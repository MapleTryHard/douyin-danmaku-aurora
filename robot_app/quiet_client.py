"""DanmakuClient subclass with every file-logging path disabled.

The tray robot only needs the event stream; it must not create CSV files,
badge probes, emoji dumps or message dumps next to the exe.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import danmaku_gui  # noqa: E402


class QuietClient(danmaku_gui.DanmakuClient):
    """Same parsing/reconnect logic, no logs on disk."""

    def _open_logs(self) -> None:  # noqa: D401 - keep signature
        try:
            self.session_date = self._resolve_session_date()
        except Exception:  # noqa: BLE001
            self.session_date = ""
        self.csv_path = None
        for name in (
            "_csv_file",
            "_csv_writer",
            "_gift_raw",
            "_badge_raw",
            "_badge_probe_file",
            "_emoji_raw",
            "_emoji_frames",
            "_probe_count",
        ):
            setattr(self, name, None)

    def _close_logs(self) -> None:
        return

    def _write_csv(self, *args, **kwargs) -> None:
        return

    def _log_badge_sample(self, *args, **kwargs) -> None:
        return

    def _probe_pay(self, *args, **kwargs) -> None:
        return

    def _log_emoji_message(self, *args, **kwargs) -> None:
        return

    def _dump_emoji_frame(self, *args, **kwargs) -> None:
        return

    def _dump_all(self, *args, **kwargs) -> None:
        return

    def _dump_unknown(self, *args, **kwargs) -> None:
        return

    def _count_method(self, *args, **kwargs) -> None:
        return
