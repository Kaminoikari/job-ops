"""日報失敗時不能無聲無息：等網路、失敗寄通知信，皆由 main() 入口驅動。"""
from __future__ import annotations

import socket
import sys

import pytest

from job_ops.email_sender import SendResult
from tests.test_run_daily_wiring import _load_run_daily, _point_paths


@pytest.fixture
def daily(tmp_path, monkeypatch):
    """載入 run-daily，網路預設暢通、爬蟲預設 0 筆、寄信全部攔下。"""
    mod = _load_run_daily()
    _point_paths(mod, monkeypatch, tmp_path)
    mod.calls = []
    mod.sent = []
    mod.unreachable = set()

    def _wait(host, port, **kwargs):
        mod.calls.append(f"wait:{host}:{port}")
        return host not in mod.unreachable

    async def _scrape(**kwargs):
        mod.calls.append("scrape")
        return []

    def _send(**kwargs):
        mod.calls.append("send")
        mod.sent.append(kwargs)
        return SendResult(True)

    monkeypatch.setattr(mod, "wait_for_host", _wait)
    monkeypatch.setattr(mod, "scrape_all", _scrape)
    monkeypatch.setattr(mod, "send_daily_email", _send)
    monkeypatch.setattr(mod, "load_email_env", lambda _p: type(
        "E", (), {"sender": "s@x", "app_password": "p", "recipient": "r@x"})())
    monkeypatch.setattr(sys, "argv", ["run-daily.py"])
    return mod


def _break_scrape(mod, monkeypatch, exc):
    async def _scrape(**kwargs):
        raise exc

    monkeypatch.setattr(mod, "scrape_all", _scrape)


def test_waits_for_104_before_scraping(daily):
    assert daily.main() == 0
    assert daily.calls == ["wait:www.104.com.tw:443", "scrape", "send"]
    assert "失敗" not in daily.sent[0]["subject"]


def test_network_never_up_skips_scrape_and_notifies(daily):
    daily.unreachable = {"www.104.com.tw"}
    assert daily.main() == 1
    assert "scrape" not in daily.calls
    assert len(daily.sent) == 1
    assert "失敗" in daily.sent[0]["subject"]
    assert "www.104.com.tw" in daily.sent[0]["text"]


def test_scrape_error_sends_notice_after_waiting_for_smtp(daily, monkeypatch):
    _break_scrape(daily, monkeypatch, RuntimeError("Circuit breaker open for <104>"))
    assert daily.main() == 1
    assert daily.calls == ["wait:www.104.com.tw:443", "wait:smtp.gmail.com:465", "send"]
    notice = daily.sent[0]
    assert (notice["sender"], notice["app_password"], notice["recipient"]) == ("s@x", "p", "r@x")
    assert "RuntimeError: Circuit breaker open for <104>" in notice["text"]
    assert "Circuit breaker open for &lt;104&gt;" in notice["html"]


def test_failure_keeps_traceback_in_log(daily, monkeypatch, caplog):
    _break_scrape(daily, monkeypatch, RuntimeError("boom"))
    daily.main()
    assert any(r.exc_info for r in caplog.records)


def test_no_notice_attempt_when_smtp_unreachable(daily, monkeypatch, caplog):
    _break_scrape(daily, monkeypatch, RuntimeError("boom"))
    daily.unreachable = {"smtp.gmail.com"}
    assert daily.main() == 1
    assert daily.sent == []
    assert "無法寄出失敗通知" in caplog.text


def test_report_email_failure_retries_with_notice_and_keeps_exit_code(daily, monkeypatch):
    results = [SendResult(False, "connection reset"), SendResult(True)]

    def _send(**kwargs):
        daily.sent.append(kwargs)
        return results.pop(0)

    monkeypatch.setattr(daily, "send_daily_email", _send)
    assert daily.main() == 2
    assert len(daily.sent) == 2
    assert "失敗" in daily.sent[1]["subject"]
    assert "connection reset" in daily.sent[1]["text"]


def test_notice_send_failure_is_logged(daily, monkeypatch, caplog):
    _break_scrape(daily, monkeypatch, RuntimeError("boom"))
    monkeypatch.setattr(daily, "send_daily_email", lambda **k: SendResult(False, "auth bad"))
    assert daily.main() == 1
    assert "失敗通知寄送失敗：auth bad" in caplog.text


def test_missing_config_notifies(daily, monkeypatch, tmp_path):
    monkeypatch.setattr(daily, "CONFIG_PATH", tmp_path / "nope.yml")
    assert daily.main() == 1
    assert "nope.yml" in daily.sent[0]["text"]
    assert "search.yml.example" in daily.sent[0]["text"], "要告訴使用者怎麼補設定檔"


@pytest.mark.parametrize("flag", ["--dry-run", "--no-email", "--email-only"])
def test_manual_modes_do_not_send_notice(daily, monkeypatch, tmp_path, flag):
    monkeypatch.setattr(daily, "CONFIG_PATH", tmp_path / "nope.yml")
    monkeypatch.setattr(sys, "argv", ["run-daily.py", flag])
    assert daily.main() == 1
    assert daily.sent == []


def test_cached_mode_does_not_wait_for_104(daily, monkeypatch):
    monkeypatch.setattr(daily, "_load_cached_scan", lambda: ([], daily.ScanResult(today="2026-12-11")))
    monkeypatch.setattr(sys, "argv", ["run-daily.py", "--email-only"])
    assert daily.main() == 0
    assert daily.calls == ["send"]


def test_real_wait_is_wired_to_run_daily(tmp_path, monkeypatch):
    """不替換 wait_for_host，只在 socket 邊界讓 DNS 先失敗一次：重現 2026-12-11 的情境。"""
    from job_ops import network

    mod = _load_run_daily()
    _point_paths(mod, monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "wait_for_host", network.wait_for_host)
    attempts = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    def _connect(address, timeout):
        attempts.append(address)
        if len(attempts) == 1:
            raise socket.gaierror(8, "nodename nor servname provided, or not known")
        return _Conn()

    async def _scrape(**kwargs):
        assert len(attempts) == 2, "網路還沒連上就開始爬"
        return []

    monkeypatch.setattr(network.socket, "create_connection", _connect)
    monkeypatch.setattr(network.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "scrape_all", _scrape)
    monkeypatch.setattr(sys, "argv", ["run-daily.py", "--no-email"])
    assert mod.main() == 0
    assert attempts == [("www.104.com.tw", 443)] * 2


def test_failure_before_scan_saved_suggests_full_rerun(daily, monkeypatch):
    _break_scrape(daily, monkeypatch, RuntimeError("boom"))
    daily.main()
    assert "launchctl kickstart" in daily.sent[0]["text"]
    assert "--email-only" not in daily.sent[0]["text"]


def test_failure_after_scan_saved_suggests_resend_only(daily, monkeypatch):
    """history 已寫入後重爬，當天的新職缺會被歸到「仍在架」而從日報消失，所以只能重寄。"""
    results = [SendResult(False, "connection reset"), SendResult(True)]

    def _send(**kwargs):
        daily.sent.append(kwargs)
        return results.pop(0)

    monkeypatch.setattr(daily, "send_daily_email", _send)
    daily.main()
    assert "--email-only" in daily.sent[1]["text"]
    assert "launchctl kickstart" not in daily.sent[1]["text"]


def test_report_is_dated_after_the_network_wait(daily, monkeypatch, tmp_path):
    """等網路跨過午夜時，日報要用連上之後的日期。"""
    import datetime

    class _Date(datetime.date):
        current = datetime.date(2026, 12, 11)

        @classmethod
        def today(cls):
            return cls.current

    def _wait(host, port, **kwargs):
        _Date.current = datetime.date(2026, 12, 12)
        return True

    monkeypatch.setattr(daily, "date", _Date)
    monkeypatch.setattr(daily, "wait_for_host", _wait)
    assert daily.main() == 0
    assert [p.name for p in (tmp_path / "reports").glob("*.md")] == ["2026-12-12.md"]


def test_cache_write_failure_leaves_history_untouched(daily, monkeypatch, tmp_path):
    """快取沒寫成時只能重爬，此時 history 必須還沒寫入，否則新職缺會從日報消失。"""
    def _broken(*args):
        raise OSError("No space left on device")

    monkeypatch.setattr(daily, "_cache_last_scan", _broken)
    assert daily.main() == 1
    assert not (tmp_path / "history.tsv").exists()
    assert "launchctl kickstart" in daily.sent[0]["text"]
