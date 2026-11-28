"""Rigsby's memory: notes the user asked it to keep, in ~/.config/rigsby/memory.md.

A plain Markdown file so it is easy to read and edit by hand (or in the portal). Each note
is a "- " bullet; anything else in the file (headings, blank lines) is kept as written.
The whole file is given to the agent on every run, so keep notes short and free of secrets.
"""

from __future__ import annotations

import threading

from rigsby_core import config

MAX_NOTE_CHARS = 500
MAX_PROMPT_CHARS = 8000
_lock = threading.Lock()


def path():
    return config.config_dir() / "memory.md"


def read() -> str:
    p = path()
    return p.read_text() if p.exists() else ""


def write(text: str) -> None:
    p = path()
    with _lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".md.tmp")
        tmp.write_text(text if text.endswith("\n") or not text else text + "\n")
        tmp.replace(p)


def notes() -> list[str]:
    return [line[2:].strip() for line in read().splitlines() if line.startswith("- ") and line[2:].strip()]


def add(note: str) -> str:
    note = " ".join(note.split())[:MAX_NOTE_CHARS]
    if not note:
        raise ValueError("empty note")
    with _lock:
        p = path()
        p.parent.mkdir(parents=True, exist_ok=True)
        text = p.read_text() if p.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        p.write_text(text + f"- {note}\n")
    return note


def forget(number: int) -> str:
    """Remove note `number` (1-based, as `notes()` lists them). Returns the removed note."""
    lines = read().splitlines()
    bullets = [i for i, line in enumerate(lines) if line.startswith("- ") and line[2:].strip()]
    if not 1 <= number <= len(bullets):
        raise IndexError(f"there is no note {number}")
    removed = lines.pop(bullets[number - 1])[2:].strip()
    write("\n".join(lines))
    return removed


def for_prompt() -> str:
    """The memory as it goes into the agent's prompt ('' if there is none)."""
    text = read().strip()
    if not text:
        return ""
    if len(text) > MAX_PROMPT_CHARS:
        text = text[:MAX_PROMPT_CHARS] + "\n(memory truncated)"
    return text
