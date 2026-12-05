from pathlib import Path

from app.services.accounting.mail.parse import ParsedPart, classify_part, parse, safe_filename, split_quoted

F = Path(__file__).parent / "fixtures" / "mail"


def test_gmail_reply_threading_and_quote():
    m = parse((F / "gmail_reply.eml").read_bytes())
    assert m.to == ["mabuhay-cpas+abcde23456@autoaccounting.ph"]
    assert m.cc == ["ana@example.com"]
    assert m.from_addr == "juan@gmail.com" and m.from_name == "Juan Dela Cruz"
    assert m.in_reply_to == "<m1@autoaccounting.ph>"
    assert m.references == ["<m0@autoaccounting.ph>", "<m1@autoaccounting.ph>"]
    assert m.dmarc == "pass"
    assert m.body_text.startswith("Here is the October 2307")
    assert "wrote:" in m.quoted_text and "wrote:" not in m.body_text


def test_outlook_quote_split():
    body, quoted = split_quoted("Attached.\n\nFrom: Juan\nSent: Monday\nTo: x\nSubject: y\n\nold")
    assert body == "Attached." and quoted.startswith("From: Juan")


def test_outlook_fixture_dmarc_fail_and_split():
    m = parse((F / "outlook_reply.eml").read_bytes())
    assert m.dmarc == "fail" and m.body_text == "Attached."


def test_split_quoted_variants():
    assert split_quoted("Hi\nOn Mon, Nov 3, 2026 at 9:00 AM Someone\n<a@b.c> wrote:\nold")[0] == "Hi"
    assert split_quoted("Hi\n-----Original Message-----\nold") == ("Hi", "-----Original Message-----\nold")
    assert split_quoted("Hi\n> old\n> older")[0] == "Hi"
    assert split_quoted("From: me\nnothing else") == ("From: me\nnothing else", "")


def test_html_only_becomes_text():
    m = parse((F / "html_only.eml").read_bytes())
    assert "<" not in m.body_text and "Thanks & regards" in m.body_text
    assert "color" not in m.body_text


def test_iphone_heic_and_inline_logo():
    m = parse((F / "iphone_heic.eml").read_bytes())
    states = {p.filename: classify_part(p)[0] for p in m.parts}
    assert states["IMG_0001.HEIC"] == "skip"
    assert states["receipt.jpg"] == "read"
    assert [s for n, s in states.items() if n not in ("IMG_0001.HEIC", "receipt.jpg")] == ["skip_silent"]
    logo = next(p for p in m.parts if p.filename == "logo.png")
    assert logo.inline and logo.cid == "logo1"


def test_classify_reasons():
    big = b"x" * 30000
    assert classify_part(ParsedPart("a.heic", "image/heic", big, False, None)) == (
        "skip", "iPhone photo format. Ask the client to send it as a photo/JPEG.")
    assert classify_part(ParsedPart("a.docx", "application/octet-stream", big, False, None)) == (
        "skip", "Word and Excel files can't be read yet. Ask for a PDF.")
    assert classify_part(ParsedPart("a.zip", "application/zip", big, False, None)) == (
        "skip", "This file type can't be read.")
    assert classify_part(ParsedPart("a.pdf", "application/pdf", b"x", False, None)) == ("read", "")
    assert classify_part(ParsedPart("a.png", "image/png", b"x" * 100, False, None))[0] == "skip_silent"


def test_missing_message_id_uses_hash():
    assert parse((F / "no_message_id.eml").read_bytes()).message_id.startswith("sha256:")


def test_garbage_does_not_raise():
    m = parse(b"\x00\xff\xfe\x01garbage\r\n\r\n\x80")
    assert m.message_id.startswith("sha256:") and m.parts == [] and m.to == []
    assert parse(b"").message_id.startswith("sha256:")


def test_safe_filename():
    assert safe_filename("../../etc/pa:ss\\wd.pdf") == "wd.pdf"
    assert safe_filename("a\x00b\n.pdf") == "ab.pdf"
    assert safe_filename("") == "attachment" and safe_filename("///") == "attachment"
    assert len(safe_filename("x" * 300 + ".pdf")) <= 120


def test_large_inline_photo_is_read():
    big = b"\xff\xd8\xff\xe0" + b"x" * 70_000
    assert classify_part(ParsedPart("photo.jpg", "image/jpeg", big, True, "img1")) == ("read", "")
    assert classify_part(ParsedPart("logo.jpg", "image/jpeg", b"x" * 50_000, True, "img1"))[0] == "skip_silent"
    assert classify_part(ParsedPart("a.jpg", "image/jpeg", b"x" * 100, False, None))[0] == "skip_silent"


def _mail(*ar: str, frm: str = "a@b.co") -> bytes:
    heads = "".join(f"Authentication-Results: {h}\r\n" for h in ar)
    return (heads + f"From: {frm}\r\nTo: x@y.co\r\nSubject: s\r\n\r\nhi\r\n").encode()


def test_dmarc_only_from_trusted_topmost():
    t = "mx.cloudflare.net"
    forged = _mail("mx.cloudflare.net; dmarc=fail header.from=b.co", "evil.example; dmarc=pass")
    assert parse(forged, trusted_authserv=t).dmarc == "fail"
    assert parse(_mail("evil.example; dmarc=pass"), trusted_authserv=t).dmarc == ""
    assert parse(_mail("MX.Cloudflare.NET; spf=pass; dmarc=pass"), trusted_authserv=t).dmarc == "pass"
    assert parse(_mail("mx.cloudflare.net; dmarc=temperror"), trusted_authserv=t).dmarc == "none"
    assert parse(_mail(), trusted_authserv=t).dmarc == ""


def test_safe_filename_dots():
    assert safe_filename(".") == "attachment" and safe_filename("..") == "attachment"
    assert safe_filename("....") == "attachment"
    assert safe_filename(".htaccess") == "htaccess"


def test_dmarc_ignores_quoted_and_comment_injection():
    h = 'mx.cloudflare.net; spf=pass smtp.mailfrom="a;dmarc=pass" (comment; dmarc=pass (nested \\) x)); dmarc=fail header.from=client.ph'
    assert parse(_mail(h, frm="Bob <bob@client.ph>"), trusted_authserv="mx.cloudflare.net").dmarc == "fail"


def test_dmarc_two_results_rejected():
    h = "mx.cloudflare.net; dmarc=pass header.from=client.ph; dmarc=fail header.from=client.ph"
    assert parse(_mail(h, frm="bob@client.ph"), trusted_authserv="mx.cloudflare.net").dmarc == ""


def test_dmarc_header_from_mismatch():
    h = "mx.cloudflare.net; dmarc=pass header.from=other.ph"
    assert parse(_mail(h, frm="bob@client.ph"), trusted_authserv="mx.cloudflare.net").dmarc == ""
