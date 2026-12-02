import unittest
from unittest.mock import AsyncMock, patch

from yes_captcha import YesCaptchaError, solve_turnstile


class YesCaptchaTests(unittest.IsolatedAsyncioTestCase):
    async def test_creates_and_polls_until_ready(self):
        responses = [
            {'errorId': 0, 'taskId': 'task-1'},
            {'errorId': 0, 'status': 'processing'},
            {'errorId': 0, 'status': 'ready', 'solution': {'token': 'verification-token', 'userAgent': 'browser'}},
        ]
        with patch('yes_captcha._post_json', side_effect=responses) as post, \
                patch('yes_captcha.asyncio.sleep', new_callable=AsyncMock) as sleep:
            result = await solve_turnstile(
                'secret-key', 'https://zap-hosting.com/en/login', 'site-key', action='login', data='context',
            )
        self.assertEqual(result, {'token': 'verification-token', 'user_agent': 'browser'})
        self.assertEqual(post.call_count, 3)
        self.assertEqual(post.call_args_list[0].args[:2], (
            'createTask', {
                'clientKey': 'secret-key',
                'task': {
                    'type': 'TurnstileTaskProxyless', 'websiteURL': 'https://zap-hosting.com/en/login',
                    'websiteKey': 'site-key', 'pageAction': 'login', 'data': 'context',
                },
            },
        ))
        self.assertEqual(post.call_args_list[1].args[:2], (
            'getTaskResult', {'clientKey': 'secret-key', 'taskId': 'task-1'},
        ))
        self.assertEqual(sleep.await_count, 2)

    async def test_errors_do_not_disclose_api_responses_or_secrets(self):
        with patch('yes_captcha._post_json', return_value={
            'errorId': 1, 'errorCode': 'secret-key', 'errorDescription': 'verification-token',
        }):
            with self.assertRaises(YesCaptchaError) as error:
                await solve_turnstile('secret-key', 'https://zap-hosting.com/en/login', 'site-key')
        self.assertNotIn('secret-key', str(error.exception))
        self.assertNotIn('verification-token', str(error.exception))

    async def test_rejects_incomplete_solution_and_stops_at_deadline(self):
        with patch('yes_captcha._post_json', side_effect=[
            {'errorId': 0, 'taskId': 'task-1'},
            {'errorId': 0, 'status': 'ready', 'solution': {}},
        ]), patch('yes_captcha.asyncio.sleep', new_callable=AsyncMock):
            with self.assertRaisesRegex(YesCaptchaError, '验证结果无效'):
                await solve_turnstile('secret-key', 'https://zap-hosting.com/en/login', 'site-key')
        with patch('yes_captcha._post_json', return_value={'errorId': 0, 'taskId': 'task-1'}) as post:
            with self.assertRaisesRegex(YesCaptchaError, '超时'):
                await solve_turnstile('secret-key', 'https://zap-hosting.com/en/login', 'site-key', timeout=1)
            self.assertEqual(post.call_count, 1)

    async def test_rejects_bad_configuration_without_network_access(self):
        with patch('yes_captcha._post_json') as post:
            with self.assertRaises(YesCaptchaError):
                await solve_turnstile('', 'https://zap-hosting.com/en/login', 'site-key')
            with self.assertRaises(YesCaptchaError):
                await solve_turnstile('secret', 'http://example.test/login', 'site-key')
            post.assert_not_called()
