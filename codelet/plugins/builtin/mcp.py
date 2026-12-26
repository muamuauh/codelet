"""Built-in `mcp` bridge plugin -- connect external MCP servers (stdio / HTTP).

Zero extra dependencies beyond Python stdlib + `httpx` (already a core dep).
Configure servers in `.codelet/settings.json`:

    {
      "plugins": {
        "enabled": ["cockpit", "mcp"],
        "config": {
          "mcp": {
            "servers": {
              "local_demo": {
                "transport": "stdio",
                "command": ["python", "my_mcp_server.py"],
                "env": {"FOO": "bar"}
              },
              "remote_api": {
                "transport": "http",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer ..."}
              }
            }
          }
        }
      }
    }

Lifecycle:
  - On mount: connects to each configured server (`initialize` -> `notifications/initialized`
    -> `tools/list`), wraps every discovered tool as `mcp__<server>__<tool>` in `ToolRegistry`,
    and registers an `MCP` dynamic panel in the Web Inspector + `/mcp` slash command.
  - On unmount (`ctx.on_dispose`): cleanly terminates every stdio subprocess and closes HTTP
    clients so toggling `mcp` off leaves zero orphan processes.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Any

import httpx

from ...tools.base import Tool, ToolResult
from ..base import PluginContext

MCP_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_TIMEOUT = 15.0


def _safe_ident(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", (raw or "").strip()).strip("_")
    return s or "tool"


def _format_call_result(result: Any) -> ToolResult:
    """Translate an MCP `tools/call` JSON-RPC result into a codelet `ToolResult`."""
    if not isinstance(result, dict):
        return ToolResult(output=str(result))
    is_error = bool(result.get("isError", False))
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            itype = item.get("type")
            if itype == "text":
                parts.append(str(item.get("text", "")))
            elif itype == "resource":
                res = item.get("resource") or {}
                parts.append(str(res.get("text") or res.get("uri") or json.dumps(res, ensure_ascii=False)))
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return ToolResult(output="\n".join(p for p in parts if p) or "(empty)", is_error=is_error)
    return ToolResult(output=json.dumps(result, ensure_ascii=False, indent=2), is_error=is_error)


class MCPServerClient:
    """Abstract base for stdio / HTTP JSON-RPC 2.0 MCP server connections."""

    transport: str = "base"

    def __init__(self, name: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.name = name
        self.timeout = float(timeout)
        self._next_id = 0
        self._lock = threading.Lock()
        self.connected = False
        self.connecting = False
        self.error: str = ""
        self.server_info: dict[str, Any] = {}
        self.tools: list[dict[str, Any]] = []

    def _alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        raise NotImplementedError

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        pass

    def connect(self) -> list[dict[str, Any]]:
        init_res = self.request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "codelet", "version": "0.1.0"},
            },
        )
        if isinstance(init_res, dict):
            self.server_info = dict(init_res.get("serverInfo") or {})
        self.notify("notifications/initialized", {})
        listed = self.request("tools/list", {})
        tools = listed.get("tools", []) if isinstance(listed, dict) else []
        self.tools = [t for t in tools if isinstance(t, dict) and t.get("name")]
        self.connected = True
        self.connecting = False
        self.error = ""
        return self.tools

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        res = self.request("tools/call", {"name": tool_name, "arguments": arguments})
        return _format_call_result(res)

    def close(self) -> None:
        self.connected = False


class StdioMCPClient(MCPServerClient):
    """Line-delimited JSON-RPC 2.0 over stdin/stdout of a local MCP subprocess."""

    transport = "stdio"

    def __init__(
        self,
        name: str,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        super().__init__(name, timeout=timeout)
        self.command = list(command)
        self.env = dict(env or {})
        self.cwd = cwd
        self._proc: subprocess.Popen[str] | None = None
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list[Any]]] = {}
        self._reader_err: Exception | None = None
        self._reader_thread: threading.Thread | None = None

    def _start_stdout_reader(self, proc: subprocess.Popen[str]) -> None:
        """Run a single dedicated stdout reader thread per child process so timed-out
        requests never leave multiple threads competing on `proc.stdout.readline()`."""
        stdout_stream = proc.stdout
        if stdout_stream is None:
            return
        self._reader_err = None

        def _loop() -> None:
            err: Exception | None = None
            try:
                while True:
                    line = stdout_stream.readline()
                    if not line:
                        err = EOFError(f"MCP stdio server '{self.name}' closed stdout")
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # skip stray log lines printed to stdout
                    if not isinstance(msg, dict) or "id" not in msg:
                        continue
                    rid = msg.get("id")
                    with self._pending_lock:
                        slot = self._pending.get(rid) if isinstance(rid, int) else None
                    if slot is not None:
                        ev, box = slot
                        box.append(msg)
                        ev.set()
            except Exception as exc:
                err = exc
            finally:
                with self._pending_lock:
                    self._reader_err = err or EOFError(f"MCP stdio server '{self.name}' closed stdout")
                    for ev, _ in self._pending.values():
                        ev.set()

        t = threading.Thread(target=_loop, daemon=True, name=f"mcp-stdout-{self.name}")
        self._reader_thread = t
        t.start()

    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        merged_env = {**os.environ, **self.env}
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=merged_env,
            cwd=self.cwd,
        )
        self._start_stdout_reader(self._proc)
        # Drain stderr in a daemon thread so verbose MCP servers never deadlock on a full pipe buffer.
        if self._proc.stderr is not None:
            stderr_stream = self._proc.stderr
            def _drain_stderr() -> None:
                try:
                    for _ in stderr_stream:
                        pass
                except Exception:
                    pass
            threading.Thread(target=_drain_stderr, daemon=True, name=f"mcp-stderr-{self.name}").start()
        return self._proc

    def _write_msg(self, payload: dict[str, Any]) -> None:
        proc = self._ensure_proc()
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _read_response(self, expected_id: int, ev: threading.Event, box: list[Any]) -> Any:
        try:
            signaled = ev.wait(timeout=self.timeout)
            if not signaled:
                raise TimeoutError(f"MCP server '{self.name}' timed out after {self.timeout}s")
            if not box:
                with self._pending_lock:
                    err = self._reader_err
                raise err or EOFError(f"MCP stdio server '{self.name}' closed stdout")
            msg = box[0]
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise RuntimeError(f"MCP error from '{self.name}': {detail}")
            return msg.get("result")
        finally:
            with self._pending_lock:
                self._pending.pop(expected_id, None)

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        with self._lock:
            rid = self._alloc_id()
            ev = threading.Event()
            box: list[Any] = []
            with self._pending_lock:
                self._pending[rid] = (ev, box)
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                payload["params"] = params
            try:
                self._write_msg(payload)
            except Exception:
                with self._pending_lock:
                    self._pending.pop(rid, None)
                raise
            return self._read_response(rid, ev, box)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        with self._lock:
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            self._write_msg(payload)

    def close(self) -> None:
        super().close()
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


class HttpMCPClient(MCPServerClient):
    """Streamable HTTP / JSON-RPC 2.0 MCP client over httpx."""

    transport = "http"

    def __init__(
        self,
        name: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        super().__init__(name, timeout=timeout)
        self.url = url.strip()
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **(headers or {}),
        }
        self._session_id: str | None = None
        self._client: httpx.Client | None = None

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self.timeout, follow_redirects=True)
        return self._client

    def _parse_http_body(self, resp: httpx.Response) -> dict[str, Any]:
        ctype = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in ctype:
            # Parse SSE `data: {...}` lines and take the last JSON-RPC payload.
            last_obj: dict[str, Any] | None = None
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict):
                            last_obj = obj
                    except json.JSONDecodeError:
                        continue
            if last_obj is None:
                raise ValueError("Empty SSE response from MCP server")
            return last_obj
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid JSON-RPC response from MCP server")
        return data

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        with self._lock:
            rid = self._alloc_id()
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                payload["params"] = params
            hdrs = dict(self.headers)
            if self._session_id:
                hdrs["Mcp-Session-Id"] = self._session_id
            resp = self._get_client().post(self.url, json=payload, headers=hdrs)
            resp.raise_for_status()
            sid = resp.headers.get("mcp-session-id")
            if sid:
                self._session_id = sid
            msg = self._parse_http_body(resp)
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise RuntimeError(f"MCP error from '{self.name}': {detail}")
            return msg.get("result")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        with self._lock:
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            hdrs = dict(self.headers)
            if self._session_id:
                hdrs["Mcp-Session-Id"] = self._session_id
            try:
                self._get_client().post(self.url, json=payload, headers=hdrs)
            except Exception:
                pass

    def close(self) -> None:
        super().close()
        cl = self._client
        self._client = None
        if cl is not None:
            try:
                cl.close()
            except Exception:
                pass


class MCPProxyTool(Tool):
    """Bridges one remote MCP tool into codelet's native `Tool` interface."""

    read_only = False
    confirm_in_ask = True

    def __init__(self, client: MCPServerClient, spec: dict[str, Any]) -> None:
        self._client = client
        self._remote_name = str(spec["name"])
        self._tool_name = f"mcp__{_safe_ident(client.name)}__{_safe_ident(self._remote_name)}"
        raw_desc = str(spec.get("description") or f"MCP tool '{self._remote_name}' from server '{client.name}'").strip()
        self._description = f"[MCP:{client.name}] {raw_desc}"
        schema = spec.get("inputSchema") or spec.get("input_schema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        schema = dict(schema)
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        self._schema = schema
        ann = spec.get("annotations") or {}
        if isinstance(ann, dict) and ann.get("readOnlyHint") is True:
            self.read_only = True
            self.confirm_in_ask = False

    @property
    def name(self) -> str:
        return self._tool_name

    @property
    def description(self) -> str:
        return self._description

    @property
    def input_schema(self) -> dict[str, Any]:
        return self._schema

    def preview_diff(self, params: dict[str, Any]) -> str | None:
        args_str = json.dumps(params or {}, ensure_ascii=False, indent=2)
        return f"MCP call → {self._client.name}/{self._remote_name}\n{args_str}"

    def execute(self, params: dict[str, Any]) -> ToolResult:
        try:
            return self._client.call_tool(self._remote_name, dict(params or {}))
        except Exception as exc:
            return ToolResult(output=f"MCP tool '{self._tool_name}' failed: {exc}", is_error=True)


@dataclass
class MCPRuntime:
    clients: dict[str, MCPServerClient] = field(default_factory=dict)
    registered_tools: list[str] = field(default_factory=list)

    def status_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for name, cl in list(self.clients.items()):
            rows.append({
                "name": name,
                "transport": cl.transport,
                "connected": cl.connected,
                "connecting": bool(getattr(cl, "connecting", False)),
                "tools": [t["name"] for t in list(cl.tools)],
                "error": cl.error,
                "server_info": cl.server_info,
            })
        return rows

    def close_all(self) -> None:
        for cl in self.clients.values():
            cl.close()
        self.clients.clear()


def _build_client(name: str, spec: dict[str, Any]) -> MCPServerClient:
    transport = str(spec.get("transport") or ("http" if spec.get("url") else "stdio")).strip().lower()
    timeout = float(spec.get("timeout", DEFAULT_TIMEOUT))
    if transport == "http":
        url = str(spec.get("url") or "").strip()
        if not url:
            raise ValueError(f"MCP server '{name}' (http) missing 'url'")
        return HttpMCPClient(name, url, headers=spec.get("headers"), timeout=timeout)
    cmd = spec.get("command")
    if isinstance(cmd, str):
        cmd = [cmd, *(spec.get("args") or [])]
    elif isinstance(cmd, list):
        cmd = [str(x) for x in cmd] + [str(x) for x in (spec.get("args") or [])]
    else:
        raise ValueError(f"MCP server '{name}' (stdio) missing 'command'")
    return StdioMCPClient(name, cmd, env=spec.get("env"), cwd=spec.get("cwd"), timeout=timeout)


class MCPPlugin:
    name = "mcp"
    description = "Bridge external MCP servers (stdio / HTTP) into native codelet tools (/mcp)."

    def setup(self, ctx: PluginContext) -> None:
        servers_cfg = ctx.config.get("servers") or {}
        runtime = MCPRuntime()
        disposed = threading.Event()
        reg_lock = threading.Lock()
        ctx.provide("mcp", runtime)

        def _dispose() -> None:
            disposed.set()
            with reg_lock:
                reg = getattr(ctx, "_registry", None)
                if reg is not None:
                    for tname in list(runtime.registered_tools):
                        reg.unregister(tname)
                runtime.registered_tools.clear()
            runtime.close_all()

        ctx.on_dispose(_dispose)

        def _connect_and_register(cl: MCPServerClient) -> bool:
            if disposed.is_set():
                cl.close()
                return False
            try:
                tools = cl.connect()
                if disposed.is_set():
                    cl.close()
                    return False
                with reg_lock:
                    if disposed.is_set():
                        cl.close()
                        return False
                    applied = getattr(ctx.host, "_applied_plugins", None) if ctx.host is not None else None
                    for tspec in tools:
                        proxy = MCPProxyTool(cl, tspec)
                        ctx.register_tool(proxy)
                        runtime.registered_tools.append(proxy.name)
                        if applied is not None and hasattr(applied, "register_late_tool"):
                            applied.register_late_tool("mcp", proxy.name)
                        if ctx.host is not None and isinstance(getattr(ctx.host, "_tool_origins", None), dict):
                            ctx.host._tool_origins[proxy.name] = "mcp"
                return True
            except Exception as exc:
                cl.connecting = False
                cl.error = str(exc)
                return False

        async_http_clients: list[MCPServerClient] = []
        if isinstance(servers_cfg, dict):
            for srv_name, spec in servers_cfg.items():
                if not isinstance(spec, dict) or spec.get("enabled") is False:
                    continue
                try:
                    cl = _build_client(str(srv_name), spec)
                    runtime.clients[str(srv_name)] = cl
                except Exception as exc:
                    dummy = MCPServerClient(str(srv_name))
                    dummy.error = str(exc)
                    runtime.clients[str(srv_name)] = dummy
                    continue

                if cl.transport == "http":
                    # Connect remote HTTP MCP servers concurrently in background so startup
                    # and session switching never stall on external network handshakes.
                    cl.connecting = True
                    async_http_clients.append(cl)
                else:
                    # Local stdio servers are fast and tests expect immediate availability.
                    _connect_and_register(cl)

        if async_http_clients:
            def _connect_http_pool() -> None:
                any_added = False
                with ThreadPoolExecutor(max_workers=min(6, len(async_http_clients))) as pool:
                    futs = [pool.submit(_connect_and_register, c) for c in async_http_clients]
                    for fut in futs:
                        try:
                            if fut.result():
                                any_added = True
                        except Exception:
                            pass
                if disposed.is_set():
                    return
                if any_added and ctx.host is not None:
                    # Only rebuild system prompt when no conversation history exists yet;
                    # mutating system prompt mid-session would invalidate the active KV cache.
                    host_msgs = getattr(getattr(ctx.host, "context", None), "messages", None)
                    if not host_msgs:
                        rebuild = getattr(ctx.host, "rebuild_system_prompt", None)
                        if callable(rebuild):
                            try:
                                rebuild()
                            except Exception:
                                pass
                try:
                    ctx.refresh_panel("mcp-servers")
                except Exception:
                    pass

            threading.Thread(
                target=_connect_http_pool,
                daemon=True,
                name="mcp-http-connect",
            ).start()

        ctx.register_skill(
            name="mcp-usage",
            description="Discover and invoke bridged external MCP tools (`mcp__<server>__<tool>`) safely",
            category="integration",
            triggers=("mcp", "external tool", "connector", "server"),
            body=(
                "# MCP Tool Usage Guidelines\n\n"
                "1. External MCP tools are namespaced as `mcp__<server>__<tool>`.\n"
                "2. Check tool input schemas carefully before calling; prefer read-only MCP calls first.\n"
                "3. Run `/mcp` if a server looks disconnected or needs inspection."
            ),
        )

        def _cmd_mcp(args: str) -> str:
            rows = runtime.status_rows()
            if not rows:
                return "[mcp] no servers configured (add `plugins.config.mcp.servers` in .codelet/settings.json)"
            lines = [f"[mcp] {len(rows)} server(s), {len(runtime.registered_tools)} tool(s):"]
            for r in rows:
                if r["connected"]:
                    st = "connected"
                elif r.get("connecting"):
                    st = "connecting..."
                else:
                    st = f"error: {r['error']}"
                lines.append(f"  - {r['name']} ({r['transport']}): {st} · {len(r['tools'])} tools")
            return "\n".join(lines)

        ctx.register_command("mcp", _cmd_mcp)

        def _render_panel() -> dict[str, Any]:
            rows = runtime.status_rows()
            if not rows:
                return {
                    "status_bar": {
                        "tone": "idle",
                        "label": "尚未配置外部 MCP 服务",
                        "right": "0 服务",
                        "sub": "可在「设置 → 插件 → mcp」添加远程或本地 MCP 服务",
                    },
                    "sections": [],
                }
            connected_cnt = sum(1 for r in rows if r.get("connected"))
            connecting_cnt = sum(1 for r in rows if r.get("connecting") and not r.get("connected"))
            total_tools = sum(
                len(list(runtime.clients[r["name"]].tools))
                for r in rows
                if r.get("name") in runtime.clients
            )
            if connected_cnt == len(rows):
                sb_tone = "ok"
                sb_lbl = f"已连接 {connected_cnt}/{len(rows)} 台服务"
            elif connecting_cnt > 0:
                sb_tone = "warn"
                sb_lbl = f"连接中 ({connected_cnt}/{len(rows)} 就绪)"
            else:
                sb_tone = "err" if connected_cnt == 0 else "warn"
                sb_lbl = f"在线 {connected_cnt}/{len(rows)} 台服务"

            sections = []
            for r in rows:
                cl = runtime.clients.get(r["name"])
                tool_specs = list(cl.tools) if cl is not None else []
                ver = str((r.get("server_info") or {}).get("version") or "").strip()
                transport_lbl = str(r["transport"] or "").upper()
                is_connecting = bool(r.get("connecting")) and not r["connected"]
                if r["connected"]:
                    status_val = f"已连接 · {transport_lbl}"
                    status_badge = "ok"
                    status_sub = f"v{ver} · {len(tool_specs)} 个工具" if ver else f"{len(tool_specs)} 个工具"
                elif is_connecting:
                    status_val = f"连接中… · {transport_lbl}"
                    status_badge = "info"
                    status_sub = "正在后台握手远程 MCP 服务"
                else:
                    status_val = "未连接"
                    status_badge = "err"
                    status_sub = r["error"] or ""
                items: list[dict[str, Any]] = [
                    {
                        "label": "状态",
                        "value": status_val,
                        "badge": status_badge,
                        "sub": status_sub,
                    },
                ]
                for tspec in tool_specs:
                    tname = str(tspec.get("name") or "")
                    if not tname:
                        continue
                    full_name = f"mcp__{_safe_ident(r['name'])}__{_safe_ident(tname)}"
                    ann = tspec.get("annotations") or {}
                    is_ro = isinstance(ann, dict) and ann.get("readOnlyHint") is True
                    raw_desc = " ".join(str(tspec.get("description") or "").split())
                    if len(raw_desc) > 84:
                        raw_desc = raw_desc[:83].rstrip() + "…"
                    sub_text = f"{full_name} — {raw_desc}" if raw_desc else full_name
                    items.append({
                        "label": tname,
                        "value": "只读" if is_ro else "工具",
                        "badge": "ok" if is_ro else "info",
                        "sub": sub_text,
                    })
                sections.append({"title": r["name"], "items": items})
            return {
                "status_bar": {
                    "tone": sb_tone,
                    "label": sb_lbl,
                    "right": f"{total_tools} 个工具",
                },
                "sections": sections,
            }

        ctx.register_panel(
            "mcp-servers",
            "MCP",
            _render_panel,
            description="Connected external MCP servers and bridged tools",
        )


PLUGIN = MCPPlugin()
