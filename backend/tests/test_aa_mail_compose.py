from email import message_from_bytes, policy

import pytest

from app.services.accounting.mail import compose


def test_build_message_headers_and_footer():
    raw = compose.build_message(firm_name="Mabuhay CPAs", handle="mabuhay-cpas", code="abcde23456",
        to="owner@client.ph", cc=["bk@client.ph"], subject="Missing documents", body="Hi",
        message_id="m1", in_reply_to="<m0@autoaccounting.ph>", references=["<m0@autoaccounting.ph>"])
    m = message_from_bytes(raw, policy=policy.default)
    assert b'From: "Mabuhay CPAs via AutoAccounting" <mabuhay-cpas@autoaccounting.ph>' in raw  # the parser drops needless quotes
    assert m["From"].addresses[0].display_name == "Mabuhay CPAs via AutoAccounting"
    assert m["From"].addresses[0].addr_spec == "mabuhay-cpas@autoaccounting.ph"
    assert m["Reply-To"] == "mabuhay-cpas+abcde23456@autoaccounting.ph"
    assert m["Message-ID"] == "<m1@autoaccounting.ph>" and m["In-Reply-To"] == "<m0@autoaccounting.ph>"
    assert "Reply to this email to answer Mabuhay CPAs." in m.get_content()


def test_header_injection_refused():
    with pytest.raises(ValueError):
        compose.build_message(firm_name="X", handle="x-firm", code="a"*10, to="a@b.ph", cc=[],
            subject="hi\r\nBcc: evil@x.com", body="b", message_id="m", in_reply_to=None, references=[])
    with pytest.raises(ValueError):
        compose.build_message(firm_name="X\nBcc: e@x.com", handle="x-firm", code="a"*10, to="a@b.ph", cc=[],
            subject="hi", body="b", message_id="m", in_reply_to=None, references=[])


def test_firm_name_quotes_stripped():
    raw = compose.build_message(firm_name='A "B" CPAs', handle="ab-cpas", code="a"*10, to="a@b.ph", cc=[],
        subject="hi", body="b", message_id="m", in_reply_to=None, references=[])
    assert b'From: "A B CPAs via AutoAccounting" <ab-cpas@autoaccounting.ph>' in raw


def test_reply_code_shape():
    c = compose.new_reply_code()
    assert len(c) == 10 and set(c) <= set("abcdefghijklmnopqrstuvwxyz234567")


def test_valid_address():
    assert compose.valid_address("Owner <OWNER@Client.PH>") == "owner@client.ph"
    assert compose.valid_address("not an email") is None
    assert compose.valid_address("a@b@c.ph") is None


def test_ref_lines():
    assert compose.ref_lines([{"label": "Invoice Acme 2026-10-01", "page": 2}]) == "• Invoice Acme 2026-10-01, page 2"
