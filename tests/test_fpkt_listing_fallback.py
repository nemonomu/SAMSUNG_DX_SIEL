"""Offline coverage of preview and DB-writer listing fallback boundaries."""
from __future__ import annotations

import sys
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, Mock, mock_open, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'fpkt_api'))

from test_amazon_savings import ITR
import ops_test as ops
from fpkt_merge import listing_value

DATE = '2026-12-24 01:30:00'
FIELDS = ('sku_popularity', 'available_quantity_for_purchase')


def row(pid, **changes):
    result = {'product_id': pid, 'product_url': f'https://www.flipkart.com/item/p/abc?pid={pid}&lid=LID123',
              'product_name': 'TV', 'crawl_datetime': DATE, 'rank': 1}
    result.update(changes)
    return result


def outputs(main, bsr):
    retail, product_list, jsonl = ops.build_schema_outputs(
        'tv', [main] if main else [], [bsr] if bsr else [], [], [], DATE, 'f_20261224_013000')
    stages = {entry['stage']: entry for entry in jsonl}
    writer_retail = ITR.make_row(stages.get('main'), stages.get('bsr'), {})
    writer_listing = ITR.make_row_listing(stages.get('main'), stages.get('bsr'))
    return retail, product_list, writer_retail, writer_listing


def test_values_and_sources_match_preview_and_db_writer():
    cases = [
        ('main', 'bsr', 'main'), ('main', None, 'main'),
        (None, 'bsr', 'bsr'), (' ', 'bsr', 'bsr'),
        (None, None, None), ('same', 'same', 'same'),
    ]
    for field in FIELDS:
        for main_value, bsr_value, expected in cases:
            main = row('TVS123', **{field: main_value})
            bsr = row('TVS123', product_url='https://www.flipkart.com/other?pid=TVS123&lid=LID123&sort=popular',
                      **{field: bsr_value})
            retail, product_list, writer_retail, writer_listing = outputs(main, bsr)
            for item in (retail[0], product_list[0], writer_retail, writer_listing):
                assert item[field] == expected, (field, main_value, bsr_value, item)


def test_single_listing_with_verified_item_is_retained():
    for field in FIELDS:
        for main, bsr in ((row('TVS123', **{field: 'value'}), None),
                          (None, row('TVS123', **{field: 'value'}))):
            retail, product_list, writer_retail, writer_listing = outputs(main, bsr)
            assert len(retail) == len(product_list) == 1
            for item in (retail[0], product_list[0], writer_retail, writer_listing):
                assert item[field] == 'value'


def test_invalid_identity_blocks_cross_page_copy():
    for field in FIELDS:
        main = row('TVS123', **{field: None})
        for bsr in (
            row('TVS456', **{field: 'bsr'}),
            row('TVS123', product_url='https://www.flipkart.com/item', **{field: 'bsr'}),
            row('TVS456', product_url='https://www.flipkart.com/item?pid=TVS123', **{field: 'bsr'}),
            row('TVS123', product_url='https://www.flipkart.com/item?pid=TVS123&pid=TVS456', **{field: 'bsr'}),
        ):
            value, source = listing_value(main, bsr, field)
            assert value is None and source == 'identity_blocked'
            writer_main = ops.listing_schema_record(main, 'tv', 'main', DATE, 'batch')
            writer_bsr = ops.listing_schema_record(bsr, 'tv', 'bsr', DATE, 'batch')
            assert ITR.make_row(writer_main, writer_bsr, {})[field] is None
            assert ITR.make_row_listing(writer_main, writer_bsr)[field] is None
        retail, product_list, _ = ops.build_schema_outputs('tv', [main], [row('TVS456', **{field: 'bsr'})], [], [], DATE, 'batch')
        assert len(retail) == len(product_list) == 2


def test_original_product_id_conflict_is_preserved_for_db_writer():
    main = row('TVS123', sku_popularity=None)
    bsr = row('WRONG', product_url='https://www.flipkart.com/item?pid=TVS123', sku_popularity='Bestseller')
    retail, listing, db_retail, db_listing = outputs(main, bsr)
    assert all(r['sku_popularity'] is None for r in (retail[0], listing[0], db_retail, db_listing))
    assert ops.listing_fallback_summary([main], [bsr])['identity_blocked'] == 1


def test_observed_december_cases_and_fallback_counts():
    fixtures = [
        ('TVSHMHKP5GFWZFAZ', 'sku_popularity', 'Bestseller', 'Z6EXGH', 'Z6EXGH', 'Bestseller'),
        ('TVSHM44HUBRAPYGV', 'sku_popularity', 'Bestseller', 'OGZOXC', 'OGZOXC', 'Bestseller'),
        ('TVSHMH5GTEE83U68', 'available_quantity_for_purchase', 'Only 1 left', 'GXPYWC', 'JBOG9E', 'Only 1 left'),
        ('TVSHGNZ59QEPSKEY', 'available_quantity_for_purchase', 'Only 4 left', '06ATSI', '06ATSI', 'Only 4 left'),
    ]
    mains, bsrs = [], []
    for pid, field, value, main_lid, bsr_lid, expected in fixtures:
        def url(lid):
            return f'https://www.flipkart.com/item?pid={pid}&lid=LST{pid}{lid}'
        main, bsr = row(pid, product_url=url(main_lid)), row(pid, product_url=url(bsr_lid), **{field: value})
        mains.append(main)
        bsrs.append(bsr)
        retail, product_list, writer_retail, writer_listing = outputs(main, bsr)
        assert all(r[field] == expected for r in (retail[0], product_list[0], writer_retail, writer_listing))
    summary = ops.listing_fallback_summary(mains, bsrs)
    assert summary['sku_popularity'] == 2
    assert summary['available_quantity_for_purchase'] == 2
    assert summary['bsr_different_listing'] == 1
    assert summary['identity_blocked'] == 0
    events = ops.listing_fallback_events(mains, bsrs)
    samsung = next(e for e in events if e['item'] == 'TVSHMH5GTEE83U68')
    assert samsung['source'] == 'bsr'
    assert samsung['main_listing_id'].endswith('GXPYWC')
    assert samsung['bsr_listing_id'].endswith('JBOG9E')


def test_url_tag_inference_and_detail_fallback_are_consistent():
    main = row('TVS123', sku_popularity=' ')
    bsr = row('TVS123', product_url='https://www.flipkart.com/item?pid=TVS123&spotlightTagId=default_BestsellerId_x')
    retail, listing, db_retail, db_listing = outputs(main, bsr)
    assert all(r['sku_popularity'] == 'Bestseller' for r in (retail[0], listing[0], db_retail, db_listing))
    writer_main = ops.listing_schema_record(main, 'tv', 'main', DATE, 'batch')
    detail = {'sku_popularity': 'detail', 'source_url': main['product_url'], '_identity_verified_pid': 'TVS123'}
    assert ITR.make_row(writer_main, None, detail)['sku_popularity'] is None
    assert ITR.make_row_listing(writer_main, None, {'sku_popularity': 'detail'})['sku_popularity'] is None


def test_real_batch_writer_receives_fallback_in_both_table_inserts():
    main = row('TVS123')
    bsr = row('TVS123', sku_popularity='Bestseller', available_quantity_for_purchase='Only 1 left')
    _, _, records = ops.build_schema_outputs('tv', [main], [bsr], [], [], DATE, 'f_20261224_013000')
    source = '\n'.join(json.dumps(record) for record in records)
    conn, batch = MagicMock(), Mock()
    with patch.object(ITR.config, 'DB_CONFIG', {}, create=True), \
            patch.object(ITR.psycopg2, 'connect', Mock(return_value=conn), create=True), \
            patch.object(ITR.psycopg2.extras, 'execute_batch', batch, create=True), \
            patch.object(ITR.siel_item_mst, 'fill_from_mst', Mock(return_value=0), create=True), \
            patch.object(ITR.siel_item_mst, 'upsert_item_mst_batch', Mock(return_value=0), create=True), \
            patch.object(ITR.os.path, 'exists', return_value=True), \
            patch.dict(ITR.os.environ, {'SIEL_INSERT_DRY_RUN': '0'}), \
            patch('builtins.open', mock_open(read_data=source)), \
            patch.object(sys, 'argv', ['insert_test_retail_com.py', 'synthetic.jsonl', '0']), \
            redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert ITR.main() == 0
    assert batch.call_count == 2
    tables = set()
    for call in batch.call_args_list:
        sql, rows = call.args[1:3]
        tables.add(sql.split()[2])
        assert rows[0]['sku_popularity'] == 'Bestseller'
        assert rows[0]['available_quantity_for_purchase'] == 'Only 1 left'
    assert tables == {'dx_siel_tv_retail_com', 'dx_siel_tv_product_list'}
