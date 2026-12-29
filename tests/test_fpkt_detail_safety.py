"""Offline, fail-closed product identity and redirect regressions."""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, Mock, mock_open, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'fpkt_api'))

import ops_test as ops
from detail_safety import (UnsafeDetailError, fetch_json_no_redirect, request_without_redirect,
                           verify_api_product, verify_html_product)
from fpkt_merge import listing_value
from test_fpkt_listing_fallback import DATE, ITR, outputs, row


def response(pid, slots=()):
    return {'RESPONSE': {'pageData': {'pageContext': {'productId': pid}}, 'slots': list(slots)}}


class DetailSafetyTests(unittest.TestCase):
    def test_http_redirect_targets_are_never_requested(self):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(int(self.path[1:]) if self.path != '/dest' else 200)
                if self.path != '/dest':
                    self.send_header('Location', '/dest')
                self.end_headers()

            def do_POST(self):
                # Drain the request before closing so Windows sends the redirect, not a reset.
                self.rfile.read(int(self.headers['Content-Length']))
                self.do_GET()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status, method='GET'):
                with self.assertRaises(UnsafeDetailError):
                    request_without_redirect(f'{base}/{status}', {})
            with self.subTest(status=status, method='POST'):
                with self.assertRaises(UnsafeDetailError):
                    fetch_json_no_redirect(f'{base}/{status}', {}, {'pageUri': '/item'})
        self.assertNotIn('/dest', hits)
        self.assertEqual(len(hits), 10)

    def test_target_identity_is_required_and_recommendations_do_not_prove_it(self):
        recommendation = {'widget': {'type': 'PRODUCT_SUMMARY', 'data': {'products': [
            {'productInfo': {'value': {'id': 'TARGET'}}}]}}}
        with self.assertRaises(UnsafeDetailError):
            verify_api_product({'RESPONSE': {'slots': [recommendation]}}, 'TARGET')
        with self.assertRaises(UnsafeDetailError):
            verify_api_product(response('OTHER', [recommendation]), 'TARGET')
        self.assertEqual(verify_api_product(response('TARGET', [recommendation]), 'TARGET'), 'TARGET')
        redirected = response('TARGET')
        redirected['RESPONSE']['pageData']['redirectUrl'] = '/different-product'
        with self.assertRaises(UnsafeDetailError):
            verify_api_product(redirected, 'TARGET')
        with self.assertRaises(UnsafeDetailError):
            verify_html_product({'sku': 'OTHER'}, 'TARGET')
        with self.assertRaises(UnsafeDetailError):
            verify_html_product({}, 'TARGET')

    def test_html_redirect_retries_only_the_original_url_twice(self):
        url = 'https://www.flipkart.com/item?pid=TARGET'
        with patch.object(ops, 'request_without_redirect', side_effect=UnsafeDetailError('redirect')) as fetch:
            with self.assertRaises(UnsafeDetailError):
                ops.html_detail_with_retries(url, {}, 10)
        self.assertEqual(fetch.call_count, 3)
        self.assertTrue(all(call.args[0] == url for call in fetch.call_args_list))

    def test_unrelated_recommendation_fields_are_not_used_as_target_details(self):
        rec = {'widget': {'viewType': 'pp_reco_pmu_horizontal_scrollable_ads', 'data': {
            'prependingText': 'WRONG NAME', 'rating': 5, 'reviewText': '9,999 Ratings & 200 Reviews'}}}
        foreign = {'widget': {'viewType': 'unknown', 'data': {
            'parentProduct': {'value': {'id': 'OTHER'}}, 'prependingText': 'WRONG OTHER'}}}
        target = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_PRODUCT_TITLE',
                             'tracking': {'productId': 'TARGET'}, 'data': {}}}
        with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [rec, target])):
            detail, _ = ops.detail_from_api_with_retries(
                Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
        self.assertIsNone(detail['retailer_sku_name'])
        self.assertIsNone(detail['star_rating'])
        self.assertEqual(detail['_identity_verified_pid'], 'TARGET')
        with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [foreign])):
            with self.assertRaises(UnsafeDetailError):
                ops.detail_from_api_with_retries(Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')

    def test_unknown_and_conflicting_slots_cannot_supply_target_fields(self):
        good = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_PRODUCT_TITLE',
                           'tracking': {'productId': 'TARGET'}, 'data': {'dlsData': {
                               'customEllipsisData_0': {'value': {'prependingText': 'TARGET NAME'}}}}}}
        unknown = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'UNKNOWN',
                              'tracking': {'productId': 'TARGET'}, 'data': {
                                  'productId': 'OTHER', 'prependingText': 'OTHER NAME',
                                  'rating': 5, 'reviewText': '999 Ratings & 200 Reviews'}}}
        conflict = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_PRODUCT_TITLE',
                               'tracking': {'productId': 'TARGET'}, 'data': {
                                   'productId': 'OTHER', 'prependingText': 'OTHER NAME'}}}
        payload = response('TARGET', [unknown, conflict, good])
        payload['RESPONSE']['pageData']['prependingText'] = 'WRONG METADATA NAME'
        with patch.object(ops, 'detail_api_response', return_value=payload):
            detail, _ = ops.detail_from_api_with_retries(
                Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
        self.assertEqual(detail['retailer_sku_name'], 'TARGET NAME')
        self.assertIsNone(detail['star_rating'])
        self.assertIsNone(detail['count_of_reviews'])
        self.assertEqual(detail['_identity_verified_pid'], 'TARGET')

    def test_unidentified_nested_product_cannot_supply_target_name(self):
        slot = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_PRODUCT_TITLE',
                           'tracking': {'productId': 'TARGET'}, 'data': {
                               'productId': 'TARGET',
                               'nested_foreign': {'prependingText': 'OTHER PRODUCT'}}}}
        with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [slot])):
            try:
                detail, _ = ops.detail_from_api_with_retries(
                    Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
            except UnsafeDetailError:
                return
        self.assertNotEqual(detail.get('retailer_sku_name'), 'OTHER PRODUCT')

    def test_actual_observed_field_paths_ignore_unrelated_nested_values(self):
        def widget(name, data, pid='TARGET'):
            return {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': name,
                               'tracking': {'productId': pid}, 'data': {'dlsData': data}}}
        payload = response('TARGET', [
            widget('ATLAS_PRODUCT_TITLE', {
                'unrelated': {'value': {'prependingText': 'OTHER PRODUCT'}},
                'customEllipsisData_0': {'value': {'prependingText': 'TARGET PRODUCT',
                                                   'nested': {'prependingText': 'OTHER'}}}}),
            widget('ATLAS_RATING_INLINE_SLIDER_WITHOUT_SPOTLIGHT', {
                'noise': {'value': {'rating': 1, 'reviewText': '1 Ratings & 999 Reviews'}},
                'ratingData_0': {'value': {'rating': 4.4, 'reviewText': '| 91,272'}}}),
            widget('ATLAS_PRODUCT_PRICING_SUMMARY_WITH_EMI', {
                'unrelated': {'value': {'prependingText': 'OTHER', 'text': '₹1,000'}},
                'price_description_1': {'value': {
                    'label_2': {'value': {'UNLOCKED': {'value': {'text': '₹32,250'}},
                                           'LOCKED': {'value': {'text': '₹32,250'}}}},
                    'label_1': {'value': {'text': '39,900'}},
                    'label_0': {'value': {'UNLOCKED': {'value': {'text': '19%'}}}},
                    'nested_foreign': {'value': {'text': '₹999,999'}}}}}),
        ])
        with patch.object(ops, 'detail_api_response', return_value=payload):
            detail, _ = ops.detail_from_api_with_retries(
                Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
        self.assertEqual(detail['retailer_sku_name'], 'TARGET PRODUCT')
        self.assertEqual(detail['star_rating'], 4.4)
        self.assertEqual(detail['count_of_star_ratings'], 91272)
        self.assertEqual(detail['final_sku_price'], 32250)
        self.assertEqual(detail['original_sku_price'], 39900)
        self.assertIsNone(detail['count_of_reviews'])

    def test_foreign_review_inside_unknown_field_is_ignored(self):
        target = {'customEllipsisData_0': {'value': {'prependingText': 'target review',
                                                    'nested_foreign': {'prependingText': 'wrong'}}},
                  'RatingStarsData_0': {'value': {'rating': 4}},
                  'likeDislikeData_0': {'value': {'reviewId': '1'}}}
        slot = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_ASPECT_REVIEWS',
                           'tracking': {'productId': 'TARGET'}, 'data': {'dlsData': {
                               'gridData_0': {'value': [{'value': target}]},
                               'foreign': {'rating': 5, 'text': 'wrong', 'id': 'foreign'}}}}}
        payload = {'RESPONSE': {'pageData': {'pageContext': {}}, 'slots': [slot]}}
        with patch.object(ops, 'page_fetch_curl_commands', return_value=[(0, 'https://example.test', '{}', {})]), \
                patch.object(ops, 'fetch_json_no_redirect', return_value=payload):
            rows = ops.review_for_product(Path('.'), 'https://www.flipkart.com/product-reviews/x?pid=TARGET', 1, 20)
        self.assertEqual([r['text'] for r in rows], ['target review'])

    def test_conflicting_price_states_and_duplicate_titles_are_not_guessed(self):
        def title(value):
            return {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_PRODUCT_TITLE',
                               'tracking': {'productId': 'TARGET'}, 'data': {'dlsData': {
                                   'customEllipsisData_0': {'value': {'prependingText': value}}}}}}
        price = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_PRODUCT_PRICING_SUMMARY_WITH_EMI',
                            'tracking': {'productId': 'TARGET'}, 'data': {'dlsData': {
                                'price_description_1': {'value': {
                                    'label_2': {'value': {'UNLOCKED': {'value': {'text': '₹32,250'}},
                                                           'LOCKED': {'value': {'text': '₹40,000'}}}},
                                    'label_1': {'value': {'text': '49,900'}}}}}}}}
        with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [title('A'), title('B'), price])):
            detail, _ = ops.detail_from_api_with_retries(
                Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
        self.assertIsNone(detail['retailer_sku_name'])
        self.assertIsNone(detail['final_sku_price'])
        self.assertIsNone(detail['original_sku_price'])

    def test_observed_tv_specification_grid_is_scoped_to_known_rows(self):
        def spec(label, value):
            return {'value': {'label_0': {'value': {'text': label}},
                              'label_1': {'value': {'text': value}},
                              'foreign': {'prependingText': 'OTHER PRODUCT'}}}
        rows = [spec('Display Size', ['108 cm (43 inch)']), spec('Launch Year', ['2026']),
                spec('Model Name', ['UA43UE84AHULXL']), spec('Other Product', 'OTHER'),
                spec('Power Consumption', ['55 W,', '0.5 W (Standby)'])]
        group = {'value': {'rpd_grid_0': {'value': {'gridData_0': {'value': rows}}}}}
        layout = {'value': {'gridData_0': {'value': [group]}}}
        showcase = {'value': {'rpd_specifications_grid_layout_1': layout}}
        slot = {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_RICH_PRODUCT_DETAILS_VERTICAL_LIST',
                           'viewType': 'rpd_all_details_showcase_vertical_list_layout',
                           'tracking': {'productId': 'TARGET'}, 'data': {'dlsData': {
                               'rpd_tab_showcase_vertical_list_0': showcase,
                               'foreign': {'prependingText': 'OTHER PRODUCT'}}}}}
        with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [slot])):
            detail, _ = ops.detail_from_api_with_retries(
                Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
        self.assertEqual(detail['screen_size'], '108 cm (43 inch)')
        self.assertEqual(detail['model_year'], '2026')
        self.assertEqual(detail['sku'], 'UA43UE84AHULXL')
        self.assertEqual(detail['estimated_annual_electricity_use'], '55 W, 0.5 W (Standby)')
        rows[:] = [spec('Model Name', '32FSN'), spec('Launch Year', []),
                   spec('Power Consumption', ['55 W', {'text': 'OTHER'}])]
        with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [slot])):
            detail, _ = ops.detail_from_api_with_retries(
                Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
        self.assertEqual(detail['sku'], '32FSN')
        self.assertIsNone(detail['model_year'])
        self.assertIsNone(detail['estimated_annual_electricity_use'])
        self.assertIsNone(detail['retailer_sku_name'])

    def test_delivery_callout_and_unavailable_message(self):
        message = 'Not deliverable at your location'
        data = {'default_fk_pp_delivery_widget_delivery_not_delivery_0': {
            'value': {'label_0': {'value': {'text': message}}}}}
        widget = {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_DELIVERY',
                  'viewType': 'default_fk_pp_delivery_widget', 'tracking': {'productId': 'TARGET'},
                  'data': {'dlsData': data}}

        def read():
            with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [{'widget': widget}])):
                detail, _ = ops.detail_from_api_with_retries(
                    Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
            return detail['delivery_availability']

        self.assertEqual(read(), message)
        callout = {'label_2': {'value': {'text': 'Delivery'}},
                   'label_7': {'value': {'text': 'by 31 Dec, Thu'}}}
        data['default_fk_pp_delivery_widget_delivery_callout_new_0'] = {'value': callout}
        for date, expected in [('by 3 Jan, Sun', 'Delivery by 3 Jan, Sun'),
                               ('Tomorrow', 'Delivery by Tomorrow'), ('Installation', None)]:
            callout['label_7']['value']['text'] = date
            self.assertEqual(read(), expected)
        callout['label_7']['value']['text'] = 'by 31 Dec, Thu'
        callout['timerData_1'] = {'value': {'endTime': 1798440184775}}
        self.assertEqual(read(), 'Delivery by 31 Dec, Thu')
        callout['label_7']['value']['text'] = 'Today, 11 PM'
        self.assertEqual(read(), 'Delivery by Today, 11 PM')
        widget['tracking']['productId'] = 'OTHER'
        with self.assertRaises(UnsafeDetailError):
            read()

    def test_delivery_warning_is_nonblocking(self):
        rows = [{'item': str(i)} for i in range(10)]
        rows[0]['delivery_availability'] = 'Not deliverable at your location'
        issues, summary = ops.validate_tv_outputs(rows, [], 20)
        self.assertTrue(any('[delivery_warning]' in line for line in summary))
        self.assertFalse(any(issue['check'] == 'delivery_warning' for issue in issues))
        rows[1]['delivery_availability'] = 'Delivery by Tomorrow'
        self.assertFalse(any('[delivery_warning]' in line for line in ops.validate_tv_outputs(rows, [], 20)[1]))

    def test_multimedia_rating_keeps_only_exact_counts(self):
        for count, expected in [('| 123', 123), ('| 18.9K+', None)]:
            rating = {'ratingData_0': {'value': {'rating': 4.5, 'reviewText': count}}}
            slot = {'widget': {'type': 'ATLAS_WIDGET', 'tracking': {'productId': 'TARGET'},
                               'widgetName': 'ATLAS_MULTIMEDIA_INLINE_SLIDER_WITHOUT_SPOTLIGHT',
                               'data': {'dlsData': {'default_fk_pp_multimedia_rating_2': {'value': rating}}}}}
            with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [slot])):
                detail, _ = ops.detail_from_api_with_retries(
                    Path('.'), 'https://www.flipkart.com/item?pid=TARGET', 'tv', 0, 'TARGET')
            self.assertEqual(detail['star_rating'], 4.5)
            self.assertEqual(detail['count_of_star_ratings'], expected)

    def test_delivery_uses_only_the_target_callout_across_appliances(self):
        message = 'Not deliverable at your location'
        for product in ('tv', 'ref', 'ldy'):
            for date, unavailable, expected in (
                ('Friday, 1 Jan', True, 'Delivery by Friday, 1 Jan'),
                ('Friday, 1 Jan', False, 'Delivery by Friday, 1 Jan'),
                ('Today', True, 'Delivery by Today'),
                ('Tomorrow, 11 PM', True, 'Delivery by Tomorrow, 11 PM'),
                (None, True, message), ('  ', True, message),
                (None, False, None), ('Installation by Monday, 4 Jan', False, None),
            ):
                with self.subTest(product=product, date=date, unavailable=unavailable):
                    callout = {'label_0': {'value': {'text': 'Delivery by'}}}
                    fields = {
                        'pp_delivery_widget_installation_callout_v2_0': {'value': {
                            'label_6': {'value': {'text': 'By Monday, 4 Jan'}}}},
                        'pp_delivery_widget_delivery_callout_v2_0': {'value': callout},
                    }
                    if date is not None:
                        callout['label_8'] = {'value': {'text': date}}
                    if unavailable:
                        fields['default_fk_pp_delivery_widget_delivery_not_delivery_0'] = {
                            'value': {'label_0': {'value': {'text': message}}}}
                    slot = {'widget': {
                        'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_DELIVERY_V2',
                        'viewType': 'pp_delivery_widget_v2', 'tracking': {'productId': 'TARGET'},
                        'data': {'dlsData': fields}}}
                    with patch.object(ops, 'detail_api_response', return_value=response('TARGET', [slot])):
                        detail, _ = ops.detail_from_api_with_retries(
                            Path('.'), 'https://www.flipkart.com/item?pid=TARGET', product, 0, 'TARGET')
                    self.assertEqual(detail['delivery_availability'], expected)

    def test_review_slot_requires_matching_tracker_and_skips_foreign_review(self):
        def slot(tracker, data):
            return {'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_ASPECT_REVIEWS',
                               'tracking': {'productId': tracker}, 'data': data}}
        card = {'customEllipsisData_0': {'value': {'prependingText': 'correct review'}},
                'RatingStarsData_0': {'value': {'rating': 4}},
                'likeDislikeData_0': {'value': {'reviewId': '1'}}}
        good_data = {'dlsData': {'gridData_0': {'value': [{'value': card}]}}}
        foreign_data = {'productId': 'OTHER', 'dlsData': {'gridData_0': {'value': [
            {'value': {**card, 'customEllipsisData_0': {'value': {'prependingText': 'wrong review'}}}}]}}}
        payload = {'RESPONSE': {'pageData': {'pageContext': {}}, 'slots': [
            slot('OTHER', good_data), slot('TARGET', foreign_data), slot('TARGET', good_data)]}}
        with patch.object(ops, 'page_fetch_curl_commands', return_value=[(0, 'https://example.test', '{}', {})]), \
                patch.object(ops, 'fetch_json_no_redirect', return_value=payload):
            rows = ops.review_for_product(Path('.'), 'https://www.flipkart.com/product-reviews/x?pid=TARGET', 1, 20)
        self.assertEqual([r['text'] for r in rows], ['correct review'])
        self.assertEqual(rows[0]['_identity_verified_pid'], 'TARGET')

    def test_actual_dec24_seller_id_differences_are_preserved(self):
        fixtures = [
            ('TVSHMHKP5GFWZFAZ', 'Z6EXGH', 'Z6EXGH', 'sku_popularity', 'Bestseller', 'Bestseller'),
            ('TVSHM44HUBRAPYGV', 'OGZOXC', 'OGZOXC', 'sku_popularity', 'Bestseller', 'Bestseller'),
            ('TVSHMH5GTEE83U68', 'GXPYWC', 'JBOG9E', 'available_quantity_for_purchase', 'Only 1 left', 'Only 1 left'),
            ('TVSHGNZ59QEPSKEY', '06ATSI', '06ATSI', 'available_quantity_for_purchase', 'Only 4 left', 'Only 4 left'),
        ]
        for item, main_suffix, bsr_suffix, field, value, expected in fixtures:
            def url(suffix):
                return f'https://www.flipkart.com/x/p/a?pid={item}&lid=LST{item}{suffix}'
            main = row(item, product_url=url(main_suffix))
            bsr = row(item, product_url=url(bsr_suffix), **{field: value})
            retail, listing, db_retail, db_listing = outputs(main, bsr)
            for record in (retail[0], listing[0], db_retail, db_listing):
                self.assertEqual(record[field], expected, item)

    def test_matching_item_allows_bsr_even_when_lids_differ(self):
        main = row('TVS123', available_quantity_for_purchase='')
        for url, expected, expected_popularity in (
            ('https://www.flipkart.com/item?pid=TVS123&lid=LID123', 'Only 1 left', 'Bestseller'),
            ('https://www.flipkart.com/item?pid=TVS123&lid=OTHER', 'Only 1 left', 'Bestseller'),
            ('https://www.flipkart.com/item?pid=TVS123', 'Only 1 left', 'Bestseller'),
            ('https://www.flipkart.com/item?pid=TVS123&lid=LID123&lid=OTHER', 'Only 1 left', 'Bestseller'),
        ):
            bsr = row('TVS123', product_url=url, sku_popularity='Bestseller',
                      available_quantity_for_purchase='Only 1 left')
            retail, listing, db_retail, db_listing = outputs(main, bsr)
            for result in (retail[0], listing[0], db_retail, db_listing):
                self.assertEqual(result['available_quantity_for_purchase'], expected)
                self.assertEqual(result['sku_popularity'], expected_popularity)
        conflicting = row('TVS123', listing_id='DIFFERENT', available_quantity_for_purchase='Only 1 left')
        self.assertEqual(listing_value(main, conflicting, 'available_quantity_for_purchase')[1], 'bsr_fallback')

    def test_different_listing_values_use_main_for_both_fields(self):
        main = row('TVS123', sku_popularity='Trending', available_quantity_for_purchase='Only 2 left')
        bsr = row('TVS123', product_url='https://www.flipkart.com/item?pid=TVS123&lid=OTHER',
                  sku_popularity='Bestseller', available_quantity_for_purchase='Only 1 left')
        retail, listing, db_retail, db_listing = outputs(main, bsr)
        for result in (retail[0], listing[0], db_retail, db_listing):
            self.assertEqual(result['sku_popularity'], 'Trending')
            self.assertEqual(result['available_quantity_for_purchase'], 'Only 2 left')

    def test_bad_listing_is_never_merged_or_given_bsr_rank(self):
        main = row('TVS123', main_rank=1)
        bad = row('OTHER', product_url='https://www.flipkart.com/item?pid=TVS123&lid=LID123',
                  bsr_rank=5, sku_popularity='Bestseller')
        retail, listing, records = ops.build_schema_outputs('tv', [main], [bad], [], [], DATE, 'batch')
        self.assertEqual(len(retail), 1)
        self.assertIsNone(retail[0]['bsr_rank'])
        self.assertIsNone(retail[0]['sku_popularity'])
        self.assertEqual([record['stage'] for record in records], ['main'])
        m = ops.listing_schema_record(main, 'tv', 'main', DATE, 'batch')
        b = ops.listing_schema_record(bad, 'tv', 'bsr', DATE, 'batch')
        self.assertIsNone(ITR.make_row(m, b, {})['bsr_rank'])

    def test_other_verified_item_ids_survive_jsonl_conversion(self):
        main = row('TVS123', product_id=None, fsn='TVS123')
        bsr = row('TVS123', product_id=None, fsn='TVS123', sku_popularity='Bestseller')
        retail, listing, writer_retail, writer_listing = outputs(main, bsr)
        self.assertTrue(all(item['sku_popularity'] == 'Bestseller'
                            for item in (retail[0], listing[0], writer_retail, writer_listing)))

    def test_unverified_review_response_is_rejected(self):
        review_url = 'https://www.flipkart.com/product-reviews/item?pid=TARGET'
        with patch.object(ops, 'page_fetch_curl_commands', return_value=[(0, 'https://example.test/api', '{}', {})]), \
                patch.object(ops, 'fetch_json_no_redirect', return_value=response('OTHER')):
            with self.assertRaises(UnsafeDetailError):
                ops.review_for_product(Path('.'), review_url, 1, 20)

    def test_detail_popularity_does_not_replace_missing_listing_values(self):
        main = row('TVS123')
        detail = {'source_url': main['product_url'], 'product_id': 'TVS123',
                  '_identity_verified_pid': 'TVS123', 'sku_popularity': 'detail value'}
        retail, listing, records = ops.build_schema_outputs('tv', [main], [], [detail], [], DATE, 'batch')
        stages = {record['stage']: record for record in records}
        self.assertIsNone(retail[0]['sku_popularity'])
        self.assertIsNone(listing[0]['sku_popularity'])
        self.assertIsNone(ITR.make_row(stages['main'], None, stages['detail'])['sku_popularity'])
        self.assertIsNone(ITR.make_row_listing(stages['main'], None, stages['detail'])['sku_popularity'])
        detail['_identity_verified_pid'] = 'OTHER'
        retail, _, records = ops.build_schema_outputs('tv', [main], [], [detail], [], DATE, 'batch')
        self.assertIsNone(retail[0]['sku_popularity'])
        self.assertEqual([record['stage'] for record in records], ['main'])

    def test_batch_insert_does_not_use_detail_popularity(self):
        main = row('TVS123')
        detail = {'source_url': main['product_url'], 'product_id': 'TVS123',
                  '_identity_verified_pid': 'TVS123', 'sku_popularity': 'detail value'}
        _, _, records = ops.build_schema_outputs('tv', [main], [], [detail], [], DATE, 'f_20261224_013000')
        source = '\n'.join(json.dumps(record) for record in records)
        conn, batch = MagicMock(), Mock()
        with patch.object(ITR.config, 'DB_CONFIG', {}, create=True), \
                patch.object(ITR.psycopg2, 'connect', return_value=conn, create=True), \
                patch.object(ITR.psycopg2.extras, 'execute_batch', batch, create=True), \
                patch.object(ITR.siel_item_mst, 'fill_from_mst', return_value=0, create=True), \
                patch.object(ITR.siel_item_mst, 'upsert_item_mst_batch', return_value=0, create=True), \
                patch.object(ITR.os.path, 'exists', return_value=True), \
                patch.dict(ITR.os.environ, {'SIEL_INSERT_DRY_RUN': '0'}), \
                patch('builtins.open', mock_open(read_data=source)), \
                patch.object(sys, 'argv', ['insert_test_retail_com.py', 'synthetic.jsonl', '0']), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(ITR.main(), 0)
        found = {call.args[1].split()[2]: call.args[2][0] for call in batch.call_args_list}
        self.assertIsNone(found['dx_siel_tv_retail_com']['sku_popularity'])
        self.assertIsNone(found['dx_siel_tv_product_list']['sku_popularity'])

    def test_batch_writer_quarantines_conflicting_bsr_before_grouping(self):
        main = row('TVS123', main_rank=1)
        bad = row('OTHER', product_url='https://www.flipkart.com/item?pid=TVS123&lid=LID123',
                  bsr_rank=5, sku_popularity='Bestseller')
        records = [ops.listing_schema_record(main, 'tv', 'main', DATE, 'f_20261224_013000'),
                   ops.listing_schema_record(bad, 'tv', 'bsr', DATE, 'f_20261224_013000')]
        source = '\n'.join(json.dumps(record) for record in records)
        conn, batch, errors = MagicMock(), Mock(), io.StringIO()
        with patch.object(ITR.config, 'DB_CONFIG', {}, create=True), \
                patch.object(ITR.psycopg2, 'connect', return_value=conn, create=True), \
                patch.object(ITR.psycopg2.extras, 'execute_batch', batch, create=True), \
                patch.object(ITR.siel_item_mst, 'fill_from_mst', return_value=0, create=True), \
                patch.object(ITR.siel_item_mst, 'upsert_item_mst_batch', return_value=0, create=True), \
                patch.object(ITR.os.path, 'exists', return_value=True), \
                patch.dict(ITR.os.environ, {'SIEL_INSERT_DRY_RUN': '0'}), \
                patch('builtins.open', mock_open(read_data=source)), \
                patch.object(sys, 'argv', ['insert_test_retail_com.py', 'synthetic.jsonl', '0']), \
                redirect_stdout(io.StringIO()), redirect_stderr(errors):
            self.assertEqual(ITR.main(), 0)
        self.assertIn('identity_quarantine stage=bsr', errors.getvalue())
        for call in batch.call_args_list:
            record, = call.args[2]
            self.assertIsNone(record['bsr_rank'])
            self.assertIsNone(record['sku_popularity'])

    def test_redirect_failure_retries_twice_then_next_item_and_quarantine(self):
        main = [row('BADREDIRECT', main_rank=1), row('GOOD', main_rank=2),
                row('WRONG', product_url='https://www.flipkart.com/item?pid=OTHER&lid=LID123', main_rank=3)]
        calls = []

        def fetch(_dir, url):
            calls.append(url)
            if 'BADREDIRECT' in url:
                raise UnsafeDetailError('HTTP redirect blocked')
            return response('GOOD', [{'widget': {'type': 'ATLAS_WIDGET', 'widgetName': 'ATLAS_PRODUCT_TITLE',
                'tracking': {'productId': 'GOOD'}, 'data': {'dlsData': {
                'customEllipsisData_0': {'value': {'prependingText': 'GOOD'}}}}}}])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = argparse.Namespace(insecure=False, query=None, product='tv', out_dir=root / 'out',
                real_batch_id=False, db_insert=False, db_dry_run=False, api_dir=root,
                main_target=3, max_pages_main=3, bsr_target=0, max_pages_bsr=1,
                listing_retries=0, listing_retry_delay=0, email_report=False,
                max_detail=0, detail_retries=10, review_pages=0, review_retries=0,
                review_short_max_pages=1, max_reviews_per_product=20, allow_qa_insert=False, insert_max_n=0)
            mock_listing = [(main, main, 1, [], []), ([], [], 0, [], [])]
            with patch.object(ops, 'ROOT', root), patch.object(ops, 'listing_until', side_effect=mock_listing), \
                    patch.object(ops, 'detail_api_response', side_effect=fetch), patch.object(ops, 'safe_print'):
                _, _, code = ops.run(args)
            self.assertEqual(code, 0)
            self.assertEqual(sum('BADREDIRECT' in url for url in calls), 3)
            self.assertEqual(sum('GOOD' in url for url in calls), 1)
            self.assertFalse(any('OTHER' in url for url in calls))
            def read(name):
                with (args.out_dir / name).open(encoding='utf-8-sig', newline='') as f:
                    return list(csv.DictReader(f))
            self.assertEqual([r['product_id'] for r in read('identity_quarantine.csv')], ['WRONG'])
            self.assertEqual({r['product_id'] for r in read('main_raw.csv')}, {'BADREDIRECT', 'GOOD', 'WRONG'})
            self.assertEqual({r['item'] for r in read('out_tv_product_list.csv')}, {'BADREDIRECT', 'GOOD'})
            self.assertEqual([r['product_id'] for r in read('errors.csv')], ['BADREDIRECT'])
            self.assertEqual([r['product_id'] for r in read('detail.csv')], ['GOOD'])


if __name__ == '__main__':
    unittest.main()
