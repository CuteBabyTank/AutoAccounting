"""Background detection + extraction for AutoAccounting uploads.

Each job opens its own session (no request context), binds its validated firm owner for
RLS independently of the initiating user's membership, and commits before every Gemini call so
no transaction is held open across the network (transaction pooler).
"""

import asyncio
import logging
import random
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session
from app.dependencies import bind_session_user
from app.models.accounting import AAAccount, AACompany, AADocument, AAFile, AASupplierRule, AAUpload
from app.models.user import User, UserRole
from app.services.memberships import is_firm_owner
from app.services import gemini_service
from app.services.accounting import audit, duplicates, gemini as aa_gemini
from app.services.accounting.assignment import lock_firm
from app.services.accounting.field_hints import document_hints
from app.services.accounting.classify import (
    CompanyProfile, classify_document, duplicate_key, empty_document_fields, mark_duplicates,
)
from app.services.accounting.books import bank
from app.services.accounting.books.chart import Chart
from app.services.accounting.books.links import relink_receipts
from app.services.accounting.review_rules import flag_locked
from app.services.accounting.jobs import INTERRUPTED_MESSAGE, MAX_INTERRUPTS, RUNNING_STATUSES, STALE_AFTER, JobSlots
from app.services.accounting.extraction import (
    DETECT_PROMPT, extract_prompt, parse_detection, parse_extraction,
)
from app.services.accounting.matching import (
    CompanyCandidate, detection_json, file_options, is_ambiguous, match_company,
)
from app.services.plans import allowance
from app.services.usage_service import increment_usage

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# Accounting jobs per instance (each holds a DB session for its run), one per firm.
_SLOTS = JobSlots(total=4)
_TASKS: set[asyncio.Task] = set()
# Uploads with a job on this instance (queued for a slot or running) -> trusted firm scope.
_ACTIVE: dict[uuid.UUID, uuid.UUID] = {}
_IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg"}
# Gemini reads in flight per extraction job: files read ahead of the one being filed, and chunks of one file.
READ_AHEAD = 3


def company_candidates(companies) -> list[CompanyCandidate]:
    return [
        CompanyCandidate(str(c.id), c.registered_name, c.tin, tuple(c.aliases or ()))
        for c in companies
    ]


def company_profile(c: AACompany) -> CompanyProfile:
    owners = tuple(n for n in (*(c.owner_names or ()), c.books_signatory or "") if n and n.strip())
    return CompanyProfile(
        c.tin, c.registered_name, tuple(c.aliases or ()), c.vat_status == "vat", c.fiscal_year_end_month,
        is_withholding_agent=bool(c.is_withholding_agent or c.is_top_withholding_agent), owner_names=owners,
    )


def _spawn(upload_id: uuid.UUID, firm_id: uuid.UUID, coro: Coroutine[Any, Any, None]) -> None:
    _ACTIVE[upload_id] = firm_id
    task = asyncio.create_task(coro)
    _TASKS.add(task)

    def done(t: asyncio.Task) -> None:
        _TASKS.discard(t)
        _ACTIVE.pop(upload_id, None)

    task.add_done_callback(done)


def start_detection(upload_id: uuid.UUID, user_id: str, firm_id: uuid.UUID) -> None:
    _spawn(upload_id, firm_id, _guarded(run_detection, upload_id, user_id, firm_id))


def start_extraction(upload_id: uuid.UUID, user_id: str, firm_id: uuid.UUID) -> None:
    _spawn(upload_id, firm_id, _guarded(run_extraction, upload_id, user_id, firm_id))


def is_running(upload_id: uuid.UUID) -> bool:
    """A job for this upload is queued or running on this instance (it may look stale while it waits for a slot)."""
    return upload_id in _ACTIVE


def resume(upload_id: uuid.UUID, user_id: str, firm_id: uuid.UUID, status: str) -> None:
    """Restart a dead job where it stopped: both jobs only pick up files they haven't finished."""
    (start_detection if status == "detecting" else start_extraction)(upload_id, user_id, firm_id)


async def release_running() -> None:
    """Shutdown: stop this instance's jobs and date their uploads back past ``STALE_AFTER``, so the next read
    resumes them at once instead of waiting for them to go stale (deploys, Cloud Run scale-in)."""
    if not _ACTIVE:
        return
    active = dict(_ACTIVE)
    tasks = list(_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=3)
    back = datetime.now(timezone.utc) - STALE_AFTER - timedelta(minutes=1)
    for upload_id, firm_id in active.items():
        try:
            async with async_session() as db:
                await _bind_job_firm(db, firm_id)
                await db.execute(
                    update(AAUpload)
                    .where(AAUpload.id == upload_id, AAUpload.enterprise_id == firm_id,
                           AAUpload.status.in_(RUNNING_STATUSES))
                    .values(updated_at=back)
                )
                await db.commit()
        except Exception:
            logger.exception("accounting_job_release_failed upload_id=%s", upload_id)


async def _guarded(job: Callable[[uuid.UUID, str, uuid.UUID], Awaitable[None]], upload_id: uuid.UUID,
                   user_id: str, firm_id: uuid.UUID) -> None:
    try:
        async with _SLOTS.slot(str(firm_id)):
            await job(upload_id, user_id, firm_id)
    except Exception:
        logger.exception("accounting_job_failed upload_id=%s", upload_id)
        await _fail_upload(upload_id, user_id, firm_id)


FAILED_MESSAGE = "Processing failed. Retry this upload or drop the file again."


async def _fail_upload(upload_id: uuid.UUID, user_id: str, firm_id: uuid.UUID) -> None:
    """Final failure cannot resume: mark the upload failed and its unfinished files ``error`` (releasing their
    pending-page reservations so retry_upload can reclaim them) atomically with the audit event, as the GET
    recovery path does. Keeps finished files. A failing cleanup (a transient DB error, or a firm binding that
    raises) is retried, then tried under the initiating user's own binding; RLS and the firm check below keep
    that to this firm's upload. Never raises."""

    async def bind_owner(db: AsyncSession) -> None:
        await _bind_job_firm(db, firm_id)

    async def bind_initiator(db: AsyncSession) -> None:
        await bind_session_user(db, user_id, str(firm_id))  # the initiator acting in this upload's firm

    for attempt, bind in enumerate((bind_owner, bind_owner, bind_initiator), 1):
        try:
            async with async_session() as db:
                await bind(db)
                await lock_firm(db, firm_id)
                upload = await db.get(AAUpload, upload_id)
                if upload is None or upload.enterprise_id != firm_id:
                    return
                files = list((await db.execute(select(AAFile).where(
                    AAFile.enterprise_id == firm_id, AAFile.upload_id == upload_id,
                ))).scalars().all())
                before = {"status": upload.status,
                          "files": [{"id": str(f.id), "status": f.status} for f in files]}
                upload.status = "failed"
                for f in files:
                    if f.status in ("uploaded", "detected", "extracting"):
                        f.status, f.error_message = "error", FAILED_MESSAGE
                audit.record(db, ent=firm_id, company_id=None, user=None, entity="upload", entity_id=upload_id,
                             action="fail", before=before,
                             after={"status": upload.status,
                                    "files": [{"id": str(f.id), "status": f.status} for f in files]},
                             reason="Background processing failed")
                await db.commit()
                return
        except Exception:
            logger.exception("accounting_job_fail_cleanup_failed upload_id=%s attempt=%d", upload_id, attempt)


async def _bind_job_firm(db: AsyncSession, firm_id: uuid.UUID) -> User:
    """The server-supplied firm owns persistence; the initiating user is attribution only."""
    owner = await db.get(User, firm_id)  # users is outside accounting RLS
    # Ownership is the own-space membership (the users row only mirrors the owner's default space).
    if owner is None or not await is_firm_owner(db, owner):
        raise ValueError("Upload firm owner is missing or invalid")
    await bind_session_user(db, str(owner.id))
    return owner


async def _first_page(stored_path: str, file_type: str, page: int = 0) -> tuple[bytes, str]:
    loop = asyncio.get_running_loop()
    if file_type == "pdf":
        from app.services.accounting.render_pool import run_pdf_work

        data = await run_pdf_work(gemini_service.render_pdf_page_jpeg, stored_path, page, wait=True)
        return data, "image/jpeg"
    data = await loop.run_in_executor(None, Path(stored_path).read_bytes)
    return data, _IMAGE_MIME[file_type]


# A sub-PDF only holds resources from its own pages, so a real one is never much bigger than the whole file.
# Past twice the file (or this floor, for small files) it is a file built to balloon: refused, not held in memory.
CHUNK_BYTES_FLOOR = 64 * 1024 * 1024


def _build_chunk(stored_path: str, start0: int, end0: int) -> bytes:
    limit = max(2 * Path(stored_path).stat().st_size, CHUNK_BYTES_FLOOR)
    return aa_gemini.pdf_chunk(stored_path, start0, end0, limit=limit)


async def _chunks(stored_path: str, file_type: str) -> list[tuple[str, int, int]]:
    """(mime, start_page_0, end_page_0) pieces to send to the reader; bytes are built by ``_chunk_bytes``."""
    loop = asyncio.get_running_loop()
    if file_type == "pdf":
        count = await loop.run_in_executor(None, gemini_service.get_pdf_page_count_safe, stored_path)
        if count > settings.max_pdf_pages:
            raise ValueError(f"PDF has {count} pages; the limit is {settings.max_pdf_pages}")
        return [("application/pdf", s, e) for s, e in aa_gemini.pdf_chunk_ranges(max(count, 1))]
    return [(_IMAGE_MIME[file_type], 0, 0)]


# Chunk builds run on their own small pool (each opens its own documents; concurrent builds differ only in the
# random trailer /ID). One upload job builds one chunk at a time (``run_extraction`` shares one lock across its
# files), and a job holds a whole firm (JobSlots), so a firm never holds more than one builder: at most
# CHUNK_BUILDERS builds are in memory at once, each bounded by its file, and other firms keep a builder free.
CHUNK_BUILDERS = 3
_CHUNK_THREADS = ThreadPoolExecutor(max_workers=CHUNK_BUILDERS, thread_name_prefix="pdf-chunk")


async def _chunk_bytes(stored_path: str, file_type: str, start0: int, end0: int) -> bytes:
    loop = asyncio.get_running_loop()
    if file_type == "pdf":
        return await loop.run_in_executor(_CHUNK_THREADS, _build_chunk, stored_path, start0, end0)
    return await loop.run_in_executor(None, Path(stored_path).read_bytes)


async def _read_chunk(file_id: uuid.UUID, data: bytes, mime: str, start0: int, end0: int, prompt: str,
                      user_id: str) -> tuple[int, int, list | None]:
    """(start page, page count, extracted documents or None) for one chunk."""
    pages = end0 - start0 + 1
    # Gemini occasionally replies with valid JSON but no documents for a whole
    # chunk; retry once, then file a placeholder so those pages land in review.
    for attempt in (1, 2):
        raw = await aa_gemini.call_gemini_raw(data, mime, prompt, user_id)
        extracted = parse_extraction(raw, page_offset=start0, chunk_pages=pages)
        if extracted:
            return start0, pages, extracted
        logger.warning(
            "accounting_empty_chunk file_id=%s pages=%d-%d attempt=%d",
            file_id, start0 + 1, end0 + 1, attempt,
        )
    return start0, pages, None


async def read_chunks(stored_path: str, file_type: str,
                      read: Callable[[bytes, str, int, int], Awaitable[_T]],
                      building: asyncio.Lock | None = None, done: Callable[[], None] | None = None) -> list[_T]:
    """``read(data, mime, start0, end0)`` for every chunk of a file, at most ``chunks_at_once()`` at a time, each
    chunk built inside that gate and one build at a time per ``building`` lock; results in page order. ``done`` is
    called (synchronously) after each chunk is read. No database. Shared by uploads and the Extract tab."""
    gate = asyncio.Semaphore(aa_gemini.chunks_at_once())
    building = building or asyncio.Lock()  # the job's: one build at a time for all of its files

    async def one(chunk: tuple[str, int, int]) -> _T:
        mime, start0, end0 = chunk
        async with gate:  # build the chunk inside the gate: at most chunks_at_once() sub-PDFs exist per file
            async with building:
                data = await _chunk_bytes(stored_path, file_type, start0, end0)
            result = await read(data, mime, start0, end0)
        if done is not None:
            done()
        return result

    chunks = await _chunks(stored_path, file_type)
    try:
        async with asyncio.TaskGroup() as group:  # a failed chunk fails the file and cancels its other chunks
            tasks = [group.create_task(one(c)) for c in chunks]
    except ExceptionGroup as eg:
        raise eg.exceptions[0] from None
    return [t.result() for t in tasks]


async def _read_file(file_id: uuid.UUID, stored_path: str, file_type: str, prompt: str,
                     user_id: str, building: asyncio.Lock | None = None) -> list[tuple[int, int, list | None]]:
    """Every chunk of a file, at most ``chunks_at_once()`` read at a time, in page order. No database."""

    async def read(data: bytes, mime: str, start0: int, end0: int) -> tuple[int, int, list | None]:
        return await _read_chunk(file_id, data, mime, start0, end0, prompt, user_id)

    return await read_chunks(stored_path, file_type, read, building)


async def _claim_file(db, file_id: uuid.UUID, company_id: uuid.UUID, sha256: str, stored_path: str) -> bool:
    """Mark a file as extracting, or as a duplicate if the same file is already filed for the company.

    A partial unique index on (company_id, sha256) for extracting/extracted files makes
    the claim atomic, so the same file dropped in two tabs is only read and billed once.
    Earlier copies whose documents were all deleted are superseded first.
    """
    has_live_docs = exists().where(AADocument.file_id == AAFile.id, AADocument.deleted_at.is_(None))
    await db.execute(
        update(AAFile)
        .where(
            AAFile.company_id == company_id, AAFile.sha256 == sha256, AAFile.id != file_id,
            AAFile.status == "extracted", ~has_live_docs,
        )
        .values(status="superseded")
    )
    f = await db.get(AAFile, file_id)
    f.status = "extracting"
    try:
        await db.commit()
        return True
    except IntegrityError:
        await db.rollback()
        f = await db.get(AAFile, file_id)
        f.status = "duplicate"
        await db.commit()
        await asyncio.get_running_loop().run_in_executor(None, lambda: Path(stored_path).unlink(missing_ok=True))
        return False


async def _store_statement(db, doc: AADocument) -> None:
    """Save a bank statement's lines; a bad statement never fails the file (its document is still filed)."""
    try:
        async with db.begin_nested():
            await bank.store_statement(db, doc)
    except Exception:
        logger.exception("accounting_statement_failed document_id=%s", doc.id)


# Shown to the firm when the reading service itself failed (out of credit, quota, outage): not the file's fault.
READER_DOWN_MESSAGE = "Our document reader was unavailable, so this file wasn't read. Drop it again in a little while."


def sample_pages(page_count: int) -> list[int]:
    """0-based pages to read for detection: the first, plus one random later page when the file has one."""
    return [0] if page_count <= 1 else [0, random.randrange(1, page_count)]


async def run_detection(upload_id: uuid.UUID, user_id: str, firm_id: uuid.UUID) -> None:
    async with async_session() as db:
        await _bind_job_firm(db, firm_id)
        upload = await db.get(AAUpload, upload_id)
        if upload is None:
            return
        if upload.enterprise_id != firm_id:
            raise ValueError("Upload does not belong to the job's firm")
        companies = (await db.execute(
            select(AACompany).where(AACompany.enterprise_id == upload.enterprise_id, AACompany.archived_at.is_(None))
        )).scalars().all()
        candidates = company_candidates(companies)
        files = (await db.execute(
            select(AAFile)
            .where(AAFile.enterprise_id == firm_id, AAFile.upload_id == upload_id, AAFile.status == "uploaded")
            .order_by(AAFile.created_at)
        )).scalars().all()
        jobs = [(f.id, f.stored_path, f.file_type, f.page_count or 1) for f in files]
        await db.commit()

        async def read_page(stored_path: str, file_type: str, page: int):
            image, mime = await _first_page(stored_path, file_type, page)
            return parse_detection(await aa_gemini.call_gemini_raw(image, mime, DETECT_PROMPT, user_id))

        for file_id, stored_path, file_type, page_count in jobs:
            f = await db.get(AAFile, file_id)
            if (f.interrupts or 0) >= MAX_INTERRUPTS:
                f.status = "error"
                f.error_message = INTERRUPTED_MESSAGE
                upload = await db.get(AAUpload, upload_id)
                upload.processed_files += 1
                await db.commit()
                continue
            # Durable before opening the PDF. Keep "uploaded" so pending-page budget checks still count it.
            f.detection = {"_in_progress": True}
            await db.commit()
            try:
                pages = sample_pages(page_count) if file_type == "pdf" else [0]
                # The first page decides; a second page (when there is one) is read side by side to catch a file
                # that isn't what its first page suggests. Only the first page's failure fails the file.
                reads = await asyncio.gather(*(read_page(stored_path, file_type, p) for p in pages),
                                             return_exceptions=True)
                if isinstance(reads[0], BaseException):
                    raise reads[0]
                ok = [(p + 1, d) for p, d in zip(pages, reads) if not isinstance(d, BaseException)]
                detection = ok[0][1]
                matches = [match_company(d.seller, d.buyer, candidates) for _, d in ok]
                options = file_options(ok, candidates, suggested=matches[0].company_id)
                ambiguous = is_ambiguous(matches, options)
                if ambiguous:  # nothing is suggested: order by what the pages share
                    options = file_options(ok, candidates)
                result = detection_json(detection, matches[0], options, ambiguous, [p for p, _ in ok])
            except Exception as e:  # one bad file never blocks the rest
                logger.warning("accounting_detect_failed file_id=%s error=%s", file_id, str(e)[:200])
                result = {"error": str(e)[:200]}
                if isinstance(e, aa_gemini.ReaderUnavailable):  # quota / outage: the file itself may be fine
                    result["reader_down"] = True
            f = await db.get(AAFile, file_id)
            f.detection = result
            f.status = "detected"
            upload = await db.get(AAUpload, upload_id)
            upload.processed_files += 1
            await db.commit()

        upload = await db.get(AAUpload, upload_id)
        upload.status = "awaiting_confirmation"
        await db.commit()


async def run_extraction(upload_id: uuid.UUID, user_id: str, firm_id: uuid.UUID) -> None:
    async with async_session() as db:
        owner = await _bind_job_firm(db, firm_id)
        upload = await db.get(AAUpload, upload_id)
        if upload is None:
            return
        if upload.enterprise_id != firm_id:
            raise ValueError("Upload does not belong to the job's firm")
        enterprise_scope = firm_id
        # Only an explicitly admin-owned scope is exempt. Uploader membership cannot change the payer.
        enterprise_id = None if owner.role == UserRole.ADMIN else enterprise_scope
        # The pages count against the uploader's seat (the owner's for email; allowance checks membership).
        seat = None if upload.source == "email" else upload.uploaded_by
        building = asyncio.Lock()  # this job's chunk builds, one at a time across all its files

        files = (await db.execute(
            select(AAFile)
            .where(
                AAFile.enterprise_id == enterprise_scope,
                AAFile.upload_id == upload_id,
                AAFile.company_id.is_not(None),
                AAFile.status.in_(("uploaded", "detected")),
            )
            .order_by(AAFile.created_at)
        )).scalars().all()
        jobs = [(f.id, f.company_id, f.stored_path, f.file_type, f.page_count, f.sha256) for f in files]
        company_ids = list({company_id for _, company_id, *_ in jobs})

        companies = (await db.execute(
            select(AACompany).where(AACompany.id.in_(company_ids), AACompany.enterprise_id == enterprise_scope, AACompany.archived_at.is_(None))
        )).scalars().all() if company_ids else []
        profiles = {c.id: company_profile(c) for c in companies}
        prompts = {c.id: extract_prompt(c.registered_name, c.tin, c.business_type) for c in companies}
        all_tins = (await db.execute(
            select(AACompany.id, AACompany.tin)
            .where(AACompany.enterprise_id == enterprise_scope, AACompany.tin != "")
        )).all()
        rules: dict[uuid.UUID, dict[str, tuple[str, str]]] = {}
        for r in (await db.execute(
            select(AASupplierRule).where(AASupplierRule.company_id.in_(company_ids))
        )).scalars().all() if company_ids else []:
            rules.setdefault(r.company_id, {})[r.counterparty_tin] = (r.category, r.account)
        locks = await _locked_charts(db, company_ids)
        seen: dict[uuid.UUID, set[tuple[str, str]]] = {cid: set() for cid in company_ids}
        for company_id, seller_tin, seller_name, doc_number in (await db.execute(
            select(AADocument.company_id, AADocument.seller_tin, AADocument.seller_name, AADocument.doc_number)
            .where(
                AADocument.company_id.in_(company_ids),
                AADocument.doc_number != "",
                AADocument.deleted_at.is_(None),
            )
        )).all() if company_ids else []:
            key = duplicate_key({"seller_tin": seller_tin, "seller_name": seller_name, "doc_number": doc_number})
            if key:
                seen[company_id].add(key)

        upload.status = "extracting"
        upload.total_files = len(jobs)
        upload.processed_files = 0
        await db.commit()

        # Gemini reads up to READ_AHEAD files at once (it is the slow part); their rows are written one file at a
        # time, in order, as each read finishes.
        reading: deque[tuple[tuple, asyncio.Task | None]] = deque()
        pending = iter(jobs)
        try:
            while True:
                while len(reading) < READ_AHEAD and (job := next(pending, None)) is not None:
                    file_id, company_id, stored_path, file_type, _, sha256 = job
                    if not await _claim_file(db, file_id, company_id, sha256, stored_path):
                        upload = await db.get(AAUpload, upload_id)
                        upload.processed_files += 1
                        await db.commit()
                        continue
                    prompt = prompts.get(company_id)
                    task = asyncio.create_task(_read_file(file_id, stored_path, file_type, prompt, user_id,
                                                          building)) if prompt else None
                    reading.append((job, task))
                if not reading:
                    break
                (file_id, company_id, stored_path, file_type, page_count, sha256), task = reading.popleft()
                profile = profiles.get(company_id)
                others = frozenset(t for cid, t in all_tins if cid != company_id)
                new_seen = seen[company_id]
                try:
                    if profile is None:
                        raise ValueError("company no longer exists")
                    rows = []
                    for start0, pages, extracted in await task:
                        if extracted:
                            for ext in extracted:
                                fields = classify_document(ext, profile, rules.get(company_id, {}), others)
                                fields["field_hints"] = document_hints(
                                    getattr(ext, "raw", None), getattr(ext, "page_offset", 0), fields)
                                rows.append(fields)
                        else:
                            rows.append(empty_document_fields(pages, page_start=start0 + 1))
                    if not rows:
                        rows = [empty_document_fields(page_count)]
                    if company_id in locks:
                        for fields in rows:
                            flag_locked(fields, *locks[company_id])
                    new_seen = mark_duplicates(rows, seen[company_id])
                    added = [AADocument(enterprise_id=enterprise_scope, company_id=company_id, file_id=file_id, **fields)
                             for fields in rows]
                    db.add_all(added)

                    await db.flush()  # surface bad rows (e.g. out-of-range amounts) inside this file's try
                    for doc in added:
                        if doc.doc_type == "statement":
                            await _store_statement(db, doc)
                    f = await db.get(AAFile, file_id)
                    if not f.pages_charged and enterprise_id is not None:
                        ent = await db.get(User, enterprise_id)
                        if ent is None or not await is_firm_owner(db, ent):  # never an admin here (unbilled)
                            raise ValueError("Upload firm owner is missing or invalid")
                        await allowance.charge_pages(db, ent, seat, page_count)
                        await increment_usage(db, enterprise_id, page_count)
                        f.pages_charged = True
                    f.status = "extracted"
                    f.error_message = None
                    filed = True
                except Exception as e:  # file-level isolation: one bad file never fails the upload
                    logger.exception("accounting_extract_failed file_id=%s", file_id)
                    await db.rollback()
                    f = await db.get(AAFile, file_id)
                    f.status = "error"
                    f.error_message = (READER_DOWN_MESSAGE if isinstance(e, aa_gemini.ReaderUnavailable)
                                       else str(e)[:500])  # provider errors (billing, quota) stay in the log
                    filed = False
                upload = await db.get(AAUpload, upload_id)
                upload.processed_files += 1
                await db.commit()  # nothing stays open while the next read is awaited
                if filed:
                    seen[company_id] = new_seen  # adopt keys only once this file's rows are committed

        finally:  # job cancelled (shutdown) or failed: stop the reads still in flight
            for _, task in reading:
                if task is not None:
                    task.cancel()

        for company_id in company_ids:
            try:
                await lock_firm(db, enterprise_scope)
                await relink_receipts(db, company_id)
                await duplicates.refresh_flags(db, company_id)  # copies dropped in earlier uploads too
                company = await db.get(AACompany, company_id)
                if company is not None:
                    # New statement lines, or new documents they pay; lines already posting in retained history
                    # (closed / filed / reconciled) keep their matches.
                    from app.services.accounting import deletion
                    await bank.rematch(db, company, line_ids=await deletion.rematchable_line_ids(db, company))
                await db.commit()
            except Exception:  # linking is a convenience; never fail the upload over it
                logger.exception("accounting_relink_failed company_id=%s", company_id)
                await db.rollback()

        upload = await db.get(AAUpload, upload_id)
        upload.status = "done"
        await db.commit()


async def _locked_charts(db, company_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[Chart, dict[str, str]]]:
    """Chart + supplier default accounts of the companies that have a locked account (the only ones whose new
    documents can need ``account_locked``)."""
    from app.services.accounting.books.loader import _chart_account

    if not company_ids:
        return {}
    locked = set((await db.execute(select(AAAccount.company_id).where(
        AAAccount.company_id.in_(company_ids), AAAccount.locked.is_(True)).distinct())).scalars().all())
    out: dict[uuid.UUID, tuple[Chart, dict[str, str]]] = {}
    for cid in locked:
        rows = (await db.execute(select(AAAccount).where(AAAccount.company_id == cid))).scalars().all()
        gl = dict((await db.execute(select(AASupplierRule.counterparty_tin, AASupplierRule.gl_account_code).where(
            AASupplierRule.company_id == cid, AASupplierRule.gl_account_code != ""))).all())
        out[cid] = (Chart(_chart_account(r) for r in rows), gl)
    return out
