#!/usr/bin/env python
# coding: utf-8
"""启动登录 + 发送核验。

每次进程启动都走这三步，而不是等开播后再扫码：

1. 清空本机浏览器 profile（强制重新扫码，登录态不跨进程复用）；
2. 打开 Edge 停在 douyin.com 首页等扫码，扫码成功后把 Cookie 写进 cookie.txt；
3. 随便挑一个正在直播的公共房间，用真实浏览器发一条测试弹幕，
   以 ``/webcast/room/chat/`` 响应里的 ``msg_id`` 为准判断“能不能发”。

第 3 步成功 -> 本次运行启用房管指令机器人；失败 -> 机器人关闭，只跑采集/礼物/看板。
"""

from __future__ import annotations

import json
import random
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import browser_login as bl
from browser_sender import BotNeedsLogin, BrowserSender

LOGIN_HOME = "https://www.douyin.com/"
LIVE_HOME = "https://live.douyin.com/"
ROOM_URL = "https://live.douyin.com/{web_rid}"

FEED_URL = (
    "https://live.douyin.com/webcast/feed/?aid=6383&app_name=douyin_web&live_id=1"
    "&device_platform=web&language=zh-CN&enter_from=link_share&cookie_enabled=true"
    "&screen_width=1280&screen_height=800&browser_language=zh-CN&browser_platform=Win32"
    "&browser_name=Edge&browser_version=131.0.0.0"
)

FEED_JS = """(async () => {
  try {
    const r = await fetch(%s, {credentials: 'include'});
    const j = await r.json();
    const rooms = (j.data || []).map(x => {
      const d = x.data || {};
      const o = d.owner || {};
      return {
        web_rid: String(o.web_rid || ''),
        room_id: String(d.id_str || ''),
        share_url: String(d.share_url || ''),
        title: String(d.title || ''),
        status: d.status,
        users: d.user_count,
      };
    }).filter(x => x.share_url && x.status !== 4);
    return JSON.stringify(rooms);
  } catch (e) {
    return JSON.stringify({error: String(e)});
  }
})()""" % json.dumps(FEED_URL)


class StartupError(RuntimeError):
    """启动流程失败（扫码超时、找不到测试房间、浏览器起不来等）。"""


def default_test_text() -> str:
    return "弹幕助手已就绪 " + datetime.now().strftime("%H:%M:%S")


class StartupSession:
    """One browser session shared by login verification, collection and the bot."""

    def __init__(
        self,
        app_dir: Path | str,
        log: Optional[Callable[[str], None]] = None,
        cancel_event=None,
    ):
        self.app_dir = Path(app_dir)
        self.log = log or (lambda _msg: None)
        self.cancel_event = cancel_event
        self.browser = BrowserSender(self.app_dir / "login_profile", log=self.log)
        self.cookie = ""
        self.account: dict = {"name": "", "uid": 0}
        self.verified = False
        self.test_room = ""
        self.test_text = ""
        self.tried_rooms = 0
        self._closed = False

    # ------------------------------------------------------------------ utils
    def _cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _status(self, text: str) -> None:
        self.log(text)

    @staticmethod
    def _read_port(profile_dir: Path) -> int:
        try:
            return int((profile_dir.parent / "bot_port.txt").read_text(encoding="utf-8").strip())
        except Exception:  # noqa: BLE001
            return 0

    def _close_leftover_browser(self) -> None:
        """Close an Edge left behind by an earlier run, so the profile can be wiped."""
        port = self._read_port(self.browser.profile_dir)
        if not port:
            return
        cdp = None
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as resp:
                info = json.loads(resp.read().decode("utf-8", "ignore"))
            ws = info.get("webSocketDebuggerUrl") or ""
            if not ws:
                raise RuntimeError("no ws url")
            cdp = bl._Cdp(ws)
            cdp.call("Browser.close", timeout=2)
            self.log("[startup] 已关闭上次遗留的浏览器")
        except Exception:  # noqa: BLE001
            pass
        finally:
            if cdp is not None:
                cdp.close()
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
            except Exception:  # noqa: BLE001
                return
            time.sleep(0.3)

    def _wipe_profile(self) -> None:
        profile = self.browser.profile_dir
        for attempt in range(12):
            if self._cancelled():
                raise StartupError("已取消")
            try:
                bl.clear_login_profile(profile)
                if not profile.exists():
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        if profile.exists():
            raise StartupError("清理登录 profile 失败：文件仍被占用，请先关闭扫码窗口后重试")

    # ------------------------------------------------------------------ login
    QR_JS = """(() => {
      for (const im of document.querySelectorAll('img')) {
        const s = im.src || '';
        const r = im.getBoundingClientRect();
        if (s.startsWith('data:image') && r.width >= 120 && r.height >= 120) return '1';
      }
      for (const c of document.querySelectorAll('canvas')) {
        const r = c.getBoundingClientRect();
        if (r.width >= 120 && r.height >= 120) return '1';
      }
      return '0';
    })()"""

    MODAL_JS = """(() => {
      const t = (document.body && document.body.innerText) || '';
      if (t.includes('扫码登录') || t.includes('验证码登录')) return '1';
      for (const im of document.querySelectorAll('img')) {
        const s = im.src || '';
        const r = im.getBoundingClientRect();
        if (s.startsWith('data:image') && r.width >= 120 && r.height >= 120) return '1';
      }
      for (const c of document.querySelectorAll('canvas')) {
        const r = c.getBoundingClientRect();
        if (r.width >= 120 && r.height >= 120) return '1';
      }
      return '0';
    })()"""

    def _qr_ready(self) -> bool:
        try:
            return self.browser._value(self.QR_JS) == "1"
        except Exception:  # noqa: BLE001
            return False

    def _modal_open(self) -> bool:
        """登录浮层是否已经露出来（文案或二维码任一见效）。"""
        try:
            return self.browser._value(self.MODAL_JS) == "1"
        except Exception:  # noqa: BLE001
            return False

    def login(
        self,
        wait: float = 300.0,
        status_cb: Optional[Callable[[str], None]] = None,
        poll: float = 1.0,
    ) -> str:
        """Force a fresh QR scan and return the douyin.com cookie header."""
        status = status_cb or (lambda _t: None)

        status("正在清理上次的登录状态…")
        self._close_leftover_browser()
        self._wipe_profile()

        status("正在打开扫码窗口…")
        self.browser.open(LOGIN_HOME)
        self.browser.show_window()
        try:
            self.browser._open_login_modal()
        except Exception:  # noqa: BLE001
            pass

        deadline = time.time() + wait
        last_report = 0.0
        last_reload = time.time()
        last_click = 0.0
        last_stale_reload = 0.0
        clicks_since_reload = 0
        modal_since = 0.0
        modal_logged = False
        while time.time() < deadline:
            if self._cancelled():
                raise StartupError("已取消扫码")
            try:
                if self.browser.logged_in():
                    break
                if not self.browser.alive():
                    raise StartupError("扫码窗口已关闭，本次不启用机器人")
                now = time.time()
                modal = self._modal_open()
                if modal:
                    if not modal_since:
                        modal_since = now
                    if not modal_logged:
                        modal_logged = True
                        self.log("[startup] 登录浮层已打开，等待二维码…")
                elif now - last_click >= 6:
                    # 连续点击会把刚打开的浮层又关掉（遮罩层点击即关闭），
                    # 所以只在浮层确实不在时点、且留足 6 秒冷却。
                    state = self.browser._open_login_modal()
                    last_click = time.time()
                    clicks_since_reload += 1
                    self.log(f"[startup] 点击登录：{state}")

                qr = self._qr_ready()
                if qr:
                    modal_since = 0.0
                # 抖音二维码 5 分钟内没扫会变成「已失效」；此时重载登录页换一张新码，
                # 用户不用关窗口重开。45 秒冷却避免页面还没渲染完就反复刷。
                if qr and self.browser.qr_stale() and now - last_stale_reload > 45:
                    if self._cancelled():
                        raise StartupError("已取消扫码")
                    last_stale_reload = time.time()
                    modal_since = 0.0
                    modal_logged = False
                    last_click = 0.0
                    clicks_since_reload = 0
                    self.log("[startup] 二维码已失效，正在刷新登录页")
                    status("二维码已失效，正在换一张新码…")
                    try:
                        self.browser.navigate(LOGIN_HOME)
                    except Exception as exc:  # noqa: BLE001
                        if self._cancelled() or not self.browser.running:
                            raise StartupError("已取消扫码")
                        self.log(f"[startup] 刷新登录页失败：{exc}")
                # 只处理「点了登录但浮层一直不出来」；浮层已经打开就绝不重载，
                # 否则会把用户正在扫的二维码刷掉（二维码本身可能几十秒后才渲染）。
                stuck = (
                    not modal
                    and not qr
                    and clicks_since_reload >= 3
                    and now - last_reload > 45
                )
                if stuck and now - last_reload > 45:
                    if self._cancelled():
                        raise StartupError("已取消扫码")
                    last_reload = time.time()
                    clicks_since_reload = 0
                    modal_since = 0.0
                    modal_logged = False
                    last_click = last_reload
                    self.log("[startup] 二维码没有出现，重新加载登录页")
                    try:
                        self.browser.navigate(LOGIN_HOME)
                    except Exception as exc:  # noqa: BLE001
                        if self._cancelled() or not self.browser.running:
                            raise StartupError("已取消扫码")
                        self.log(f"[startup] 重新加载失败：{exc}")
            except BotNeedsLogin:
                raise
            except StartupError:
                raise
            except Exception:  # noqa: BLE001
                pass
            now = time.time()
            if now - last_report > 10:
                last_report = now
                if self._qr_ready():
                    status("二维码已显示，请用抖音 App 扫码登录…")
                elif self._modal_open():
                    status("二维码还在加载，请稍候…")
                else:
                    status("扫码窗口已就绪，请用抖音 App 扫码登录…")
            time.sleep(max(0.4, poll))
        else:
            self.log(f"[startup] 扫码等待超时（{int(wait)} 秒），关闭扫码窗口")
            try:
                self.browser.stop(kill=True)
            except Exception:  # noqa: BLE001
                pass
            raise StartupError(f"扫码等待超时（{int(wait)} 秒），本次不启用机器人")

        status("已检测到登录，正在读取账号信息…")
        self.account = self.browser.account_info()
        self.cookie = self.browser.cookie_header()
        if not self.cookie:
            raise StartupError("读取登录 Cookie 失败，请重新扫码")
        try:
            (self.app_dir / "cookie.txt").write_text(self.cookie, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            self.log(f"[startup] 写入 cookie.txt 失败：{exc}")

        name = (self.account or {}).get("name") or "未知账号"
        status(f"已登录：{name}")
        # 登录完成就不再需要人看这个窗口了：发送核验会自己挑房间、发测试弹幕，
        # 全程在屏幕外做，避免用户看到一个自动跳来跳去的浏览器。
        try:
            self.browser.hide_window()
            self.log("[startup] 登录完成，浏览器窗口已移到屏幕外")
        except Exception as exc:  # noqa: BLE001
            self.log(f"[startup] 移出屏幕失败：{exc}")
        return self.cookie

    # --------------------------------------------------------------- verify
    def _fetch_rooms(self) -> list[dict]:
        raw = self.browser._value(FEED_JS, await_promise=True, timeout=25)
        try:
            data = json.loads(raw or "[]")
        except Exception:  # noqa: BLE001
            raise StartupError("解析直播间列表失败")
        if isinstance(data, dict) and data.get("error"):
            raise StartupError("获取直播间列表失败：" + str(data["error"]))
        return [
            dict(item)
            for item in data
            if isinstance(item, dict) and item.get("share_url")
        ]

    def verify(
        self,
        text: Optional[str] = None,
        max_rooms: int = 4,
        status_cb: Optional[Callable[[str], None]] = None,
    ) -> dict:
        """Send a test comment into random live rooms; success -> bot may start."""
        status = status_cb or (lambda _t: None)
        if self.browser.cdp is None:
            raise StartupError("浏览器尚未启动，无法核验发送")
        self.test_text = text or default_test_text()

        status("正在找一个正在直播的房间做发送测试…")
        if not self.browser.navigate(LIVE_HOME):
            raise StartupError("打不开抖音直播首页")
        rooms = self._fetch_rooms()
        if not rooms:
            raise StartupError("直播间列表里没有正在直播的房间")
        random.shuffle(rooms)

        reason = ""
        for index, room in enumerate(rooms[:max_rooms], start=1):
            if self._cancelled():
                raise StartupError("已取消核验")
            url = str(room.get("share_url") or "")
            self.tried_rooms = index
            title = (room.get("title") or "").strip()[:24]
            status(f"正在测试第 {index} 个直播间（{title or '公共直播间'}）…")
            try:
                if not self.browser.navigate(url, wait_editor=18):
                    reason = "直播间里没有聊天输入框"
                    self.log(f"[startup] {url[:80]} 没有聊天框，换下一个")
                    continue
                room_url = str(self.browser._value("location.href") or url).split("?")[0]
                if self.browser.send(self.test_text):
                    self.verified = True
                    self.test_room = room_url
                    status("发送测试通过，房管机器人已启用")
                    self._park_window()
                    return {
                        "ok": True,
                        "room": room_url,
                        "text": self.test_text,
                        "tried": index,
                        "reason": "",
                    }
                reason = "服务端没有确认这条弹幕"
                self.log(f"[startup] {url[:80]} 发送未被确认，换下一个")
            except BotNeedsLogin as exc:
                reason = str(exc)
                self.log(f"[startup] {url[:80]} 调试连接断开：{exc}")
                break
            except Exception as exc:  # noqa: BLE001
                reason = str(exc)
                self.log(f"[startup] {url[:80]} 测试出错：{exc}")

        self._park_window()
        return {
            "ok": False,
            "room": self.test_room,
            "text": self.test_text,
            "tried": self.tried_rooms,
            "reason": reason or "没有可用的测试房间",
        }

    def _park_window(self) -> None:
        """Leave the browser running but out of the user's way."""
        try:
            if not self.browser.running:
                return
            self.browser.hide_window()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ close
    def close(self, kill: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.browser.stop(kill=kill)
        except Exception as exc:  # noqa: BLE001
            self.log(f"[startup] 关闭浏览器失败：{exc}")

    @property
    def running(self) -> bool:
        return self.browser.running
