#!/usr/bin/env python3
"""Daily pipeline entry point — invoked by launchd at 7:00 AM.

Flow:
    1. Wait for the network, then load config
    2. Scrape 104 (all keyword × area combos)
    3. Compare against TSV history → compute lifecycle
    4. Save TSV history + cache last scan
    5. Render markdown + HTML report
    6. Send Gmail email

A failed run sends a failure notice by email, except with the three flags below.

CLI flags:
    --dry-run     : use cached last-scan.json, skip scraping AND TSV write, skip email
    --no-email    : full pipeline but skip email send
    --email-only  : use cached last-scan.json, re-render report, send email
"""
from __future__ import annotations

import argparse
import asyncio
import html as html_lib
import json
import logging
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path

# 確保可以 import job_ops（即使從 launchd 啟動）
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from job_ops.ai_intent import annotate_ai_intent, has_ai_signal
from job_ops.config import (
    drop_excluded,
    is_excluded_employer,
    load_email_env,
    load_search_config,
    passes_filters,
)
from job_ops.domain_filter import has_software_signal, passes_domain_gate
from job_ops.email_sender import send_daily_email
from job_ops.history import (
    Record,
    ScanResult,
    classify_missing,
    compare,
    load_history,
    merge_into_history,
    save_history,
)
from job_ops.network import wait_for_host
from job_ops.report import build_markdown, build_subject, render_html, strip_pictographs
from job_ops.scraper_104 import scrape_all, verify_listings_alive


CONFIG_PATH = ROOT / "config" / "search.yml"
ENV_PATH = ROOT / ".env"
HISTORY_PATH = ROOT / "data" / "scan-history.tsv"
LAST_SCAN_PATH = ROOT / "data" / "last-scan.json"
SAMPLE_DUMP_PATH = ROOT / "data" / "logs" / "sample-detail.json"
LOG_DIR = ROOT / "data" / "logs"
REPORT_DIR = ROOT / "reports" / "daily"

SCRAPE_HOST = ("www.104.com.tw", 443)
SMTP_HOST = ("smtp.gmail.com", 465)

RERUN_COMMAND = "launchctl kickstart gui/$(id -u)/com.job-ops.daily"
RESEND_COMMAND = f"cd '{ROOT}' && .venv/bin/python scripts/run-daily.py --email-only"


class DailyRunError(Exception):
    """日報流程中可預期的失敗；code 是程式的結束碼。"""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def _setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def _cache_last_scan(today_jobs: list[dict], scan: ScanResult) -> None:
    payload = {
        "today": scan.today,
        "today_jobs": today_jobs,
        "scan": {
            "new_items": scan.new_items,
            "refreshed": scan.refreshed,
            "salary_changed": scan.salary_changed,
            "still_listed": scan.still_listed,
            "expired": [asdict(r) for r in scan.expired],
            "listed_not_scanned": [asdict(r) for r in scan.listed_not_scanned],
        },
    }
    LAST_SCAN_PATH.parent.mkdir(parents=True, exist_ok=True)
    LAST_SCAN_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_cached_scan() -> tuple[list[dict], ScanResult]:
    if not LAST_SCAN_PATH.exists():
        print(f"ERROR: no cached scan at {LAST_SCAN_PATH}", file=sys.stderr)
        print("執行 --dry-run / --email-only 之前需要先正常跑過一次 pipeline。", file=sys.stderr)
        sys.exit(1)
    data = json.loads(LAST_SCAN_PATH.read_text(encoding="utf-8"))
    scan = ScanResult(
        today=data["today"],
        new_items=data["scan"]["new_items"],
        refreshed=data["scan"]["refreshed"],
        salary_changed=data["scan"]["salary_changed"],
        still_listed=data["scan"]["still_listed"],
        expired=[Record(**r) for r in data["scan"]["expired"]],
        listed_not_scanned=[Record(**r) for r in data["scan"].get("listed_not_scanned", [])],
    )
    return data["today_jobs"], scan


def apply_domain_gate(jobs: list[dict], log: logging.Logger) -> list[dict]:
    """納入日報的領域門檻：AI 訊號或軟體/SaaS 訊號擇一即可。

    只要求其一，是因為「標準的 SaaS 產品經理」這種 JD 通篇沒提 AI 的缺也是
    目標職缺；舊的 AI 單一硬門檻會把它整筆剔除。詞庫取捨見 job_ops/domain_filter.py。

    三個桶分開統計後寫進 log，之後要調整詞庫時才有實際數字可依據，
    不必再為了估算影響去重跑一次掃描（104 會限流）。
    """
    before = len(jobs)
    ai_only = sum(1 for j in jobs if has_ai_signal(j) and not has_software_signal(j))
    sw_only = sum(1 for j in jobs if has_software_signal(j) and not has_ai_signal(j))
    kept = [j for j in jobs if passes_domain_gate(j)]
    log.info(
        "領域門檻：%d → %d 筆（剔除 %d 筆）｜僅 AI 訊號 %d、僅軟體訊號 %d、兩者皆有 %d",
        before, len(kept), before - len(kept),
        ai_only, sw_only, len(kept) - ai_only - sw_only,
    )
    return kept


async def _do_scrape(cfg) -> list[dict]:
    return await scrape_all(
        keywords=cfg.keywords,
        areas=cfg.areas,
        max_pages=cfg.max_pages_per_keyword,
        detail_concurrency=3,
        sample_dump_path=SAMPLE_DUMP_PATH,
        from_date=cfg.from_date,
        jobcats=cfg.jobcats,
        jobcat_recency_days=cfg.jobcat_recency_days,
    )


def _notify_failure(reason: str, rerun_command: str, log: logging.Logger) -> None:
    """寄出失敗通知。失敗原因常是網路，所以先等 Gmail 連得上再寄。"""
    if not wait_for_host(*SMTP_HOST):
        log.error("無法寄出失敗通知：連不上 %s", SMTP_HOST[0])
        return
    today = date.today().isoformat()
    body = (
        f"{today} 的職缺日報沒有產出或寄出。\n\n"
        f"原因：{reason}\n\n"
        f"補跑指令：{rerun_command}\n"
        f"紀錄：{LOG_DIR / 'daily.out.log'}\n"
    )
    env = load_email_env(ENV_PATH)
    result = send_daily_email(
        subject=f"[job-ops] {today} 職缺日報失敗",
        text=body,
        html=f'<pre style="white-space:pre-wrap">{html_lib.escape(body)}</pre>',
        sender=env.sender,
        app_password=env.app_password,
        recipient=env.recipient,
    )
    if result.ok:
        log.info("已寄出失敗通知")
    else:
        log.error("失敗通知寄送失敗：%s", result.reason)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="用 cache 重跑，不爬 / 不寫 TSV / 不寄信")
    ap.add_argument("--no-email", action="store_true", help="完整爬完但不寄信")
    ap.add_argument("--email-only", action="store_true", help="用 cache 重新渲染並寄信")
    ap.add_argument("--full", action="store_true", help="包含全部活躍職缺多排序視角（預設只顯示變化）")
    args = ap.parse_args()

    _setup_logging()
    log = logging.getLogger("run-daily")

    args.scan_saved = False
    try:
        _run(args, log)
        return 0
    except Exception as e:
        log.exception("日報失敗")
        # 這三個模式是人在終端機前手動執行，錯誤已直接看得到
        if not (args.dry_run or args.no_email or args.email_only):
            # history 寫入後若重爬，當天的新職缺會被歸到「仍在架」而從日報消失，只能用快取重寄
            rerun_command = RESEND_COMMAND if args.scan_saved else RERUN_COMMAND
            _notify_failure(f"{type(e).__name__}: {e}", rerun_command, log)
        return e.code if isinstance(e, DailyRunError) else 1


def _run(args: argparse.Namespace, log: logging.Logger) -> None:
    if not CONFIG_PATH.exists():
        raise DailyRunError(f"找不到設定檔 {CONFIG_PATH}（請從 config/search.yml.example 複製）")

    skip_scrape = args.dry_run or args.email_only
    if not skip_scrape and not wait_for_host(*SCRAPE_HOST):
        raise DailyRunError(f"等不到網路，連不上 {SCRAPE_HOST[0]}")

    cfg = load_search_config(CONFIG_PATH)
    # 等待可能跨過午夜，連上之後才取日期
    today = date.today().isoformat()
    if cfg.from_date:
        log.info("from_date 設定為 %s — 只保留此日期之後上架/更新的職缺", cfg.from_date)

    if skip_scrape:
        today_jobs, scan = _load_cached_scan()
        scan = drop_excluded(scan, cfg.filters)
        log.info("[%s mode] loaded cached scan: %d total jobs, %d new",
                 "email-only" if args.email_only else "dry-run",
                 len(today_jobs), len(scan.new_items))
    else:
        log.info("=== Phase 1: 爬 104 ===")
        log.info("keywords=%s jobcats=%s areas=%s max_pages=%d jobcat_recency_days=%s",
                 cfg.keywords, cfg.jobcats, cfg.areas, cfg.max_pages_per_keyword,
                 cfg.jobcat_recency_days)
        raw_jobs = asyncio.run(_do_scrape(cfg))
        log.info("scrape complete: %d jobs (before filter)", len(raw_jobs))

        today_jobs = [j for j in raw_jobs if passes_filters(j, cfg.filters)]
        # 只有 JD 認得出隸屬的雇主：歷史紀錄沒有 JD，靠今天爬到的 URL 擋住它的 missing 紀錄
        excluded_urls = frozenset(
            j["url"] for j in raw_jobs
            if is_excluded_employer(j.get("company", "") or "", j.get("jd", "") or "", cfg.filters)
        )
        log.info("after filter: %d jobs", len(today_jobs))

        # AI 意圖標記：在 compare 前標好，scan 各 list 沿用同批 dict 即帶有 ai_intent
        annotate_ai_intent(today_jobs)

        today_jobs = apply_domain_gate(today_jobs, log)

        log.info("=== Phase 2: 比對 history ===")
        history = load_history(HISTORY_PATH)
        log.info("history records: %d", len(history))
        scan = compare(today_jobs, history, today=today)
        # 在 detail 驗證前排除：否則歷史裡同公司的職缺會被確認在架而列進日報
        scan = drop_excluded(scan, cfg.filters, excluded_urls)

        # 今天沒撈到的職缺先別當下架——逐筆向 104 detail 確認，避免「掉出掃描覆蓋窗」
        # 被誤標成 Expired（假下架）。只有 detail 回 404 才判真下架。
        if scan.missing:
            log.info("=== Phase 2b: 驗證 %d 筆今天沒撈到的職缺是否真下架 ===", len(scan.missing))
            alive_map = asyncio.run(verify_listings_alive([r.url for r in scan.missing]))
            scan.expired, scan.listed_not_scanned = classify_missing(
                scan.missing, lambda u: alive_map.get(u)
            )
            log.info("驗證結果：真下架 %d 筆、在架未掃到（漏掃補回）%d 筆",
                     len(scan.expired), len(scan.listed_not_scanned))

        log.info(
            "scan result: new=%d refreshed=%d salary_changed=%d still_listed=%d "
            "missing=%d expired=%d listed_not_scanned=%d",
            len(scan.new_items), len(scan.refreshed), len(scan.salary_changed),
            len(scan.still_listed), len(scan.missing), len(scan.expired),
            len(scan.listed_not_scanned),
        )

        log.info("=== Phase 3: 寫回 history ===")
        new_history = merge_into_history(today_jobs, history, scan, today=today)
        # 先寫快取：history 一旦寫入就不能重爬，屆時必須有快取可重寄
        _cache_last_scan(today_jobs, scan)
        save_history(HISTORY_PATH, new_history)
        args.scan_saved = True

    # 確保 scan 各 list 都帶 ai_intent（cached 模式的 dict 與 today_jobs 是分開反序列化的）
    annotate_ai_intent(
        scan.new_items + scan.refreshed + scan.salary_changed + scan.still_listed
    )
    n_ai = sum(1 for j in scan.new_items if (j.get("ai_intent") or {}).get("is_ai_pm"))
    log.info("AI 意圖標記：今日新上架 %d / %d 筆判定為 AI PM", n_ai, len(scan.new_items))

    log.info("=== Phase 4: 產出報告 ===")
    md = build_markdown(scan, today, full=args.full)
    html = render_html(scan, today, full=args.full)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    md_path = REPORT_DIR / f"{today}.md"
    html_path = REPORT_DIR / f"{today}.html"
    md_path.write_text(md, encoding="utf-8")
    html_path.write_text(html, encoding="utf-8")
    log.info("報告寫入：%s / %s", md_path, html_path)

    if args.dry_run or args.no_email:
        log.info("⊘ Email 已跳過（%s）", "--dry-run" if args.dry_run else "--no-email")
        return

    log.info("=== Phase 5: 寄送 Email ===")
    env = load_email_env(ENV_PATH)
    result = send_daily_email(
        subject=build_subject(scan, today),
        text=strip_pictographs(md),
        html=html,
        sender=env.sender,
        app_password=env.app_password,
        recipient=env.recipient,
    )
    if not result.ok:
        raise DailyRunError(f"Email 寄送失敗：{result.reason}", code=2)
    log.info("✓ Email 已寄出至 %s", env.recipient)


if __name__ == "__main__":
    sys.exit(main())
