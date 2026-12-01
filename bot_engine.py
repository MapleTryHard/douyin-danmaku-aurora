"""Config-driven command bot.

Everything the bot says and the shape of every command lives in ``bot_config.json``
(next to the exe).  The three streamer commands (/new, /update, /查询) are only the
default preset; any other state board can be described without touching code:

{
  "state_file": "bot_state.json",
  "commands": [
    {
      "name": "new",
      "patterns": ["^/new\\s+(?P<owner>\\S+)\\s+(?P<target>\\S+)\\s+(?P<score>\\d+)$"],
      "permission": "admin",              // admin | all
      "action": "set",                    // set | update | query
      "fields": ["owner", "target", "score"],
      "reply": "新建成功 兰兰正在玩{owner}的号，要打{target}，当前巅峰分{score}。"
    },
    ...
  ],
  "cooldowns": {"query": {"seconds": 60, "scope": "global"}}
}
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

STATE_FILE = "bot_state.json"
CONFIG_FILE = "bot_config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "state_file": STATE_FILE,
    "commands": [
        {
            "name": "new",
            "patterns": [r"^/new\s+(?P<owner>\S+)\s+(?P<target>\S+)\s+(?P<score>\d+)\s*$"],
            "permission": "admin",
            "action": "set",
            "fields": ["owner", "target", "score"],
            "reply": "新建成功 兰兰正在玩{owner}的号，要打{target}，当前巅峰分{score}。",
        },
        {
            "name": "update",
            "patterns": [r"^/update\s+(?P<score>\d+)\s*$"],
            "permission": "admin",
            "action": "update",
            "fields": ["score"],
            "reply": "更新成功 当前巅峰分{score}。",
        },
        {
            "name": "query",
            "patterns": [r"^/查询\s*$", r"^/查詢\s*$"],
            "permission": "all",
            "action": "query",
            "fields": ["owner", "target", "score"],
            "reply": "兰兰正在玩{owner}的号，要打{target}，当前巅峰分数{score}。",
            "empty_reply": "还没设置账号信息，等房管发 /new。",
        },
    ],
    "cooldowns": {"query": {"seconds": 60, "scope": "global"}},
    "ignore_self_prefixes": [
        "新建成功",
        "更新成功",
        "兰兰正在玩",
        "还没设置账号信息",
    ],
    "dedupe_window": 400,
}


def _normalise(text: str) -> str:
    """Full-width slash/punctuation and stray spaces -> ascii-ish command text."""
    text = (text or "").strip()
    text = text.replace("／", "/").replace("＃", "#")
    text = text.replace("？", "?").replace("：", ":")
    return re.sub(r"[ \t\u3000]+", " ", text)


@dataclass
class BotState:
    fields: dict[str, str] = field(default_factory=dict)
    updated_at: float = 0.0

    def render(self, template: str) -> str:
        values = dict(self.fields)
        # 「浓浓的号」+「的号」会变成「浓浓的号的号」
        if "{owner}的号" in template and values.get("owner"):
            values["owner"] = re.sub(r"(的)?号$", "", values["owner"].strip())
        out = template
        for key, value in values.items():
            out = out.replace("{%s}" % key, value)
        return out


class BotEngine:
    def __init__(self, state_path: Path | str, config_path: Path | str | None = None):
        self.state_path = Path(state_path)
        self.config_path = Path(config_path) if config_path else self.state_path.parent / CONFIG_FILE
        self.config = self._load_config()
        self.state = self._load_state()
        self._seen: list[str] = []
        self._last_query: float | None = None

    # ---------------------------------------------------------------- config
    def _load_config(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("commands"):
                return raw
        except Exception:
            pass
        try:
            self.config_path.write_text(
                json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        return json.loads(json.dumps(DEFAULT_CONFIG))

    @property
    def state_file(self) -> Path:
        name = str(self.config.get("state_file") or STATE_FILE)
        return self.state_path.parent / name

    # ----------------------------------------------------------------- state
    def _load_state(self) -> BotState:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return BotState()
        if "fields" in raw and isinstance(raw["fields"], dict):
            return BotState({str(k): str(v) for k, v in raw["fields"].items()}, float(raw.get("updated_at") or 0))
        # legacy flat layout
        fields = {k: str(v) for k, v in raw.items() if k != "updated_at"}
        return BotState(fields, float(raw.get("updated_at") or 0))

    def _save_state(self) -> None:
        payload = {"fields": self.state.fields, "updated_at": self.state.updated_at}
        try:
            self.state_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    # --------------------------------------------------------------- helpers
    def _match(self, text: str) -> tuple[Optional[dict], Optional[dict]]:
        for cmd in self.config.get("commands", []):
            for pattern in cmd.get("patterns", []):
                hit = re.match(pattern, text)
                if hit:
                    return cmd, hit.groupdict()
        return None, None

    def _ignored_self(self, text: str) -> bool:
        return any(text.startswith(p) for p in self.config.get("ignore_self_prefixes", []))

    def _cooldown(self, name: str, nickname: str, now: float) -> bool:
        spec = (self.config.get("cooldowns") or {}).get(name) or {}
        seconds = float(spec.get("seconds") or 0)
        if seconds <= 0:
            return True
        scope = spec.get("scope") or "global"
        if scope == "user":
            key = f"{name}:{nickname}"
            last = (self._user_cd or {}).get(key)  # type: ignore[attr-defined]
            if last is not None and now - float(last) < seconds:
                return False
            self._user_cd[key] = now  # type: ignore[attr-defined]
            return True
        if self._last_query is not None and now - self._last_query < seconds:
            return False
        self._last_query = now
        return True

    # ------------------------------------------------------------------- api
    def handle(
        self,
        nickname: str,
        content: str,
        is_admin: bool,
        msg_id: str = "",
        now: float | None = None,
    ) -> Optional[str]:
        now = time.time() if now is None else now
        text = _normalise(content)
        if not text or self._ignored_self(text):
            return None
        if msg_id:
            window = int(self.config.get("dedupe_window") or 400)
            if msg_id in self._seen:
                return None
            self._seen.append(msg_id)
            if len(self._seen) > window:
                del self._seen[: len(self._seen) - window]

        cmd, captured = self._match(text)
        if not cmd:
            return None

        if str(cmd.get("permission") or "all") == "admin" and not is_admin:
            return None

        if not self._cooldown(str(cmd.get("name") or ""), nickname, now):
            return None

        action = str(cmd.get("action") or "query")
        fields = [str(f) for f in (cmd.get("fields") or [])]

        if action == "query":
            if not self.state.fields:
                return str(cmd.get("empty_reply") or "")
            return self.state.render(str(cmd.get("reply") or ""))

        if action == "set":
            self.state.fields = {k: v for k, v in (captured or {}).items() if v}
        elif action == "update":
            for key, value in (captured or {}).items():
                if value:
                    self.state.fields[key] = value
        else:
            return None

        self.state.updated_at = now
        self._save_state()
        template = str(cmd.get("reply") or "")
        return self.state.render(template) if template else None
