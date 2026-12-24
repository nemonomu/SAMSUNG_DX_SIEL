"""Amazon recommendation layout regression; no DB or network access."""
import sys
import types
import unittest
from unittest.mock import patch
from lxml import html
from selenium.common.exceptions import NoSuchElementException, TimeoutException

pg = types.ModuleType('psycopg2')
pg.extras = types.ModuleType('psycopg2.extras')
with patch.dict(sys.modules, {'psycopg2': pg, 'psycopg2.extras': pg.extras,
                              'config': types.ModuleType('config')}):
    from amzn import detail

OLD = ('//div[@aria-labelledby="Customers who viewed this item also viewed"]'
       '//li[not(contains(@class,"a-carousel-card-empty"))]'
       '//a[contains(@href,"/dp/")]//div[contains(@class,"p13n-sc-truncate-fallback")]')
SELECTORS = {'retailer_sku_name_similar': {'xpath': OLD}}
URL = 'https://www.amazon.in/dp/B0GTZ27TH9'

class Element:
    def __init__(self, node): self.node = node
    @property
    def text(self): return self.node.text_content()
    def get_attribute(self, name): return self.text if name == 'textContent' else self.node.get(name)

class Driver:
    def __init__(self, markup):
        self.tree = html.fromstring(markup)
        self.current_url = URL
        self.title = 'Amazon product'
        self.page_source = markup
    def get(self, url): self.current_url = url
    def execute_script(self, script, *args): return False
    def find_elements(self, by, selector): return [Element(x) for x in self.tree.xpath(selector)]
    def find_element(self, by, selector):
        nodes = self.tree.xpath('//*[@id=$id]' if by == 'id' else selector, id=selector)
        if not nodes: raise NoSuchElementException()
        return Element(nodes[0])

def collect(markup, product):
    with patch.object(detail, 'check_and_recover_sorry', return_value=True), \
         patch.object(detail, 'maybe_save_html'), patch.object(detail, 'maybe_save_html_post'), \
         patch.object(detail, 'scroll_to_bottom'), patch.object(detail.time, 'sleep'), \
         patch.object(detail.WebDriverWait, 'until', side_effect=TimeoutException()):
        return detail.crawl_detail(Driver(markup), product, URL, SELECTORS, 'test')['retailer_sku_name_similar']

def widget(attr, label, name):
    return f'<div {attr}="{label}"><li><a href="/dp/B000000001"><div class="p13n-sc-truncate-fallback">{name}</div></a></li></div>'

class AmazonSimilarTests(unittest.TestCase):
    def test_existing_layout_has_priority(self):
        markup = '<main>' + widget('aria-labelledby', 'Customers who viewed this item also viewed', 'Original TV') + widget('aria-label', 'Customers also viewed these products', 'New TV') + '</main>'
        self.assertEqual(collect(markup, 'tv'), 'Original TV')

    def test_current_layout_and_unrelated_ads(self):
        markup = '<main>' + widget('aria-label', 'Customers who viewed this item also viewed', 'Sample TV') + widget('aria-label', 'Products related to this item', 'Sponsored TV') + '</main>'
        self.assertEqual(collect(markup, 'tv'), 'Sample TV')
        self.assertIsNone(collect(markup, 'hhp'))

    def test_ref_fridge_and_unrelated_items(self):
        markup = '<main>' + widget('aria-label', 'Customers also viewed these products', 'Solimo Mini Fridge 45 Liters') + widget('aria-label', 'Customers also viewed these products', 'Washing Machine 6 kg') + widget('aria-label', 'Customers also viewed these products', 'Decorative fridge magnets') + '</main>'
        self.assertEqual(collect(markup, 'ref'), 'Solimo Mini Fridge 45 Liters')
        self.assertIsNone(collect('<main></main>', 'ref'))

    def test_ldy_current_layout_preserves_filter_and_old_priority(self):
        current = widget('aria-label', 'Customers who viewed this item also viewed', 'Haier 6 kg Washing Machine')
        unrelated = widget('aria-label', 'Customers who viewed this item also viewed', 'Decorative fridge magnets')
        self.assertEqual(collect('<main>' + current + unrelated + '</main>', 'ldy'), 'Haier 6 kg Washing Machine')
        old = widget('aria-labelledby', 'Customers who viewed this item also viewed', 'Samsung Washer')
        self.assertEqual(collect('<main>' + old + current + '</main>', 'ldy'), 'Samsung Washer')

if __name__ == '__main__': unittest.main()
