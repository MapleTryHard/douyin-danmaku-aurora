"""Tray robot for Douyin live rooms: fill room + host name, scan once, stays in tray.

Reuses the battle-tested pieces from the danmaku helper:
  * ``danmaku_gui.DanmakuClient`` for the websocket/pb parsing (logging disabled)
  * ``bot_engine.BotEngine`` for /new, /update, /查询
  * ``bot_service.BotService`` for queue, pacing, 3x2s verification, 15s retry
  * ``browser_sender.BrowserSender`` for the muted, off-screen Edge that types
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import messagebox

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot_engine  # noqa: E402
import bot_service  # noqa: E402
import liveMan  # noqa: E402

from robot_app.quiet_client import QuietClient  # noqa: E402

BG = "#0b0e15"
CARD = "#121722"
FIELD = "#0a0d14"
BORDER = "#232a3a"
FG = "#e9eef7"
MUTED = "#8b96a8"
ACCENT = "#7c5cff"
GOLD = "#f5c451"
GREEN = "#2dd4a7"
RED = "#ff5d73"
FONT = "Microsoft YaHei UI"

APP_TITLE = "弹幕机器人"
DEFAULT_HOST = "主播"
SETTINGS_FILE = "bot_settings.json"


def parse_live_id(value: str) -> str:
    """Accept a live.douyin.com link or a bare room id."""
    value = (value or "").strip()
    match = re.search(r"live\.douyin\.com/(\d+)", value)
    if match:
        return match.group(1)
    if value.isdigit():
        return value
    raise SystemExit("请填 https://live.douyin.com/<房间号> 或直接填房间号")


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return ROOT


def read_cookie(app: Path) -> str:
    path = app / "cookie.txt"
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except Exception:  # noqa: BLE001
        return ""


def load_settings(app: Path) -> dict:
    path = app / SETTINGS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_settings(app: Path, data: dict) -> None:
    try:
        (app / SETTINGS_FILE).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001
        pass


def ensure_profile(app: Path) -> Path:
    """Reuse an existing browser profile when possible so no second scan is needed."""
    target = app / "login_profile"
    if target.exists():
        return target
    candidates = [
        app.parent / "DouyinDanmaku-bot-test" / "login_profile",
        ROOT / "release" / "DouyinDanmaku-bot-test" / "login_profile",
    ]
    for src in candidates:
        if not src.exists():
            continue
        try:
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(target), str(src)],
                capture_output=True,
                check=True,
            )
            return target
        except Exception:  # noqa: BLE001
            continue
    return target


def write_bot_config(app: Path, host: str) -> Path:
    """Same command set as the helper, but with the host name filled in."""
    cfg = json.loads(json.dumps(bot_engine.DEFAULT_CONFIG))
    host = host.strip() or DEFAULT_HOST
    for cmd in cfg.get("commands", []):
        for key in ("reply", "empty_reply"):
            if isinstance(cmd.get(key), str):
                cmd[key] = cmd[key].replace("兰兰", host)
    cfg["ignore_self_prefixes"] = [
        p.replace("兰兰", host) for p in cfg.get("ignore_self_prefixes", [])
    ]
    path = app / "bot_config.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def badge_identity(label: str, url: str = "", uri: str = "") -> str | None:
    """Mirror of aurora_gui._badge_identity: 房管 / 星守护 / 会员, else the label."""
    label = str(label or "").strip()
    blob = f"{label} {url or ''} {uri or ''}".lower()
    if "webcast_admin_badge" in blob:
        return "房管"
    if "star_guard" in blob:
        return "星守护"
    if "member" in blob or "vip" in blob or "会员" in blob:
        return "会员"
    if any(x in blob for x in ("fansclub", "粉丝团", "new_user_grade", "honor", "荣誉等级")):
        return None
    if not label or "http" in label.lower() or "webcast/" in label or label.lower().endswith(
        (".png", ".webp", ".gif", ".jpg", ".jpeg")
    ):
        return None
    return label[:6]


def is_admin_event(event: dict) -> bool:
    """True when the chatter carries the room-admin badge."""
    for item in event.get("badge_items") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "")
        if "房管" in label or "管理员" in label:
            return True
        who = badge_identity(label, str(item.get("url") or ""), str(item.get("uri") or ""))
        if who == "房管":
            return True
    return False


class RobotApp:
    def __init__(self) -> None:
        self.app = app_dir()
        self.settings = load_settings(self.app)
        self.log_path = self.app / "logs" / "robot.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        self.root.configure(bg=BG)
        self.root.geometry("480x448")
        self.root.resizable(False, False)
        self._set_window_icon()

        self.client: QuietClient | None = None
        self.client_thread: threading.Thread | None = None
        self.events: "queue.Queue[dict]" = queue.Queue()
        self.pump_thread: threading.Thread | None = None
        self.service: bot_service.BotService | None = None
        self.running = False
        self.paused = False
        self.logged_in = False
        self.recent: deque[str] = deque(maxlen=200)
        self.tray = None
        self._closing = False

        self._build_ui()
        self._log_versions()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close_button)
        self.root.bind("<Return>", lambda _e: self.on_start())
        self.root.bind("<F5>", lambda _e: self.on_start())

    # ------------------------------------------------------------------ ui
    def _log_versions(self) -> None:
        try:
            import inspect

            import danmaku_gui
            import liveMan as lm

            self.log(
                "[robot] DanmakuClient%s liveMan%s liveMan_file=%s"
                % (
                    inspect.signature(danmaku_gui.DanmakuClient.__init__),
                    inspect.signature(lm.DouyinLiveWebFetcher.__init__),
                    getattr(lm, "__file__", "?"),
                )
            )
        except BaseException as exc:  # noqa: BLE001
            self.log(f"[robot] 版本信息读取失败：{exc!r}")

    def _set_window_icon(self) -> None:
        ico = Path(__file__).resolve().parent / "robot.ico"
        try:
            if ico.exists():
                self.root.iconbitmap(default=str(ico))
        except Exception:  # noqa: BLE001
            pass

    def _sync_hint(self) -> None:
        host = (self.host_var.get() or "").strip() or DEFAULT_HOST
        self.hint_var.set("播报里会用这个名字，例如「新建成功 {0}正在玩…」".format(host))

    def _build_ui(self) -> None:
        pad = 22
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=pad, pady=(20, 6))
        tk.Label(
            header, text="弹幕机器人", bg=BG, fg=FG, font=(FONT, 20, "bold")
        ).pack(side="left")
        tk.Label(
            header, text="房管指令 · 自动播报", bg=BG, fg=MUTED, font=(FONT, 10)
        ).pack(side="left", padx=(12, 0), pady=(8, 0))

        card = tk.Frame(self.root, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x", padx=pad, pady=(8, 12))
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=18, pady=16)

        tk.Label(inner, text="直播间（链接或房间号）", bg=CARD, fg=MUTED, font=(FONT, 10)).pack(anchor="w")
        self.room_var = tk.StringVar(value=str(self.settings.get("room") or ""))
        tk.Entry(
            inner,
            textvariable=self.room_var,
            bg=FIELD,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            font=(FONT, 12),
            highlightbackground=BORDER,
            highlightthickness=1,
        ).pack(fill="x", ipady=7, pady=(6, 14))

        tk.Label(inner, text="对主播的称呼", bg=CARD, fg=MUTED, font=(FONT, 10)).pack(anchor="w")
        self.host_var = tk.StringVar(value=str(self.settings.get("host") or DEFAULT_HOST))
        tk.Entry(
            inner,
            textvariable=self.host_var,
            bg=FIELD,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            font=(FONT, 12),
            highlightbackground=BORDER,
            highlightthickness=1,
        ).pack(fill="x", ipady=7, pady=(6, 4))
        self.hint_var = tk.StringVar()
        self._sync_hint()
        self.host_var.trace_add("write", lambda *_: self._sync_hint())
        tk.Label(
            inner,
            textvariable=self.hint_var,
            bg=CARD,
            fg=MUTED,
            font=(FONT, 9),
        ).pack(anchor="w")

        row = tk.Frame(self.root, bg=BG)
        row.pack(fill="x", padx=pad)
        self.start_btn = tk.Button(
            row,
            text="开始",
            command=self.on_start,
            bg=ACCENT,
            fg="white",
            activebackground="#6a4df0",
            activeforeground="white",
            relief="flat",
            font=(FONT, 12, "bold"),
            cursor="hand2",
        )
        self.start_btn.pack(side="left", ipadx=26, ipady=8)
        self.stop_btn = tk.Button(
            row,
            text="停止",
            command=self.on_stop,
            bg="#1a2130",
            fg=FG,
            activebackground="#232c3e",
            activeforeground=FG,
            relief="flat",
            font=(FONT, 11),
            state="disabled",
            cursor="hand2",
        )
        self.stop_btn.pack(side="left", padx=(10, 0), ipadx=20, ipady=8)
        tk.Button(
            row,
            text="收进托盘",
            command=self.hide_to_tray,
            bg="#1a2130",
            fg=MUTED,
            activebackground="#232c3e",
            activeforeground=FG,
            relief="flat",
            font=(FONT, 11),
            cursor="hand2",
        ).pack(side="right", ipadx=14, ipady=8)

        self.status_var = tk.StringVar(value="未开始")
        tk.Label(
            self.root,
            textvariable=self.status_var,
            bg=BG,
            fg=GOLD,
            font=(FONT, 10),
            anchor="w",
            justify="left",
            wraplength=430,
        ).pack(fill="x", padx=pad, pady=(14, 0))

        tk.Label(
            self.root,
            text="首次使用需要扫码登录抖音；扫码成功后窗口会自动收进托盘，浏览器静音并在屏幕外工作。",
            bg=BG,
            fg=MUTED,
            font=(FONT, 9),
            anchor="w",
            justify="left",
            wraplength=430,
        ).pack(fill="x", padx=pad, pady=(6, 0))

        if not (self.app / "cookie.txt").exists():
            self.status_var.set("提示：目录里没有 cookie.txt，可能收不到弹幕（扫码登录只解决发送）")

    # ------------------------------------------------------------------ log
    def log(self, message: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {message}"
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass

    def status(self, message: str) -> None:
        self.log(message)
        self.root.after(0, lambda: self.status_var.set(message))

    # ------------------------------------------------------------- start/stop
    def on_start(self) -> None:
        try:
            self._start_impl()
        except BaseException as exc:  # noqa: BLE001
            self.log(f"[robot] 启动失败：{exc!r}")
            self.status(f"启动失败：{exc}")
            self.start_btn.configure(state="normal", text="开始")
            messagebox.showerror("启动失败", f"{exc}", parent=self.root)

    def _start_impl(self) -> None:
        room = self.room_var.get().strip()
        self.log(f"[robot] 收到开始：room={room!r} host={self.host_var.get()!r}")
        if not room:
            messagebox.showwarning("直播间", "请先填直播间链接或房间号。", parent=self.root)
            return
        host = self.host_var.get().strip() or DEFAULT_HOST
        try:
            live_id = parse_live_id(room)
        except SystemExit as exc:
            messagebox.showerror("直播间", str(exc), parent=self.root)
            return
        self.settings.update({"room": room, "host": host})
        save_settings(self.app, self.settings)
        self.log("[robot] 设置已保存")
        write_bot_config(self.app, host)
        self.log("[robot] bot_config.json 已写入")
        profile = ensure_profile(self.app)
        self.log(f"[robot] profile={profile} exists={profile.exists()}")

        self.start_btn.configure(state="disabled", text="启动中…")
        self.status("正在连接直播间…")
        self.running = True
        self.events = queue.Queue()

        cookie = read_cookie(self.app)
        self.log(f"[robot] cookie={'有' if cookie else '无'} live_id={live_id}")
        try:
            self.client = QuietClient(live_id, self.events, cookie=cookie)
        except TypeError:
            self.log("[robot] cookie 参数不被支持，退回无 cookie 构造并注入")
            self.client = QuietClient(live_id, self.events)
            try:
                self.client.cookie = cookie
            except BaseException:  # noqa: BLE001
                pass
        self.log("[robot] 采集器已创建")
        self.client_thread = threading.Thread(
            target=self.client.run, name="quiet-client", daemon=True
        )
        self.client_thread.start()

        self.service = bot_service.BotService(
            self.app,
            log=self.log,
            status=self.status,
            seen=self.seen_in_feed,
            notify=self.notify,
        )
        room_url = room if room.startswith("http") else f"https://live.douyin.com/{live_id}"
        self.service.set_room(room_url)
        self.log("[robot] 机器人服务已就绪")

        self.pump_thread = threading.Thread(target=self._pump, name="event-pump", daemon=True)
        self.pump_thread.start()

        threading.Thread(target=self._login_and_settle, name="login", daemon=True).start()
        self.stop_btn.configure(state="normal")

    def _login_and_settle(self) -> None:
        assert self.service is not None
        try:
            self.status("正在启动浏览器，请扫码登录抖音…")
            self.service.sender.start(
                wait_login=900.0,
                on_need_login=lambda: self.status("请在弹出的浏览器窗口里扫码登录抖音"),
            )
        except BaseException as exc:  # noqa: BLE001
            self.log(f"[robot] 登录失败：{exc!r}")
            self.root.after(0, lambda: self._login_failed(str(exc)))
            return
        self.logged_in = True
        self.status("已登录 · 机器人已就绪（窗口将收进托盘）")
        self.root.after(1200, self.hide_to_tray)

    def _login_failed(self, reason: str) -> None:
        self.status(f"登录失败：{reason}")
        self.start_btn.configure(state="normal", text="开始")
        self.stop_btn.configure(state="disabled")
        self.running = False
        try:
            self.show_window()
        except Exception:  # noqa: BLE001
            pass
        messagebox.showwarning(
            "需要登录",
            f"机器人需要先扫码登录抖音：\n{reason}\n\n扫码完成后再点一次「开始」。",
            parent=self.root,
        )

    def on_stop(self) -> None:
        self._teardown("已停止")
        self.start_btn.configure(state="normal", text="开始")
        self.stop_btn.configure(state="disabled")

    def _teardown(self, message: str) -> None:
        self.running = False
        try:
            if self.client is not None:
                self.client.stop()
        except Exception:  # noqa: BLE001
            pass
        self.client = None
        try:
            if self.service is not None:
                self.service.stop()
                self.service.sender.stop(kill=True)
        except Exception:  # noqa: BLE001
            pass
        self.service = None
        self.logged_in = False
        self.status(message)

    # ------------------------------------------------------------------ pump
    def _pump(self) -> None:
        while self.running:
            try:
                event = self.events.get(timeout=0.5)
            except queue.Empty:
                continue
            except BaseException:  # noqa: BLE001
                break
            try:
                kind = event.get("kind")
                if kind == "chat":
                    content = str(event.get("content") or "")
                    nickname = str(event.get("nickname") or "")
                    if content:
                        self.recent.append(content)
                    if not self.paused and self.service is not None:
                        self.service.feed(
                            nickname,
                            content,
                            is_admin_event(event),
                            str(event.get("msg_id") or ""),
                        )
                elif kind == "status" and event.get("state") == "connected":
                    self.status("已连接直播间 · 正在等指令")
            except BaseException as exc:  # noqa: BLE001
                self.log(f"[robot] 事件处理异常：{exc!r}")

    def seen_in_feed(self, text: str) -> bool:
        needle = text.strip()
        if not needle:
            return True
        return any(needle in row for row in list(self.recent))

    def notify(self, message: str) -> None:
        self.log(f"[robot] 提示：{message}")
        try:
            if self.tray is not None:
                self.tray.notify(message, APP_TITLE)
        except Exception:  # noqa: BLE001
            pass
        self.root.after(
            0,
            lambda: messagebox.showwarning("机器人提示", message, parent=self.root),
        )

    # ------------------------------------------------------------- tray glue
    def build_tray(self):
        if self.tray is not None:
            return self.tray
        try:
            import pystray
        except Exception as exc:  # noqa: BLE001
            self.log(f"[robot] 托盘不可用：{exc!r}")
            return None
        icon_path = Path(__file__).resolve().parent / "tray.png"
        try:
            image = Image.open(icon_path)
        except Exception:  # noqa: BLE001
            image = Image.new("RGBA", (64, 64), (124, 92, 255, 255))

        def _show(_icon, _item):
            self.root.after(0, self.show_window)

        def _toggle(_icon, _item):
            self.root.after(0, self.toggle_pause)

        def _quit(_icon, _item):
            self.root.after(0, self.quit_app)

        menu = pystray.Menu(
            pystray.MenuItem("打开设置", _show, default=True),
            pystray.MenuItem("暂停发送", _toggle),
            pystray.MenuItem("退出", _quit),
        )
        self.tray = pystray.Icon("douyin-robot", image, APP_TITLE, menu)
        try:
            self.tray.run_detached()
        except Exception as exc:  # noqa: BLE001
            self.log(f"[robot] 托盘启动失败：{exc!r}")
            self.tray = None
        return self.tray

    def toggle_pause(self) -> None:
        self.paused = not self.paused
        self.status("已暂停发送（仍在收弹幕）" if self.paused else "已恢复发送")
        try:
            if self.tray is not None:
                self.tray.update_menu()
        except Exception:  # noqa: BLE001
            pass

    def hide_to_tray(self) -> None:
        if self.build_tray() is None:
            self.status("托盘不可用，窗口保留在任务栏")
            return
        self.root.withdraw()

    def show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def on_close_button(self) -> None:
        if self.running:
            self.hide_to_tray()
        else:
            self.quit_app()

    def quit_app(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._teardown("已退出")
        try:
            if self.tray is not None:
                self.tray.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> None:
        self.log("启动")
        self.root.mainloop()


def main() -> None:
    if os.name != "nt":
        raise SystemExit("仅支持 Windows")
    RobotApp().run()


if __name__ == "__main__":
    main()
