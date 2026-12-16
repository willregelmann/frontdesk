"""Marking whose words a tool result or a prompt carries, for whatever else in the session keeps a record of them.

A result lists them as `said`, where a hook is handed it and the model isn't: `{"id", "text"}` each, with `by`, a name,
or `self`, true for the agent itself. A prompt marks them, with & < > " escaped so that nothing in them can end the
mark or name another speaker. An id is the same in both, and means the same words wherever they turn up.

A record takes what is marked as said for all that was said, so where only the start of it is shown, it is in a mark
of its own: `<excerpt>`.
"""

from __future__ import annotations

import re
from typing import Any

_ESCAPES = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"})


def escaped(text: str) -> str:
    return text.translate(_ESCAPES)


def name(channel: str, n: int) -> str:
    """A message's lasting name, which every result that mentions it gives the parts of."""
    return f"{channel}/{n}"


def entry(id: str, speaker: str, agent: str, text: str) -> dict[str, Any]:
    """Words for a tool result to list, as the agent named ``agent`` hears them."""
    return {"id": id, **({"self": True} if speaker == agent else {"by": speaker}), "text": text}


def marked(entry: dict[str, Any]) -> str:
    """The same words, marked for a prompt."""
    return f'<said {_whose(entry)}>{escaped(entry["text"])}</said>'


def excerpt(entry: dict[str, Any], most: int) -> str:
    """As much of the start of the same words as ``most`` characters hold, for a prompt."""
    text = escaped(entry["text"])
    start = text if len(text) <= most else re.sub(r"&\w*$", "", text[:most]) + "…"
    return f'<excerpt {_whose(entry)} of="{len(entry["text"])} characters">{start}</excerpt>'


def _whose(entry: dict[str, Any]) -> str:
    speaker = "self" if "self" in entry else f'by="{escaped(entry["by"])}"'
    return f'{speaker} id="{escaped(entry["id"])}"'


def carry(result: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    """List words in a tool result. Claude Code hands a hook a result's structured content when it has some, and
    otherwise its content blocks."""
    holder = result.get("structuredContent")
    if holder is None:
        holder = result["content"][0].setdefault("_meta", {})
    holder["said"] = entries
