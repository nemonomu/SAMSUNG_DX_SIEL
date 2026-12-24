"""Preserve a sponsored LDY listing seen after the same organic ASIN."""
import io
import json
import os
import sys
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, Mock, mock_open, patch

from test_amazon_listing_quantity import LISTING
from test_amazon_savings import ITR, ROOT, load_source


def runner_module():
    amzn = types.ModuleType('amzn')
    amzn.listing = LISTING
    amzn.detail = types.ModuleType('amzn.detail')
    with patch.dict(sys.modules, {'amzn': amzn}), patch.dict(os.environ, {'AMZN_AUTO_APPLY_SQL': '0'}):
        return load_source('_sponsored_run', ROOT / 'amzn/run.py')


class AmazonLdySponsoredTests(unittest.TestCase):
    def test_duplicate_sponsored_reaches_stream_and_batch_without_extra_product(self):
        runner = runner_module()
        driver = Mock()
        driver.find_elements.side_effect = [[Mock()], [Mock()]]
        driver.execute_script.return_value = []
        records = [
            {'asin': 'B0BS6RFKKL', 'sku_status': None},
            {'asin': 'B0BS6RFKKL', 'sku_status': 'Sponsored'},
        ]
        written = []
        runner.run_listing_capture._batch_id = 'batch'
        with patch.object(LISTING, 'extract_card', side_effect=records), \
                patch.object(LISTING, 'load_page', return_value=True), \
                patch.object(LISTING, 'scroll_to_bottom'), patch.object(LISTING, 'maybe_save_html'), \
                patch.object(LISTING, 'init_logging'), patch.object(LISTING, 'init_progress'), \
                patch.object(LISTING, 'load_selectors', return_value={'base_container': {'xpath': '//card'}}), \
                patch.object(LISTING.time, 'sleep'), \
                patch.object(runner, '_write_results', side_effect=lambda r: written.append(json.loads(json.dumps(r)))), \
                patch.object(LISTING, 'emit', runner._make_dual(lambda r: None)), \
                redirect_stderr(io.StringIO()):
            urls = runner.run_listing_capture(driver, 'ldy', 'main', 10, 2)
        self.assertEqual(urls, ['https://www.amazon.in/dp/B0BS6RFKKL'])
        self.assertEqual(runner._main_cache['B0BS6RFKKL']['sku_status'], 'Sponsored')
        self.assertEqual(ITR.make_row(runner._main_cache['B0BS6RFKKL'], None, {})['sku_status'], 'Sponsored')

        source = '\n'.join(json.dumps(row) for row in written)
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
            self.assertEqual(ITR.main(), 0)
        self.assertEqual(batch.call_count, 2)
        for call in batch.call_args_list:
            rows = call.args[2]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['sku_status'], 'Sponsored')

    def test_organic_duplicate_does_not_become_sponsored(self):
        runner = runner_module()
        driver = Mock()
        driver.find_elements.side_effect = [[Mock()], [Mock()]]
        driver.execute_script.return_value = []
        written = []
        with patch.object(LISTING, 'extract_card', side_effect=[
                    {'asin': 'B0BS6RFKKL', 'sku_status': None},
                    {'asin': 'B0BS6RFKKL', 'sku_status': None}]), \
                patch.object(LISTING, 'load_page', return_value=True), \
                patch.object(LISTING, 'scroll_to_bottom'), patch.object(LISTING, 'maybe_save_html'), \
                patch.object(LISTING.time, 'sleep'), \
                patch.object(runner, '_write_results', side_effect=lambda r: written.append(dict(r))), \
                patch.object(LISTING, 'emit', runner._make_dual(lambda r: None)):
            count = LISTING.crawl_main(driver, 'ldy', {'base_container': {'xpath': '//card'}}, 'batch', 10, 2)
        self.assertEqual(count, 1)
        self.assertEqual(len(written), 1)
        self.assertIsNone(runner._main_cache['B0BS6RFKKL']['sku_status'])

    def test_status_from_another_batch_does_not_change_cache(self):
        runner = runner_module()
        emit = runner._make_dual(lambda r: None)
        emit({'stage': 'main', 'product': 'ldy', 'batch_id': 'first',
              'asin': 'B0BS6RFKKL', 'sku_status': None})
        emit({'stage': 'main_status', 'product': 'ldy', 'batch_id': 'second',
              'asin': 'B0BS6RFKKL', 'sku_status': 'Sponsored'})
        self.assertIsNone(runner._main_cache['B0BS6RFKKL']['sku_status'])


if __name__ == '__main__':
    unittest.main()
