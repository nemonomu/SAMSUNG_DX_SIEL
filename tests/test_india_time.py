"""Exercise both JSONL writers without touching DB credentials or a retailer."""
import io
import json
import sys
import types
from contextlib import redirect_stderr
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock, mock_open, patch

from test_amazon_savings import ITR, ROOT, listing, load_source

sys.path.insert(0, str(ROOT / "fpkt_api"))
import ops_test as ops


class SundayUTC(datetime):
    @classmethod
    def now(cls, tz=None):
        utc = cls(2026, 12, 13, 18, 35, tzinfo=timezone.utc)
        return utc.astimezone(tz) if tz else utc.replace(tzinfo=None)


def test_india_date_week_and_batch_at_utc_sunday_boundary():
    uc = types.ModuleType('undetected_chromedriver')
    uc.Chrome = type('ChromeStub', (), {})
    with patch.dict(sys.modules, {'config': ITR.config, 'undetected_chromedriver': uc,
                                  'psycopg2': ITR.psycopg2, 'psycopg2.extras': ITR.psycopg2.extras}):
        amazon_listing = load_source('_ist_listing', ROOT / 'amzn/listing.py')
        amazon_detail = load_source('_ist_detail', ROOT / 'amzn/detail.py')
    with patch.object(amazon_listing, 'datetime', SundayUTC), \
            patch.object(amazon_detail, 'datetime', SundayUTC), \
            patch.object(ops, 'datetime', SundayUTC):
        assert amazon_listing.make_batch_id('main', 'tv') == 'a_20261214_000500'
        assert amazon_detail.make_batch_id('tv') == 'a_20261214_000500'
        assert ops.schema_batch_id(ops.now_crawl(), True) == 'f_20261214_000500'
        assert amazon_listing.now_server_ts() == amazon_detail.now_server_ts() == ops.crawl_ts()
        assert ops.crawl_ts() == '2026-12-14 00:05:00'
        assert ITR.calendar_week_iso(ops.crawl_ts()) == 'w51'


def test_writer_timezone_and_both_table_inputs():
    stamp = '2026-12-15 20:30:00'
    item = {'product_id': 'TEST123', 'product_url': 'https://www.flipkart.com/item?pid=TEST123',
            'product_name': 'TV', 'crawl_datetime': stamp}
    _, _, api_rows = ops.build_schema_outputs(
        'tv', [], [item], [], [], stamp, 'f_20261215_203000')
    api = api_rows[0]
    assert api['_crawl_timezone'] == 'Asia/Kolkata'
    older_api = {k: v for k, v in api.items() if k != '_crawl_timezone'}
    legacy = {k: v for k, v in older_api.items() if k != '_preserve_listing_rank'}
    amazon = listing(stage='main', crawl_datetime=stamp)
    base = {'options': '-c search_path=dx_siel'}
    for row, india in ((amazon, True), (api, True), (older_api, True), (legacy, False)):
        conn, batch = MagicMock(), Mock()
        with patch.object(ITR.config, 'DB_CONFIG', base, create=True), \
                patch.object(ITR.psycopg2, 'connect', return_value=conn, create=True) as connect, \
                patch.object(ITR.psycopg2.extras, 'execute_batch', batch, create=True), \
                patch.object(ITR.siel_item_mst, 'fill_from_mst', return_value=0, create=True), \
                patch.object(ITR.siel_item_mst, 'upsert_item_mst_batch', return_value=0, create=True), \
                patch.object(ITR.os.path, 'exists', return_value=True), \
                patch('builtins.open', mock_open(read_data=json.dumps(row))), \
                patch.object(sys, 'argv', ['insert_test_retail_com.py', 'sample.jsonl', '0', '--dry-run']), \
                redirect_stderr(io.StringIO()):
            assert ITR.main() == 0
        options = connect.call_args.kwargs['options']
        assert ('-c timezone=Asia/Kolkata' in options) is india
        assert '-c search_path=dx_siel' in options
        assert base == {'options': '-c search_path=dx_siel'}
        assert batch.call_count == 2
        for call in batch.call_args_list:
            assert call.args[2][0]['crawl_datetime'] == stamp
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()
