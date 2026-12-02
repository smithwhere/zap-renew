"""Inspect whether the official widget loads during a normal hosted login."""
import asyncio
import os
import re
import runpy
from pathlib import Path
from urllib.parse import urlsplit

from zapx import ZapX

original_login = ZapX.login
CHALLENGE_HOST = 'challenges.cloudflare.com'
NETWORK_ERROR = re.compile(r'^net::ERR_[A-Z0-9_]+$')

async def observed_login(self, email, mailbox, timeout):
    widget_script = set()
    challenge_frames = set()
    challenge_network_errors = set()
    browser_reported_error = False
    error_codes = set()

    def response_received(response):
        url = urlsplit(response.url)
        if url.hostname != CHALLENGE_HOST:
            return
        if url.path.startswith('/turnstile/v0/api.js'):
            widget_script.add(response.status)
        elif response.request.resource_type == 'document':
            challenge_frames.add(response.status)

    def request_failed(request):
        if urlsplit(request.url).hostname == CHALLENGE_HOST:
            failure = request.failure or ''
            challenge_network_errors.add(failure if NETWORK_ERROR.fullmatch(failure) else 'other')

    def console_message(message):
        nonlocal browser_reported_error
        msg = message.text.casefold()
        if 'turnstile' in msg and ('error' in msg or 'failed' in msg):
            browser_reported_error = True
            error_codes.update(re.findall(r'\b(?:110[0-9]{3}|200[0-9]{3}|300[0-9]{3}|400[0-9]{3}|600[0-9]{3})\b', msg))

    self.page.on('response', response_received)
    self.page.on('requestfailed', request_failed)
    self.page.on('console', console_message)
    try:
        return await original_login(self, email, mailbox, timeout)
    finally:
        self.page.remove_listener('response', response_received)
        self.page.remove_listener('requestfailed', request_failed)
        self.page.remove_listener('console', console_message)
        print('TURNSTILE_SUMMARY', 'widget_script=', sorted(widget_script),
              'challenge_document=', sorted(challenge_frames),
              'network_errors=', sorted(challenge_network_errors),
              'browser_reported_error=', browser_reported_error,
              'client_error_codes=', sorted(error_codes),
              'proxy_configured=', bool(os.environ.get('ZAP_PROXY_URL')), flush=True)

ZapX.login = observed_login
main = runpy.run_path(str(Path(__file__).with_name('zap-renew.py')))['main']
raise SystemExit(0 if asyncio.run(main()) else 1)
