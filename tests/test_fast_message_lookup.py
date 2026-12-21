"""
AppleScript message lookups address the message directly.

Asking Mail for `every message of <mailbox> whose id is N` makes it search
the whole mailbox: 7 to 33 seconds in mailboxes of 40,000 to 270,000
messages. Addressing the message by its id takes a fraction of a second
in any mailbox (measured on a real setup, 2026-12-21). The search is kept
only as a fallback for the case where the direct address fails.

Mail cannot run in tests, so run_applescript is replaced by a stub that
records the script it was given.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import applescript_helper  # noqa: E402

MAILBOX_URL = "imap://ACCOUNT-UUID/%5BGmail%5D/All%20Mail"
DIRECT = "«class mssg» id targetId of targetMailbox"
SEARCH = "every message of targetMailbox whose id is targetId"

CALLS = {
    "set_message_flag": lambda url: applescript_helper.set_message_flag(7, url, "red"),
    "clear_message_flag": lambda url: applescript_helper.clear_message_flag(7, url),
    "set_message_read_status": lambda url: applescript_helper.set_message_read_status(7, url, True),
    "open_message_in_mail": lambda url: applescript_helper.open_message_in_mail(7, url),
    "trigger_message_download": lambda url: applescript_helper.trigger_message_download(7, url),
    "trigger_message_download_silent": lambda url: applescript_helper.trigger_message_download_silent(7, url),
}


@pytest.fixture
def scripts(monkeypatch):
    captured = []

    def fake_run_applescript(script, timeout=30, operation="unknown"):
        captured.append(script)
        return True, "SUCCESS:0"

    monkeypatch.setattr(applescript_helper, "run_applescript", fake_run_applescript)
    return captured


@pytest.mark.parametrize("name", sorted(CALLS))
def test_message_is_addressed_directly_before_any_search(scripts, name):
    CALLS[name](MAILBOX_URL)
    script = scripts[-1]
    assert script.count(DIRECT) == 1
    assert script.count(SEARCH) == 1  # only as the fallback
    assert script.index(DIRECT) < script.index("on error") < script.index(SEARCH)
    assert "set targetId to 7" in script


@pytest.mark.parametrize("name", sorted(CALLS))
def test_mailbox_and_account_names_are_quoted_safely(scripts, name):
    CALLS[name]('imap://ACC"OUNT/Odd%20%22name%22%20%5Cslash')
    script = scripts[-1]
    assert 'Odd \\"name\\" \\\\slash' in script
    assert 'Odd "name"' not in script
    assert 'ACC\\"OUNT' in script


def test_applescript_text_escapes_quotes_and_backslashes():
    assert applescript_helper.applescript_text('a "b" \\ c') == 'a \\"b\\" \\\\ c'
    assert applescript_helper.applescript_text("[Gmail]/All Mail") == "[Gmail]/All Mail"
