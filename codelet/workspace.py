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
import sys
import tempfile
from contextvars import ContextVar, Token
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Literal

if TYPE_CHECKING:  # pragma: no cover
    from .config import SandboxConfig

_CURRENT: ContextVar[Path | None] = ContextVar("codelet_workspace", default=None)

# Safe placeholder env files that are allowed even though they start with `.env.`
_SAFE_ENV_NAMES = frozenset({
    ".env.example", ".env.template", ".env.sample", ".env.dist", ".env.defaults",
})

# Basenames blocked for both read and write regardless of mode (credentials/secrets)
_SENSITIVE_FILENAMES = frozenset({
    "secrets.dpapi.json",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "credentials.json", "service-account.json",
    ".netrc", "_netrc", ".npmrc", ".pypirc",
})

# Directory segments blocked for both read and write
_SENSITIVE_DIR_NAMES = frozenset({
    ".ssh", ".aws", ".gnupg", ".kube", ".docker",
})


def _norm_key(p: Path) -> str:
    try:
        resolved = p.resolve(strict=False)
    except OSError:
        resolved = p
    return os.path.normcase(os.path.normpath(str(resolved)))


def _is_within(child: Path, parent: Path) -> bool:
    c = _norm_key(child)
    p = _norm_key(parent)
    if c == p:
        return True
    sep = os.sep
    if not p.endswith(sep):
        p = p + sep
    return c.startswith(p)


def _implicit_read_roots() -> list[Path]:
    """Read-only system locations codelet itself needs to read (spilled tool outputs,
    installed skills/plans, codelet's own package files, and active Python/Conda
    stdlib + site-packages so debugging library tracebacks never hits read denials)."""
    roots: list[Path] = [
        Path(tempfile.gettempdir()) / "codelet-tool-outputs",
        Path(__file__).resolve().parent,
    ]
    home = Path.home()
    for sub in ("skills", "plans", "plugins", "plugin-data", "experience", "memory"):
        roots.append(home / ".codelet" / sub)
    # Active Python / Conda library paths (read-only inspection only; writes stay locked to workspace).
    for py_root in (Path(sys.prefix), Path(sys.base_prefix)):
        for sub in ("Lib", "lib"):
            cand = py_root / sub
            if cand.is_dir():
                roots.append(cand)
    for conda_envs in (
        home / ".conda" / "envs",
        home / "miniconda3" / "envs",
        home / "anaconda3" / "envs",
        Path("C:/ProgramData/miniconda3/envs"),
    ):
        if conda_envs.is_dir():
            roots.append(conda_envs)
    return roots


def is_sensitive_path(
    path: Path,
    *,
    mode: Literal["read", "write"] = "read",
    allow_list: list[str] | None = None,
) -> str | None:
    """Return a denial reason if `path` targets credentials, secrets, or escape-prone
    config files (like `.git/hooks`), otherwise None."""
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = path

    # Check explicit user allowlist first.
    for entry in allow_list or []:
        try:
            allowed = Path(entry).expanduser().resolve(strict=False)
            if _is_within(resolved, allowed):
                return None
        except OSError:
            continue

    name = resolved.name.lower()
    parts_lower = [part.lower() for part in resolved.parts]

    # 1. `.env` and `.env.*` (except safe template names)
    if name == ".env" or (name.startswith(".env.") and name not in _SAFE_ENV_NAMES):
        return f"access to sensitive environment file '{resolved.name}' is blocked"

    # 2. Specific secret files anywhere on disk
    if name in _SENSITIVE_FILENAMES:
        return f"access to sensitive credential file '{resolved.name}' is blocked"

    # 3. Codelet's own user settings/secrets under ~/.codelet
    codelet_home = Path.home() / ".codelet"
    if _is_within(resolved, codelet_home) and name in ("settings.json", "secrets.dpapi.json", "secrets.json"):
        return f"access to codelet credential/settings file '{resolved.name}' is blocked"

    # 4. Sensitive credential directories (~/.ssh, ~/.aws, ~/.gnupg, ...)
    for seg in parts_lower:
        if seg in _SENSITIVE_DIR_NAMES:
            return f"access inside sensitive directory '{seg}' is blocked"

    # 5. Write-only escape vectors inside `.git/` (hooks & git config)
    if mode == "write":
        for i, seg in enumerate(parts_lower):
            if seg == ".git" and i + 1 < len(parts_lower):
                nxt = parts_lower[i + 1]
                if nxt == "hooks":
                    return "writing inside '.git/hooks' is blocked (sandbox escape protection)"
                if nxt == "config":
                    return "modifying '.git/config' is blocked (sandbox escape protection)"

    return None


def check_path_access(
    raw_path: str | os.PathLike[str],
    *,
    mode: Literal["read", "write"] = "read",
    sandbox: "SandboxConfig | None" = None,
    workspace: Path | None = None,
) -> tuple[Path, str | None]:
    """Resolve `raw_path` and validate it against sensitive-file and workspace boundaries.

    Returns `(resolved_path, denial_reason_or_None)`.
    """
    ws = (workspace or current()).resolve(strict=False)
    p = Path(os.fspath(raw_path)).expanduser()
    resolved = (p if p.is_absolute() else ws / p).resolve(strict=False)

    allow_sensitive = list(sandbox.allow_sensitive_paths) if sandbox is not None else []
    sens = is_sensitive_path(resolved, mode=mode, allow_list=allow_sensitive)
    if sens is not None:
        return resolved, sens

    sbx_mode = (sandbox.mode if sandbox is not None else "workspace-write") or "workspace-write"
    if sbx_mode == "off":
        return resolved, None

    if mode == "write":
        if sbx_mode == "read-only":
            return resolved, f"sandbox mode 'read-only' blocks writing to {resolved}"
        writable_roots: list[Path] = [ws]
        for extra in (sandbox.extra_writable_dirs if sandbox is not None else []):
            try:
                writable_roots.append(Path(extra).expanduser().resolve(strict=False))
            except OSError:
                continue
        if any(_is_within(resolved, root) for root in writable_roots):
            return resolved, None
        return resolved, (
            f"path '{resolved}' is outside workspace '{ws}' "
            "(add it to sandbox.extra_writable_dirs or disable sandbox to allow)"
        )

    # Read mode: workspace + extra_readable_dirs + extra_writable_dirs + implicit safe roots
    readable_roots: list[Path] = [ws, *_implicit_read_roots()]
    if sandbox is not None:
        for extra in (*sandbox.extra_readable_dirs, *sandbox.extra_writable_dirs):
            try:
                readable_roots.append(Path(extra).expanduser().resolve(strict=False))
            except OSError:
                continue
    if any(_is_within(resolved, root) for root in readable_roots):
        return resolved, None
    return resolved, (
        f"path '{resolved}' is outside workspace '{ws}' "
        "(add it to sandbox.extra_readable_dirs or disable sandbox to allow reading)"
    )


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
