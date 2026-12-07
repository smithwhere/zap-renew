import asyncio
import imaplib
import unittest
from email.message import EmailMessage
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import async_playwright

from zapx import FlowError, ImapMailbox, ZapX, mailbox_for


LOGIN = 'https://zap-hosting.com/en/login'
DASHBOARD = 'https://zap-hosting.com/en/dashboard'
SERVICES = 'https://zap-hosting.com/en/services'
TARGET = 'https://legacy.zap-hosting.com/en/customer/vserver/show/123456/overview/'
WRONG = TARGET.replace('123456', '987654')
MONITORING = TARGET.replace('/overview/', '/monitoring/')
OVERVIEW_HTML = '<title>Overview - ZAP-Hosting</title><h1>VPS overview</h1>'
MONITORING_HTML = '<title>Resource Monitor - ZAP-Hosting</title><h2>Resource Monitor</h2>'
COOKIE_HTML = """<button onclick="document.cookie='consent=all; path=/';this.remove()">Accept all</button>"""


def mail(sender, body, subject='Your ZapX sign-in code', html=False, recipient='customer@example.test'):
    message = EmailMessage()
    message['From'] = sender
    message['To'] = recipient
    message['Subject'] = subject
    message.set_content(body, subtype='html' if html else 'plain')
    return message.as_bytes()


class MailboxTests(unittest.TestCase):
    def test_qq_account_uses_qq_imap_even_with_existing_zoho_secrets(self):
        mailbox = mailbox_for('123456@QQ.COM', {
            'QQ_MAIL_AUTH_CODE': 'qq-code',
            'ZOHO_MAIL_USER': 'old@example.test',
            'ZOHO_MAIL_APP_PASSWORD': 'zoho-password',
        })
        with patch('zapx.imaplib.IMAP4_SSL') as connect:
            connect.return_value.capabilities = ('IMAP4REV1', 'ID')
            mailbox.connect()
        self.assertEqual(connect.call_args.args, ('imap.qq.com', 993))
        connect.return_value.login.assert_called_once_with('123456@QQ.COM', 'qq-code')
        connect.return_value.xatom.assert_called_once_with('ID', '("name" "zap-renew")')

    def test_qq_account_without_authorization_code_does_not_use_zoho_password(self):
        mailbox = mailbox_for('123456@qq.com', {'ZOHO_MAIL_APP_PASSWORD': 'other-secret'})
        with patch('zapx.imaplib.IMAP4_SSL') as connect:
            with self.assertRaisesRegex(FlowError, 'QQ_MAIL_AUTH_CODE'):
                mailbox.connect()
        connect.assert_not_called()

    def test_zoho_account_retains_its_separate_receiving_address(self):
        mailbox = mailbox_for('zap@example.test', {
            'ZOHO_MAIL_USER': 'inbox@example.test',
            'ZOHO_MAIL_APP_PASSWORD': 'zoho-password',
            'ZOHO_MAIL_HOST': 'imap.zoho.com',
            'QQ_MAIL_AUTH_CODE': 'other-secret',
        })
        with patch('zapx.imaplib.IMAP4_SSL') as connect:
            connect.return_value.capabilities = ('IMAP4REV1',)
            mailbox.connect()
        self.assertEqual(connect.call_args.args, ('imap.zoho.com', 993))
        connect.return_value.login.assert_called_once_with('inbox@example.test', 'zoho-password')
        connect.return_value.xatom.assert_not_called()

    def test_reads_only_new_zap_code_and_leaves_mail_unread(self):
        mailbox = ImapMailbox('imappro.zoho.com', 'customer@example.test', 'app-password')
        mailbox.connection = connection = Mock()
        connection.select.return_value = ('OK', [b'43'])
        connection.response.return_value = ('UIDNEXT', [b'41'])
        messages = {
            b'40': mail('auth@zap-hosting.com', '000000'),
            b'41': mail('Zap <auth@spoof.example>', '111111'),
            b'42': mail('billing@zap-hosting.com', 'Invoice 222222', 'Invoice ready'),
            b'43': mail('auth@notify.zap-hosting.com', '<p>Your code:</p><strong>012345</strong>', html=True),
            b'44': mail('auth@zap-hosting.com', '555555', recipient='other@example.test'),
        }
        fetched = []

        def uid(action, *args):
            if action == 'SEARCH':
                self.assertEqual(args[1:3], ('UID', '41:4294967295'))
                return 'OK', [b'40 41 42 43 44']
            self.assertEqual(args[1], '(BODY.PEEK[])')
            fetched.append(args[0])
            return 'OK', [(b'header', messages[args[0]])]

        connection.uid.side_effect = uid
        self.assertEqual(mailbox.wait_for_code(mailbox.next_uid(), 1, 'customer@example.test'), '012345')
        connection.select.assert_called_once_with('INBOX', readonly=True)
        self.assertNotIn(b'40', fetched)

    def test_rejects_conflicting_codes_and_reports_timeout_without_message_content(self):
        mailbox = ImapMailbox('imappro.zoho.com', 'customer@example.test', 'app-password')
        mailbox.connection = connection = Mock()
        connection.uid.side_effect = [('OK', [b'41']), ('OK', [(b'header', mail(
            'auth@zap-hosting.com', 'Code: 012345 or 654321',
        ))])]
        with self.assertRaisesRegex(FlowError, '等待 Zoho'):
            mailbox.wait_for_code(41, 0, 'customer@example.test')

    def test_reconnects_after_connection_abort_without_losing_uid_boundary(self):
        mailbox = ImapMailbox('imap.qq.com', 'customer@example.test', 'app-password', provider='QQ')
        original = Mock()
        replacement = Mock()
        mailbox.connection = original
        original.uid.side_effect = imaplib.IMAP4.abort('closed')
        replacement.select.return_value = ('OK', [b'2'])
        replacement.uid.side_effect = [
            ('OK', [b'40 41']),
            ('OK', [(b'header', mail('auth@zap-hosting.com', '012345'))]),
        ]
        with patch.object(mailbox, 'connect', side_effect=lambda: setattr(mailbox, 'connection', replacement)) as connect:
            self.assertEqual(mailbox.wait_for_code(41, 10, 'customer@example.test'), '012345')
        connect.assert_called_once()
        replacement.select.assert_called_once_with('INBOX', readonly=True)
        self.assertEqual(replacement.uid.call_args_list[0].args, ('SEARCH', None, 'UID', '41:*'))
        self.assertEqual(replacement.uid.call_args_list[1].args[1], b'41')

    def test_qq_searches_new_uid_range_and_verifies_sender_locally(self):
        mailbox = ImapMailbox('imap.qq.com', 'customer@example.test', 'app-password', provider='QQ')
        mailbox.connection = connection = Mock()
        connection.uid.side_effect = [
            ('OK', [b'41 42']),
            ('OK', [(b'header', mail('sender@example.test', '123456'))]),
            ('OK', [(b'header', mail('auth@zap-hosting.com', '012345'))]),
        ]
        self.assertEqual(mailbox.wait_for_code(41, 10, 'customer@example.test'), '012345')
        self.assertEqual(connection.uid.call_args_list[0].args, ('SEARCH', None, 'UID', '41:*'))


class ZapXBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await self.playwright.chromium.launch()
        self.addAsyncCleanup(self.browser.close)
        self.context = await self.browser.new_context()
        self.page = await self.context.new_page()
        self.flow = ZapX(self.page, TARGET)

    async def test_email_code_then_named_legacy_popup_and_refresh(self):
        visited = []

        async def dispatch(route):
            url = route.request.url
            visited.append(url)
            if url == LOGIN:
                body = """
                  <input type="email" aria-label="Email address">
                  <button onclick="document.querySelector('#otp').hidden = false">Continue with email</button>
                  <div id="otp" hidden>
                    <input maxlength="1" inputmode="numeric"><input maxlength="1" inputmode="numeric">
                    <input maxlength="1" inputmode="numeric"><input maxlength="1" inputmode="numeric">
                    <input maxlength="1" inputmode="numeric"><input maxlength="1" inputmode="numeric">
                    <button onclick="if ([...document.querySelectorAll('#otp input')].map(x => x.value).join('') === '012345') location.href='/en/dashboard'">Verify code</button>
                  </div>
                """
            elif url == DASHBOARD:
                body = "<a href='/en/services'>My services</a>"
            elif url == SERVICES:
                body = f"""
                  <article><h3>Wrong server</h3><button onclick="window.open('{WRONG}')">Open in Legacy Panel</button></article>
                  <article><h3>Right server</h3><button onclick="window.open('/migrate')">Migrate to ZapX</button><button onclick="window.open('{TARGET}')">Open in Legacy Panel</button></article>
                """
            else:
                body = OVERVIEW_HTML
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        await self.page.goto(LOGIN)
        mailbox = Mock()
        mailbox.next_uid.return_value = 41
        mailbox.wait_for_code.return_value = '012345'
        await self.flow.login('customer@example.test', mailbox, 15)
        mailbox.wait_for_code.assert_called_once_with(41, 15, 'customer@example.test')
        await self.flow.open_legacy('Right server')
        await self.flow.refresh(0)
        self.assertEqual(self.flow.page.url, TARGET)
        self.assertEqual(visited.count(TARGET), 2)
        self.assertNotIn(WRONG, visited)
        self.assertNotIn('https://zap-hosting.com/migrate', visited)

    async def test_login_reports_which_step_timed_out(self):
        async def dispatch(route):
            if route.request.method == 'POST':
                await route.fulfill(status=200, content_type='application/json',
                                    body='{"error":"Turnstile verification failed: private-site-response"}')
                return
            await route.fulfill(content_type='text/html', body='''
                <input type="email" aria-label="Email address">
                <button onclick="fetch('/test/request-code', {method: 'POST'})">Continue with email</button>
            ''')

        await self.context.route('**/*', dispatch)
        await self.page.goto(LOGIN)
        mailbox = Mock()
        mailbox.next_uid.return_value = 41
        with patch('zapx.TIMEOUT_MS', 150):
            with self.assertRaisesRegex(FlowError, '等待邮箱验证码输入框超时.*200.*人机验证') as error:
                await self.flow.login('customer@example.test', mailbox, 15)
        self.assertNotIn('private-site-response', str(error.exception))
        mailbox.wait_for_code.assert_not_called()

    async def test_visible_verification_rejection_stops_before_mailbox_poll(self):
        await self.context.route('**/*', lambda route: route.fulfill(content_type='text/html', body="""
            <input type="email">
            <button onclick="document.querySelector('[role=alert]').hidden=false">Continue with email</button>
            <div role="alert" hidden>Turnstile verification failed</div>
        """))
        mailbox = Mock()
        with self.assertRaisesRegex(FlowError, '人机验证.*--interactive-login'):
            await asyncio.wait_for(self.flow.login('customer@example.test', mailbox, 15), 5)
        mailbox.wait_for_code.assert_not_called()

    async def test_solver_supplies_token_via_site_callback_before_email_submission(self):
        async def dispatch(route):
            if route.request.url == DASHBOARD:
                body = '<h1>Dashboard</h1>'
            else:
                body = """
                    <script type="application/json">{"turnstileSiteKey":"0x123456789example"}</script>
                    <input type="email">
                    <div id="challenge"></div>
                    <button onclick="window.submitRequested = true;
                        if (window.token === 'solved-token') document.querySelector('#otp').hidden = false">
                        Continue with email</button>
                    <div id="otp" hidden><input autocomplete="one-time-code"
                        oninput="if (this.value === '012345') location.href='/en/dashboard'"></div>
                    <script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"></script>
                    <script>
                        window.turnstile.render(document.querySelector('#challenge'), {
                            sitekey: '0x123456789example',
                            callback: token => {
                                window.token = token;
                                if (window.submitRequested && token === 'solved-token')
                                    document.querySelector('#otp').hidden = false;
                            }
                        });
                    </script>
                """
            await route.fulfill(content_type='text/html', body=body, headers={
                'Content-Security-Policy': "script-src 'unsafe-inline' https://challenges.cloudflare.com",
            })

        await self.context.route('**/*', dispatch)
        mailbox = Mock()
        mailbox.next_uid.return_value = 41
        mailbox.wait_for_code.return_value = '012345'
        solver = AsyncMock(return_value={'token': 'solved-token', 'user_agent': None})
        with patch('zapx.solve_turnstile', solver):
            await self.flow.login('customer@example.test', mailbox, 15, solver_api_key='example-key')
        solver.assert_awaited_once_with('example-key', LOGIN, '0x123456789example')
        mailbox.wait_for_code.assert_called_once_with(41, 15, 'customer@example.test')
        self.assertEqual(self.page.url, DASHBOARD)

    async def test_single_field_can_submit_without_a_verify_button(self):
        async def dispatch(route):
            body = """<input type="email" aria-label="Email address">
                <button onclick="location.href='/en/login/verify'">Continue with email</button>"""
            if route.request.url.endswith('/verify'):
                body = """<input autocomplete="one-time-code"
                  oninput="if (this.value === '012345') location.href='/en/dashboard'">"""
            elif route.request.url == DASHBOARD:
                body = '<h1>Dashboard</h1>'
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        mailbox = Mock()
        mailbox.next_uid.return_value = 41
        mailbox.wait_for_code.return_value = '012345'
        await self.flow.login('customer@example.test', mailbox, 15)
        self.assertEqual(self.page.url, DASHBOARD)

    async def test_late_cookie_banner_does_not_block_email_submission(self):
        async def dispatch(route):
            if route.request.url == DASHBOARD:
                body = '<h1>Dashboard</h1>'
            else:
                body = """
                    <input type="email" oninput="document.querySelector('#consent').hidden = false">
                    <button onclick="document.querySelector('#otp').hidden = false">Continue with email</button>
                    <div id="consent" hidden style="position: fixed; inset: 0; z-index: 10; background: white">
                        <button onclick="this.parentElement.remove()">Accept all</button>
                    </div>
                    <div id="otp" hidden>
                        <input autocomplete="one-time-code"
                               oninput="if (this.value === '012345') location.href='/en/dashboard'">
                    </div>
                """
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        self.page.set_default_timeout(2000)
        mailbox = Mock()
        mailbox.next_uid.return_value = 41
        mailbox.wait_for_code.return_value = '012345'
        await self.flow.login('customer@example.test', mailbox, 15)
        mailbox.wait_for_code.assert_called_once_with(41, 15, 'customer@example.test')
        self.assertEqual(self.page.url, DASHBOARD)

    async def test_interactive_sign_in_waits_for_browser_user(self):
        async def dispatch(route):
            body = """<input type="email" aria-label="Email address">
                <button onclick="location.href='/en/dashboard'">Complete sign-in</button>"""
            if route.request.url == DASHBOARD:
                body = '<h1>Dashboard</h1>'
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        sign_in = asyncio.create_task(self.flow.wait_for_interactive_login())
        try:
            form = self.page.get_by_role('textbox', name='Email address')
            await form.wait_for(timeout=3000)
            self.assertEqual(await form.input_value(), '')
            self.assertFalse(sign_in.done())
            await self.page.get_by_role('button', name='Complete sign-in').click()
            await asyncio.wait_for(sign_in, 3)
        finally:
            if not sign_in.done():
                sign_in.cancel()
        self.assertEqual(self.page.url, DASHBOARD)

    async def test_interactive_login_uses_mailbox_only_after_user_opens_code_prompt(self):
        async def dispatch(route):
            body = """
                <button onclick="document.querySelector('#code').hidden = false">Finish verification</button>
                <div id="code" hidden>
                  <input autocomplete="one-time-code"
                         oninput="if (this.value === '012345') location.href='/en/dashboard'">
                </div>
            """
            if route.request.url == DASHBOARD:
                body = '<h1>Dashboard</h1>'
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        mailbox = Mock()
        mailbox.wait_for_code.return_value = '012345'
        sign_in = asyncio.create_task(self.flow.wait_for_interactive_login(
            email='customer@example.test', mailbox=mailbox, start_uid=41, otp_timeout=15,
        ))
        try:
            user_action = self.page.get_by_role('button', name='Finish verification')
            await user_action.wait_for(timeout=3000)
            mailbox.wait_for_code.assert_not_called()
            await user_action.click()
            await asyncio.wait_for(sign_in, 3)
        finally:
            if not sign_in.done():
                sign_in.cancel()
        mailbox.wait_for_code.assert_called_once_with(41, 15, 'customer@example.test')
        self.assertEqual(self.page.url, DASHBOARD)

    async def test_chooses_matching_link_and_rejects_error_response(self):
        async def dispatch(route):
            if route.request.url == DASHBOARD:
                await route.fulfill(content_type='text/html', body=f"""
                   <a href='{WRONG}'>Open in Legacy Panel</a>
                   <a href='{TARGET}'>Open in Legacy Panel</a>
                """)
            elif route.request.url == TARGET:
                await route.fulfill(status=403, content_type='text/html', body='Access denied')
            else:
                self.fail('Opened the wrong service')

        await self.context.route('**/*', dispatch)
        await self.page.goto(DASHBOARD)
        with self.assertRaisesRegex(FlowError, '403'):
            await self.flow.open_legacy()

    async def test_legacy_fallback_visits_monitoring_with_cookie_then_refreshes_overview(self):
        visited = []
        legacy_requested = False

        async def dispatch(route):
            nonlocal legacy_requested
            url = route.request.url
            visited.append(url)
            if url == DASHBOARD:
                body = """<button onclick="fetch('/prepare-legacy', {method: 'POST'})">Open in Legacy Panel</button>"""
            elif url == 'https://zap-hosting.com/prepare-legacy':
                legacy_requested = True
                await route.fulfill(status=204)
                return
            elif url == MONITORING:
                self.assertIn('consent=all', (await route.request.all_headers()).get('cookie', ''))
                body = MONITORING_HTML
            else:
                self.assertEqual(url, TARGET)
                self.assertTrue(legacy_requested)
                body = OVERVIEW_HTML + COOKIE_HTML
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        await self.page.goto(DASHBOARD)
        with patch('zapx.LEGACY_FALLBACK_SECONDS', 0.5, create=True), patch('zapx.TIMEOUT_MS', 1500):
            await self.flow.open_legacy()
        await self.flow.visit_monitoring()
        await self.flow.refresh(0)
        self.assertEqual(visited, [
            DASHBOARD, 'https://zap-hosting.com/prepare-legacy',
            TARGET, MONITORING, TARGET, TARGET,
        ])
        self.assertEqual(self.flow.page.url, TARGET)

    async def test_service_name_never_uses_a_siblings_legacy_link(self):
        async def dispatch(route):
            self.assertEqual(route.request.url, DASHBOARD)
            await route.fulfill(content_type='text/html', body=f"""
                <div class='tiles'>
                  <div class='tile'><h3>Right server</h3><button>Migrate to ZapX</button></div>
                  <div class='tile'><h3>Wrong server</h3><a href='{WRONG}'>Open in Legacy Panel</a></div>
                </div>
            """)

        await self.context.route('**/*', dispatch)
        await self.page.goto(DASHBOARD)
        with self.assertRaisesRegex(FlowError, '指定服务卡片'):
            await self.flow.open_legacy('Right server')
        with self.assertRaisesRegex(FlowError, '指向其他 VPS'):
            await self.flow.open_legacy()

    async def test_legacy_navigation_accepts_changed_labels_and_exact_target_link(self):
        visited = []

        async def dispatch(route):
            url = route.request.url
            visited.append(url)
            if url == DASHBOARD:
                body = '<a href="/en/services">Products</a>'
            elif url == SERVICES:
                body = f'<a href="{TARGET}">Manage existing service</a>'
            elif url == TARGET:
                body = OVERVIEW_HTML
            else:
                self.fail('Unexpected navigation')
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        await self.page.goto(DASHBOARD)
        await self.flow.open_legacy()
        self.assertEqual(self.flow.page.url, TARGET)
        self.assertEqual(visited, [DASHBOARD, SERVICES, TARGET])

    async def test_legacy_discovery_retries_dashboard_after_timeout(self):
        dashboard_visits = 0

        async def dispatch(route):
            nonlocal dashboard_visits
            if route.request.url == DASHBOARD:
                dashboard_visits += 1
                body = '<h1>Dashboard</h1>' if dashboard_visits == 1 else (
                    f'<a href="{TARGET}">Open Legacy Panel</a>'
                )
            elif route.request.url == TARGET:
                body = OVERVIEW_HTML
            else:
                self.fail('Unexpected navigation')
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        await self.page.goto(DASHBOARD)
        with patch('zapx.LEGACY_TIMEOUT_MS', 1000):
            await self.flow.open_legacy()
        self.assertEqual(dashboard_visits, 2)
        self.assertEqual(self.flow.page.url, TARGET)

    async def test_legacy_timeout_identifies_missing_control_without_private_data(self):
        dashboard_visits = 0

        async def dispatch(route):
            nonlocal dashboard_visits
            if route.request.url == DASHBOARD:
                dashboard_visits += 1
                body = '<a href="/en/services">My services (1)</a>'
            elif route.request.url == SERVICES:
                body = '<h1>private-account@example.test</h1>'
            else:
                self.fail('Unexpected navigation')
            await route.fulfill(content_type='text/html', body=body)

        await self.context.route('**/*', dispatch)
        await self.page.goto(DASHBOARD)
        with patch('zapx.LEGACY_TIMEOUT_MS', 1000):
            with self.assertRaisesRegex(FlowError, '等待 Open in Legacy Panel 入口超时.*2/2.*My services') as error:
                await self.flow.open_legacy()
        self.assertEqual(dashboard_visits, 2)
        self.assertNotIn('private-account@example.test', str(error.exception))

    async def test_refresh_must_remain_on_target(self):
        async def dispatch(route):
            if route.request.url == TARGET:
                await route.fulfill(status=302, headers={'Location': LOGIN})
            else:
                await route.fulfill(content_type='text/html', body='<h1>Log in</h1>')

        await self.context.route('**/*', dispatch)
        with self.assertRaisesRegex(FlowError, '刷新'):
            await self.flow.refresh(0)


if __name__ == '__main__':
    unittest.main()
