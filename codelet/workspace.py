"""Per-task working directory.

The web server used to switch workspaces with `os.chdir`, so every file tool, shell
command and project lookup followed the *process* cwd. A session running in the
background in workspace A would then act on workspace B as soon as the user looked
at B. Each AgentLoop now sets its own workspace in a ContextVar for the duration
of its turn; asyncio tasks and `asyncio.to_thread` copy the context, so concurrent
sessions stay isolated. Code outside any agent turn falls back to the process cwd.
"""
from __future__ import annotations

import contextlib
import os
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Iterator

_CURRENT: ContextVar[Path | None] = ContextVar("codelet_workspace", default=None)


def current() -> Path:
    """The active workspace directory (the process cwd when none is set)."""
    ws = _CURRENT.get()
    return ws if ws is not None else Path(os.getcwd())


def resolve(path: str | os.PathLike[str]) -> Path:
    """`path` with `~` expanded, made absolute against the active workspace."""
    p = Path(os.fspath(path)).expanduser()
    return p if p.is_absolute() else current() / p


def set(path: str | os.PathLike[str] | None) -> Token:  # noqa: A001 - mirrors ContextVar.set
    return _CURRENT.set(Path(path).resolve() if path else None)


def reset(token: Token) -> None:
    _CURRENT.reset(token)


@contextlib.contextmanager
def use(path: str | os.PathLike[str] | None) -> Iterator[Path]:
    token = set(path)
    try:
        yield current()
    finally:
        reset(token)
