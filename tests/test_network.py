"""wait_for_host：Mac 剛喚醒時網路還沒連上，開始爬之前要等到連得上。"""
from __future__ import annotations

import socket

from job_ops import network


class _FakeWorld:
    """只假造環境邊界：時鐘與 socket。前 fail_times 次連線失敗，之後成功。"""

    def __init__(self, monkeypatch, fail_times: int, error: OSError | None = None):
        self.now = 1000.0
        self.attempts: list[tuple[str, int]] = []
        self.sleeps: list[float] = []
        self.closed = 0
        self._fail_times = fail_times
        self._error = error or socket.gaierror(8, "nodename nor servname provided, or not known")
        monkeypatch.setattr(network.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(network.time, "sleep", self._sleep)
        monkeypatch.setattr(network.socket, "create_connection", self._connect)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _connect(self, address, timeout):
        self.attempts.append(address)
        if len(self.attempts) <= self._fail_times:
            raise self._error
        world = self

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                world.closed += 1

        return _Conn()


def test_connected_immediately_does_not_sleep(monkeypatch):
    world = _FakeWorld(monkeypatch, fail_times=0)
    assert network.wait_for_host("example.test", 443) is True
    assert world.attempts == [("example.test", 443)]
    assert world.sleeps == []
    assert world.closed == 1


def test_keeps_waiting_through_dns_failure_until_connected(monkeypatch):
    world = _FakeWorld(monkeypatch, fail_times=3)
    assert network.wait_for_host("example.test", 443, timeout=600, interval=15) is True
    assert len(world.attempts) == 4
    assert world.sleeps == [15, 15, 15]


def test_connect_timeout_is_also_waited_out(monkeypatch):
    world = _FakeWorld(monkeypatch, fail_times=1, error=TimeoutError("timed out"))
    assert network.wait_for_host("example.test", 443, timeout=600, interval=15) is True
    assert len(world.attempts) == 2


def test_gives_up_after_timeout(monkeypatch):
    world = _FakeWorld(monkeypatch, fail_times=10_000)
    assert network.wait_for_host("example.test", 443, timeout=60, interval=15) is False
    # 0、15、30、45、60 秒各試一次，滿 60 秒就放棄
    assert len(world.attempts) == 5
    assert sum(world.sleeps) == 60
