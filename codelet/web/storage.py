"""Workspace upload lifecycle. Only marked, unsubmitted copies are reclaimable."""
from __future__ import annotations

import json
import re
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any

LIMIT = 25 * 1024 * 1024
CHUNK = 256 * 1024
STALE = 7 * 86400
PENDING = ".codelet-pending"
RELEASED = ".codelet-released"
TRASH = ".recycle"
_LOCK = threading.RLock()


def _plain(p: Path) -> bool:
    st = p.lstat()
    return not (stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _root(workspace: Path) -> Path:
    root = workspace.resolve() / ".codelet" / "uploads"
    for p in (root.parent, root, root / TRASH):
        if p.is_symlink() or (p.exists() and (not p.is_dir() or not _plain(p))):
            raise ValueError("invalid upload directory")
    return root


class TooLarge(ValueError):
    pass


def save_uploads(workspace: Path, files: list, images: set, owner: str) -> list[dict]:
    root = _root(workspace)
    saved = []
    created = []
    try:
        for upload in files:
            name = Path((upload.filename or "file").replace("\\", "/")).name
            if (name in ("", ".", "..") or name.lower() in (PENDING, RELEASED)
                    or ":" in name or name.endswith((" ", "."))):
                raise ValueError("invalid file name")
            # One directory per copy avoids collisions between equal file names.
            folder = root / uuid.uuid4().hex
            folder.mkdir(parents=True)
            dest = folder / name
            created.append(dest)
            size = 0
            with dest.open("xb") as out:
                while chunk := upload.file.read(CHUNK):
                    size += len(chunk)
                    if size > LIMIT:
                        raise TooLarge(f"File '{name}' exceeds 25 MB limit")
                    out.write(chunk)
            meta = dict(name=name, owner=owner, size=size, mtime=dest.stat().st_mtime_ns)
            (folder / PENDING).write_text(json.dumps(meta), encoding="utf8")
            saved.append(dict(name=name, path=str(dest), upload_id=folder.name,
                              is_image=dest.suffix.lower() in images))
    except Exception:
        for dest in created:
            try:
                dest.unlink(missing_ok=True)
                (dest.parent / PENDING).unlink(missing_ok=True)
                dest.parent.rmdir()
            except OSError:
                pass
        raise
    return saved


def _marked(folder: Path) -> tuple[Path, Path, dict] | None:
    """Reject unknown directories, user edits, extra entries and links."""
    if not re.fullmatch("[0-9a-f]{32}", folder.name) or not folder.is_dir() or not _plain(folder):
        return None
    children = list(folder.iterdir())
    if len(children) != 2 or not all(_plain(p) and p.is_file() for p in children):
        return None
    marker = next((p for p in children if p.name in (PENDING, RELEASED)), None)
    if not marker or marker.stat().st_size > 8192:
        return None
    file = next(p for p in children if p != marker)
    try:
        meta = json.loads(marker.read_text(encoding="utf8"))
    except ValueError:
        return None
    st = file.stat()
    if not isinstance(meta, dict) or (meta.get("name"), meta.get("size"), meta.get("mtime")) != (
            file.name, st.st_size, st.st_mtime_ns):
        return None
    return marker, file, meta


def claim(workspace: Path, files: list[dict]) -> bool:
    """Protect submitted files before acknowledging the message, including queued tools."""
    if not files:
        return True
    with _LOCK:
        root = _root(workspace)
        markers = []
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                return False
            file = Path(item["path"])
            if file.parent.parent != root or not re.fullmatch("[0-9a-f]{32}", file.parent.name):
                continue  # external paths and legacy uploads have no staging marker
            if not file.is_file() or not _plain(file.parent) or not _plain(file):
                return False
            entry = _marked(file.parent)
            if entry and entry[1] == file:
                markers.append(entry[0])
        for marker in set(markers):
            marker.unlink()
        return True


def _eligible(marker: Path, meta: dict, owners: set[str]) -> bool:
    return marker.name == RELEASED or (
        meta.get("owner") not in owners and time.time() - marker.stat().st_mtime >= STALE)


def overview(workspace: Path, owners: set[str]) -> dict[str, Any]:
    from ..persistence.session import SESSION_DIR
    root = _root(workspace)
    result = {"workspace": str(workspace), "uploads": 0, "available": 0, "trash": 0,
              "candidates": [], "recycled": [], "sessions": 0, "usage": 0, "archives": 0}
    for path in SESSION_DIR.glob("*"):
        try:
            if not _plain(path) or not path.is_file():
                continue
            category = "archives" if ".archive." in path.name else "usage" if ".usage." in path.name else "sessions"
            result[category] += path.stat().st_size
        except OSError:
            continue
    for parent, trash in ((root, False), (root / TRASH, True)):
        if not parent.is_dir():
            continue
        for folder in parent.iterdir():
            try:
                if folder.name == TRASH or not _plain(folder) or not folder.is_dir():
                    continue
                if not trash:
                    result["uploads"] += sum(p.stat().st_size for p in folder.iterdir()
                                             if _plain(p) and p.is_file() and p.name not in (PENDING, RELEASED))
                entry = _marked(folder)
                if entry and (trash or _eligible(entry[0], entry[2], owners)):
                    result["trash" if trash else "available"] += entry[2]["size"]
                    result["recycled" if trash else "candidates"].append(folder.name)
            except OSError:
                continue
    return result


def manage(workspace: Path, action: str, ids: list[str], owners: set[str]) -> int:
    """Apply only the IDs in the preview. Re-check eligibility at action time."""
    if action not in ("release", "recycle", "restore", "purge"):
        raise ValueError("unknown storage action")
    if not isinstance(ids, list) or not all(isinstance(i, str) and re.fullmatch("[0-9a-f]{32}", i) for i in ids):
        raise ValueError("invalid upload ids")
    root = _root(workspace)
    trash = root / TRASH
    count = 0
    for key in set(ids):
        with _LOCK:
            folder = (trash if action in ("restore", "purge") else root) / key
            entry = _marked(folder)
            if not entry:
                continue
            marker, file, meta = entry
            if action == "release":
                if marker.name != PENDING:
                    continue
                marker.rename(folder / RELEASED)
            elif action == "purge":
                file.unlink()
                marker.unlink()
                folder.rmdir()
            else:
                if action == "recycle":
                    if not _eligible(marker, meta, owners):
                        continue
                    trash.mkdir(exist_ok=True)
                target = (trash if action == "recycle" else root) / key
                if target.exists() or target.is_symlink():
                    continue
                folder.rename(target)
            count += 1
    return count


def resolve_upload(workspace: Path, upload_id: str) -> Path | None:
    """Safely resolve a workspace upload by 32-hex `upload_id` (pending or claimed).

    Rejects path traversal, symlinks/reparse points, marker files, and ambiguous folders.
    """
    uid = str(upload_id or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", uid):
        return None
    try:
        root = _root(workspace)
    except (OSError, ValueError):
        return None
    folder = root / uid
    try:
        if not folder.is_dir() or not _plain(folder):
            return None
        files = [
            p for p in folder.iterdir()
            if p.name not in (PENDING, RELEASED) and _plain(p) and p.is_file()
        ]
    except OSError:
        return None
    if len(files) != 1:
        return None
    return files[0]
