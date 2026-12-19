"""Filing a set of files as one upload: stream + compress, dedupe against the company, add rows, reserve pages.

Shared by the upload route (files dropped in the app) and inbound client email (reply attachments). The caller
commits, then starts extraction (company known) or detection (no company) when ``fresh`` is non-zero.
"""

import shutil
import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import RateLimiter
from app.config import settings
from app.models.accounting import AACompany, AADocument, AAFile, AAUpload
from app.models.user import User
from app.services.accounting import audit
from app.services.accounting.assignment import lock_firm
from app.services.accounting.storage import filed_hashes, stream_upload, upload_dir
from app.services.plans import allowance

ARCHIVED_MESSAGE = "Restore the company before uploading files"


class CompanyArchived(ValueError):
    """The company was archived while the files were being stored."""


class BudgetExceeded(ValueError):
    """The firm's plan can't take these pages on top of what is already waiting to be read. ``reason`` is
    ``plan_inactive`` (the plan has lapsed) or ``pages_used`` (no seat / pool room)."""

    def __init__(self, message: str, reason: str = "pages_used") -> None:
        super().__init__(message)
        self.reason = reason

upload_limiter = RateLimiter(max_attempts=20, window_seconds=600)


def upload_gate(user: User, n_files: int) -> None:
    """Checks every route that files uploads shares: storage configured, per-person rate, files per drop."""
    if settings.environment == "production" and not settings.accounting_dir:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "AutoAccounting storage is not configured yet")
    if not upload_limiter.check_and_record(str(user.id)):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many uploads. Please try again later.",
            headers={"Retry-After": "60"},
        )
    if n_files > settings.max_batch_size:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Upload exceeds the maximum of {settings.max_batch_size} files")


async def ingest_files(db: AsyncSession, *, ent: uuid.UUID, company: AACompany | None, uploaded_by: uuid.UUID,
                       files: list[UploadFile], shrunk: list[bool], source: str, enterprise: User | None,
                       actor: User | None = None) -> tuple[uuid.UUID, int]:
    """Store ``files`` as one upload of firm ``ent``; returns ``(upload_id, fresh)``. Never commits.

    ``enterprise`` is the firm owner whose plan admits the pages (None: no reservation, as for the platform
    admin); ``actor`` is who the audit event names (None: a system event). Raises ``UploadRejected`` (a file was
    refused), ``CompanyArchived`` or ``BudgetExceeded``; on any error the files written so far are removed.
    """
    upload_id = uuid.uuid4()
    dest = upload_dir(upload_id)
    stored = []
    try:
        for f, was_shrunk in zip(files, shrunk):
            stored.append(await stream_upload(f, dest, was_shrunk))

        await lock_firm(db, ent)
        if company is not None:
            # Compression happens before the lock; then re-check archive status so an overlapping retirement
            # cannot admit a new drop after the archive's pending-upload guard has passed.
            company = (await db.execute(select(AACompany).where(
                AACompany.id == company.id, AACompany.enterprise_id == ent,
            ).with_for_update().execution_options(populate_existing=True))).scalar_one()
            if company.archived_at is not None:
                raise CompanyArchived(ARCHIVED_MESSAGE)

        # Dedupe is per company, so it can only happen up front when the company is known;
        # auto-detected drops are deduped atomically when extraction claims each file.
        known: set[str] = set()
        if company:
            live_docs = (
                select(func.count(AADocument.id))
                .where(AADocument.file_id == AAFile.id, AADocument.deleted_at.is_(None))
                .scalar_subquery()
            )
            rows = (await db.execute(
                select(AAFile.sha256, AAFile.company_id, AAFile.status, live_docs).where(
                    AAFile.enterprise_id == ent,
                    AAFile.sha256.in_(list({s.sha256 for s in stored})),
                )
            )).all()
            known = filed_hashes(rows, company.id)

        db.add(AAUpload(
            id=upload_id, enterprise_id=ent, uploaded_by=uploaded_by,
            preselected_company_id=company.id if company else None,
            status="extracting" if company else "detecting", source=source,
        ))
        await db.flush()
        fresh = 0
        duplicates: list[str] = []
        for s in stored:
            duplicate = s.sha256 in known
            known.add(s.sha256)
            if duplicate:
                duplicates.append(s.stored_path)
            else:
                fresh += 1
            db.add(AAFile(
                enterprise_id=ent, upload_id=upload_id,
                company_id=company.id if company and not duplicate else None,
                original_filename=s.filename, stored_path=s.stored_path, file_type=s.file_type,
                file_size=s.size, sha256=s.sha256, page_count=s.page_count,
                status="duplicate" if duplicate else "uploaded",
            ))
        upload = await db.get(AAUpload, upload_id)
        upload.total_files = fresh
        if fresh == 0:
            upload.status = "done"
        await db.flush()
        if enterprise is not None:
            try:
                await allowance.assert_admission(db, enterprise)
            except ValueError as exc:
                raise BudgetExceeded(str(exc), getattr(exc, "reason", "pages_used")) from None
        audit.record(db, ent=ent, company_id=company.id if company else None, user=actor, entity="upload",
                     entity_id=upload_id, action="create", label="Upload",
                     after={"status": upload.status, "files": [s.filename for s in stored], "new_files": fresh})
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise

    # Duplicate copies are never read, so they aren't kept (a failed commit removes the whole folder anyway).
    for path in duplicates:
        Path(path).unlink(missing_ok=True)
    return upload_id, fresh
