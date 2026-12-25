"""Lightweight Git-backed auto-checkpoint & one-click rollback manager.

Uses `git stash create` (creates a dangling commit object without modifying the
user's stash stack or commit history) plus a snapshot of pre-existing untracked
files, so autonomous edits can be reverted cleanly in one click.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any
import uuid

from ..persistence.session import _replace_with_retry


def _checkpoints_path() -> Path:
    return Path.home() / ".codelet" / "checkpoints.json"


def _ws_key(workspace: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(workspace).expanduser().resolve()))
    except OSError:
        return os.path.normcase(str(workspace))


def _run_git(workspace: Path, args: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


class CheckpointManager:
    """Create and restore lightweight per-turn Git checkpoints."""

    MAX_PER_WORKSPACE = 15

    def _read_all(self) -> dict[str, list[dict[str, Any]]]:
        path = _checkpoints_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_all(self, data: dict[str, list[dict[str, Any]]]) -> None:
        path = _checkpoints_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            _replace_with_retry(str(tmp), path)
        except Exception:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

    def list_checkpoints(self, workspace: str | Path) -> list[dict[str, Any]]:
        data = self._read_all()
        rows = data.get(_ws_key(workspace))
        if not isinstance(rows, list):
            return []
        return list(reversed(rows))

    def create(
        self,
        workspace: str | Path,
        *,
        label: str = "",
        session_id: str = "",
    ) -> dict[str, Any] | None:
        ws = Path(workspace).expanduser().resolve()
        rc, inside, _ = _run_git(ws, ["rev-parse", "--is-inside-work-tree"])
        if rc != 0 or inside.lower() != "true":
            return None

        rc_head, head_sha, _ = _run_git(ws, ["rev-parse", "HEAD"])
        if rc_head != 0 or not head_sha:
            return None

        # `git stash create` returns a commit hash when tracked files are dirty, or "" when clean.
        # It NEVER pushes onto the user's `git stash list`.
        rc_st, stash_sha, _ = _run_git(ws, ["stash", "create", f"codelet-checkpoint:{label[:60]}"])
        if rc_st != 0:
            stash_sha = ""

        # Record pre-existing untracked files so rollback only deletes newly created files.
        rc_un, un_out, _ = _run_git(ws, ["ls-files", "--others", "--exclude-standard"])
        untracked = [ln.strip() for ln in un_out.splitlines() if ln.strip()] if rc_un == 0 else []

        cp = {
            "id": f"cp-{uuid.uuid4().hex[:8]}",
            "ts": time.time(),
            "label": (label or "auto-checkpoint")[:120],
            "session_id": session_id,
            "head": head_sha,
            "stash_sha": stash_sha,
            "clean_tracked": not bool(stash_sha),
            "untracked_before": untracked[:500],
        }

        key = _ws_key(ws)
        data = self._read_all()
        rows = list(data.get(key) or [])
        rows.append(cp)
        if len(rows) > self.MAX_PER_WORKSPACE:
            rows = rows[-self.MAX_PER_WORKSPACE :]
        data[key] = rows
        with contextlib.suppress(Exception):
            self._write_all(data)
        return cp

    def rollback(self, workspace: str | Path, checkpoint_id: str) -> tuple[bool, str]:
        ws = Path(workspace).expanduser().resolve()
        key = _ws_key(ws)
        data = self._read_all()
        rows = data.get(key) or []
        cp = next((r for r in rows if isinstance(r, dict) and r.get("id") == checkpoint_id), None)
        if cp is None:
            return False, f"未找到检查点 {checkpoint_id}"

        rc_head, cur_head, _ = _run_git(ws, ["rev-parse", "HEAD"])
        if rc_head != 0:
            return False, "当前目录不是有效的 Git 仓库"
        if cur_head != cp.get("head"):
            return False, "自该检查点创建以来已有新的 Git 提交（HEAD 已变化），为保护提交历史已取消自动回滚"

        # 1. Remove untracked files created AFTER this checkpoint.
        rc_un, un_out, _ = _run_git(ws, ["ls-files", "--others", "--exclude-standard"])
        before_set = set(cp.get("untracked_before") or [])
        removed_new = 0
        if rc_un == 0:
            for rel in (ln.strip() for ln in un_out.splitlines() if ln.strip()):
                if rel not in before_set:
                    target = (ws / rel).resolve()
                    try:
                        target.relative_to(ws)
                        if target.is_file() or target.is_symlink():
                            target.unlink()
                            removed_new += 1
                    except Exception:
                        pass

        # 2. Reset tracked working tree & index back to HEAD.
        rc_reset, _, err_reset = _run_git(ws, ["reset", "--hard", "HEAD"])
        if rc_reset != 0:
            return False, f"重置工作区失败: {err_reset}"

        # 3. Re-apply the checkpoint's pre-existing dirty tracked state, if any.
        stash_sha = str(cp.get("stash_sha") or "").strip()
        if stash_sha:
            rc_app, _, err_app = _run_git(ws, ["stash", "apply", "--index", stash_sha])
            if rc_app != 0:
                rc_app2, _, err_app2 = _run_git(ws, ["stash", "apply", stash_sha])
                if rc_app2 != 0:
                    return False, f"已重置至 HEAD，但还原检查点脏改动失败: {err_app2 or err_app}"

        extra = f"（并清理了 {removed_new} 个新增未跟踪文件）" if removed_new else ""
        return True, f"已回滚至检查点 {checkpoint_id}（{cp.get('label', '')}）{extra}"
