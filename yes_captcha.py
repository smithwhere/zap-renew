"""YesCaptcha's asynchronous Turnstile API client."""

import asyncio
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API_BASE = 'https://api.yescaptcha.com'
POLL_INTERVAL = 5
REQUEST_TIMEOUT = 15
MAX_RESPONSE_BYTES = 65536


class YesCaptchaError(RuntimeError):
    """A message safe to show in a workflow log."""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_json(method, payload, timeout):
    request = Request(
        f'{API_BASE}/{method}',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
        method='POST',
    )
    try:
        with build_opener(_NoRedirects()).open(request, timeout=timeout) as response:
            content = response.read(MAX_RESPONSE_BYTES + 1)
        if len(content) > MAX_RESPONSE_BYTES:
            raise YesCaptchaError('YesCaptcha 响应过大')
        result = json.loads(content)
    except (HTTPError, URLError, OSError, UnicodeError, ValueError):
        raise YesCaptchaError('无法获取有效的 YesCaptcha 响应') from None
    if not isinstance(result, dict):
        raise YesCaptchaError('YesCaptcha 响应格式无效')
    return result


async def solve_turnstile(api_key, website_url, website_key, *, action=None, data=None, timeout=120):
    """Return the token and optional browser user agent without logging secrets."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise YesCaptchaError('请配置 YESCAPTCHA_API_KEY')
    if not isinstance(website_url, str):
        raise YesCaptchaError('Turnstile 网站地址无效')
    try:
        url = urlsplit(website_url)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.port not in (None, 443):
            raise ValueError
    except ValueError:
        raise YesCaptchaError('Turnstile 网站地址无效') from None
    if not isinstance(website_key, str) or not website_key.strip():
        raise YesCaptchaError('Turnstile sitekey 缺失')
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 300:
        raise YesCaptchaError('YesCaptcha 超时设置无效')

    task = {'type': 'TurnstileTaskProxyless', 'websiteURL': website_url, 'websiteKey': website_key}
    if action:
        task['pageAction'] = action
    if data:
        task['data'] = data
    deadline = time.monotonic() + timeout

    async def request(method, payload):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise YesCaptchaError('等待 YesCaptcha 结果超时')
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_post_json, method, payload, min(REQUEST_TIMEOUT, remaining)),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            raise YesCaptchaError('等待 YesCaptcha 结果超时') from None
        if result.get('errorId') != 0:
            raise YesCaptchaError('YesCaptcha 返回任务错误，请检查余额和服务状态')
        return result

    created = await request('createTask', {'clientKey': api_key, 'task': task})
    task_id = created.get('taskId')
    if isinstance(task_id, bool) or not isinstance(task_id, (str, int)) or not str(task_id):
        raise YesCaptchaError('YesCaptcha 未返回有效任务编号')

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= POLL_INTERVAL:
            raise YesCaptchaError('等待 YesCaptcha 结果超时')
        await asyncio.sleep(POLL_INTERVAL)
        response = await request('getTaskResult', {'clientKey': api_key, 'taskId': task_id})
        if response.get('status') == 'processing':
            continue
        solution = response.get('solution')
        if response.get('status') != 'ready' or not isinstance(solution, dict):
            raise YesCaptchaError('YesCaptcha 返回无效任务状态')
        token = solution.get('token')
        user_agent = solution.get('userAgent')
        if not isinstance(token, str) or not token or (
            user_agent is not None and (not isinstance(user_agent, str) or not user_agent)
        ):
            raise YesCaptchaError('YesCaptcha 返回的验证结果无效')
        return {'token': token, 'user_agent': user_agent}
