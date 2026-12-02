import unittest

from runner.strategy_runtime import StrategyRuntime


class _BrowserStrategy:
    def requires_selenium(self):
        return True

    def fetch_with_selenium(self, url, driver_path, task):
        raise AssertionError('the public runner must not start a browser')


class _IncompletePageStrategy:
    def requires_selenium(self):
        return False

    def is_page_complete(self, soup, url, text_content):
        return False

    def check_stock(self, soup, url, text_content):
        raise AssertionError('check_stock should not run for incomplete pages')

    def extract_price(self, soup, url, task=None):
        return '$10.00'


class _StaticRegistry:
    def __init__(self, strategy):
        self.strategy = strategy

    def get_strategy(self, url):
        return self.strategy


class _StockStrategy:
    site_identifier = 'default'

    def requires_selenium(self):
        return False

    def check_stock(self, soup, url, text_content):
        return False

    def extract_price(self, soup, url, task=None):
        return '€10.00'


class SiteStrategy:
    def is_page_complete(self, soup, url, text_content):
        return True


class _NoSpecificCompletenessStrategy(SiteStrategy):
    site_identifier = 'example.test'

    def requires_selenium(self):
        return False

    def check_stock(self, soup, url, text_content):
        return False

    def extract_price(self, soup, url, task=None):
        return '$12.50'


class _ExplicitCompletenessStrategy(_NoSpecificCompletenessStrategy):
    def is_page_complete(self, soup, url, text_content):
        return True


class StrategyRuntimeTests(unittest.TestCase):
    def test_evaluate_rejects_browser_strategy_without_parsing_html(self):
        runtime = StrategyRuntime()
        runtime._registry = _StaticRegistry(_BrowserStrategy())
        task = {'url': 'https://example.test/products/sample'}

        self.assertTrue(runtime.requires_selenium(task))
        self.assertEqual(runtime.evaluate(task, '<p>In stock</p>'), {
            'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': 'browser_strategy_unsupported',
        })

    def test_evaluate_marks_incomplete_strategy_page_as_bad_fetch(self):
        runtime = StrategyRuntime()
        runtime._registry = _StaticRegistry(_IncompletePageStrategy())

        result = runtime.evaluate(
            {'url': 'https://dreamingpipes.com/product/item'},
            '<html><body><button>Add to Cart</button></body></html>',
        )

        self.assertFalse(result['fetch_ok'])
        self.assertFalse(result['in_stock'])
        self.assertEqual(result['price'], '')
        self.assertEqual(result['reason'], 'incomplete_product_page')

    def test_bundled_default_requires_the_same_evidence_and_keeps_its_price(self):
        runtime = StrategyRuntime()
        runtime._registry = _StaticRegistry(_StockStrategy())
        task = {'url': 'https://example.test/products/sample'}
        cases = (
            ('Auf Lager', True, True, ''),
            ('Nicht auf Lager', True, False, ''),
            ('Maintenance', False, False, 'missing_stock_evidence'),
            ('Ausverkauft <button>Add to bag</button>', False, False, 'conflicting_stock_evidence'),
        )
        for text, fetch_ok, in_stock, reason in cases:
            with self.subTest(text=text):
                result = runtime.evaluate(task, f'<html><body>{text}</body></html>')
                self.assertEqual(result['fetch_ok'], fetch_ok)
                self.assertEqual(result['in_stock'], in_stock)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(result['price'], '€10.00')

    def test_explicit_strategy_keeps_its_own_stock_decision(self):
        runtime = StrategyRuntime()
        strategy = _StockStrategy()
        strategy.site_identifier = 'example.test'
        runtime._registry = _StaticRegistry(strategy)

        result = runtime.evaluate({'url': 'https://example.test/products/sample'},
                                  '<main class="product"><h1>Sample</h1><span class="price">€10.00</span>'
                                  '<p>Sold out</p><button>Add to cart</button></main>')

        self.assertEqual(result, {'fetch_ok': True, 'in_stock': False, 'price': '€10.00', 'reason': ''})

    def test_inherited_noop_completeness_does_not_trust_long_partial_page(self):
        runtime = StrategyRuntime()
        runtime._registry = _StaticRegistry(_NoSpecificCompletenessStrategy())

        result = runtime.evaluate({'url': 'https://example.test/products/sample'},
                                  '<html><body>' + 'x' * 2100 + '</body></html>')

        self.assertEqual(result, {'fetch_ok': False, 'in_stock': False,
                                  'price': '', 'reason': 'incomplete_product_page'})

    def test_inherited_noop_completeness_accepts_explicit_product_stockout(self):
        runtime = StrategyRuntime()
        runtime._registry = _StaticRegistry(_NoSpecificCompletenessStrategy())
        html = ('<main class="product"><h1>Sample</h1><span class="price">$12.50</span>'
                '<p class="stock out-of-stock">Sold out</p></main>')

        result = runtime.evaluate({'url': 'https://example.test/products/sample'}, html)

        self.assertEqual(result, {'fetch_ok': True, 'in_stock': False,
                                  'price': '$12.50', 'reason': ''})

    def test_inherited_noop_completeness_requires_negative_evidence(self):
        runtime = StrategyRuntime()
        runtime._registry = _StaticRegistry(_NoSpecificCompletenessStrategy())
        html = ('<main class="product"><h1>Sample</h1><span class="price">$12.50</span>'
                '<p>Delivery information</p></main>')

        result = runtime.evaluate({'url': 'https://example.test/products/sample'}, html)

        self.assertEqual(result, {'fetch_ok': False, 'in_stock': False,
                                  'price': '', 'reason': 'missing_stock_evidence'})

    def test_specific_completeness_preserves_site_stock_decision(self):
        runtime = StrategyRuntime()
        runtime._registry = _StaticRegistry(_ExplicitCompletenessStrategy())

        result = runtime.evaluate({'url': 'https://example.test/products/sample'},
                                  '<main class="product"><h1>Sample</h1></main>')

        self.assertEqual(result, {'fetch_ok': True, 'in_stock': False,
                                  'price': '$12.50', 'reason': ''})


if __name__ == '__main__':
    unittest.main()
