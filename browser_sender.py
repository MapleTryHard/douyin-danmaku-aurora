"""Hidden, muted Edge instance used to post chat messages through the real web page.

Login note: Douyin invalidates a live session once the browser process exits, so the
sender keeps ONE Edge process alive for the whole app run. It starts visible (the
operator may need to scan a QR code), then the window is pushed off-screen.
"""

from __future__ import annotations

import json
import random
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

import browser_login as bl

OFFSCREEN_X = -32000
OFFSCREEN_Y = -32000

LAUNCH_FLAGS = [
    "--window-size=1280,800",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    # 内存瘦身：抖音直播页默认会开 10 个进程、占用约 1 GB。
    # 关 GPU 进程、把渲染进程限制到 2 个、V8 堆限 256 MB，
    # 并关掉媒体路由/优化提示/扩展/后台服务，实测同页面降到约 380 MB。
    "--disable-features=CalculateNativeWinOcclusion,MediaRouter,OptimizationHints",
    "--disable-gpu",
    "--renderer-process-limit=2",
    "--js-flags=--max-old-space-size=256",
    "--disable-background-networking",
    "--disable-extensions",
    "--disable-component-update",
    "--remote-allow-origins=*",
    "--mute-audio",
    "--autoplay-policy=no-user-gesture-required",
]


def _focus_window(pid: int) -> None:
    """把机器人浏览器拉到前台，方便扫码。

    Windows 默认禁止后台进程「抢焦点」，而扫码窗口正是后台启动的 Edge：
    只调 SetForegroundWindow 经常静默失败，窗口停在别的程序后面。这里用
    AllowSetForegroundWindow(ASFW_ANY) + AttachThreadInput + 短暂 TOPMOST
    三重手段强制置顶，并校验 GetForegroundWindow 是否真的成功。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        found: list[int] = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def _enum(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid:
                found.append(hwnd)
            return True

        user32.EnumWindows(_enum, 0)
        if not found:
            return
        try:
            user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        except Exception:  # noqa: BLE001
            pass

        SW_RESTORE = 9
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_SHOWWINDOW = 0x0040
        flags = SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW

        for _attempt in range(3):
            for hwnd in found:
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
                user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)

                foreground = user32.GetForegroundWindow()
                fg_tid = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
                cur_tid = kernel32.GetCurrentThreadId()
                attached = False
                if fg_tid and fg_tid != cur_tid:
                    attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
                try:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                    user32.SetActiveWindow(hwnd)
                finally:
                    if attached:
                        user32.AttachThreadInput(cur_tid, fg_tid, False)
            if user32.GetForegroundWindow() in found:
                return
            time.sleep(0.5)
    except Exception:  # noqa: BLE001
        pass


def _defocus_window(pid: int) -> None:
    """Push the browser window to the bottom and keep it inactive.

    CDP input does not need foreground focus, so this only stops Edge from
    stealing the mouse/keyboard/focuses of whatever the user is doing.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found: list[int] = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def _enum(hwnd, _lparam):
            wpid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value == pid and user32.IsWindowVisible(hwnd):
                found.append(hwnd)
            return True

        user32.EnumWindows(_enum, 0)

        HWND_BOTTOM = 1
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_NOACTIVATE = 0x0010
        SW_SHOWNOACTIVATE = 4
        for hwnd in found:
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            user32.SetWindowPos(
                hwnd,
                HWND_BOTTOM,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
    except Exception:
        pass


class BotNeedsLogin(RuntimeError):
    pass


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class BrowserSender:
    """Owns one hidden Edge process and types text into the room chat box."""

    def __init__(self, profile_dir: Path | str, log: Optional[Callable[[str], None]] = None):
        self.profile_dir = Path(profile_dir)
        self.log = log or (lambda _msg: None)
        self.room_url: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None
        self.cdp: Optional[bl._Cdp] = None
        self.port: Optional[int] = None
        self.window_id: Optional[int] = None
        self._hidden = False

    # ------------------------------------------------------------------ edge
    def set_room(self, room_url: str) -> None:
        self.room_url = room_url

    @property
    def _port_file(self) -> Path:
        return self.profile_dir.parent / "bot_port.txt"

    def _try_attach_existing(self) -> bool:
        """Attach to a bot Edge that is still running from an earlier run."""
        try:
            port = int(self._port_file.read_text(encoding="utf-8").strip())
        except Exception:
            return False
        if not port:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as resp:
                resp.read()
        except Exception:
            return False
        try:
            self.port = port
            self._attach()
        except Exception as exc:  # noqa: BLE001
            self.log(f"[bot] 复用已有浏览器失败：{exc}")
            self.cdp = None
            return False
        self.log(f"[bot] 复用已在运行的浏览器（端口 {port}）")
        return True

    def _launch(self) -> None:
        edge = bl.find_edge()
        self.port = _free_port()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            edge,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--window-size=1280,860",
            *LAUNCH_FLAGS,
            f"--app={self.room_url}",
        ]
        self.log(f"[bot] 启动浏览器（端口 {self.port}）")
        self.proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.8)
        _focus_window(self.proc.pid)
        deadline = time.time() + 45
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/version", timeout=1
                ) as resp:
                    resp.read()
                try:
                    self._port_file.write_text(str(self.port), encoding="utf-8")
                except Exception:
                    pass
                return
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError("浏览器启动失败")
                time.sleep(0.4)
        raise RuntimeError("浏览器调试端口未就绪")

    def _attach(self) -> None:
        target = bl._wait_for_target(self.port)
        self.cdp = bl._Cdp(target["webSocketDebuggerUrl"])
        self.cdp.call("Runtime.enable", {}, timeout=10)
        self.cdp.call("Page.enable", {}, timeout=10)

    # ------------------------------------------------------------- navigation
    def open(self, url: str, ready_timeout: float = 25.0) -> None:
        """Launch a fresh Edge window on ``url`` and attach to it.

        Unlike :meth:`start` this never re-attaches to an older browser: the
        startup login wants a guaranteed-clean profile.
        """
        self.room_url = url
        self._launch()
        self._attach()
        deadline = time.time() + ready_timeout
        while time.time() < deadline:
            try:
                if self._value("document.readyState", timeout=5) in ("interactive", "complete"):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)
        _focus_window(self.proc.pid) if self.proc is not None else None

    def alive(self) -> bool:
        """Cheap liveness probe: the page still answers CDP evaluations."""
        if self.cdp is None:
            return False
        try:
            return self._value("1+1", timeout=5) == "2"
        except Exception:  # noqa: BLE001
            return False

    QR_STALE_JS = """(() => {
      const t = (document.body && document.body.innerText) || '';
      return /二维码\\s*(已)?\\s*(失效|过期)|点击刷新|刷新二维码/.test(t) ? 1 : 0;
    })()"""

    def qr_stale(self) -> bool:
        """True when Douyin shows the '二维码已失效' state on the login modal."""
        if self.cdp is None:
            return False
        try:
            return self._value(self.QR_STALE_JS, timeout=6) == "1"
        except Exception:  # noqa: BLE001
            return False

    def navigate(self, url: str, wait_editor: float = 0.0) -> bool:
        """Navigate the page; optionally wait for the live chat editor to mount."""
        if self.cdp is None:
            raise BotNeedsLogin("浏览器尚未启动")
        self.cdp.call("Page.navigate", {"url": url}, timeout=12)
        self.room_url = url
        deadline = time.time() + 25
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                if self._value("document.readyState", timeout=5) in ("interactive", "complete"):
                    break
            except Exception:  # noqa: BLE001
                pass
        if wait_editor > 0:
            return self._wait_chat_ready(wait_editor)
        return True

    def account_info(self) -> dict:
        """Nickname / uid of the account logged into this browser."""
        if self.cdp is None:
            return {"name": "", "uid": 0}
        expr = (
            "(async () => { try {"
            " const r = await fetch('https://www.douyin.com/passport/account/info/v2/?aid=6383',"
            " {credentials: 'include'});"
            " const j = await r.json(); const d = j.data || {};"
            " return JSON.stringify({name: d.name || '', uid: d.user_id || 0});"
            " } catch (e) { return JSON.stringify({name: '', uid: 0}); } })()"
        )
        try:
            res = self.cdp.call(
                "Runtime.evaluate",
                {"expression": expr, "awaitPromise": True, "returnByValue": True},
                timeout=20,
            )
            return json.loads((res.get("result", {}) or {}).get("value") or "{}")
        except Exception:  # noqa: BLE001
            return {"name": "", "uid": 0}

    def cookie_header(self) -> str:
        """Cookie header for www.douyin.com / live.douyin.com sessions."""
        if self.cdp is None:
            return ""
        try:
            return bl._cookie_header(bl._read_cookies(self.cdp))
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------ login
    def _editor_count(self) -> int:
        """Count only the live chat editor (class contains editor-kit/zone-container)."""
        if self.cdp is None:
            return 0
        expr = """(() => {
          const eds = [...document.querySelectorAll('[contenteditable="true"]')].filter(e => {
            if (e.offsetParent === null) return false;
            const cls = (e.className || '').toString();
            return cls.includes('editor-kit') || cls.includes('zone-container');
          });
          return eds.length;
        })()"""
        res = self.cdp.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True},
            timeout=8,
        )
        value = (res.get("result", {}) or {}).get("value")
        try:
            return int(value or 0)
        except Exception:  # noqa: BLE001
            return 0

    def logged_in(self) -> bool:
        """Chat editor present, or a real passport identity (search box does not count)."""
        if self.cdp is None:
            return False
        try:
            if self._editor_count() > 0:
                return True
        except Exception:  # noqa: BLE001
            pass
        expr = (
            "(async () => { try {"
            " const t = document.body ? (document.body.innerText || '') : '';"
            " if (t.includes('需先登录')) return JSON.stringify({name: '', uid: 0, need: 1});"
            " const r = await fetch('https://www.douyin.com/passport/account/info/v2/?aid=6383', {credentials: 'include'});"
            " const j = await r.json(); const d = j.data || {};"
            " return JSON.stringify({name: d.name || '', uid: d.user_id || 0, code: d.error_code || 0});"
            " } catch (e) { return JSON.stringify({name: '', uid: 0, code: -1}); } })()"
        )
        try:
            res = self.cdp.call(
                "Runtime.evaluate",
                {"expression": expr, "awaitPromise": True, "returnByValue": True},
                timeout=20,
            )
        except Exception:  # noqa: BLE001
            return False
        raw = (res.get("result", {}) or {}).get("value") or "{}"
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            return False
        return bool(data.get("name")) and int(data.get("uid") or 0) > 0

    LOGIN_JS = """(() => {
      const t = document.body ? (document.body.innerText || '') : '';
      if (t.includes('扫码登录') || t.includes('验证码登录')) return 'already';
      const nodes = [...document.querySelectorAll('button, div, span, a')].filter(n => n.offsetParent !== null);
      const cands = nodes.filter(n => (n.innerText || '').trim() === '登录' && n.getBoundingClientRect().width > 20);
      // 优先页面右上角那个（right/top 最大），避免点到卡片里同名的“登录”文字。
      cands.sort((a, b) => {
        const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
        return (rb.right - ra.right) || (ra.top - rb.top);
      });
      const hit = cands[0];
      if (!hit) return 'notfound';
      const r = hit.getBoundingClientRect();
      return JSON.stringify({x: r.left + r.width / 2, y: r.top + r.height / 2,
                             tag: hit.tagName, cls: (hit.className || '').toString().slice(0, 40)});
    })()"""

    MODAL_MARK_JS = """(() => {
      const t = document.body ? (document.body.innerText || '') : '';
      if (t.includes('扫码登录') || t.includes('验证码登录')) return '1';
      for (const im of document.querySelectorAll('img')) {
        const s = im.src || '';
        const r = im.getBoundingClientRect();
        if (s.startsWith('data:image') && r.width >= 120 && r.height >= 120) return '1';
      }
      return '0';
    })()"""

    def _open_login_modal(self) -> str:
        """Point the real mouse at the top-right 登录 button (JS .click often no-ops)."""
        if self.cdp is None:
            return "nocdp"
        try:
            if self._value("document.readyState") != "complete":
                return "notready"
        except Exception:  # noqa: BLE001
            return "error"
        try:
            raw = self._value(self.LOGIN_JS)
        except Exception:  # noqa: BLE001
            return "error"
        if raw in ("already", "notfound"):
            return raw
        try:
            info = json.loads(raw)
            x, y = float(info["x"]), float(info["y"])
        except Exception:  # noqa: BLE001
            return "error"
        try:
            for kind, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
                self.cdp.call(
                    "Input.dispatchMouseEvent",
                    {
                        "type": kind,
                        "x": x,
                        "y": y,
                        "button": "left",
                        "buttons": buttons,
                        "clickCount": 1,
                    },
                    timeout=8,
                )
            # 抖音的登录浮层是异步挂载的，实测点击后要 3–6 秒才出现；
            # 慢的时候更久，等够 10 秒再补一次 DOM click，避免过早重点把浮层关掉。
            deadline = time.time() + 10.0
            while time.time() < deadline:
                time.sleep(0.5)
                if self._value(self.MODAL_MARK_JS) == "1":
                    return "clicked"
            # 兜底：直接对同一个节点调用 DOM click()。
            self._value(
                """(() => {
                  const nodes = [...document.querySelectorAll('button, div, span, a')].filter(n => n.offsetParent !== null);
                  const cands = nodes.filter(n => (n.innerText || '').trim() === '登录' && n.getBoundingClientRect().width > 20);
                  cands.sort((a, b) => b.getBoundingClientRect().right - a.getBoundingClientRect().right);
                  if (cands[0]) cands[0].click();
                  return 'ok';
                })()"""
            )
            time.sleep(1.0)
            return "clicked" if self._value(self.MODAL_MARK_JS) == "1" else "noop"
        except Exception:  # noqa: BLE001
            return "error"

    def _window_id(self) -> int | None:
        if self.cdp is None:
            return None
        try:
            res = self.cdp.call("Browser.getWindowForTarget", {}, timeout=8)
            return int((res.get("windowId") or 0)) or None
        except Exception:  # noqa: BLE001
            return None

    def hide_window(self) -> bool:
        window_id = self._window_id()
        if not window_id or self.cdp is None:
            return False
        try:
            self.cdp.call(
                "Browser.setWindowBounds",
                {
                    "windowId": window_id,
                    "bounds": {
                        "left": OFFSCREEN_X,
                        "top": OFFSCREEN_Y,
                        "width": 1280,
                        "height": 860,
                        "windowState": "normal",
                    },
                },
                timeout=10,
            )
            self._hidden = True
            self.log("[bot] 浏览器窗口已移到屏幕外")
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(f"[bot] 隐藏窗口失败：{exc}")
            return False

    def show_window(self) -> bool:
        window_id = self._window_id()
        if not window_id or self.cdp is None:
            return False
        try:
            self.cdp.call(
                "Browser.setWindowBounds",
                {
                    "windowId": window_id,
                    "bounds": {
                        "left": 120,
                        "top": 80,
                        "width": 1280,
                        "height": 860,
                        "windowState": "normal",
                    },
                },
                timeout=10,
            )
            self._hidden = False
            if self.proc is not None:
                _focus_window(self.proc.pid)
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(f"[bot] 显示窗口失败：{exc}")
            return False

    def _wait_chat_ready(self, timeout: float = 25.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self._editor_count() > 0:
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        return False

    def start(self, wait_login: float = 240.0, on_need_login: Optional[Callable[[], None]] = None) -> bool:
        if self.cdp is not None:
            return True
        if not self.room_url:
            raise RuntimeError("未设置直播间地址")
        if self.cdp is None and not self._try_attach_existing():
            self._launch()
            self._attach()

        deadline = time.time() + wait_login
        notified = False
        last_try = 0.0
        if self.proc is not None:
            _focus_window(self.proc.pid)
        while time.time() < deadline:
            if self.logged_in():
                break
            if not notified and on_need_login is not None:
                on_need_login()
                notified = True
            if time.time() - last_try > 3.0:
                last_try = time.time()
                try:
                    shown = self._open_login_modal()
                    if shown == "clicked":
                        self.log("[bot] 已点开登录二维码")
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(1.0)
        else:
            raise BotNeedsLogin("等待扫码登录超时")

        self.log("[bot] 已登录")
        if not self._wait_chat_ready():
            self.show_window()
            raise BotNeedsLogin("页面里没有聊天输入框，可能还没登录")
        self.hide_window()
        if self.proc is not None:
            _defocus_window(self.proc.pid)
        return True

    EDITOR_JS = """(() => {
      const es = Array.from(document.querySelectorAll('[contenteditable="true"]')).filter(e => e.offsetParent !== null);
      return es.length ? es[es.length - 1].innerText : '<none>';
    })()"""

    FOCUS_JS = """(() => {
      const es = Array.from(document.querySelectorAll('[contenteditable="true"]')).filter(e => e.offsetParent !== null);
      if (!es.length) return 'none';
      const ed = es[es.length - 1];
      ed.focus();
      const sel = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(ed);
      range.collapse(false);
      sel.removeAllRanges();
      sel.addRange(range);
      return 'ok';
    })()"""

    def _value(self, expr: str, await_promise: bool = False, timeout: float = 10.0) -> str:
        res = self.cdp.call(
            "Runtime.evaluate",
            {"expression": expr, "awaitPromise": await_promise, "returnByValue": True},
            timeout=timeout,
        )
        value = (res.get("result", {}) or {}).get("value")
        return "" if value is None else str(value)

    def _press_enter(self) -> None:
        for kind in ("keyDown", "keyUp"):
            self.cdp.call(
                "Input.dispatchKeyEvent",
                {
                    "type": kind,
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                    "text": "\r" if kind == "keyDown" else "",
                },
                timeout=10,
            )

    def _collect(self, timeout: float) -> list[dict]:
        """Read pending CDP events (used to catch the chat request/response)."""
        events: list[dict] = []
        end = time.time() + timeout
        try:
            while time.time() < end:
                self.cdp.ws.settimeout(max(0.15, end - time.time()))
                try:
                    raw = self.cdp.ws.recv()
                except Exception:
                    break
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if data.get("method"):
                    events.append(data)
        finally:
            try:
                self.cdp.ws.settimeout(3)
            except Exception:
                pass
        return events

    BOX_JS = """
    (() => {
      const el = document.querySelector('[contenteditable="true"]');
      if (!el) return '';
      const r = el.getBoundingClientRect();
      return JSON.stringify({x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height});
    })()
    """

    def _click_input(self) -> None:
        """Click into the editor like a person would, instead of focusing it via JS."""
        try:
            raw = self._value(self.BOX_JS)
            box = json.loads(raw) if raw else None
        except Exception:
            box = None
        if not box:
            return
        x = box["x"] + box["w"] * random.uniform(-0.28, 0.28)
        y = box["y"] + box["h"] * random.uniform(-0.18, 0.18)
        try:
            self.cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"}, timeout=6)
            time.sleep(random.uniform(0.04, 0.12))
            self.cdp.call(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
                timeout=6,
            )
            time.sleep(random.uniform(0.03, 0.09))
            self.cdp.call(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
                timeout=6,
            )
        except Exception:
            pass

    def _type_text(self, text: str) -> None:
        """Real key events typed at a human-ish cadence.

        execCommand/Input.insertText only touch the DOM, so Douyin's editor never
        treats the text as typed and Enter submits nothing. Per-character key events
        are what the page listens to.
        """
        pause_every = random.randint(6, 11)
        for i, ch in enumerate(text):
            self.cdp.call(
                "Input.dispatchKeyEvent",
                {"type": "keyDown", "text": ch, "unmodifiedText": ch, "key": ch},
                timeout=6,
            )
            self.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch}, timeout=6)

            delay = random.uniform(0.045, 0.135)
            if ch in "，。！？、：；,…":
                delay += random.uniform(0.08, 0.22)
            if i and i % pause_every == 0:
                delay += random.uniform(0.15, 0.5)
            time.sleep(delay)

    def _chat_response(self, events: list[dict]) -> dict | None:
        for ev in events:
            if ev.get("method") != "Network.responseReceived":
                continue
            params = ev.get("params") or {}
            url = ((params.get("response") or {}).get("url")) or ""
            if "/webcast/room/chat/" not in url:
                continue
            try:
                body = self.cdp.call("Network.getResponseBody", {"requestId": params.get("requestId")}, timeout=6)
            except Exception:
                continue
            try:
                return json.loads(body.get("body") or "")
            except Exception:
                continue
        return None

    def send(self, text: str) -> bool:
        if self.cdp is None:
            raise BotNeedsLogin("浏览器尚未启动")

        try:
            self.cdp.call("Network.enable", {}, timeout=8)
        except Exception:
            pass

        for attempt in (1, 2, 3):
            try:
                focus = self._value(self.FOCUS_JS)
            except Exception:
                self.cdp = None
                raise BotNeedsLogin("调试连接已断开")
            if focus != "ok":
                self._wait_chat_ready(timeout=8)
                continue

            self._click_input()
            time.sleep(random.uniform(0.12, 0.35))

            try:
                self._type_text(text)
            except Exception:
                self.cdp = None
                raise BotNeedsLogin("调试连接已断开")
            time.sleep(random.uniform(0.5, 1.4))  # 读一眼再按回车

            editor = self._value(self.EDITOR_JS)
            if text not in editor:
                self.log(f"[bot] 输入未生效（第 {attempt} 次）")
                continue

            self._collect(0.15)  # drop stale frames
            self._press_enter()
            payload = self._chat_response(self._collect(4.0))
            data = (payload or {}).get("data") or {}
            if data.get("msg_id"):
                self.log(f"[bot] 已发送（msg_id {data['msg_id']}）：{text}")
                return True
            self.log(f"[bot] 发送未被服务端确认（第 {attempt} 次）：{text}")
            time.sleep(0.8)

        self.log(f"[bot] 发送失败：{text}")
        return False

    def stop(self, kill: bool = False) -> None:
        try:
            if self.cdp is not None:
                self.cdp.close()
        except Exception:
            pass
        self.cdp = None
        self._hidden = False
        import os as _os

        if not kill and _os.environ.get("DANMAKU_BOT_KILL", "0") != "1":
            self.log("[bot] 浏览器留在后台常驻（下次启动可直接复用登录态）")
            self.proc = None
            return
        try:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=6)
                except Exception:
                    self.proc.kill()
        except Exception:
            pass
        self.proc = None

    @property
    def running(self) -> bool:
        return self.cdp is not None
