"""
Flag colours written through AppleScript must read back as the same colour.

Mail's AppleScript `flag index` is 0 for red up to 6 for gray, and -1 for
no flag. Errol reads a flagged message's colour from the Envelope Index as
((flags >> 39) & 7) + 1, a key of DEFAULT_FLAG_COLORS (1 = Red ... 7 = Gray).
So a colour written with index i reads back as DEFAULT_FLAG_COLORS[i + 1].

Mail itself cannot run in tests, so run_applescript is replaced by a stub
that records the script and reports success.
"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import applescript_helper  # noqa: E402
import database  # noqa: E402

COLOURS = ["red", "orange", "yellow", "green", "blue", "purple", "gray"]
MAILBOX_URL = "imap://ACCOUNT-UUID/INBOX"
FLAG_INDEX = re.compile(r"set flag index of msg to (-?\d+)")

# Made-up labels in the shape get_flag_names() returns (1 = red ... 7 = gray).
FLAG_NAMES = {
    1: "Do today",
    2: "Waiting",
    3: "Read later",
    4: "Team",
    5: "For reference",
    6: "Reply",
    7: "Grey",
}


@pytest.fixture
def scripts(monkeypatch):
    captured = []

    def fake_run_applescript(script, timeout=30, operation="unknown"):
        captured.append(script)
        return True, "SUCCESS:" + FLAG_INDEX.search(script).group(1)

    monkeypatch.setattr(applescript_helper, "run_applescript", fake_run_applescript)
    return captured


def _written_index(scripts):
    return int(FLAG_INDEX.search(scripts[-1]).group(1))


@pytest.mark.parametrize("colour", COLOURS)
def test_written_flag_reads_back_as_same_colour(scripts, colour):
    result = applescript_helper.set_message_flag(1, MAILBOX_URL, colour)

    assert result["success"] is True
    index = _written_index(scripts)
    assert database.DEFAULT_FLAG_COLORS.get(index + 1, "").lower() == colour


def test_clearing_writes_no_flag(scripts):
    result = applescript_helper.clear_message_flag(1, MAILBOX_URL)

    assert result["success"] is True
    assert _written_index(scripts) == -1


def test_flag_label_resolves_to_its_colour():
    assert database.flag_color_name("Do today", FLAG_NAMES) == "red"
    assert database.flag_color_name("for REFERENCE", FLAG_NAMES) == "blue"


def test_colour_names_pass_through():
    assert database.flag_color_name("Purple", FLAG_NAMES) == "purple"
    assert database.flag_color_name("grey", FLAG_NAMES) == "gray"


def test_partial_or_unknown_label_is_rejected():
    assert database.flag_color_name("reference", FLAG_NAMES) is None
    assert database.flag_color_name("urgent", FLAG_NAMES) is None
