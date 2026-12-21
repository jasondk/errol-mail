"""
Hints in tool output must name tools that exist.

list_attachments used to tell the caller to use `extract_attachment(...)`,
a tool Errol does not have (the tool is get_attachment).
"""

import re
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent / "server.py"


def test_every_tool_named_in_a_hint_exists():
    source = SERVER.read_text(encoding="utf-8")
    tools = set(re.findall(r"@mcp\.tool\(\)\n@log_tool_call\ndef (\w+)\(", source))
    assert len(tools) >= 30
    # a hint is a backticked call inside a string the tools return, e.g. `get_attachment(123, 'file')`
    hinted = set(re.findall(r"`(\w+)\(", source))
    assert hinted, "expected at least one hint"
    assert sorted(hinted - tools) == []
