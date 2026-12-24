"""Amazon.In 통합 크롤러 (SIEL) — listing → detail 한 프로세스, dual emit + streaming INSERT.

사용:
  python amzn/run.py --product hhp tv ref ldy --stages main detail --max-rank 10 --max-detail 10
  python amzn/run.py --product hhp --max-detail 50
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone, timedelta

from pathlib import Path

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from collection_receipt import collection_attempt

_IST = timezone(timedelta(hours=5, minutes=30))
_results_path = None
_results_file = None
_run_log_path = None

# streaming insert state — main/bsr cache + DB connection
_main_cache: dict = {}
_bsr_cache: dict = {}
_db_conn = None
_db_cursor = None
_streaming_enabled = False
_proven_detail_keys = None
_committed_rows = None
# 8 운영 테이블 SQL (5/10 사용자 룰) — product 별 retail_com + product_list
_retail_sqls: dict = {}
_list_sqls: dict = {}


def _prevent_windows_sleep() -> None:
    if os.name != 'nt':
        return
    try:
        import ctypes
        es_continuous = 0x80000000
        es_system_required = 0x00000001
        es_display_required = 0x00000002
        ctypes.windll.kernel32.SetThreadExecutionState(
            es_continuous | es_system_required | es_display_required
        )
        _run_log('windows sleep/display idle prevention enabled')
    except Exception:
        _run_log('windows sleep/display idle prevention failed', 'WARNING')


def _clear_windows_sleep_prevention() -> None:
    if os.name != 'nt':
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        _run_log('windows sleep/display idle prevention cleared')
    except Exception:
        pass


def _url_key(url: str) -> str:
    """? 앞 path 만 — fallback dedupe key. ASIN 우선 (rec 기반)."""
    return (url or '').split('?', 1)[0].rstrip('/')


def _canonical_url_from_asin(asin: str) -> str:
    return f'https://www.amazon.in/dp/{asin}' if asin else ''


def _rec_key(rec: dict) -> str:
    """ASIN 우선, fallback url path. main / bsr / detail 공통 매칭 key."""
    asin = rec.get('asin')
    if asin:
        return asin
    src = rec.get('product_url') or rec.get('source_url') or ''
    # url 에서 ASIN 추출 시도
    import re as _re
    m = _re.search(r'/(?:dp|gp/product)/([A-Z0-9]{10})', src)
    return m.group(1) if m else _url_key(src)



def _listing_rec_for_url(url: str) -> dict | None:
    key = _rec_key({'product_url': url})
    if not key:
        return None
    return _main_cache.get(key) or _bsr_cache.get(key)

def _setup_db():
    """run 시작 시 DB connection long-lived. detail emit 마다 INSERT.
    5/10 사용자 룰: 본 운영 8 테이블 (4 retail_com + 4 product_list) 만 INSERT, test 제거."""
    global _db_conn, _db_cursor, _streaming_enabled, _retail_sqls, _list_sqls
    try:
        import psycopg2
        sys.path.insert(0, _ROOT)
        import config
        import insert_test_retail_com as ITR
        cfg = ITR.result_db_config(config.DB_CONFIG, india_time=True)
        _db_conn = psycopg2.connect(**cfg)
        _db_cursor = _db_conn.cursor()
        # retail_com — product 별 컬럼 분기 (5/10 사용자 룰)
        _retail_sqls = {}
        for p in ITR.PRODUCT_LOWERS:
            cols_p = ITR.COLUMNS_BY_PRODUCT[p]
            cols_join = ', '.join(cols_p)
            placeholders_join = ', '.join(f'%({c})s' for c in cols_p)
            _retail_sqls[p] = f'INSERT INTO dx_siel_{p}_retail_com ({cols_join}) VALUES ({placeholders_join})'
        # product_list — 4 product 동일 컬럼
        columns_list = getattr(ITR, 'COLUMNS_LIST_AMZN', ITR.COLUMNS_LIST)
        cols_list = ', '.join(columns_list)
        placeholders_list = ', '.join(f'%({c})s' for c in columns_list)
        _list_sqls = {p: f'INSERT INTO dx_siel_{p}_product_list ({cols_list}) VALUES ({placeholders_list})'
                      for p in ITR.PRODUCT_LOWERS}
        _streaming_enabled = True
        print('[run.py] streaming INSERT enabled — 8 운영 테이블 (4 retail_com + 4 product_list)',
              file=sys.stderr)
        _run_log('streaming INSERT enabled')
    except Exception as e:
        print(f'[run.py] streaming INSERT setup failed: {type(e).__name__}: {e}', file=sys.stderr)
        _run_log(f'streaming INSERT setup failed: {type(e).__name__}: {e}', 'ERROR')
        _streaming_enabled = False


def _close_db():
    global _db_conn, _db_cursor, _streaming_enabled
    if _db_cursor is not None:
        try:
            _db_cursor.close()
        except Exception:
            pass
        _db_cursor = None
    if _db_conn is not None:
        try:
            _db_conn.close()
        except Exception:
            pass
        _db_conn = None
    _streaming_enabled = False


def _stream_insert(detail_rec: dict) -> None:
    """detail record 도착 즉시 main/bsr cache 와 merge → 8 운영 테이블 INSERT.
    product 별 retail_com (full columns) + product_list (detail 제외 columns) 둘 다."""
    if not _streaming_enabled or _db_cursor is None:
        return
    try:
        import insert_test_retail_com as ITR
    except Exception:
        return
    key = _rec_key(detail_rec)
    main_rec = _main_cache.get(key)
    bsr_rec = _bsr_cache.get(key)
    detail_skip_reason = detail_rec.get('_detail_skip')
    detail_skipped = bool(detail_skip_reason)
    redirect_skip = detail_skip_reason == 'asin_mismatch' and detail_rec.get('redirect') is True
    # retail_com — full merge (main + bsr + detail). ASIN mismatch keeps listing data only with redirect=true.
    row_full = None if (detail_skipped and not redirect_skip) else ITR.make_row(main_rec, bsr_rec, detail_rec)
    # product_list — main + bsr only. redirect records the ASIN comparison result.
    row_listing = ITR.make_row_listing(main_rec, bsr_rec, detail_rec)
    if not row_full and not row_listing:
        return
    prod_lower = (row_full or row_listing or {}).get('product', '').lower()
    if prod_lower not in _retail_sqls:
        return
    try:
        if row_full:
            _db_cursor.execute(_retail_sqls[prod_lower], row_full)
        if row_listing:
            _db_cursor.execute(_list_sqls[prod_lower], row_listing)
        # item_mst upsert — retail_com 적재된 row 만 대상. 실패해도 retail/list 는 commit.
        if row_full and not row_full.get('_redirect_listing_only'):
            try:
                import siel_item_mst
            except ImportError:
                siel_item_mst = None
            if siel_item_mst is not None:
                _db_cursor.execute('SAVEPOINT mst_sp')
                try:
                    siel_item_mst.upsert_item_mst_batch(_db_conn, prod_lower, [row_full])
                    _db_cursor.execute('RELEASE SAVEPOINT mst_sp')
                except Exception as mst_e:
                    _db_cursor.execute('ROLLBACK TO SAVEPOINT mst_sp')
                    print(f'[run.py] streaming mst upsert failed: {type(mst_e).__name__}: {mst_e}',
                          file=sys.stderr)
                    _run_log(f'streaming mst upsert failed: {type(mst_e).__name__}: {mst_e}', 'WARNING')
        _db_conn.commit()
        if _committed_rows is not None and row_full:
            _committed_rows[key] = row_full
    except Exception as e:
        try:
            _db_conn.rollback()
        except Exception:
            pass
        print(f'[run.py] streaming INSERT row failed: {type(e).__name__}: {e}', file=sys.stderr)
        _run_log(f'streaming INSERT row failed: {type(e).__name__}: {e}', 'ERROR')


def _run_log(message: str, level: str = 'INFO') -> None:
    if not _run_log_path:
        return
    try:
        ts = datetime.now(_IST).strftime('%Y-%m-%d %H:%M:%S')
        with open(_run_log_path, 'a', encoding='utf-8') as f:
            f.write(f'{ts} [{level}] {message}\n')
    except Exception:
        pass


def _setup_results(product: str) -> None:
    global _results_path, _results_file, _run_log_path
    ts = datetime.now(_IST).strftime('%Y%m%d%H%M%S')
    logs_dir = os.path.join(_ROOT, 'amzn', 'logs')
    os.makedirs(logs_dir, exist_ok=True)
    base = os.path.join(logs_dir, f'siel_amazon_{product}_run_{ts}')
    _results_path = base + '.jsonl'
    _run_log_path = base + '.log'
    _results_file = open(_results_path, 'w', encoding='utf-8')
    _run_log(f'run log file={_run_log_path}')
    _run_log(f'jsonl file={_results_path}')


def _log_record_event(rec: dict) -> None:
    if not isinstance(rec, dict):
        return
    stage = rec.get('stage') or rec.get('error_stage') or rec.get('summary_stage') or 'unknown'
    product = rec.get('product') or ''
    page = rec.get('page_no')
    url = rec.get('source_url') or rec.get('product_url') or ''
    page_part = f' page={page}' if page not in (None, '') else ''
    url_part = f' url={url}' if url else ''
    product_part = f' product={product}' if product else ''
    if rec.get('_error'):
        reason = rec.get('message') or rec.get('_error')
        _run_log(
            f'stage={stage}{page_part}{product_part}{url_part} '
            f'error={rec.get("_error")} reason={reason}',
            'ERROR',
        )
    elif rec.get('_warn'):
        reason = rec.get('message') or rec.get('_warn')
        _run_log(
            f'stage={stage}{page_part}{product_part}{url_part} '
            f'warning={rec.get("_warn")} reason={reason}',
            'WARNING',
        )
    elif rec.get('_detail_skip'):
        _run_log(
            f'stage={stage}{product_part}{url_part} detail_skip={rec.get("_detail_skip")}',
            'WARNING',
        )
    elif rec.get('_summary'):
        fields = []
        for key in (
            'summary_stage', 'target_records', 'captured_urls', 'unique_records',
            'emitted_records', 'target_met', 'stage_error', 'returncode',
            'rows_full', 'rows_listing', 'inserted_total',
        ):
            if key in rec:
                fields.append(f'{key}={rec.get(key)}')
        _run_log(f'stage={stage} summary={rec.get("_summary")} ' + ' '.join(fields))


def _write_results(rec: dict) -> None:
    if _results_file is None:
        return
    try:
        _results_file.write(json.dumps(rec, ensure_ascii=False) + '\n')
        _results_file.flush()
    except Exception:
        pass


def _close_results() -> None:
    global _results_file
    if _results_file is not None:
        try:
            _results_file.close()
        except Exception:
            pass
        _results_file = None


def _reset_caches() -> None:
    """product 변경 시 in-memory cache reset (다중 product run 사이)."""
    _main_cache.clear()
    _bsr_cache.clear()


def _append_results_record(jsonl_path: str | None, rec: dict) -> None:
    if not jsonl_path:
        return
    try:
        with open(jsonl_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        _log_record_event(rec)
    except Exception:
        pass


def _auto_insert(jsonl_path: str | None, *, attempt=None, expected_count=None) -> dict | None:
    """Run batch INSERT after crawling has finished and the JSONL file is closed."""
    insert_script = os.path.join(_ROOT, 'insert_test_retail_com.py')
    if not (jsonl_path and os.path.exists(jsonl_path)
            and os.path.exists(insert_script)):
        return None
    print(f'[run.py] auto INSERT (batch) from {jsonl_path}', file=sys.stderr)
    _run_log(f'auto INSERT start jsonl={jsonl_path}')
    summary = {
        '_summary': 'db insert summary',
        'stage': 'db_insert_summary',
        'jsonl_path': jsonl_path,
        'returncode': None,
        'rows_full': None,
        'rows_listing': None,
        'inserted_total': None,
        'run_log_path': _run_log_path,
    }
    evidence_root = os.getenv("DX_COLUMN_EVIDENCE_DIR")
    evidence_digest = None
    if evidence_root:
        try:
            evidence_digest = hashlib.sha256(Path(jsonl_path).read_bytes()).hexdigest()
        except OSError as error:
            _run_log(f"column evidence source unreadable: {type(error).__name__}", "WARNING")
    try:
        proc = subprocess.run(
            [sys.executable, insert_script, jsonl_path, '999999'],
            check=False,
            timeout=600,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
        )
        summary['returncode'] = proc.returncode
        for stream_text in (proc.stdout, proc.stderr):
            if stream_text:
                for line in stream_text.splitlines():
                    print(line, file=sys.stderr)
                    _run_log(f'auto INSERT output: {line}')
        combined = (proc.stdout or '') + '\n' + (proc.stderr or '')
        if attempt and proc.returncode == 0:
            attempt.committed_output(combined.splitlines(), expected_count=expected_count)
        import re as _re
        m = _re.search(r'\[insert\] merge: (\d+) rows \(full\) / (\d+) rows', combined)
        if m:
            summary['rows_full'] = int(m.group(1))
            summary['rows_listing'] = int(m.group(2))
        m = _re.search(r'\[insert\] DONE: total (\d+) rows inserted', combined)
        if m:
            summary['inserted_total'] = int(m.group(1))
        if proc.returncode != 0:
            tail = combined.strip().splitlines()[-5:]
            summary['message'] = ' | '.join(tail)
            _run_log(
                f'auto INSERT failed returncode={proc.returncode} '
                f'message={summary.get("message")}',
                'ERROR',
            )
        else:
            _run_log(
                f'auto INSERT done returncode={proc.returncode} '
                f'rows_full={summary.get("rows_full")} '
                f'rows_listing={summary.get("rows_listing")} '
                f'inserted_total={summary.get("inserted_total")}'
            )
    except Exception as e:
        print(f'[run.py] auto INSERT failed: {type(e).__name__}: {e}', file=sys.stderr)
        summary['message'] = f'{type(e).__name__}: {e}'
        _run_log(f'auto INSERT exception: {summary["message"]}', 'ERROR')
    if evidence_digest and summary["returncode"] == 0 and summary["inserted_total"] is not None:
        try:
            from amzn.column_evidence import publish_committed_batch
            import insert_test_retail_com as importer
            publish_committed_batch(jsonl_path, summary, evidence_digest, evidence_root, importer)
        except (ImportError, OSError, TypeError, ValueError, KeyError) as error:
            _run_log(f"column evidence export unavailable: {type(error).__name__}", "WARNING")
    return summary


def _auto_apply_sql():
    """run 시작 전 selectors SQL 자동 적용 (post-merge hook 미설치 안전망).
    test_retail_com 은 적용 X — DROP 자동 트리거 차단."""
    sql_path = os.path.join(_ROOT, 'sql', 'dx_siel_xpath_selectors.sql')
    apply_script = os.path.join(_ROOT, 'apply_sql.py')
    if not (os.path.exists(sql_path) and os.path.exists(apply_script)):
        return
    try:
        subprocess.run([sys.executable, apply_script, sql_path],
                       check=False, timeout=60)
    except Exception as e:
        print(f'[run.py] auto apply_sql skip: {type(e).__name__}: {e}', file=sys.stderr)


if os.environ.get('AMZN_AUTO_APPLY_SQL', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
    _auto_apply_sql()

from amzn import listing as L
from amzn import detail as D


def _sync_logs_to_retail_com() -> None:
    """logs/ → retail_com sync (best-effort)."""
    try:
        src = os.path.join(_ROOT, 'amzn', 'logs')
        dst = os.path.expanduser(
            r'~\Documents\퀵오일\삼성전자\samsung_dx_retail_com\siel\logs')
        if not (os.path.isdir(src) and os.path.isdir(dst)):
            return
        for fname in os.listdir(src):
            sp = os.path.join(src, fname)
            if os.path.isfile(sp):
                shutil.copy2(sp, os.path.join(dst, fname))
    except Exception:
        pass


def _cleanup_large_artifacts(products: list[str]) -> None:
    """Best-effort cleanup. Collection must continue even if cleanup fails."""
    try:
        from cleanup_crawler_artifacts import (
            cleanup_amazon_artifacts,
            cleanup_disabled,
            retention_days_from_env,
        )
        if cleanup_disabled():
            print('[artifact_cleanup] skipped by SIEL_SKIP_ARTIFACT_CLEANUP', file=sys.stderr)
            return
        results = cleanup_amazon_artifacts(
            Path(_ROOT),
            products,
            days=retention_days_from_env(),
            apply=True,
        )
        for result in results:
            print(result.summary(), file=sys.stderr)
            for failure in result.failures[:10]:
                print(
                    f'[artifact_cleanup][warning] {result.scope} {failure}',
                    file=sys.stderr,
                )
    except Exception as exc:
        print(
            f'[artifact_cleanup][warning] cleanup failed; collection continues: '
            f'{type(exc).__name__}: {exc}',
            file=sys.stderr,
        )


def _make_dual(orig_emit):
    """emit monkey-patch: stdout + jsonl + listing cache + optional streaming INSERT."""
    def dual(rec):
        orig_emit(rec)
        _write_results(rec)
        _log_record_event(rec)
        stage = rec.get('stage')
        key = _rec_key(rec)
        if not key:
            return
        if stage == 'main':
            _main_cache.setdefault(key, rec)
        elif stage == 'main_status':
            previous = _main_cache.get(key)
            if (previous and rec.get('product') == 'ldy' and rec.get('sku_status') == 'Sponsored'
                    and previous.get('product') == 'ldy' and previous.get('batch_id') == rec.get('batch_id')):
                previous['sku_status'] = 'Sponsored'
        elif stage == 'bsr':
            _bsr_cache.setdefault(key, rec)
        elif stage == 'detail':
            if (_proven_detail_keys is not None and not rec.get("_error")
                    and (not rec.get("_detail_skip") or
                         (rec["_detail_skip"] == "asin_mismatch" and rec.get("redirect") is True))):
                _proven_detail_keys.add(key)
            if _streaming_enabled:
                _stream_insert(rec)
    return dual


def run_listing_capture(driver, product: str, stage: str,
                        max_rank: int, max_pages: int) -> list:
    L.init_logging(product, stage)
    L.init_progress(max_rank)
    captured: list = []
    seen_keys: set = set()
    stats = {'emitted': 0, 'with_id': 0, 'with_url': 0}
    missing_url_ranks: list = []
    duplicate_ranks: list = []
    stage_error = None
    rank_field = 'bsr_rank' if stage == 'bsr' else 'main_rank'
    original_emit = L.emit

    def capturing(rec):
        original_emit(rec)
        if rec.get('stage') == 'main_status':
            return
        stats['emitted'] += 1
        rank = rec.get(rank_field)
        u = rec.get('product_url') or ''
        asin = rec.get('asin') or D.asin_from_url(u)
        if asin:
            stats['with_id'] += 1
        if not u and asin:
            u = _canonical_url_from_asin(asin)
        if u:
            stats['with_url'] += 1
            captured.append(u)
        else:
            missing_url_ranks.append(rank)
        key = asin or _url_key(u)
        if key:
            if key in seen_keys:
                duplicate_ranks.append(rank)
            else:
                seen_keys.add(key)

    L.emit = capturing
    try:
        sels = L.load_selectors(L.SITE_ACCOUNT, stage, product)
        if not sels:
            L.emit({'_error': 'no selectors loaded',
                    'site': L.SITE_ACCOUNT, 'stage': f'{stage}_error',
                    'error_stage': stage, 'product': product})
            return captured
        batch_id = getattr(run_listing_capture, '_batch_id', None) or L.make_batch_id(stage, product)
        if stage == 'main':
            L.crawl_main(driver, product, sels, batch_id,
                         max_rank=max_rank, max_pages=max_pages)
        else:
            L.crawl_bsr(driver, product, sels, batch_id, max_rank=max_rank)
    except Exception as exc:
        stage_error = f'{type(exc).__name__}: {str(exc)[:240]}'
        try:
            L.emit({
                '_error': 'listing stage failed',
                'stage': f'{stage}_error',
                'error_stage': stage,
                'product': product,
                'message': stage_error,
            })
        except Exception:
            pass
    finally:
        L.emit = original_emit
        target_met = (len(seen_keys) >= max_rank) if max_rank else True
        original_emit({
            '_summary': 'listing stage summary',
            'stage': f'{stage}_summary',
            'summary_stage': stage,
            'product': product,
            'target_records': max_rank,
            'captured_urls': len(captured),
            'unique_records': len(seen_keys),
            'emitted_records': stats['emitted'],
            'target_met': target_met,
            'stage_error': stage_error,
        })
        print(
            f'[run] product={product} stage={stage} raw_summary '
            f'emitted={stats["emitted"]} id={stats["with_id"]} '
            f'url={stats["with_url"]} unique_keys={len(seen_keys)} '
            f'missing_url_ranks={missing_url_ranks[:20]} '
            f'duplicate_ranks={duplicate_ranks[:20]}',
            file=sys.stderr)
    return captured


def _list_chrome_pids() -> set:
    """Return current chrome.exe PIDs."""
    try:
        out = subprocess.run(
            ['tasklist', '/FI', 'IMAGENAME eq chrome.exe', '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=10)
        pids = set()
        for line in out.stdout.splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2:
                pid_s = parts[1].strip('"').strip()
                if pid_s.isdigit():
                    pids.add(int(pid_s))
        return pids
    except Exception:
        return set()


def _make_driver_tracked(headless: bool, page_load_strategy: str | None = None):
    """Track chrome.exe PIDs created by this crawler run."""
    before = _list_chrome_pids()
    drv = L.make_driver(headless=headless, page_load_strategy=page_load_strategy)
    try:
        drv.set_page_load_timeout(60)
        drv.set_script_timeout(30)
    except Exception:
        pass
    time.sleep(3)
    after = _list_chrome_pids()
    drv._amzn_chrome_pids = after - before
    print(f'[run] new driver chrome.exe PIDs tracked={sorted(drv._amzn_chrome_pids)}',
          file=sys.stderr)
    _run_log(
        f'new driver chrome.exe PIDs tracked={sorted(drv._amzn_chrome_pids)} '
        f'page_load_strategy={page_load_strategy or "normal"}'
    )
    return drv


def _hard_kill_driver(driver) -> None:
    """Close Selenium and force-kill Chrome processes that this driver started."""
    if driver is None:
        return
    _run_log('driver shutdown start')
    pids = set()
    try:
        pids.update(getattr(driver, '_amzn_chrome_pids', set()) or set())
    except Exception:
        pass
    try:
        sp = getattr(getattr(driver, 'service', None), 'process', None)
        if sp is not None and hasattr(sp, 'pid'):
            pids.add(sp.pid)
    except Exception:
        pass
    try:
        bpid = getattr(driver, 'browser_pid', None)
        if bpid is not None:
            pids.add(bpid)
    except Exception:
        pass
    try:
        driver.quit()
    except Exception:
        pass
    for pid in pids:
        try:
            subprocess.run(['taskkill', '/F', '/PID', str(pid), '/T'],
                           capture_output=True, timeout=5)
            _run_log(f'taskkill pid={pid}')
        except Exception:
            _run_log(f'taskkill failed pid={pid}: {traceback.format_exc()}', 'ERROR')


def run_detail(driver, product: str, urls: list, sleep_s: float, batch_id: str | None = None) -> int:
    _run_log(f'stage=detail product={product} start urls={len(urls)}')
    D.init_logging(product)
    D.init_progress(len(urls))
    sels = D.load_selectors(D.SITE_ACCOUNT, D.STAGE, product)
    batch_id = batch_id or D.make_batch_id(product)
    if not sels:
        _run_log(f'stage=detail product={product} no selectors loaded', 'ERROR')
        D.emit({'_error': 'no selectors loaded',
                'site': D.SITE_ACCOUNT, 'stage': D.STAGE,
                'product': product, 'batch_id': batch_id})
        return 0
    n = 0
    for u in urls:
        rec = D.crawl_detail(driver, product, u, sels, batch_id, listing_rec=_listing_rec_for_url(u))
        D.emit(rec)
        n += 1
        if sleep_s > 0:
            time.sleep(sleep_s)
    _run_log(f'stage=detail product={product} done records={n}')
    return n


def _bsr_expected_count(stage_max: int) -> int:
    return stage_max if stage_max and stage_max > 0 else 100


def _bsr_required_count(args, stage_max: int) -> int:
    expected = _bsr_expected_count(stage_max)
    return min(expected, max(1, args.bsr_min_rank))


def _bsr_page_load_strategies(args) -> list[str]:
    raw = getattr(args, 'bsr_page_load_strategies', '') or 'eager,none,eager'
    valid = {'normal', 'eager', 'none'}
    strategies = [s.strip().lower() for s in raw.split(',') if s.strip()]
    strategies = [s for s in strategies if s in valid]
    return strategies or ['eager', 'none', 'eager']


def run_bsr_capture_with_retries(product: str, args, stage_max: int) -> list:
    strategies = _bsr_page_load_strategies(args)
    attempts = max(1, args.bsr_retries + 1, len(strategies))
    expected = _bsr_expected_count(stage_max)
    required = _bsr_required_count(args, stage_max)
    best_urls: list = []
    for attempt in range(1, attempts + 1):
        strategy = strategies[(attempt - 1) % len(strategies)]
        _run_log(
            f'stage=bsr product={product} isolated driver start '
            f'attempt={attempt}/{attempts} required={required} expected={expected} '
            f'page_load_strategy={strategy}'
        )
        listing_driver = _make_driver_tracked(args.headless, page_load_strategy=strategy)
        try:
            urls = run_listing_capture(listing_driver, product, 'bsr',
                                       stage_max, args.max_pages)
        finally:
            _hard_kill_driver(listing_driver)
            _run_log(
                f'stage=bsr product={product} isolated driver closed '
                f'attempt={attempt}/{attempts}'
            )

        if len(urls) > len(best_urls):
            best_urls = urls
        if len(urls) >= required:
            return urls

        _run_log(
            f'stage=bsr product={product} retry_needed '
            f'attempt={attempt}/{attempts} captured={len(urls)} '
            f'required={required} expected={expected}',
            'WARNING',
        )
        if attempt < attempts:
            time.sleep(min(10, 2 * attempt))
    return best_urls


def _send_product_email_report(product: str, jsonl_path: str | None) -> None:
    """product 별 jsonl 을 읽어 이메일 리포트 발송. 실패해도 run 진행."""
    if not jsonl_path:
        return
    try:
        from amzn import email_report as ER
        if hasattr(ER, 'build_email_report_with_severity'):
            body, severity = ER.build_email_report_with_severity(product, jsonl_path)
        else:
            body, has_warn = ER.build_email_report(product, jsonl_path)
            severity = 'warning' if has_warn else 'ok'
        try:
            txt_path = os.path.splitext(jsonl_path)[0] + '.email.txt'
            with open(txt_path, 'w', encoding='utf-8') as f:
                f.write(body)
        except Exception as e:
            print(f'[run.py] email_report write failed: {type(e).__name__}: {e}', file=sys.stderr)
            _run_log(f'email_report write failed: {type(e).__name__}: {e}', 'ERROR')
        subject = f'[SIEL] AMZN {product.upper()} crawling report'
        if severity == 'sos':
            subject = 'SOS ' + subject
        elif severity == 'warning':
            subject = 'WARNING ' + subject
        _run_log(f'email_report severity={severity} subject={subject}')
        _sent, em_lines = ER.send_email_report(subject, body)
        for ln in em_lines:
            print(ln, file=sys.stderr)
            _run_log(ln, 'ERROR' if 'failed' in ln.lower() else 'INFO')
    except Exception as e:
        print(f'[run.py] email_report failed: {type(e).__name__}: {e}', file=sys.stderr)
        _run_log(f'email_report failed: {type(e).__name__}: {e}', 'ERROR')


def _run_one_product(driver, product: str, args):
    """단일 product 의 main/bsr/detail 처리 — driver 공유, cache reset, jsonl/INSERT 별개."""
    global _proven_detail_keys, _committed_rows
    product_batch_id = L.make_batch_id('run', product)
    dry_run = os.getenv("SIEL_INSERT_DRY_RUN", "").strip().lower() in {"1", "true", "yes", "y"}
    full = (not dry_run and set(args.stages) == {"main", "bsr", "detail"} and not args.no_auto_insert
            and args.max_detail is None and args.max_rank == 300
            and args.bsr_max_rank == 100 and args.max_pages == 30)
    kst = timezone(timedelta(hours=9))
    with collection_attempt("SIEL", product, "Amazon", datetime.now(kst).date(),
                            product_batch_id, enabled=full) as attempt:
        _proven_detail_keys = set() if attempt.root else None
        _committed_rows = {} if attempt.root and args.streaming_insert else None
        try:
            return _collect_product(driver, product, args, product_batch_id, attempt)
        finally:
            _proven_detail_keys = None
            _committed_rows = None


def _collect_product(driver, product, args, product_batch_id, attempt):
    _reset_caches()
    _setup_results(product)
    _run_log(f'product={product} start stages={args.stages}')
    captured: list = []
    seen = set()
    fatal_run_error = False
    expected_count = None
    main_complete = False
    active_driver = driver
    try:
        for stage in args.stages:
            _run_log(f'stage={stage} product={product} start')
            if stage in ('main', 'bsr'):
                stage_max = args.max_rank if stage == 'main' else args.bsr_max_rank
                run_listing_capture._batch_id = product_batch_id
                if stage == 'bsr':
                    if active_driver is not None:
                        _run_log(
                            f'stage=bsr product={product} closing shared driver '
                            'before isolated BSR capture'
                        )
                        _hard_kill_driver(active_driver)
                        active_driver = None
                    urls = run_bsr_capture_with_retries(product, args, stage_max)
                    required = _bsr_required_count(args, stage_max)
                    expected = _bsr_expected_count(stage_max)
                    if len(urls) < required:
                        message = (
                            f'BSR target not met: captured={len(urls)} '
                            f'required={required} expected={expected}'
                        )
                        D.emit({
                            '_error': 'bsr target not met',
                            'stage': 'bsr',
                            'product': product,
                            'message': message,
                            'captured': len(urls),
                            'required': required,
                            'expected': expected,
                        })
                        raise RuntimeError(message)
                else:
                    if active_driver is None:
                        _run_log(
                            f'stage={stage} product={product} starting fresh shared driver'
                        )
                        active_driver = _make_driver_tracked(args.headless)
                    urls = run_listing_capture(active_driver, product, stage,
                                               stage_max, args.max_pages)
                if stage == 'main':
                    main_complete = len(urls) >= args.max_rank
                added = 0
                for u in urls:
                    key = D.asin_from_url(u or '') or _url_key(u)
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    captured.append(u)
                    added += 1
                print(f'[run] product={product} stage={stage} captured={len(urls)} unique_added={added} total={len(captured)}',
                      file=sys.stderr)
                _run_log(
                    f'stage={stage} product={product} captured={len(urls)} '
                    f'unique_added={added} total={len(captured)}'
                )
            else:  # detail
                use_urls = captured if args.max_detail is None else captured[:args.max_detail]
                if not use_urls:
                    _run_log(f'stage=detail product={product} no product_urls captured', 'WARNING')
                    D.emit({'_warn': 'no product_urls captured', 'product': product})
                    continue
                if active_driver is None:
                    _run_log(
                        f'stage=detail product={product} starting fresh driver after BSR'
                    )
                    active_driver = _make_driver_tracked(args.headless)
                print(f'[run] product={product} stage=detail processing={len(use_urls)}',
                      file=sys.stderr)
                _run_log(f'stage=detail product={product} processing={len(use_urls)}')
                read = run_detail(active_driver, product, use_urls, args.detail_sleep, product_batch_id)
                if read == len(use_urls):
                    expected_count = read
        if (attempt.root and main_complete and expected_count and _proven_detail_keys == seen
                and _committed_rows is not None and set(_committed_rows) == seen):
            from insert_test_retail_com import committed_scope_counts

            counts = committed_scope_counts(_db_conn, f"dx_siel_{product}_retail_com", list(_committed_rows.values()))
            if counts and counts[1] == product_batch_id:
                attempt.committed(*counts)
    except Exception as exc:
        fatal_run_error = True
        _run_log(f'product={product} failed: {type(exc).__name__}: {exc}', 'ERROR')
        _run_log(traceback.format_exc(), 'ERROR')
        try:
            D.emit({
                '_error': 'product run failed',
                'stage': 'run_error',
                'product': product,
                'message': repr(exc),
            })
        except Exception:
            pass
        raise
    finally:
        try:
            delattr(run_listing_capture, '_batch_id')
        except AttributeError:
            pass
        results_path_snapshot = _results_path
        _close_results()
        if fatal_run_error:
            _run_log(f'auto_insert skipped product={product} because product run failed', 'ERROR')
        elif not getattr(args, 'no_auto_insert', False) and not getattr(args, 'streaming_insert', False):
            receipt = ({'attempt': attempt, 'expected_count': expected_count}
                       if attempt.root and main_complete and expected_count and _proven_detail_keys == seen else {})
            insert_summary = _auto_insert(results_path_snapshot, **receipt)
            if insert_summary:
                _append_results_record(results_path_snapshot, insert_summary)
        if getattr(args, 'email_report', False):
            _send_product_email_report(product, results_path_snapshot)
    return active_driver


def main() -> int:
    ap = argparse.ArgumentParser(description='Amazon.In 통합 크롤러')
    ap.add_argument('--product', nargs='+', required=True,
                    choices=['hhp', 'tv', 'ref', 'ldy'],
                    help='1개 이상 — 여러 개 주면 driver 공유하며 순차 처리')
    ap.add_argument('--stages', nargs='+',
                    default=['main', 'bsr', 'detail'],
                    choices=['main', 'bsr', 'detail'],
                    help='default: main bsr detail')
    ap.add_argument('--max-rank', type=int, default=300,
                    help='main 단계 max rank (default 300)')
    ap.add_argument('--bsr-max-rank', type=int, default=100,
                    help='bsr 단계 max rank cap (default 100)')
    ap.add_argument('--bsr-retries', type=int, default=2,
                    help='retry BSR with a fresh isolated driver when captured rows are below target')
    ap.add_argument('--bsr-min-rank', type=int, default=97,
                    help='minimum successful BSR rows before detail/insert can continue (default 97)')
    ap.add_argument('--bsr-page-load-strategies', default='eager,none,eager',
                    help='comma-separated BSR pageLoadStrategy retry order (default eager,none,eager)')
    ap.add_argument('--max-pages', type=int, default=30)
    ap.add_argument('--max-detail', type=int, default=None,
                    help='detail 단계 처리 URL 수 제한 (default 무제한)')
    ap.add_argument('--detail-sleep', type=float, default=2.0)
    ap.add_argument('--headless', action='store_true')
    ap.add_argument('--no-auto-insert', action='store_true',
                    help='disable post-crawl batch INSERT (jsonl only)')
    ap.add_argument('--streaming-insert', action='store_true',
                    help='insert each detail row while crawling (legacy; can block crawler on DB/VPN waits)')
    ap.add_argument('--email-report', action='store_true',
                    help='product 별 크롤링 리포트 이메일 발송 (config.EMAIL_CONFIG). '
                         'final_sku_price>=original_sku_price, sku null, redirect=true URL 포함')
    args = ap.parse_args()

    # 각 Amazon 인스턴스의 해당 제품 대용량 HTML/JSONL만 72시간 보존.
    # 실패해도 기존 수집은 중단하지 않는다.
    _cleanup_large_artifacts(args.product)

    # dual emit (stdout + jsonl + streaming INSERT) — emit monkey-patch 1번만
    L.emit = _make_dual(L.emit)
    D.emit = _make_dual(D.emit)
    _prevent_windows_sleep()

    if args.streaming_insert and not args.no_auto_insert:
        _setup_db()

    driver = _make_driver_tracked(args.headless)
    try:
        for product in args.product:
            print(f'\n=== [run] starting product={product} ===\n', file=sys.stderr)
            try:
                driver = _run_one_product(driver, product, args)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                _run_log(f'outer product failure product={product}', 'ERROR')
                _run_log(traceback.format_exc(), 'ERROR')
                _hard_kill_driver(driver)
                driver = _make_driver_tracked(args.headless)
                _run_log(f'product={product} failed; driver restarted; continuing next product', 'ERROR')
                print(f'[run] product={product} failed — 다음 product 진행', file=sys.stderr)
        return 0
    finally:
        _hard_kill_driver(driver)
        _close_results()
        _close_db()
        _clear_windows_sleep_prevention()
        _sync_logs_to_retail_com()


if __name__ == '__main__':
    sys.exit(main())
