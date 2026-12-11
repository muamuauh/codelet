"""Phase 3: Verify-Before-Finish self-verification & auto-repair loop."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any


@dataclass
class VerifyResult:
    ok: bool
    command: str
    exit_code: int
    output: str
    duration_ms: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_verify_command(workspace: str | Path, configured_cmd: str = "", *, python_path: str = "") -> str:
    """Resolve the verification command: explicit config wins, else lightweight repo probe."""
    explicit = (configured_cmd or "").strip()
    if explicit:
        return explicit
    ws = Path(workspace).expanduser().resolve()
    if (ws / "pytest.ini").is_file() or (ws / "pyproject.toml").is_file() or (ws / "tests").is_dir():
        py_override = (python_path or "").strip()
        if py_override and Path(py_override).is_file():
            return f'"{py_override}" -m pytest -q'
        for cand in (
            ws / ".venv" / "Scripts" / "python.exe",
            ws / "venv" / "Scripts" / "python.exe",
            ws / ".venv" / "bin" / "python",
            ws / "venv" / "bin" / "python",
        ):
            if cand.is_file():
                return f'"{cand}" -m pytest -q'
        py = sys.executable or "python"
        if "python" in Path(py).name.lower():
            return f'"{py}" -m pytest -q'
        return "pytest -q"
    pkg_json = ws / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
            scripts = data.get("scripts") if isinstance(data, dict) else None
            if isinstance(scripts, dict) and scripts.get("test"):
                return "npm test"
        except Exception:
            pass
    if (ws / "Cargo.toml").is_file():
        return "cargo test"
    if (ws / "go.mod").is_file():
        return "go test ./..."
    return ""


def run_verification(
    workspace: str | Path,
    command: str,
    *,
    timeout: float = 120.0,
) -> VerifyResult:
    """Execute the verification command in `workspace` and return a concise result."""
    ws = Path(workspace).expanduser().resolve()
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        merged = "\n".join(p for p in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if p)
        if len(merged) > 3500:
            merged = "…(truncated)…\n" + merged[-3500:]
        return VerifyResult(
            ok=(proc.returncode == 0),
            command=command,
            exit_code=int(proc.returncode),
            output=merged,
            duration_ms=int((time.perf_counter() - t0) * 1000),
        )
    except subprocess.TimeoutExpired:
        return VerifyResult(
            ok=False,
            command=command,
            exit_code=124,
            output=f"Verification command timed out after {int(timeout)}s: {command}",
            duration_ms=int((time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        return VerifyResult(
            ok=False,
            command=command,
            exit_code=1,
            output=f"Verification command failed to launch: {exc}",
            duration_ms=int((time.perf_counter() - t0) * 1000),
        )
