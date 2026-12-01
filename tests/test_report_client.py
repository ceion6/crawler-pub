import unittest
from unittest.mock import Mock, call, patch

from requests.exceptions import ConnectTimeout, HTTPError, ReadTimeout

from runner import auth_client, report_client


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

    def test_connect_timeout_retries_with_fresh_signature(self):
        self.response.json.return_value = {'status': 'ok', 'updated': 1}
        results = [{'url': 'https://example.test/product'}]
        with patch.dict('os.environ', {'MONITOR_API_CLIENT_ID': 'test-client',
                                       'MONITOR_API_SECRET': 'test-secret'}), \
                patch('runner.report_client.signed_post', wraps=auth_client.signed_post), \
                patch('runner.auth_client.requests.post', side_effect=[ConnectTimeout('connect'), self.response]) as transport, \
                patch('runner.report_client.time.sleep') as sleep:
            reply = report_client.report_results(run_id='sample-run', results=results)

        self.assertEqual(reply['updated'], 1)
        self.assertEqual(transport.call_count, 2)
        first, second = transport.call_args_list
        self.assertEqual(first.kwargs['data'], second.kwargs['data'])
        self.assertNotEqual(first.kwargs['headers']['X-Nonce'], second.kwargs['headers']['X-Nonce'])
        self.assertNotEqual(first.kwargs['headers']['X-Signature'], second.kwargs['headers']['X-Signature'])
        sleep.assert_called_once_with(1)

    def test_connect_timeout_retries_are_bounded(self):
        with patch('runner.report_client.signed_post', side_effect=ConnectTimeout('connect')) as post, \
                patch('runner.report_client.time.sleep') as sleep:
            with self.assertRaises(ConnectTimeout):
                report_client.report_results(run_id='sample-run', results=[])
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    def test_permanent_http_error_and_read_timeout_do_not_retry(self):
        self.response.raise_for_status.side_effect = HTTPError('403')
        with patch('runner.report_client.signed_post', return_value=self.response) as post, \
                patch('runner.report_client.time.sleep') as sleep:
            with self.assertRaises(HTTPError):
                report_client.report_results(run_id='sample-run', results=[])
            post.assert_called_once()
            sleep.assert_not_called()

        with patch('runner.report_client.signed_post', side_effect=ReadTimeout('read')) as post, \
                patch('runner.report_client.time.sleep') as sleep:
            with self.assertRaises(ReadTimeout):
                report_client.report_results(run_id='sample-run', results=[])
            post.assert_called_once()
            sleep.assert_not_called()
