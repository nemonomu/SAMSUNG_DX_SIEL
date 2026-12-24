"""Offline Amazon detail rating regression tests; no DB or network access."""
import sys
import types
import unittest
from unittest.mock import patch

from lxml import html
from selenium.common.exceptions import NoSuchElementException

pg = types.ModuleType('psycopg2')
pg.extras = types.ModuleType('psycopg2.extras')
with patch.dict(sys.modules, {'psycopg2': pg, 'psycopg2.extras': pg.extras,
                              'config': types.ModuleType('config')}):
    from amzn import detail


class Element:
    def __init__(self, node):
        self.node = node

    @property
    def text(self):
        return self.node.text_content()

    def get_attribute(self, name):
        return self.text if name == 'textContent' else self.node.get(name)


class Driver:
    def __init__(self, markup):
        self.tree = html.fromstring(markup)
        self.current_url = 'https://www.amazon.in/dp/B0HQJDZX9K'
        self.title = 'Amazon product'
        self.page_source = markup

    def get(self, url):
        self.current_url = url

    def execute_script(self, script, *args):
        return False

    def find_element(self, by, selector):
        nodes = self.tree.xpath('//*[@id=$id]' if by == 'id' else selector, id=selector)
        if not nodes:
            raise NoSuchElementException()
        return Element(nodes[0])


class AmazonRatingTests(unittest.TestCase):
    def test_detail_flow_for_all_products_and_existing_fallback(self):
        selector = {'star_rating': {'xpath': '//*[@data-hook="rating-out-of-text"]'}}
        samples = [
            ('<div id="averageCustomerReviews"><span id="acrPopover" title="3.9 out of 5 stars"><span class="a-size-small a-color-base">3.9</span></span></div>', '3.9'),
            ('<div data-hook="rating-out-of-text">4.2 out of 5</div>', '4.2'),
            ('<div><span id="acrPopover" title="4.8 out of 5 stars"></span></div>', None),
            ('<div id="averageCustomerReviews"><span id="acrPopover" title="8.9 out of 5 stars"></span></div>', None),
        ]
        with patch.object(detail, 'check_and_recover_sorry', return_value=True), \
             patch.object(detail, 'maybe_save_html'), patch.object(detail, 'maybe_save_html_post'), \
             patch.object(detail, 'scroll_to_bottom'), patch.object(detail.time, 'sleep'):
            for product in ('tv', 'ref', 'ldy', 'hhp'):
                for markup, expected in samples:
                    with self.subTest(product=product, expected=expected):
                        row = detail.crawl_detail(Driver(markup), product,
                                                  'https://www.amazon.in/dp/B0HQJDZX9K', selector, 'test')
                        self.assertEqual(row.get('star_rating'), expected)

    def test_review_keeps_best_snapshot_up_to_eight_bodies(self):
        field = 'detailed_review_content'
        with patch.object(detail, 'check_and_recover_sorry', return_value=True), \
             patch.object(detail, 'maybe_save_html'), patch.object(detail, 'maybe_save_html_post'), \
             patch.object(detail, 'scroll_to_bottom'), patch.object(detail.time, 'sleep'), \
             patch.object(detail, '_extract_multi_raw') as read:
            for later, expected in (([], 1), (['[media-only review]'] + list('123456789'), 8)):
                read.side_effect = [['Great tv'], [], later]
                row = detail.crawl_detail(Driver('<div/>'), 'tv', 'https://www.amazon.in/dp/B0HQJDZX9K',
                                          {field: {'xpath': '//p'}}, 'test')
                self.assertEqual(len(row[field].split('|||')), expected)
                self.assertNotIn('[media-only review]', row[field])

    def test_no_reviews_sentinel_is_preserved(self):
        markup = '<div><div id="reviewsMedley">There are 0 customer reviews</div></div>'
        selector = {'star_rating': {'xpath': '//*[@data-hook="rating-out-of-text"]'},
                    'count_of_star_ratings': {'xpath': '//*[@id="acrCustomerReviewText"]'}}
        with patch.object(detail, 'check_and_recover_sorry', return_value=True), \
             patch.object(detail, 'maybe_save_html'), patch.object(detail, 'maybe_save_html_post'), \
             patch.object(detail, 'scroll_to_bottom'), patch.object(detail.time, 'sleep'):
            row = detail.crawl_detail(Driver(markup), 'tv',
                                      'https://www.amazon.in/dp/B0HQJDZX9K', selector, 'test')
        self.assertEqual((row['star_rating'], row['count_of_star_ratings']), ('No customer reviews', '0'))


if __name__ == '__main__':
    unittest.main()
