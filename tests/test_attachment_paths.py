"""
Attachment lookups must stay inside Mail's own Attachments folder.

Mail keeps large attachments outside the .emlx file, under
.../Attachments/{rowid}/{index}/{filename}. Errol finds them by the
attachment's filename, which comes from the email itself, so a sender
controls it. These tests build a fake Mail account folder with a file
outside it and check that no filename can reach that file.
"""

import sys
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import attachments  # noqa: E402

SECRET = b"secret contents outside the Mail folder"
LEGIT = b"%PDF-1.4 legitimate external attachment"


def _write_emlx(path: Path, attachment_names):
    """Write an .emlx whose attachments have empty bodies, as Mail does
    when it stores the attachment files separately."""
    msg = MIMEMultipart()
    msg["Subject"] = "test"
    msg["From"] = "sender@example.com"
    msg.attach(MIMEText("body", "plain"))
    for name in attachment_names:
        part = MIMEBase("application", "octet-stream")
        part.set_payload(b"")
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=name)
        msg.attach(part)
    raw = msg.as_bytes()
    path.write_bytes(str(len(raw)).encode() + b"\n" + raw + b'<?xml version="1.0"?>\n<plist version="1.0"><dict/></plist>\n')


@pytest.fixture
def mail_tree(tmp_path):
    """tmp/acct/Messages/123.emlx with tmp/acct/Attachments/123/1/report.pdf,
    and tmp/secret/secret.txt outside the account folder."""
    secret = tmp_path / "secret" / "secret.txt"
    secret.parent.mkdir()
    secret.write_bytes(SECRET)

    messages = tmp_path / "acct" / "Messages"
    messages.mkdir(parents=True)
    att_dir = tmp_path / "acct" / "Attachments" / "123" / "1"
    att_dir.mkdir(parents=True)
    (att_dir / "report.pdf").write_bytes(LEGIT)

    return {
        "tmp": tmp_path,
        "emlx": messages / "123.emlx",
        "secret": secret,
        "out": tmp_path / "out",
    }


def _files_under(path: Path):
    return [p for p in path.rglob("*") if p.is_file()] if path.exists() else []


def _assert_secret_not_copied(out_dir: Path):
    for f in _files_under(out_dir):
        assert f.read_bytes() != SECRET, f"secret file was copied to {f}"


def test_extract_attachment_rejects_absolute_path_name(mail_tree):
    name = str(mail_tree["secret"])
    _write_emlx(mail_tree["emlx"], [name])

    result = attachments.extract_attachment(str(mail_tree["emlx"]), name, output_dir=str(mail_tree["out"]))

    assert result["success"] is False
    _assert_secret_not_copied(mail_tree["out"])


def test_extract_attachment_rejects_parent_dir_name(mail_tree):
    # From Attachments/123/1/ up four levels is tmp/, then into secret/.
    name = "../../../../secret/secret.txt"
    _write_emlx(mail_tree["emlx"], [name])

    result = attachments.extract_attachment(str(mail_tree["emlx"]), name, output_dir=str(mail_tree["out"]))

    assert result["success"] is False
    _assert_secret_not_copied(mail_tree["out"])


def test_extract_all_attachments_skips_outside_file(mail_tree):
    name = str(mail_tree["secret"])
    _write_emlx(mail_tree["emlx"], [name])

    result = attachments.extract_all_attachments(str(mail_tree["emlx"]), output_dir=str(mail_tree["out"]))

    assert result["extracted_count"] == 0
    _assert_secret_not_copied(mail_tree["out"])


def test_list_attachments_does_not_report_outside_file_size(mail_tree):
    name = str(mail_tree["secret"])
    _write_emlx(mail_tree["emlx"], [name])

    result = attachments.list_attachments(str(mail_tree["emlx"]))

    assert result["success"] is True
    assert result["attachments"][0]["size_bytes"] == 0


def test_legitimate_external_attachment_still_extracted(mail_tree):
    _write_emlx(mail_tree["emlx"], ["report.pdf"])

    result = attachments.extract_attachment(str(mail_tree["emlx"]), "report.pdf", output_dir=str(mail_tree["out"]))

    assert result["success"] is True
    assert Path(result["output_path"]).read_bytes() == LEGIT
