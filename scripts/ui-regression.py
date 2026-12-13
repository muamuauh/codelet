"""Offline browser regression. Run in a fresh process, with Chrome or Electron."""
import argparse
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from websockets.sync.client import connect
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Tab:
    def __init__(self, ws, target):
        self.ws = ws
        self.seq = 0
        self.sid = None
        self.sid = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]

    def call(self, method, **params):
        self.seq += 1
        req = dict(id=self.seq, method=method, params=params)
        if self.sid and not method.startswith(("Target.", "Browser.")):
            req["sessionId"] = self.sid
        self.ws.send(json.dumps(req))
        while True:
            event = json.loads(self.ws.recv(timeout=15))
            if event.get("id") == self.seq:
                if "error" in event:
                    raise RuntimeError(event["error"])
                return event["result"]

    def js(self, expression):
        res = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in res:
            raise RuntimeError(res["result"].get("description", expression))
        return res["result"].get("value")

    def wait(self, expression, timeout=12):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.js(expression):
                return
            time.sleep(.05)
        raise AssertionError(expression)

    def load(self, url):
        self.call("Page.enable")
        self.call("Page.addScriptToEvaluateOnNewDocument", source="""
          window.errors = []; window.framesSeen = [];
          window.onerror = m => errors.push(String(m));
          window.onunhandledrejection = e => errors.push(String(e.reason));
          console.error = (...a) => errors.push(String(a));
          const Native = WebSocket;
          window.WebSocket = class extends Native {
            constructor(...args) {
              super(...args);
              this.addEventListener('message', e => framesSeen.push(JSON.parse(e.data).type));
            }
          };
        """)
        self.call("Page.navigate", url=url)
        self.wait("document.readyState === 'complete' && typeof ws !== 'undefined' && !!connectionId && !!activeSession")

    def capture(self, directory, screenshot):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "events.json").write_text(json.dumps(self.js("[window.framesSeen, window.errors]")), encoding="utf8")
        if screenshot:
            (directory / "failure.png").write_bytes(base64.b64decode(self.call("Page.captureScreenshot")["data"]))


def backend():
    import codelet.agent_loop as loop
    import codelet.web.server as web
    from codelet.llm.base import LLMClient, LLMResponse, ToolCall

    class Fake(LLMClient):
        def chat(self, *, messages, on_text=None, **kwargs):
            prompt = messages[-1]["content"]
            if isinstance(prompt, str) and "partial-demo" in prompt:
                on_text("interrupted")
                raise ConnectionResetError("stream ended")
            if isinstance(prompt, str) and "long-code-demo" in prompt:
                body = "Intro paragraph with " + ("detail " * 40) + "\n\n```python\n" + "\n".join(
                    f"line_{i} = {i}" for i in range(32)
                ) + "\n```"
                for i in range(0, len(body), 64):
                    time.sleep(.01)
                    if on_text:
                        on_text(body[i:i + 64])
                return LLMResponse(text_blocks=[body], raw_content=[dict(type="text", text=body)],
                                   usage={"input_tokens": 2000, "cache_read_tokens": 1000,
                                          "output_tokens": 120, "ttft_ms": 20}, stop_reason="end_turn")
            if isinstance(prompt, str) and "write-demo" in prompt:
                tool = ToolCall("w1", "write_file", {"path": "demo.txt", "content": "approved\n"})
                return LLMResponse(tool_calls=[tool], stop_reason="tool_use",
                                   raw_content=[dict(type="tool_use", **vars(tool))])
            for _ in range(6):
                time.sleep(.04)
                if on_text:
                    on_text("hello ")
            text = "hello " * 6
            return LLMResponse(text_blocks=[text], raw_content=[dict(type="text", text=text)],
                               usage={"input_tokens": 8000, "cache_read_tokens": 4000,
                                      "output_tokens": 10, "ttft_ms": 40}, stop_reason="end_turn")

    async def skip_aux(*args, **kwargs):
        pass

    loop.build_client = web.build_client = lambda config: Fake()
    web.Connection._generate_session_title = web.Connection._generate_proactive_suggestions = skip_aux
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(web.create_app(auto_refresh=False), log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            return server, thread, f"http://127.0.0.1:{sock.getsockname()[1]}/"
        time.sleep(.05)
    raise TimeoutError("uvicorn")


def exercise(tab, url):
    js, wait = tab.js, tab.wait
    for palette in ("warm", "indigo", "nordic", "sage"):
        theme = "dark" if palette in ("indigo", "nordic") else "light"
        js(f"document.documentElement.dataset.theme='{theme}'")
        js(f"document.documentElement.dataset.palette='{palette}'")
        for width in (320, 390, 768, 860, 960, 1024, 1360):
            zoom = 1.25 if palette in ("indigo", "sage") else 1
            tab.call("Emulation.setDeviceMetricsOverride", width=round(width / zoom),
                     height=round(900 / zoom), deviceScaleFactor=zoom, mobile=False)
            # Wait for the grid transition, then check the final controls rather
            # than transient geometry from the previous viewport.
            js("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(true))))")
            js("Promise.all($('app').getAnimations().filter(a=>a instanceof CSSTransition).map(a=>a.finished.catch(()=>{}))).then(()=>true)")
            layout = js("""(()=>{
                const buttons = [...document.querySelectorAll('#topbar button')]
                  .map(el=>el.getBoundingClientRect()).filter(r=>r.width);
                return [$('input').clientWidth, $('composer').scrollWidth - $('composer').clientWidth,
                  document.documentElement.scrollWidth - innerWidth,
                  buttons.every((r,i)=>i===0 || buttons[i-1].right <= r.left + 1)];
            })()""")
            assert layout[0] > 50 and layout[1] <= 1 and layout[2] <= 1 and layout[3], (palette,width,zoom,layout)
            if width == 390:
                js("openInspector('cockpit')")
                tab.call("Input.dispatchKeyEvent", type="keyDown", key="Escape", windowsVirtualKeyCode=27)
                tab.call("Input.dispatchKeyEvent", type="keyUp", key="Escape", windowsVirtualKeyCode=27)
                wait("!isInspectorOpen() && document.activeElement.id==='toggle-inspector'")
    js("send({type:'set_mode',mode:'ask'}); $('input').value='write-demo';submit()")
    wait("!$('modal').classList.contains('hidden')")
    wait("document.activeElement.id==='approve'")
    js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Tab',bubbles:true,cancelable:true}))")
    assert js("$('modal').contains(document.activeElement)")
    js("window.beforeApproval=connectionId; ws.close()")
    wait("connectionId && connectionId!==beforeApproval && !resumingId && !!_approvalActive && document.activeElement.id==='approve'")
    tab.call("Input.dispatchKeyEvent", type="keyDown", key="Enter", windowsVirtualKeyCode=13, modifiers=2)
    tab.call("Input.dispatchKeyEvent", type="keyUp", key="Enter", windowsVirtualKeyCode=13, modifiers=2)
    wait("!busy && framesSeen.includes('turn_done')")
    assert Path("demo.txt").read_text() == "approved\n"
    js("window.firstId=activeSession; $('input').value='one';submit();$('input').value='two';submit({modeOverride:'queue'})")
    assert js("getActiveQueue().length") == 1
    wait("!busy && !delivery.pending.size && !getActiveQueue().length && framesSeen.filter(x=>x==='turn_done').length===3")
    for name in ("history", "budget", "tasks", "cache", "compare", "branches"):
        js(f"Activity.open('{name}')")
        assert js("$('activity').open && !!$('activity-body').firstChild")
        if name == "history":
            assert js("document.querySelectorAll('#activity-body details.ac-row').length===3")
            assert js("$('activity-body').textContent.includes('demo.txt')")
        elif name == "budget":
            assert js("document.querySelectorAll('.ac-budget input:enabled').length===4")
            js("document.querySelector('.ac-budget [name=todayTokens]').value='1';"
               "document.querySelector('.ac-budget').requestSubmit()")
        elif name in ("cache", "compare"):
            assert js("!!document.querySelector('.ac-table')")
        elif name == "tasks":
            assert js("!!document.querySelector('#activity-body select')")
        else:
            assert js("!!document.querySelector('#activity-body button')")
    js("$('activity-close').click()")
    js("$('input').value='budget';submit();$('input').value='held';submit({modeOverride:'queue'})")
    wait("!busy && !!document.querySelector('.ac-warn')")
    assert js("getActiveQueue().length") == 1
    js("localStorage.removeItem('codelet_budget_v1');document.querySelector('.ac-warn button:last-child').click()")
    wait("!busy && !getActiveQueue().length")
    js("$('input').value='partial-demo';submit()")
    wait("!busy && !!document.querySelector('.note.error button')")
    js("window.nDone=framesSeen.filter(t=>t==='turn_done').length;document.querySelector('.note.error button').click()")
    wait("!busy && framesSeen.filter(t=>t==='turn_done').length>nDone")
    js("window.prevId=connectionId; window.nResumed=framesSeen.filter(t=>t==='resumed').length; ws.close()")
    wait("connectionId && connectionId!==prevId && activeSession===firstId && !resumingId && framesSeen.filter(t=>t==='resumed').length>nResumed")
    second = Tab(tab.ws, tab.call("Target.createTarget", url="about:blank")["targetId"])
    second.load(url)
    second.wait("autoResumeDone && !resumingId && !!activeSession")
    second.js("window.initial=activeSession; $('new-chat').click()")
    second.wait("!resumingId && !!activeSession && activeSession!==initial && framesSeen.includes('cleared')")
    assert second.js("activeSession") != js("activeSession")
    js("Activity.open('history')")
    js("document.querySelector('#activity-body .ac-table button').click()")
    wait("!$('activity').open")
    wait("document.querySelectorAll('[data-tool-use-id=w1]').length===1")
    js("document.querySelector('[data-tool-use-id=w1] .head').focus()")
    tab.call("Input.dispatchKeyEvent", type="keyDown", key="Enter", windowsVirtualKeyCode=13)
    tab.call("Input.dispatchKeyEvent", type="keyUp", key="Enter", windowsVirtualKeyCode=13)
    assert js("document.querySelector('[data-tool-use-id=w1] .head').getAttribute('aria-expanded')==='true'")
    js("window.parentId=activeSession; $('input').value='draft'; Activity.open('branches')")
    js("document.querySelector('#activity-body button').click()")
    wait("!resumingId && !!activeSession && activeSession!==parentId")
    js("Activity.open('branches')")
    assert js("!!document.querySelector('.ac-branch')")
    js("document.querySelector('#activity-body .ac-row button').click()")
    wait("!resumingId && activeSession===parentId && $('input').value==='draft'")
    # Verify incremental streaming Markdown (>400 chars with trailing >25-line code block)
    # unwraps `.md-tail` on turn_done and expands beyond 360px when clicked.
    js("window.nDone=framesSeen.filter(t=>t==='turn_done').length; $('input').value='long-code-demo'; submit()")
    wait("!busy && framesSeen.filter(t=>t==='turn_done').length>nDone")
    assert js("document.querySelectorAll('.md-tail').length===0")
    assert js("!!document.querySelector('.code-block.collapsible .code-expand-btn')")
    js("document.querySelector('.code-block.collapsible .code-expand-btn').click()")
    assert js("document.querySelector('.code-block.expanded pre').getBoundingClientRect().height > 400")
    assert not second.js("errors")
    assert not js("errors"), js("errors")
    print("PASS layout, keyboard, approval reconnect, queue, budgets, text continuation, six views, independent tabs", flush=True)


def stress_test(tab, tmp, artifacts, proc, idle_seconds):
    js, wait = tab.js, tab.wait
    artifacts.mkdir(parents=True, exist_ok=True)
    samples = []

    def sample(stage):
        # The hidden Electron test host publishes the renderer PID separately.
        pids = [os.getpid(), proc.pid, int((tmp / "renderer.pid").read_text())]
        info = subprocess.check_output([
            "powershell.exe", "-NoProfile", "-Command",
            "Get-Process -Id " + ",".join(map(str, pids))
            + " | Select-Object Id,WorkingSet64,Handles | ConvertTo-Json -Compress",
        ], creationflags=subprocess.CREATE_NO_WINDOW)
        values = {v["Id"]: v for v in json.loads(info)}
        row = {"stage": stage, "processes": {name: values[pid] for name, pid in
               zip(("backend", "electron", "renderer"), pids)},
               "disk": sum(p.stat().st_size for root in (tmp / "work", tmp / ".codelet")
                           for p in root.rglob("*") if p.is_file()),
               "dom": js("document.getElementsByTagName('*').length"),
               "queue": js("delivery.pending.size+getActiveQueue().length")}
        samples.append(row)
        (artifacts / "stress.json").write_text(json.dumps(samples, indent=2))
        print(stage, row["dom"], row["queue"], flush=True)

    js("$('input').value='first session';submit()")
    wait("!busy && framesSeen.includes('turn_done')")
    sample("start")
    first = js("activeSession")
    js("$('new-chat').click()")
    wait(f"activeSession && activeSession!=='{first}' && !resumingId")
    js("$('input').value='second session';submit()")
    wait("!busy && !delivery.pending.size")
    other = js("activeSession")
    for i in range(50):
        sid = (first, other)[i % 2]
        js(f"send({{type:'resume',id:'{sid}'}})")
        wait(f"activeSession==='{sid}' && !resumingId")
    sample("switch-50")
    for i in range(20):
        js("window.stopCount=framesSeen.filter(k=>k==='turn_cancelled').length;"
           "$('input').value='cancel';submit()")
        wait("busy && !delivery.pending.size")
        js("requestStop()")
        wait("!busy && framesSeen.filter(k=>k==='turn_cancelled').length>stopCount")
    sample("cancel-20")
    js("uploadFiles(Array.from({length:12},(_,i)=>new File(['a'.repeat(8192)],'item-'+i+'.txt')))")
    wait("attachments.length===12")
    sample("upload-12")
    js("discardUploads(attachments.splice(0));renderAttachments()")
    for elapsed in range(0, idle_seconds, 60):
        interval = min(60, idle_seconds - elapsed)
        time.sleep(interval)
        sample(f"tray-idle-{elapsed + interval}s")
    assert not js("errors"), js("errors")
    assert all(r["queue"] == 0 for r in samples)


def electron_args(tmp, env):
    env.pop("ELECTRON_RUN_AS_NODE", None)
    desktop = ROOT / "desktop"
    env.update(TRAY_ICON=str(desktop / "assets/tray.png"), PRELOAD=str(desktop / "preload.js"),
               PID_FILE=str((tmp / "renderer.pid").resolve()),
               APPDATA=str(tmp), LOCALAPPDATA=str(tmp))
    runner = tmp / "probe.cjs"
    runner.write_text("""
      const {app, BrowserWindow, Tray, ipcMain} = require("electron");
      const fs = require("node:fs");
      let tray, win;
      app.disableHardwareAcceleration();
      ipcMain.handle("desktop:version", () => "test");
      app.whenReady().then(()=>{
        tray = new Tray(process.env.TRAY_ICON);
        tray.setToolTip("Codelet UI regression");
        win = new BrowserWindow({show:false, webPreferences:{preload:process.env.PRELOAD,
          contextIsolation:true, nodeIntegration:false, sandbox:true, backgroundThrottling:false}});
        win.webContents.on("did-finish-load",()=>{
          if (win.webContents.getURL() !== "about:blank") {
            fs.writeFileSync(process.env.PID_FILE, String(win.webContents.getOSProcessId()));
          }
        });
        win.on("closed",()=>app.quit());
        win.loadURL("about:blank");
      });
    """, encoding="utf8")
    return [str(desktop / "node_modules/electron/dist/electron.exe"), str(runner)]


def _find_chrome() -> str:
    for cand in (
        os.environ.get("CHROME"),
        shutil.which("google-chrome"),
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if cand and Path(cand).is_file():
            return str(cand)
    raise FileNotFoundError("Chrome/Edge binary not found (set CHROME env var)")


def _wait_devtools_ws(proc: subprocess.Popen, portfile: Path, stderr_lines: list[str], timeout: float = 25.0) -> str:
    import re
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for line in list(stderr_lines):
            m = re.search(r"DevTools listening on (ws://\S+)", line)
            if m:
                return m.group(1)
        if portfile.exists():
            try:
                lines = portfile.read_text(encoding="utf8", errors="replace").splitlines()
                if len(lines) >= 2 and lines[0].strip().isdigit() and lines[1].strip():
                    return f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}"
            except OSError:
                pass
        if proc.poll() is not None:
            break
        time.sleep(.1)
    tail = "\n".join(stderr_lines[-20:])
    raise RuntimeError(
        f"Browser DevTools endpoint not ready (rc={proc.poll()}, portfile={portfile.exists()})\n{tail}"
    )


def run(tmp, artifacts, stress, idle_seconds):
    env = os.environ.copy()
    os.environ.update(USERPROFILE=str(tmp), HOME=str(tmp))
    (tmp / "work").mkdir()
    os.chdir(tmp / "work")
    if not stress:
        for name in ("ZENMUX_MANAGEMENT_API_KEY", "LLM_MANAGEMENT_API_KEY"):
            os.environ.pop(name, None)
        Path(".codelet").mkdir()
        Path(".codelet/settings.json").write_text('{"plugins":{"enabled":["cockpit"]}}', encoding="utf8")
    server, thread, url = backend()
    profile = (tmp / "browser").resolve()
    profile.mkdir(parents=True, exist_ok=True)
    if stress:
        args = electron_args(tmp, env)
    else:
        chrome = _find_chrome()
        args = [
            chrome, "--headless=new", "--disable-gpu", "--disable-software-rasterizer",
            "--no-sandbox", "--disable-dev-shm-usage", "--disable-extensions",
            "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
            "--disable-sync", "--mute-audio", "--remote-allow-origins=*",
        ]
    args.extend(["--remote-debugging-port=0", "--user-data-dir=" + str(profile)])
    if not stress:
        args.append("about:blank")
    proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
    stderr_lines: list[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line.rstrip())
            if len(stderr_lines) > 80:
                del stderr_lines[:20]

    threading.Thread(target=_drain_stderr, daemon=True).start()
    try:
        ws_url = _wait_devtools_ws(proc, profile / "DevToolsActivePort", stderr_lines)
        with connect(ws_url, max_size=10_000_000) as ws:
            for _ in range(100):
                ws.send(json.dumps(dict(id=0, method="Target.getTargets")))
                items = json.loads(ws.recv(timeout=10))["result"]["targetInfos"]
                target = next((x for x in items if x["type"] == "page"), None)
                if target:
                    break
                time.sleep(.05)
            assert target
            tab = Tab(ws, target["targetId"])
            try:
                tab.load(url)
                if stress:
                    stress_test(tab, tmp, artifacts, proc, idle_seconds)
                else:
                    exercise(tab, url)
            except Exception:
                tab.capture(artifacts, not stress)
                raise
            finally:
                if stress:
                    tab.call("Target.closeTarget", targetId=target["targetId"])
                else:
                    ws.send(json.dumps(dict(id=99999, method="Browser.close")))
    finally:
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)
        server.should_exit = True
        thread.join(timeout=6)
        if thread.is_alive():
            raise TimeoutError("uvicorn shutdown")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", type=Path, default=Path("ui-results"))
    parser.add_argument("--stress", action="store_true")
    parser.add_argument("--idle-seconds", type=int, default=8,
                        help="Tray idle duration for --stress. Sample every minute and on completion.")
    opts = parser.parse_args()
    if opts.idle_seconds < 1:
        parser.error("--idle-seconds must be positive")
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        try:
            run(Path(temp), opts.artifacts.resolve(), opts.stress, opts.idle_seconds)
        finally:
            os.chdir(cwd)
