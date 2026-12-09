"""Local alarm sound that works without any window open."""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import threading

from app.utils.proc_env import spawn_clean
from app.version import resource_path

try:  # Windows only
    import winsound
except ImportError:  # pragma: no cover - non-Windows
    winsound = None  # type: ignore[assignment]

BEEP_FILE = "assets/alert_beep.wav"
_LINUX_PLAYERS = ("paplay", "aplay")


def play_alert_beep(logger: logging.Logger) -> None:
    """Play the alarm sound asynchronously; never raises, never blocks."""
    try:
        if winsound is not None:
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
            return
        if not sys.platform.startswith("linux"):
            return
        wav = resource_path(BEEP_FILE)
        if not wav.exists():
            logger.debug("提示音文件缺失：%s", wav)
            return
        for player in _LINUX_PLAYERS:
            path = shutil.which(player)
            if not path:
                continue
            args = [path, str(wav)] if player == "paplay" else [path, "-q", str(wav)]
            proc = spawn_clean(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # Reap the player so it does not linger as a zombie.
            threading.Thread(target=proc.wait, name="alert-beep-reaper", daemon=True).start()
            return
        logger.debug("未找到 paplay/aplay，告警仅通过托盘通知提示")
    except Exception:
        logger.debug("播放本机告警声音失败", exc_info=True)
