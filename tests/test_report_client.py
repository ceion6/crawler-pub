import unittest
from unittest.mock import Mock, patch

from runner import report_client


class ReportClientTests(unittest.TestCase):
    def setUp(self):
        self.response = Mock()
        patches = (
            patch.dict('os.environ', {'MONITOR_API_BASE_URL': 'https://example.test'}),
            patch('runner.report_client.signed_post', return_value=self.response),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_report_accepts_duplicate_batch_acknowledgement(self):
        self.response.json.return_value = {'status': 'ok', 'updated': 0}
        results = [{'url': 'https://example.test/product'}]

        payload = report_client.report_results(run_id='sample-run', results=results)

        self.response.raise_for_status.assert_called_once()
        self.assertEqual(payload['updated'], 0)

    def test_report_payload_forwards_price_and_matching_observation_times(self):
        self.response.json.return_value = {'status': 'ok', 'updated': 1}
        observation_time = '2026-12-01T00:00:00Z'
        results = [{'url': 'https://example.test/product', 'fetch_ok': True,
                    'in_stock': True, 'price': '$12.50',
                    'observed_at': observation_time,
                    'price_observed_at': observation_time}]

        with patch('runner.report_client.signed_post', return_value=self.response) as post:
            report_client.report_results(run_id='sample-run', results=results)

        self.assertEqual(post.call_args.args[1]['results'], results)

    def test_report_rejects_invalid_acknowledgement(self):
        for payload in ({'status': 'error', 'updated': 0}, {'status': 'ok'},
                        {'status': 'ok', 'updated': True}, {'status': 'ok', 'updated': -1},
                        {'status': 'ok', 'updated': 2}):
            with self.subTest(payload=payload):
                self.response.json.return_value = payload
                with self.assertRaisesRegex(RuntimeError, '结果回报响应无效'):
                    report_client.report_results(run_id='sample-run', results=[{'url': 'https://example.test/product'}])

    def test_report_rejects_invalid_json(self):
        self.response.json.side_effect = ValueError('invalid JSON')
        with self.assertRaisesRegex(RuntimeError, '结果回报响应无效'):
            report_client.report_results(run_id='sample-run', results=[])
