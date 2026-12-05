import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth.security import RateLimiter
from app.models.user import UserRole
from app.routers import accounting_mail
from app.services import email_service, features

_ID = str(uuid.uuid4())
PATHS = [f"/api/accounting/companies/{_ID}/mail", "/api/accounting/mail/threads",
         f"/api/accounting/mail/threads/{_ID}", f"/api/accounting/mail/threads/{_ID}/status"]


@pytest.mark.parametrize("path", PATHS)
def test_mail_routes_in_feature_table(path):
    hits = [key for methods, rx, key in features.ROUTES if rx.match(path)]
    assert hits and hits[0] == "mail"


def test_send_503_when_email_off(monkeypatch):
    monkeypatch.setattr(email_service, "ready", lambda: False)
    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    body = accounting_mail.MailSendIn(subject="s", body="b")
    with pytest.raises(HTTPException) as e:
        asyncio.run(accounting_mail.send_mail(uuid.uuid4(), body, user, object()))
    assert e.value.status_code == 503


def test_unread_rule():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    t = SimpleNamespace(last_direction="in", last_message_at=now)
    assert accounting_mail.is_unread(t, None)
    assert accounting_mail.is_unread(t, now - timedelta(minutes=1))
    assert not accounting_mail.is_unread(t, now)
    assert not accounting_mail.is_unread(SimpleNamespace(last_direction="out", last_message_at=now), None)


def test_limiter_counts_recipients_all_or_nothing():
    lim = RateLimiter(max_attempts=5, window_seconds=60)
    assert lim.check_and_record_n("k", 3)
    assert not lim.check_and_record_n("k", 3)   # doesn't fit: nothing consumed
    assert lim.remaining("k") == 2
    assert lim.check_and_record_n("k", 2)
    assert lim.remaining("k") == 0
