"""Windows 11 native Docker-free sandbox backend.

Inspired by OpenAI Codex (`codex-rs/windows-sandbox`): uses Win32 APIs directly
via `ctypes` with zero external binaries and no Administrator privileges:

1. Per-workspace Capability SID (`DeriveCapabilitySidsFromName`):
   Each workspace gets its own deterministic Capability SID so sibling repos
   (e.g. `quant-agent` vs `quant-trading`) cannot write to each other even at
   the NTFS kernel level.
2. Write-Restricted Token (`CreateRestrictedToken` with `WRITE_RESTRICTED |
   DISABLE_MAX_PRIVILEGE`):
   - Reads follow the user's normal token (conda, pwsh, git, System32 all work).
   - Writes/deletes require BOTH the user's token AND the workspace Capability
     SID in the target NTFS DACL, so everything outside `workspace` + sandbox
     temp + `extra_writable_dirs` is rejected by NTFS with Access Denied.
   - Protected subpaths (`.git/hooks`, `.git/config`, `.env`) get an explicit
     DENY ACE scoped ONLY to the capability SID (normal host user unaffected).
3. Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` + process/memory caps):
   Child is spawned suspended (`CreateProcessAsUserW`), bound to the Job Object,
   and resumed so the entire process tree is cleanly terminated on timeout/exit.
4. Built-in local filtering proxy (`SandboxProxy`):
   Enforces `allowlist` or `off` outbound network rules and records blocked hosts.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import tempfile
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Any

from ..config import SandboxConfig
from .base import SandboxBackend, SandboxResult, detect_sandbox_block, read_bounded_file
from .proxy import SandboxProxy

# ---- Win32 constants ---------------------------------------------------------

TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TOKEN_ADJUST_DEFAULT = 0x0080
TOKEN_ADJUST_SESSIONID = 0x0100
TOKEN_LOGON_SID_CLASS = 28  # TokenLogonSid

DISABLE_MAX_PRIVILEGE = 0x0001
WRITE_RESTRICTED = 0x0008

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
GRANT_ACCESS = 1
DENY_ACCESS = 3
REVOKE_ACCESS = 4
SUB_CONTAINERS_AND_OBJECTS_INHERIT = 0x0003
TRUSTEE_IS_SID = 0
TRUSTEE_IS_UNKNOWN = 0
NO_MULTIPLE_TRUSTEE = 0

FILE_GENERIC_READ = 0x00120089
FILE_GENERIC_WRITE = 0x00120116
FILE_GENERIC_EXECUTE = 0x001200A0
DELETE = 0x00010000
FILE_DELETE_CHILD = 0x00000040
FILE_WRITE_DATA = 0x00000002
FILE_APPEND_DATA = 0x00000004
FILE_WRITE_ATTRIBUTES = 0x00000100
FILE_WRITE_EA = 0x00000010
SANDBOX_RW_MASK = FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE | DELETE | FILE_DELETE_CHILD
SANDBOX_DENY_WRITE_MASK = (
    FILE_WRITE_DATA | FILE_APPEND_DATA | FILE_WRITE_ATTRIBUTES | FILE_WRITE_EA | DELETE | FILE_DELETE_CHILD
)

CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
SW_HIDE = 0
HANDLE_FLAG_INHERIT = 0x00000001

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF


# ---- Win32 ctypes structures -------------------------------------------------

class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wintypes.DWORD),
    ]


class _TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", ctypes.c_int),
        ("TrusteeForm", ctypes.c_int),
        ("TrusteeType", ctypes.c_int),
        ("ptstrName", ctypes.c_void_p),
    ]


class _EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", ctypes.c_int),
        ("grfInheritance", wintypes.DWORD),
        ("Trustee", _TRUSTEE_W),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", wintypes.WORD),
    ]


class _ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [
        ("Header", _ACE_HEADER),
        ("Mask", wintypes.DWORD),
        ("SidStart", wintypes.DWORD),
    ]


AclSizeInformation = 2
INHERITED_ACE = 0x10


class _Win32API:
    """Lazy-bound Win32 DLL functions with explicit 64-bit safe signatures."""

    def __init__(self) -> None:
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self.kernelbase = ctypes.WinDLL("kernelbase", use_last_error=True)

        k32, adv, kb = self.kernel32, self.advapi32, self.kernelbase

        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p
        k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        k32.SetHandleInformation.restype = wintypes.BOOL
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL
        k32.ResumeThread.argtypes = [wintypes.HANDLE]
        k32.ResumeThread.restype = wintypes.DWORD
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            wintypes.LPWSTR, wintypes.DWORD,
        ]
        k32.GetVolumeInformationW.restype = wintypes.BOOL

        adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        adv.OpenProcessToken.restype = wintypes.BOOL
        adv.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
        ]
        adv.GetTokenInformation.restype = wintypes.BOOL
        adv.GetLengthSid.argtypes = [ctypes.c_void_p]
        adv.GetLengthSid.restype = wintypes.DWORD
        adv.CreateRestrictedToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD,
            wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, ctypes.c_void_p,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        adv.CreateRestrictedToken.restype = wintypes.BOOL
        adv.GetNamedSecurityInfoW.argtypes = [
            wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
        adv.SetEntriesInAclW.argtypes = [
            wintypes.ULONG, ctypes.POINTER(_EXPLICIT_ACCESS_W),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        adv.SetEntriesInAclW.restype = wintypes.DWORD
        adv.SetNamedSecurityInfoW.argtypes = [
            wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p,
        ]
        adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
        adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        adv.ConvertStringSidToSidW.restype = wintypes.BOOL
        adv.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
        adv.GetAclInformation.restype = wintypes.BOOL
        adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        adv.GetAce.restype = wintypes.BOOL
        adv.DeleteAce.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        adv.DeleteAce.restype = wintypes.BOOL
        adv.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        adv.EqualSid.restype = wintypes.BOOL
        adv.CreateProcessAsUserW.argtypes = [
            wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR,
            ctypes.c_void_p, ctypes.c_void_p,
            wintypes.BOOL, wintypes.DWORD,
            ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        adv.CreateProcessAsUserW.restype = wintypes.BOOL

        kb.DeriveCapabilitySidsFromName.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
            ctypes.POINTER(wintypes.DWORD),
        ]
        kb.DeriveCapabilitySidsFromName.restype = wintypes.BOOL


_API_LOCK = threading.Lock()
_API_INSTANCE: _Win32API | None = None
_ACL_LOCK = threading.Lock()
_ACL_GRANTED_PATHS: set[str] = set()
_ACL_PROTECTED_PATHS: set[str] = set()
_ACTIVE_WORKSPACE_REFS: dict[str, int] = {}
_LOGON_SID_CACHE: bytes | None = None
_RESTRICTED_CODE_SID_CACHE: bytes | None = None
_EVERYONE_SID_CACHE: bytes | None = None


def _api() -> _Win32API:
    global _API_INSTANCE
    with _API_LOCK:
        if _API_INSTANCE is None:
            _API_INSTANCE = _Win32API()
        return _API_INSTANCE


def _string_to_sid(sid_str: str) -> bytes:
    api = _api()
    ptr = ctypes.c_void_p()
    if not api.advapi32.ConvertStringSidToSidW(sid_str, ctypes.byref(ptr)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sid_len = api.advapi32.GetLengthSid(ptr)
        return ctypes.string_at(ptr, sid_len)
    finally:
        api.kernel32.LocalFree(ptr)


def _get_restricted_code_sid() -> bytes:
    global _RESTRICTED_CODE_SID_CACHE
    if _RESTRICTED_CODE_SID_CACHE is None:
        _RESTRICTED_CODE_SID_CACHE = _string_to_sid("S-1-5-12")
    return _RESTRICTED_CODE_SID_CACHE


def _get_everyone_sid() -> bytes:
    """World / Everyone SID (S-1-1-0): allows CoreCLR/pwsh runtime DLL loading
    while granting zero NTFS write access to user or repository directories."""
    global _EVERYONE_SID_CACHE
    if _EVERYONE_SID_CACHE is None:
        _EVERYONE_SID_CACHE = _string_to_sid("S-1-1-0")
    return _EVERYONE_SID_CACHE


def _get_current_logon_sid() -> bytes:
    """Return the current process token's Logon SID (unique to this Windows logon
    session and absent from all normal NTFS folder DACLs)."""
    global _LOGON_SID_CACHE
    if _LOGON_SID_CACHE is not None:
        return _LOGON_SID_CACHE
    api = _api()
    h_tok = wintypes.HANDLE()
    if not api.advapi32.OpenProcessToken(api.kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(h_tok)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sid = _get_logon_sid(h_tok)
        if not sid:
            raise OSError("Unable to query TokenLogonSid from current Windows process token")
        _LOGON_SID_CACHE = sid
        return sid
    finally:
        api.kernel32.CloseHandle(h_tok)


def _get_logon_sid(h_token: wintypes.HANDLE) -> bytes | None:
    """Read the current token's Logon SID (needed for WindowStation/Desktop access)."""
    api = _api()
    needed = wintypes.DWORD(0)
    api.advapi32.GetTokenInformation(h_token, TOKEN_LOGON_SID_CLASS, None, 0, ctypes.byref(needed))
    if needed.value == 0:
        return None
    buf = ctypes.create_string_buffer(needed.value)
    if not api.advapi32.GetTokenInformation(h_token, TOKEN_LOGON_SID_CLASS, buf, needed.value, ctypes.byref(needed)):
        return None
    # TOKEN_GROUPS starts with DWORD GroupCount, padded on 64-bit to 8 bytes, then SID_AND_ATTRIBUTES[]
    count = ctypes.c_uint32.from_buffer(buf, 0).value
    if count < 1:
        return None
    offset = ctypes.sizeof(ctypes.c_void_p)
    sa = _SID_AND_ATTRIBUTES.from_buffer(buf, offset)
    if not sa.Sid:
        return None
    sid_len = api.advapi32.GetLengthSid(sa.Sid)
    return ctypes.string_at(sa.Sid, sid_len)


def _is_ntfs_volume(path: Path) -> bool:
    api = _api()
    anchor = path.resolve(strict=False).anchor
    if not anchor:
        return False
    fs_buf = ctypes.create_unicode_buffer(64)
    ok = api.kernel32.GetVolumeInformationW(anchor, None, 0, None, None, None, fs_buf, 64)
    return bool(ok) and fs_buf.value.upper() == "NTFS"


def _apply_sid_ace(target: Path, sid_bytes: bytes, *, mode: int, protect_dacl: bool = False) -> None:
    """Modify `target`'s NTFS DACL for `sid_bytes` (`GRANT_ACCESS` or `REVOKE_ACCESS`)
    without disturbing the normal user's ACEs."""
    api = _api()
    sid_buf = ctypes.create_string_buffer(sid_bytes, len(sid_bytes))
    old_dacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    target_str = str(target)
    rc = api.advapi32.GetNamedSecurityInfoW(
        target_str, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        None, None, ctypes.byref(old_dacl), None, ctypes.byref(sd),
    )
    if rc != 0:
        raise ctypes.WinError(rc)
    new_dacl = ctypes.c_void_p()
    try:
        ea = _EXPLICIT_ACCESS_W()
        ea.grfAccessPermissions = SANDBOX_RW_MASK if mode == GRANT_ACCESS else 0
        ea.grfAccessMode = mode
        ea.grfInheritance = SUB_CONTAINERS_AND_OBJECTS_INHERIT if mode == GRANT_ACCESS else 0
        ea.Trustee.pMultipleTrustee = None
        ea.Trustee.MultipleTrusteeOperation = NO_MULTIPLE_TRUSTEE
        ea.Trustee.TrusteeForm = TRUSTEE_IS_SID
        ea.Trustee.TrusteeType = TRUSTEE_IS_UNKNOWN
        ea.Trustee.ptstrName = ctypes.cast(sid_buf, ctypes.c_void_p).value

        rc = api.advapi32.SetEntriesInAclW(1, ctypes.byref(ea), old_dacl, ctypes.byref(new_dacl))
        if rc != 0:
            raise ctypes.WinError(rc)
        sec_info = DACL_SECURITY_INFORMATION | (PROTECTED_DACL_SECURITY_INFORMATION if protect_dacl else 0)
        rc = api.advapi32.SetNamedSecurityInfoW(
            target_str, SE_FILE_OBJECT, sec_info,
            None, None, new_dacl, None,
        )
        if rc != 0:
            raise ctypes.WinError(rc)
    finally:
        if new_dacl.value:
            api.kernel32.LocalFree(new_dacl)
        if sd.value:
            api.kernel32.LocalFree(sd)


def _strip_sid_protected_dacl(target: Path, sid_bytes: bytes) -> None:
    """Copy `target`'s effective DACL into a protected (non-inheriting) DACL and
    remove every ACE (explicit OR inherited) matching `sid_bytes`, leaving all
    host user / Administrators / SYSTEM ACEs intact."""
    api = _api()
    sid_buf = ctypes.create_string_buffer(sid_bytes, len(sid_bytes))
    old_dacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    target_str = str(target)
    rc = api.advapi32.GetNamedSecurityInfoW(
        target_str, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        None, None, ctypes.byref(old_dacl), None, ctypes.byref(sd),
    )
    if rc != 0 or not old_dacl.value:
        if sd.value:
            api.kernel32.LocalFree(sd)
        raise ctypes.WinError(rc or 5)
    try:
        info = _ACL_SIZE_INFORMATION()
        if not api.advapi32.GetAclInformation(
            old_dacl, ctypes.byref(info), ctypes.sizeof(info), AclSizeInformation
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        # Walk backwards so DeleteAce indices stay valid; clear INHERITED_ACE on kept ACEs.
        sid_offset = _ACCESS_ALLOWED_ACE.SidStart.offset
        for idx in range(info.AceCount - 1, -1, -1):
            ace_ptr = ctypes.c_void_p()
            if not api.advapi32.GetAce(old_dacl, idx, ctypes.byref(ace_ptr)):
                continue
            hdr = _ACE_HEADER.from_address(ace_ptr.value)
            ace_sid_ptr = ctypes.c_void_p(ace_ptr.value + sid_offset)
            if api.advapi32.EqualSid(ace_sid_ptr, ctypes.cast(sid_buf, ctypes.c_void_p)):
                api.advapi32.DeleteAce(old_dacl, idx)
            else:
                hdr.AceFlags &= ~INHERITED_ACE
        rc = api.advapi32.SetNamedSecurityInfoW(
            target_str,
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, old_dacl, None,
        )
        if rc != 0:
            raise ctypes.WinError(rc)
    finally:
        if sd.value:
            api.kernel32.LocalFree(sd)


def _cleanup_granted_acls() -> None:
    """Revoke ephemeral Logon SID grants on process exit so no stale ACEs remain."""
    if os.name != "nt" or _LOGON_SID_CACHE is None:
        return
    with _ACL_LOCK:
        paths = list(_ACL_GRANTED_PATHS)
        _ACL_GRANTED_PATHS.clear()
        _ACL_PROTECTED_PATHS.clear()
    for p_str in paths:
        p = Path(p_str)
        if p.exists():
            try:
                _apply_sid_ace(p, _LOGON_SID_CACHE, mode=REVOKE_ACCESS)
            except OSError:
                pass


import atexit as _atexit
_atexit.register(_cleanup_granted_acls)


def _ensure_workspace_acls(
    ws: Path,
    sandbox_temp: Path,
    extra_writable: list[str],
    logon_sid: bytes,
    *,
    read_only: bool,
) -> tuple[str, list[str]]:
    """Prepare NTFS DACLs for the active workspace and acquire refcounts so
    concurrent agents running in different workspaces never revoke each other's
    write access mid-flight. Returns `(degraded_reason, acquired_keys)`."""
    if read_only:
        return "", []
    if not _is_ntfs_volume(ws):
        return f"volume '{ws.anchor}' is not NTFS; write isolation degraded", []

    grant_dirs: list[Path] = [sandbox_temp, ws]
    for extra in extra_writable:
        try:
            ep = Path(extra).expanduser().resolve(strict=False)
            if ep.exists():
                grant_dirs.append(ep)
        except OSError:
            continue

    desired_keys = [os.path.normcase(str(d)) for d in grant_dirs]
    desired_set = set(desired_keys)
    acquired: list[str] = []
    with _ACL_LOCK:
        # Revoke only IDLE previously-granted sibling workspaces (refcount == 0)
        # so concurrent agents in workspace A and workspace B never clobber each other.
        stale = [
            p for p in list(_ACL_GRANTED_PATHS)
            if p not in desired_set and _ACTIVE_WORKSPACE_REFS.get(p, 0) <= 0
        ]
        for old_p in stale:
            _ACL_GRANTED_PATHS.discard(old_p)
            op = Path(old_p)
            if op.exists():
                try:
                    _apply_sid_ace(op, logon_sid, mode=REVOKE_ACCESS)
                except OSError:
                    pass

        for d, key in zip(grant_dirs, desired_keys):
            if key not in _ACL_GRANTED_PATHS:
                try:
                    _apply_sid_ace(d, logon_sid, mode=GRANT_ACCESS)
                    _ACL_GRANTED_PATHS.add(key)
                except OSError as exc:
                    for ak in acquired:
                        _ACTIVE_WORKSPACE_REFS[ak] = max(0, _ACTIVE_WORKSPACE_REFS.get(ak, 1) - 1)
                    return f"failed to set NTFS ACL on '{d}': {exc}", []
            _ACTIVE_WORKSPACE_REFS[key] = _ACTIVE_WORKSPACE_REFS.get(key, 0) + 1
            acquired.append(key)

        # Protect escape-prone subpaths inside workspace without denying the normal host user:
        # copy inherited ACEs into a protected DACL and strip ONLY the Logon SID.
        for sub in (ws / ".git" / "hooks", ws / ".git" / "config", ws / ".env"):
            if not sub.exists():
                continue
            skey = os.path.normcase(str(sub))
            if skey in _ACL_PROTECTED_PATHS:
                continue
            try:
                _strip_sid_protected_dacl(sub, logon_sid)
                _ACL_PROTECTED_PATHS.add(skey)
            except OSError:
                pass
    return "", acquired


def _release_workspace_refs(keys: list[str]) -> None:
    if not keys:
        return
    with _ACL_LOCK:
        for k in keys:
            nxt = _ACTIVE_WORKSPACE_REFS.get(k, 0) - 1
            if nxt <= 0:
                _ACTIVE_WORKSPACE_REFS.pop(k, None)
            else:
                _ACTIVE_WORKSPACE_REFS[k] = nxt


def _build_env_block(env: dict[str, str]) -> ctypes.Array[ctypes.c_char]:
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    text = "\0".join(f"{k}={v}" for k, v in items) + "\0\0"
    raw = text.encode("utf-16-le")
    return ctypes.create_string_buffer(raw, len(raw))


def _create_job_object(memory_limit_mb: int, max_processes: int) -> wintypes.HANDLE:
    api = _api()
    h_job = api.kernel32.CreateJobObjectW(None, None)
    if not h_job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if max_processes > 0:
        flags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        info.BasicLimitInformation.ActiveProcessLimit = int(max_processes)
    if memory_limit_mb > 0:
        flags |= JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = int(memory_limit_mb) * 1024 * 1024
    info.BasicLimitInformation.LimitFlags = flags
    ok = api.kernel32.SetInformationJobObject(
        h_job,
        JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        err = ctypes.get_last_error()
        api.kernel32.CloseHandle(h_job)
        raise ctypes.WinError(err)
    return h_job


def _decode_bytes(data: bytes) -> str:
    from ..tools.bash_tool import clean_shell_output, decode_output
    return clean_shell_output(decode_output(data))


def run_in_windows_job(
    cmdline: str,
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    memory_limit_mb: int = 4096,
    max_processes: int = 64,
    restricted_sids: list[bytes] | None = None,
) -> tuple[int, str, str, bool]:
    """Spawn `cmdline` inside a Windows Job Object, optionally under a
    `WRITE_RESTRICTED` token. Returns `(returncode, stdout, stderr, timed_out)`."""
    import msvcrt

    api = _api()
    h_token = wintypes.HANDLE()
    h_use_token = wintypes.HANDLE()
    h_job = _create_job_object(memory_limit_mb, max_processes)
    pi = _PROCESS_INFORMATION()

    try:
        if not api.advapi32.OpenProcessToken(
            api.kernel32.GetCurrentProcess(),
            TOKEN_ASSIGN_PRIMARY | TOKEN_DUPLICATE | TOKEN_QUERY | TOKEN_ADJUST_DEFAULT | TOKEN_ADJUST_SESSIONID,
            ctypes.byref(h_token),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        if restricted_sids:
            # Keep raw SID byte buffers alive for the CreateRestrictedToken call.
            sid_bufs = [ctypes.create_string_buffer(b, len(b)) for b in restricted_sids]
            arr_type = _SID_AND_ATTRIBUTES * len(sid_bufs)
            sid_arr = arr_type()
            for idx, sb in enumerate(sid_bufs):
                sid_arr[idx].Sid = ctypes.cast(sb, ctypes.c_void_p).value
                sid_arr[idx].Attributes = 0
            # Use WRITE_RESTRICTED without DISABLE_MAX_PRIVILEGE so standard
            # SeChangeNotifyPrivilege (bypass traverse checking) stays enabled —
            # otherwise PowerShell/tools cannot traverse parent directories like
            # %TEMP% or user profile folders to reach the active workspace.
            ok = api.advapi32.CreateRestrictedToken(
                h_token,
                WRITE_RESTRICTED,
                0, None,
                0, None,
                len(sid_bufs), ctypes.byref(sid_arr),
                ctypes.byref(h_use_token),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            h_use_token = h_token

        env_block = _build_env_block(env)
        cmd_buf = ctypes.create_unicode_buffer(cmdline)

        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f, open(os.devnull, "rb") as nul_f:
            h_in = wintypes.HANDLE(msvcrt.get_osfhandle(nul_f.fileno()))
            h_out = wintypes.HANDLE(msvcrt.get_osfhandle(out_f.fileno()))
            h_err = wintypes.HANDLE(msvcrt.get_osfhandle(err_f.fileno()))
            for h in (h_in, h_out, h_err):
                api.kernel32.SetHandleInformation(h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)

            si = _STARTUPINFOW()
            si.cb = ctypes.sizeof(_STARTUPINFOW)
            si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
            si.wShowWindow = SW_HIDE
            si.hStdInput = h_in
            si.hStdOutput = h_out
            si.hStdError = h_err

            # Avoid CREATE_NO_WINDOW (triggers conhost 0xC0000142 under WRITE_RESTRICTED)
            # and DETACHED_PROCESS (breaks MSIX App Execution Alias stdio inheritance for Store pwsh).
            # STARTF_USESHOWWINDOW + SW_HIDE keeps execution completely windowless.
            creation_flags = CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT
            ok = api.advapi32.CreateProcessAsUserW(
                h_use_token,
                None,
                cmd_buf,
                None,
                None,
                True,
                creation_flags,
                ctypes.byref(env_block),
                str(cwd),
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

            if not api.kernel32.AssignProcessToJobObject(h_job, pi.hProcess):
                err = ctypes.get_last_error()
                api.kernel32.TerminateJobObject(h_job, 1)
                raise ctypes.WinError(err)

            api.kernel32.ResumeThread(pi.hThread)

            wait_ms = INFINITE if timeout <= 0 else int(timeout * 1000)
            wait_rc = api.kernel32.WaitForSingleObject(pi.hProcess, wait_ms)
            timed_out = wait_rc == WAIT_TIMEOUT
            if timed_out:
                api.kernel32.TerminateJobObject(h_job, 1)
                api.kernel32.WaitForSingleObject(pi.hProcess, 5000)

            exit_code = wintypes.DWORD(1)
            if not timed_out:
                api.kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
            # Close job before reading so any lingering grandchildren are terminated cleanly.
            api.kernel32.TerminateJobObject(h_job, int(exit_code.value))

            stdout = _decode_bytes(read_bounded_file(out_f))
            stderr = _decode_bytes(read_bounded_file(err_f))
            return (124 if timed_out else int(exit_code.value)), stdout, stderr, timed_out
    finally:
        if pi.hThread:
            api.kernel32.CloseHandle(pi.hThread)
        if pi.hProcess:
            api.kernel32.CloseHandle(pi.hProcess)
        if h_job:
            api.kernel32.CloseHandle(h_job)
        if h_use_token.value and h_use_token.value != h_token.value:
            api.kernel32.CloseHandle(h_use_token)
        if h_token.value:
            api.kernel32.CloseHandle(h_token)


class WindowsNativeSandboxBackend(SandboxBackend):
    """Unelevated Windows 11 sandbox using Write-Restricted Token + NTFS ACL + Job Object."""

    name = "windows_native"

    def is_available(self, config: SandboxConfig) -> bool:
        if os.name != "nt":
            return False
        try:
            _get_current_logon_sid()
            return True
        except Exception:
            return False

    def availability_detail(self, config: SandboxConfig) -> str:
        if os.name != "nt":
            return "Windows only"
        return "Windows Restricted Token + NTFS ACL + JobObject (no Docker, no admin)" if self.is_available(config) else "Win32 Logon SID unavailable"

    def run(
        self,
        command: str,
        *,
        cwd: Path,
        env: dict[str, str],
        config: SandboxConfig,
        timeout: float = 120.0,
        shell_kind: str = "pwsh",
        shell_exe: str | None = None,
        argv: list[str] | None = None,
    ) -> SandboxResult:
        cfg = config.normalized()
        ws = cwd.resolve(strict=False)
        read_only = cfg.mode == "read-only"

        ws_hash = hashlib.sha256(os.path.normcase(str(ws)).encode("utf-8")).hexdigest()[:16]
        sbx_temp = Path(tempfile.gettempdir()) / f"codelet-sbx-{ws_hash}"
        sbx_temp.mkdir(parents=True, exist_ok=True)

        everyone_sid = _get_everyone_sid()
        acquired_refs: list[str] = []
        if read_only:
            # In read-only mode, restricting with [S-1-5-12, S-1-1-0] allows CoreCLR/pwsh
            # to initialize while blocking ALL NTFS writes (including workspace) without
            # modifying any ACLs.
            restrict_sids = [_get_restricted_code_sid(), everyone_sid]
            degraded = ""
        else:
            logon_sid = _get_current_logon_sid()
            degraded, acquired_refs = _ensure_workspace_acls(
                ws, sbx_temp, cfg.extra_writable_dirs, logon_sid, read_only=False
            )
            restrict_sids = [logon_sid, everyone_sid]

        child_env = dict(env)
        child_env["TEMP"] = str(sbx_temp)
        child_env["TMP"] = str(sbx_temp)
        child_env["CODELET_SANDBOX"] = f"{self.name}:{cfg.mode}"

        # Redirect common Python/Node/ML/linter caches into the writable sandbox
        # temp tree so `pip`, `uv`, `npm`, `ruff`, `mypy`, `matplotlib`, `pytest`,
        # etc. never fail with WinError 5 trying to write under %LOCALAPPDATA%.
        if not read_only:
            cache_root = sbx_temp / "cache"
            cache_root.mkdir(parents=True, exist_ok=True)
            passthrough_upper = {k.upper() for k in (cfg.env_passthrough or ())}
            for env_key, sub in (
                ("PIP_CACHE_DIR", "pip"),
                ("UV_CACHE_DIR", "uv"),
                ("NPM_CONFIG_CACHE", "npm"),
                ("YARN_CACHE_FOLDER", "yarn"),
                ("RUFF_CACHE_DIR", "ruff"),
                ("MYPY_CACHE_DIR", "mypy"),
                ("XDG_CACHE_HOME", "xdg"),
                ("MPLCONFIGDIR", "matplotlib"),
                ("HF_HOME", "huggingface"),
                ("TORCH_HOME", "torch"),
                ("IPYTHONDIR", "ipython"),
                ("PRE_COMMIT_HOME", "pre-commit"),
                ("PYTHONPYCACHEPREFIX", "pycache"),
            ):
                if env_key in passthrough_upper:
                    continue
                target_dir = cache_root / sub
                target_dir.mkdir(parents=True, exist_ok=True)
                child_env[env_key] = str(target_dir)

        if argv:
            cmdline = subprocess.list2cmdline(argv)
        else:
            comspec = os.environ.get("COMSPEC", "cmd.exe")
            cmdline = f'"{comspec}" /d /s /c "{command}"'

        proxy: SandboxProxy | None = None
        if cfg.network in ("allowlist", "off"):
            proxy = SandboxProxy(network_mode=cfg.network, allowed_domains=cfg.allowed_domains).start()
            child_env.update(proxy.env_vars())

        try:
            rc, stdout, stderr, timed_out = run_in_windows_job(
                cmdline,
                cwd=ws,
                env=child_env,
                timeout=timeout,
                memory_limit_mb=cfg.memory_limit_mb,
                max_processes=cfg.max_processes,
                restricted_sids=None if degraded else restrict_sids,
            )
            blocked_hosts = proxy.blocked_hosts() if proxy is not None else []
        finally:
            if proxy is not None:
                proxy.stop()
            _release_workspace_refs(acquired_refs)

        combined = (stdout or "") + ("\n" + stderr if stderr else "")
        blocked, reason = detect_sandbox_block(rc, combined, blocked_hosts)
        return SandboxResult(
            returncode=rc,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            backend=self.name,
            blocked_by_sandbox=blocked,
            blocked_reason=reason,
            blocked_hosts=blocked_hosts,
            degraded_reason=degraded,
        )
