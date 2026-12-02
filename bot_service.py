"""Glue between chat events, the command engine and the hidden browser sender."""

from __future__ import annotations

import json
import queue
import random
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from bot_engine import BotEngine
from browser_sender import BotNeedsLogin, BrowserSender


class BotService:
    def __init__(
        self,
        app_dir: Path | str,
        log: Optional[Callable[[str], None]] = None,
        status: Optional[Callable[[str], None]] = None,
        seen: Optional[Callable[[str], bool]] = None,
        notify: Optional[Callable[[str], None]] = None,
        sender: Optional[BrowserSender] = None,
        self_uid: int = 0,
    ):
        self.app_dir = Path(app_dir)
        self.log = log or (lambda _m: None)
        self.status = status or (lambda _m: None)
        self.seen = seen or (lambda _t: True)
        self.notify = notify or (lambda _m: None)
        self.engine = BotEngine(self.app_dir / "bot_state.json")
        # 机器人登录的这个账号视为房管号：它自己发的 /new、/update 直接放行。
        self.self_uid = int(self_uid or 0)
        # 启动流程核验过的那只浏览器可以直接借给机器人用；没有就自己开一只。
        self._owns_sender = sender is None
        self.sender = sender or BrowserSender(self.app_dir / "login_profile", log=self.log)
        self.queue: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._room = ""
        self._worker: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._min_gap = 2.0
        self._hour_cap = 0  # 0 = 不限制
        self._sent_times: list[float] = []
        self._last_sent = 0.0
        self._last_text = ""
        self._last_text_at = 0.0
        self._counts_path = self.app_dir / "bot_counts.json"
        self._counts: dict[str, int] = self._load_counts()
        self._log_path = self.app_dir / "logs" / "bot_sent.jsonl"
        self._pause_until = 0.0

    # ------------------------------------------------------------------ api
    def set_room(self, room_url: str) -> None:
        if room_url:
            self._room = room_url
            if self._owns_sender:
                # 自己拉起的浏览器：启动地址就是目标房间。
                self.sender.set_room(room_url)

    def feed(
        self,
        nickname: str,
        content: str,
        is_admin: bool,
        msg_id: str = "",
        user_id: int = 0,
    ) -> None:
        # 登录的机器人账号本身就是房管号（不用真房管徽章）。
        if not is_admin and self.self_uid:
            try:
                if int(user_id or 0) == self.self_uid:
                    is_admin = True
            except (TypeError, ValueError):
                pass
        reply = self.engine.handle(nickname, content, is_admin, msg_id)
        if not reply:
            return
        now = time.time()
        # 不拦重复：发送前会加「（第N次发送）」后缀，保证每次文本都不同
        self._last_text = reply
        self._last_text_at = now
        self.log(f"[bot] 指令命中：{nickname} -> {reply}")
        self.queue.put((reply, nickname))
        self._ensure_worker()

    def _load_counts(self) -> dict[str, int]:
        try:
            data = json.loads(self._counts_path.read_text(encoding="utf-8"))
            return {str(k): int(v) for k, v in data.items()}
        except Exception:
            return {}

    def _save_counts(self) -> None:
        try:
            self._counts_path.parent.mkdir(parents=True, exist_ok=True)
            self._counts_path.write_text(
                json.dumps(self._counts, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    def _decorate(self, text: str) -> str:
        """Same reply sent again gets （第N次发送）, so the text is never byte-identical."""
        n = self._counts.get(text, 0) + 1
        self._counts[text] = n
        self._save_counts()
        if n <= 1:
            return text
        return f"{text}（第{n}次发送）"

    def stop(self) -> None:
        self._stop.set()
        if not self._owns_sender:
            # 共用启动核验的浏览器：生命周期归 GUI，不在这里关。
            return
        try:
            self.sender.stop()
        except Exception:
            pass

    # ---------------------------------------------------------------- worker
    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._run, name="bot-worker", daemon=True)
        self._worker.start()

    def _ensure_sender(self) -> None:
        if not self._room:
            raise BotNeedsLogin("还没有连接直播间")
        if self.sender.running:
            # 启动核验停在随机直播间，真正发指令前要切回自己的房间。
            if self.sender.room_url != self._room:
                self.status("机器人：正在切换到本直播间…")
                if not self.sender.navigate(self._room, wait_editor=20):
                    raise BotNeedsLogin("本直播间里没有聊天输入框，可能还没开播")
            elif self.sender._editor_count() <= 0:
                raise BotNeedsLogin("本直播间里没有聊天输入框，可能还没开播")
            return
        if not self._owns_sender:
            raise BotNeedsLogin("启动核验用的浏览器已经关闭，本次不再启用机器人")
        self.status("机器人：正在启动浏览器…")
        self.sender.start(
            wait_login=900.0,
            on_need_login=lambda: self.status("机器人：请在窗口中扫码登录抖音"),
        )
        self.status("机器人：已就绪")

    def _write_log(self, record: dict) -> None:
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _verify_visible(
        self, text: str, times: int = 3, interval: float = 2.0, tag: str = ""
    ) -> tuple[bool, list[bool]]:
        """连查 times 次、每次间隔 interval 秒；任一次在房间日志里看到就算发成功。"""
        results: list[bool] = []
        label = f"{tag} " if tag else ""
        for index in range(times):
            time.sleep(interval)
            try:
                seen = bool(self.seen(text))
            except Exception as exc:  # noqa: BLE001
                seen = False
                self.log(f"[bot] {label}第 {index + 1} 次复核异常：{exc}")
            results.append(seen)
            self.log(
                f"[bot] {label}第 {index + 1} 次复核（T+{int((index + 1) * interval)}s）："
                f"{'看到' if seen else '没看到'}"
            )
            if seen:
                return True, results
        return False, results

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                text, trigger = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue

            wait_pause = self._pause_until - time.time()
            if wait_pause > 0:
                self.log(f"[bot] 冷却中（{int(wait_pause)}s），本条推迟：{text[:20]}")
                time.sleep(min(wait_pause, 30.0))

            text = self._decorate(text)
            now = time.time()
            self._sent_times = [t for t in self._sent_times if now - t < 3600]

            ok = False
            for attempt in (1, 2):
                try:
                    self._ensure_sender()
                    target = self._min_gap + random.uniform(0.0, 1.0)
                    gap = target - (time.time() - self._last_sent)
                    if gap > 0:
                        time.sleep(gap)
                    ok = self.sender.send(text)
                except BotNeedsLogin as exc:
                    self.log(f"[bot] 需要登录（第 {attempt} 次）：{exc}")
                    self.status("机器人：需要扫码登录抖音")
                    if self._owns_sender:
                        try:
                            self.sender.stop()
                        except Exception:
                            pass
                    time.sleep(20)
                    continue
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[bot] 发送异常（第 {attempt} 次）：{exc}")
                    if self._owns_sender:
                        try:
                            self.sender.stop()
                        except Exception:
                            pass
                    time.sleep(3)
                    continue

                self._last_sent = time.time()
                if ok:
                    self._sent_times.append(self._last_sent)
                    break

            visible = False
            retried = False
            retry_ok = False
            checks_first: list[bool] = []
            checks_retry: list[bool] = []
            if ok:
                # 服务端回 200 + msg_id 不等于别人能看见：用我们自己的采集端复核
                # 连查三次、每次间隔 2 秒
                visible, checks_first = self._verify_visible(text, tag="首发")
                if not visible:
                    retried = True
                    self.log("[bot] 三次复核都看不到，15 秒后重发一次")
                    self.status("机器人：第一次没发出去，15 秒后重试")
                    time.sleep(15.0)
                    try:
                        self._ensure_sender()
                        retry_ok = self.sender.send(text)
                    except Exception as exc:  # noqa: BLE001
                        retry_ok = False
                        self.log(f"[bot] 重发异常：{exc}")
                    if retry_ok:
                        self._last_sent = time.time()
                        visible, checks_retry = self._verify_visible(text, tag="重发")
                if not visible:
                    self._pause_until = time.time() + 1800.0
                    self.log("[bot] 重发后仍然看不到（疑似仅自己可见），暂停 30 分钟")
                    self.status("机器人：消息疑似被限流（仅自己可见），冷却 30 分钟")
                    try:
                        self.notify(
                            "机器人发的一条消息，房间里看不到（只有自己可见）。\n\n"
                            f"内容：{text}\n\n"
                            "已经重试过一次，仍然不可见，已自动暂停 30 分钟。"
                        )
                    except Exception:
                        pass

            self._write_log(
                {
                    "ts": round(time.time(), 3),
                    "trigger": trigger,
                    "text": text,
                    "ok": ok,
                    "visible": visible,
                    "retried": retried,
                    "retry_ok": retry_ok,
                    "checks_first": checks_first,
                    "checks_retry": checks_retry,
                }
            )
            if not ok:
                self.status("机器人：发送失败，详见 logs\\bot_sent.jsonl")
            elif not visible:
                pass
