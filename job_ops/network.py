"""等待網路可用。

launchd 在 Mac 喚醒後會立刻補跑錯過的排程，那時 Wi-Fi 與 DNS 往往還沒就緒。
"""
from __future__ import annotations

import logging
import socket
import time

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 5.0


def wait_for_host(host: str, port: int, timeout: float = 1800, interval: float = 15) -> bool:
    """反覆嘗試 TCP 連線，連上回 True；滿 timeout 秒仍連不上回 False。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT):
                return True
        except OSError as e:
            if time.monotonic() >= deadline:
                log.error("等待 %s:%d 逾時：%s", host, port, e)
                return False
            log.warning("尚未連上 %s:%d（%s），%.0f 秒後再試", host, port, e, interval)
        time.sleep(interval)
