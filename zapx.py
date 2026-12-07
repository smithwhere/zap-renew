"""ZapX's public sign-in UI and read-only IMAP verification mail."""
import asyncio
import imaplib
import re
import ssl
import time
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from yes_captcha import solve_turnstile


LOGIN_URL = 'https://zap-hosting.com/en/login'
DASHBOARD_URL = 'https://zap-hosting.com/en/dashboard'
LEGACY_HOST = 'legacy.zap-hosting.com'
LEGACY_PATH = re.compile(r'/en/customer/vserver/show/(\d+)/overview/?')
CODE = re.compile(r'(?<!\d)\d{6}(?!\d)', re.ASCII)
AUTH_SUBJECT = re.compile(r'\b(?:otp|passcode|one[ -]time password|(?:your|zapx) (?:zapx )?code)\b', re.I)
AUTH_LABEL = re.compile(r'\b(?:verification|sign[ -]?in|log[ -]?in|security|one[ -]time)\s+code\b', re.I)
EMAIL_INPUT = 'input[type=email]:visible'
OTP_INPUT = ('input[autocomplete=one-time-code]:visible, input[inputmode=numeric]:visible, '
             'input[maxlength="1"]:visible, input[maxlength="6"]:visible, '
             'input[name="code"]:visible, input[aria-label*="code" i]:visible, '
             'input[placeholder*="code" i]:visible')
TIMEOUT_MS = 30000
LEGACY_TIMEOUT_MS = 60000
LEGACY_NAV_ATTEMPTS = 2
INTERACTIVE_LOGIN_TIMEOUT_MS = 300000
LEGACY_FALLBACK_SECONDS = 8

TURNSTILE_SCRIPT = 'https://challenges.cloudflare.com/turnstile/v0/api.js**'
TURNSTILE_STUB = """
window.turnstile = {
    render(element, options) {
        window.__zapWidget = options;
        return 'zap-widget';
    },
    reset() {},
    remove() {}
};
"""
SITE_KEY = re.compile(r'turnstileSiteKey\\*":\\*"([A-Za-z0-9_-]{10,100})')

LOGIN_ERROR_PATTERNS = (
    ('站点提示需要或未通过人机验证', r'captcha|turnstile|security check|verify (?:that )?you(?: are|.re) human'),
    ('站点限制请求频率', r'too many (?:requests|attempts)|rate limit|try again in \d+|too often'),
    ('站点拒绝邮件地址', r'invalid (?:e mail|email|address)|(?:e mail|email) (?:not allowed|not supported)|disposable'),
    ('站点报告验证码发送失败', r'couldn.t send|could not send|failed to send|unable to send|error sending'),
    ('站点报告请求受限', r'access denied|forbidden|request (?:blocked|denied)|not authorized'),
    ('站点报告服务异常', r'something went wrong|internal server error|temporarily unavailable|try again later'),
)


class FlowError(RuntimeError):
    """A fixed message safe to include in an Actions log."""


class EmailText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ('style', 'script', 'head'):
            self.hidden = True
        if tag == 'br':
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('style', 'script', 'head'):
            self.hidden = False
        if tag in ('div', 'p', 'td', 'tr', 'li', 'h1', 'h2'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def verification_code(raw, recipient):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    sender = parseaddr(str(message.get('From', '')))[1]
    domain = sender.rpartition('@')[2].lower()
    if domain != 'zap-hosting.com' and not domain.endswith('.zap-hosting.com'):
        return None

    recipients = [str(value) for header in ('To', 'Delivered-To', 'X-Original-To', 'Envelope-To')
                  for value in message.get_all(header, [])]
    if recipient.casefold() not in {address.casefold() for _, address in getaddresses(recipients)}:
        return None

    subject = str(message.get('Subject', ''))
    body = message.get_body(preferencelist=('plain', 'html'))
    content = body.get_content() if body else ''
    if body and body.get_content_subtype() == 'html':
        parser = EmailText()
        parser.feed(content)
        content = ''.join(parser.parts)
    if not (AUTH_SUBJECT.search(subject) or AUTH_LABEL.search(subject) or AUTH_LABEL.search(content)):
        return None

    standalone = {line.strip() for line in content.splitlines() if CODE.fullmatch(line.strip())}
    codes = set(CODE.findall(subject)) | standalone
    if not codes:
        codes = set(CODE.findall(content))
    return codes.pop() if len(codes) == 1 else None


class ImapMailbox:
    def __init__(self, host, user, password, *, provider='Zoho', credential='ZOHO_MAIL_APP_PASSWORD'):
        self.host = host
        self.user = user
        self.password = password
        self.provider = provider
        self.credential = credential
        self.connection = None

    def connect(self):
        if not self.password:
            raise FlowError(f'请配置 {self.credential}')
        try:
            self.connection = imaplib.IMAP4_SSL(
                self.host, 993, ssl_context=ssl.create_default_context(), timeout=15,
            )
            self.connection.login(self.user, self.password)
            if self.host == 'imap.qq.com' and 'ID' in self.connection.capabilities:
                self.connection.xatom('ID', '("name" "zap-renew")')
        except imaplib.IMAP4.error:
            raise FlowError(f'{self.provider} IMAP 认证失败，请检查 IMAP 设置和 {self.credential}') from None
        except OSError:
            raise FlowError(f'无法连接 {self.provider} IMAP，请检查 TCP 993 连通性') from None

    def close(self):
        if self.connection is not None:
            try:
                self.connection.logout()
            except (imaplib.IMAP4.error, OSError):
                pass

    def next_uid(self):
        # Read the current mailbox boundary just before clicking Continue with email.
        try:
            if self.connection.select('INBOX', readonly=True)[0] != 'OK':
                raise FlowError(f'无法以只读模式打开 {self.provider} INBOX')
            _, values = self.connection.response('UIDNEXT')
        except (imaplib.IMAP4.error, OSError):
            raise FlowError(f'无法打开 {self.provider} INBOX，请检查 IMAP 服务状态') from None
        if not values or not values[0] or not values[0].isdigit():
            raise FlowError(f'{self.provider} IMAP 未提供当前收件箱的 UIDNEXT')
        return int(values[0])

    def wait_for_code(self, start_uid, timeout, recipient):
        deadline = time.monotonic() + timeout
        seen = set()
        reconnects = 0
        while True:
            try:
                if self.host == 'imap.qq.com':
                    status, rows = self.connection.uid('SEARCH', None, 'UID', f'{start_uid}:*')
                else:
                    status, rows = self.connection.uid(
                        'SEARCH', None, 'UID', f'{start_uid}:4294967295', 'HEADER', 'FROM', '"zap-hosting.com"',
                    )
                if status != 'OK':
                    raise FlowError(f'{self.provider} IMAP 无法搜索新邮件')
                uids = sorted(map(int, (rows[0] or b'').split()) if rows else [], reverse=True)
                for uid in uids:
                    if uid < start_uid or uid in seen:
                        continue
                    status, parts = self.connection.uid('FETCH', str(uid).encode(), '(BODY.PEEK[])')
                    if status != 'OK':
                        raise FlowError(f'{self.provider} IMAP 无法读取验证码邮件')
                    for part in parts:
                        if isinstance(part, tuple) and isinstance(part[1], bytes):
                            code = verification_code(part[1], recipient)
                            if code:
                                return code
                    seen.add(uid)
            except (imaplib.IMAP4.error, OSError) as error:
                if reconnects >= 2 or time.monotonic() >= deadline:
                    kind = '服务器拒绝命令' if type(error) is imaplib.IMAP4.error else '连接中断'
                    raise FlowError(f'等待验证码期间 {self.provider} IMAP {kind}，重新连接失败') from None
                reconnects += 1
                self.close()
                self.connect()
                try:
                    if self.connection.select('INBOX', readonly=True)[0] != 'OK':
                        raise FlowError(f'无法以只读模式重新打开 {self.provider} INBOX')
                except (imaplib.IMAP4.error, OSError):
                    raise FlowError(f'无法重新打开 {self.provider} INBOX') from None
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FlowError(f'等待 {self.provider} 收件箱中的新 ZAP 验证码超时')
            time.sleep(min(3, remaining))


def mailbox_for(email, config):
    if email.rpartition('@')[2].casefold() == 'qq.com':
        return ImapMailbox(
            'imap.qq.com', email, ''.join(config.get('QQ_MAIL_AUTH_CODE', '').split()),
            provider='QQ 邮箱', credential='QQ_MAIL_AUTH_CODE',
        )

    host = config.get('ZOHO_MAIL_HOST') or 'imappro.zoho.com'
    if host not in ('imap.zoho.com', 'imappro.zoho.com'):
        raise FlowError('ZOHO_MAIL_HOST 应为 Zoho Mail 美国数据中心的官方 IMAP 主机')
    return ImapMailbox(
        host, config.get('ZOHO_MAIL_USER') or email, config.get('ZOHO_MAIL_APP_PASSWORD', ''),
    )


def matches_url(url, target):
    current, expected = urlsplit(url), urlsplit(target)
    return (current.scheme, current.netloc, current.path.rstrip('/')) == (
        expected.scheme, expected.netloc, expected.path.rstrip('/'),
    )


def valid_legacy_url(url):
    parsed = urlsplit(url)
    return (parsed.scheme == 'https' and parsed.netloc == LEGACY_HOST
            and LEGACY_PATH.fullmatch(parsed.path) and not parsed.query and not parsed.fragment)


class ZapX:
    def __init__(self, page, target):
        if not valid_legacy_url(target):
            raise FlowError('ZAP_VPS_URL 必须是 Legacy Panel 的 VPS overview 链接')
        self.page = page
        self.target = target

    def service_nav(self):
        name = re.compile(r'^\s*(?:(?:My|All|Your)\s+)?services(?:\s*\(\d+\))?\s*$', re.I)
        return self.page.get_by_role('link', name=name).or_(
            self.page.get_by_role('button', name=name),
        ).or_(self.page.get_by_role('tab', name=name)).or_(
            self.page.get_by_role('menuitem', name=name),
        ).or_(self.page.locator('a[href="/en/services"], a[href="/en/services/"], '
                               'a[href="https://zap-hosting.com/en/services"], '
                               'a[href="https://zap-hosting.com/en/services/"]')).filter(visible=True)

    def legacy_controls(self, scope):
        name = re.compile(r'^\s*(?:Open\s+(?:in\s+)?(?:the\s+)?Legacy\s+Panel|'
                          r'Legacy\s+Panel|Go\s+to\s+(?:the\s+)?Legacy\s+Panel)\s*$', re.I)
        # Exact target links are safe even if the accessible label changed.
        target = self.target.rstrip('/')
        direct = scope.locator(f'a[href="{target}"], a[href="{target}/"]')
        return scope.get_by_role('link', name=name).or_(
            scope.get_by_role('button', name=name),
        ).or_(scope.get_by_role('menuitem', name=name)).or_(direct).filter(visible=True)

    async def has_session(self):
        await self.page.goto(DASHBOARD_URL, wait_until='domcontentloaded', timeout=TIMEOUT_MS)
        ready = self.service_nav().or_(self.legacy_controls(self.page)).or_(self.page.locator(EMAIL_INPUT))
        await ready.first.wait_for(timeout=TIMEOUT_MS)
        return matches_url(self.page.url, DASHBOARD_URL) and not await self.page.locator(EMAIL_INPUT).count()

    async def wait_for_interactive_login(self, *, email=None, mailbox=None, start_uid=None, otp_timeout=120):
        await self.page.goto(LOGIN_URL, wait_until='domcontentloaded', timeout=TIMEOUT_MS)
        deadline = time.monotonic() + INTERACTIVE_LOGIN_TIMEOUT_MS / 1000
        fields = self.page.locator(OTP_INPUT)
        while mailbox is not None and time.monotonic() < deadline:
            if matches_url(self.page.url, DASHBOARD_URL):
                return
            if self.is_code_page() and await fields.first.is_visible():
                remaining = max(1, int(deadline - time.monotonic()))
                try:
                    code = await asyncio.to_thread(mailbox.wait_for_code, start_uid, min(otp_timeout, remaining), email)
                except FlowError as error:
                    print(f'{error}。请在浏览器中手动填写邮件验证码。', flush=True)
                else:
                    if self.is_code_page() and await fields.first.is_visible():
                        await self.submit_code(code)
                break
            await asyncio.sleep(0.2)
        try:
            await self.page.wait_for_url(
                lambda url: matches_url(url, DASHBOARD_URL), timeout=max(1, (deadline - time.monotonic()) * 1000),
            )
        except BrowserTimeout:
            raise FlowError('等待在本地浏览器完成 ZapX 登录超时') from None

    def cookie_consent_button(self):
        return self.page.get_by_role('button', name=re.compile(r'^Accept all$', re.I)).first

    async def accept_cookies(self, *, wait_for_banner=False):
        button = self.cookie_consent_button()
        if wait_for_banner:
            try:
                await button.wait_for(timeout=3000)
            except BrowserTimeout:
                return
        if await button.is_visible():
            await button.click(timeout=5000)
            if wait_for_banner:
                await button.wait_for(state='hidden', timeout=5000)

    def is_code_page(self):
        return bool(re.fullmatch(r'https://zap-hosting\.com/en/login(?:/[^?#]*)?(?:[?#].*)?', self.page.url))

    async def submit_code(self, code):
        if not self.is_code_page():
            raise FlowError('ZAP 验证码页面地址已变化')
        fields = self.page.locator(OTP_INPUT)
        count = await fields.count()
        if count == 6:
            for field, digit in zip(await fields.all(), code):
                await field.press_sequentially(digit)
        elif count == 1:
            await fields.first.press_sequentially(code)
        else:
            raise FlowError('无法识别 ZAP 的验证码输入框')

        submit = self.page.get_by_role('button', name=re.compile(
            r'^(?:Verify(?: code| email| and (?:log in|continue))?|Confirm(?: code)?|Continue|Log in|Sign in)$', re.I,
        )).filter(visible=True).first
        if self.is_code_page() and await submit.is_visible() and await submit.is_enabled():
            await submit.click()

    async def login(self, email, mailbox, timeout, *, solver_api_key=''):
        phase = '打开 ZapX 登录页'
        post_responses = []

        def record_response(response):
            host = urlsplit(response.url).hostname
            if len(post_responses) < 8 and response.request.method == 'POST' and (
                host == 'zap-hosting.com' or (host and host.endswith('.zap-hosting.com'))
            ):
                post_responses.append(response)

        self.page.on('response', record_response)
        route_installed = False
        try:
            if solver_api_key:
                async def substitute_widget(route):
                    await route.fulfill(status=200, content_type='application/javascript', body=TURNSTILE_STUB)
                await self.page.route(TURNSTILE_SCRIPT, substitute_widget)
                route_installed = True
            if solver_api_key or not matches_url(self.page.url, LOGIN_URL):
                response = await self.page.goto(LOGIN_URL, wait_until='domcontentloaded', timeout=TIMEOUT_MS)
                if response is not None and response.status >= 400:
                    raise FlowError(f'ZapX 登录页返回 HTTP {response.status}')
            phase = 'ZapX 邮箱登录表单'
            form = self.page.locator(EMAIL_INPUT).first
            await form.wait_for(timeout=TIMEOUT_MS)
            if solver_api_key:
                await self.page.wait_for_load_state('networkidle', timeout=TIMEOUT_MS)
            if not matches_url(self.page.url, LOGIN_URL):
                raise FlowError('ZapX 登录页跳转到了意外地址')
            consent = self.cookie_consent_button()
            await self.page.add_locator_handler(consent, self.accept_cookies, times=1)
            try:
                await form.fill(email)
                start_uid = await asyncio.to_thread(mailbox.next_uid)
                if solver_api_key:
                    phase = '读取 Turnstile sitekey'
                    sitekey = SITE_KEY.search(await self.page.content())
                    if not sitekey:
                        raise FlowError('无法从 ZAP 登录页读取 Turnstile sitekey')
                    phase = '等待 YesCaptcha 验证'
                    solution = await solve_turnstile(solver_api_key, LOGIN_URL, sitekey.group(1))
                    if not matches_url(self.page.url, LOGIN_URL):
                        raise FlowError('ZAP 登录页跳转到了意外地址')
                    widget_ready = await self.page.evaluate(
                        '() => typeof window.__zapWidget?.callback === "function"',
                    )
                    if widget_ready:
                        await self.page.evaluate('(token) => window.__zapWidget.callback(token)', solution['token'])
                phase = '发送邮箱验证码'
                await self.page.get_by_role('button', name='Continue with email', exact=True).click()
                if solver_api_key and not widget_ready:
                    phase = '等待 Turnstile 控件'
                    await self.page.wait_for_function('() => typeof window.__zapWidget?.callback === "function"',
                                                      timeout=TIMEOUT_MS)
                    await self.page.evaluate('(token) => window.__zapWidget.callback(token)', solution['token'])
                if solver_api_key:
                    del solution
            finally:
                await self.page.remove_locator_handler(consent)

            phase = '邮箱验证码输入框'
            fields = self.page.locator(OTP_INPUT)
            challenge_error = self.page.locator('[role=alert]:visible, [data-type=error]:visible').filter(
                has_text=re.compile(LOGIN_ERROR_PATTERNS[0][1], re.I),
            )
            await fields.or_(challenge_error).first.wait_for(timeout=TIMEOUT_MS)
            if not await fields.first.is_visible() and await challenge_error.first.is_visible():
                raise FlowError('ZAP 要求完成人机验证。请在本地运行 python zap-renew.py --interactive-login')
            if not self.is_code_page():
                raise FlowError('ZAP 验证码页面地址已变化')
            code = await asyncio.to_thread(mailbox.wait_for_code, start_uid, timeout, email)
            phase = '填写和提交邮箱验证码'
            await self.submit_code(code)
            phase = '跳转到 ZapX Dashboard'
            await self.page.wait_for_url(lambda url: matches_url(url, DASHBOARD_URL), timeout=TIMEOUT_MS)
        except BrowserTimeout:
            details = []
            if post_responses:
                details.append('ZAP POST 状态 ' + ', '.join(str(response.status) for response in post_responses))
            else:
                details.append('未收到 ZAP POST 响应')
            errors = []
            try:
                challenge = (
                    'just a moment' in (await self.page.title()).lower()
                    or await self.page.locator(
                        '#challenge-form, #challenge-running, iframe[src*="challenges.cloudflare.com"]:visible',
                    ).first.is_visible()
                )
                if challenge:
                    details.append('网站显示额外验证')
                if await self.page.get_by_role('heading', name='Enter code', exact=True).is_visible():
                    details.append('页面已显示 Enter code 标题')
                elif await self.page.locator(EMAIL_INPUT).first.is_visible():
                    details.append('页面仍显示邮箱输入框')
                visible_errors = self.page.locator('[role=alert]:visible, [data-type=error]:visible')
                errors = [text.strip() for text in await visible_errors.all_text_contents() if text.strip()]
                if errors:
                    details.append('页面显示错误提示')
            except BrowserError:
                pass
            for response in post_responses[-3:]:
                content_type = response.headers.get('content-type', '').lower()
                if (response.status != 204 and any(kind in content_type
                        for kind in ('application/json', 'text/plain', 'text/x-component'))):
                    try:
                        body = await asyncio.wait_for(response.text(), timeout=2)
                        errors.append(body[:16384])
                    except (BrowserError, asyncio.TimeoutError, UnicodeError):
                        pass
            error_text = ' '.join(errors).lower().replace('_', ' ').replace('-', ' ')
            details.extend(label for label, pattern in LOGIN_ERROR_PATTERNS if re.search(pattern, error_text))
            if LOGIN_ERROR_PATTERNS[0][0] in details:
                details.append('请在本地运行 python zap-renew.py --interactive-login')
            raise FlowError(f'等待{phase}超时（{"；".join(details)}）') from None
        finally:
            if route_installed:
                await self.page.unroute(TURNSTILE_SCRIPT, substitute_widget)
            self.page.remove_listener('response', record_response)

    async def select_legacy_control(self, controls, service_name):
        entries = []
        for control in await controls.all():
            href = await control.get_attribute('href')
            url = urljoin(self.page.url, href) if href else ''
            entries.append((control, url))
        direct = [control for control, url in entries if matches_url(url, self.target)]
        if len(direct) == 1:
            return direct[0]
        if service_name:
            title = self.page.get_by_text(service_name, exact=True).filter(visible=True)
            if await title.count() != 1:
                raise FlowError('找不到唯一的 ZAP_SERVICE_NAME 服务卡片')
            card = title.locator("xpath=ancestor::*[self::article or self::li or @role='listitem' "
                                 "or @data-service-id or @data-slot='card' or @data-testid='service-card'][1]")
            if not await card.count():
                # Identify the card by its repeated sibling layout, without searching the shared grid.
                depth = await title.evaluate('''(el) => {
                    let depth = 0;
                    for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
                        depth += 1;
                        if (node.tagName === 'DIV' && node.className && [...node.parentElement.children].some(
                            sibling => sibling !== node && sibling.tagName === node.tagName
                                && sibling.className === node.className && sibling.getClientRects().length
                        )) return depth;
                    }
                    return 0;
                }''')
                if depth:
                    card = title.locator('xpath=' + '/'.join(['..'] * depth))
            if await card.count():
                candidates = self.legacy_controls(card)
                if await candidates.count() == 1:
                    control = candidates.first
                    href = await control.get_attribute('href')
                    if href and self.is_other_vps(urljoin(self.page.url, href)):
                        raise FlowError('指定服务卡片的入口指向其他 VPS')
                    return control
            raise FlowError('指定服务卡片中找不到唯一的 Open in Legacy Panel')

        if len(entries) == 1:
            control, url = entries[0]
            if self.is_other_vps(url):
                raise FlowError('旧面板入口指向其他 VPS')
            return control
        raise FlowError('有多个旧面板入口，请将目标 VPS 卡片名称设置为 ZAP_SERVICE_NAME')

    def is_other_vps(self, url):
        parsed = urlsplit(url)
        return (parsed.netloc == LEGACY_HOST and LEGACY_PATH.fullmatch(parsed.path)
                and not matches_url(url, self.target))

    def legacy_location(self):
        # Log only fixed categories, never account data, URL parameters, HTML or cookies.
        if matches_url(self.page.url, self.target):
            return '目标 Overview'
        parsed = urlsplit(self.page.url)
        if parsed.hostname == 'zap-hosting.com':
            if parsed.path.rstrip('/') == '/en/dashboard':
                return 'Dashboard'
            if parsed.path.rstrip('/') == '/en/services':
                return 'My services'
            if parsed.path.startswith('/en/login'):
                return '登录页'
            return 'ZapX 其他页面'
        if parsed.hostname == LEGACY_HOST:
            return 'Legacy 其他页面'
        return '其他页面'

    async def legacy_diagnostic(self):
        # Log only fixed page categories and counts; never private page content.
        location = self.legacy_location()
        try:
            nav, controls = await asyncio.wait_for(asyncio.gather(
                self.service_nav().count(), self.legacy_controls(self.page).count(),
            ), timeout=2)
            return f'页面：{location}，服务导航={nav}，旧面板入口={controls}'
        except (BrowserError, asyncio.TimeoutError):
            return f'页面：{location}，控件数量不可用'

    async def find_legacy_entry(self, service_name):
        for attempt in range(1, LEGACY_NAV_ATTEMPTS + 1):
            phase = '处理 Cookie 提示'
            try:
                await self.accept_cookies()
                controls = self.legacy_controls(self.page)
                nav = self.service_nav()
                phase = '等待 My services 或 Legacy Panel 入口'
                print(f'[VPS] {phase}（第 {attempt}/{LEGACY_NAV_ATTEMPTS} 次）', flush=True)
                await controls.or_(nav).first.wait_for(timeout=LEGACY_TIMEOUT_MS)
                if not await controls.count() and await nav.count():
                    phase = '点击 My services'
                    await self.accept_cookies()
                    await nav.first.click(timeout=LEGACY_TIMEOUT_MS)
                    phase = '处理服务页 Cookie 提示'
                    await self.accept_cookies()
                phase = '等待 Open in Legacy Panel 入口'
                await controls.first.wait_for(timeout=LEGACY_TIMEOUT_MS)
                phase = '选择指定 VPS 入口'
                return await self.select_legacy_control(controls, service_name)
            except BrowserTimeout:
                location = self.legacy_location()
                details = await self.legacy_diagnostic()
                message = f'{phase}超时（第 {attempt}/{LEGACY_NAV_ATTEMPTS} 次，{details}）'
                print(f'[VPS] {message}', flush=True)
                # Retry discovery, not the Legacy sign-in action or access-denial errors.
                if attempt == LEGACY_NAV_ATTEMPTS or location not in ('Dashboard', 'My services', 'ZapX 其他页面'):
                    raise FlowError(message) from None
                try:
                    response = await self.page.goto(
                        DASHBOARD_URL, wait_until='domcontentloaded', timeout=LEGACY_TIMEOUT_MS,
                    )
                    if response is not None and response.status >= 400:
                        raise FlowError(f'重新打开 Dashboard 返回 HTTP {response.status}')
                except BrowserTimeout:
                    raise FlowError('重新打开 Dashboard 超时') from None
                if self.legacy_location() != 'Dashboard':
                    raise FlowError('重试时未返回 Dashboard，请检查登录会话') from None

    async def open_legacy(self, service_name=''):
        control = await self.find_legacy_entry(service_name)
        print('[VPS] 已定位旧面板入口，等待目标 Overview', flush=True)

        context = self.page.context
        source_url = self.page.url
        others = set(context.pages) - {self.page}
        responses = []

        def record(response):
            if response.request.is_navigation_request() and matches_url(response.url, self.target):
                responses.append(response)

        context.on('response', record)
        phase = '点击 Legacy Panel 入口'
        try:
            await control.click(timeout=LEGACY_TIMEOUT_MS)
            phase = '等待 Legacy Panel 跳转至目标 Overview'
            started = time.monotonic()
            deadline = started + LEGACY_TIMEOUT_MS / 1000
            while time.monotonic() < deadline:
                candidates = [page for page in context.pages if page not in others]
                for page in candidates:
                    if matches_url(page.url, self.target):
                        await page.wait_for_load_state('domcontentloaded', timeout=LEGACY_TIMEOUT_MS)
                        if not matches_url(page.url, self.target):
                            continue
                        response = responses[-1] if responses else None
                        await self.check_vps(page, response, '打开')
                        self.page = page
                        return
                    if self.is_other_vps(page.url):
                        raise FlowError('旧面板打开了其他 VPS，请确认 ZAP_SERVICE_NAME')
                if (candidates == [self.page] and matches_url(self.page.url, source_url)
                        and time.monotonic() - started >= LEGACY_FALLBACK_SECONDS):
                    # The dashboard action can establish the Legacy session without a visible popup.
                    response = await self.page.goto(self.target, wait_until='domcontentloaded', timeout=LEGACY_TIMEOUT_MS)
                    await self.check_vps(self.page, response, '打开')
                    return
                await asyncio.sleep(0.25)
            details = await self.legacy_diagnostic()
            raise FlowError(f'Open in Legacy Panel 未跳转到指定 VPS overview（{details}）')
        except BrowserTimeout:
            details = await self.legacy_diagnostic()
            raise FlowError(f'{phase}超时（{details}）；未重复点击旧面板入口') from None
        finally:
            context.remove_listener('response', record)

    async def check_vps(self, page, response, action, *, expected_url=None):
        if response is not None and response.status >= 400:
            raise FlowError(f'{action}后的 VPS 页面返回 HTTP {response.status}')
        expected_url = expected_url or self.target
        if not matches_url(page.url, expected_url):
            raise FlowError(f'{action}后浏览器未停留在指定 VPS 页面')
        title = (await page.title()).lower()
        error_heading = page.get_by_role('heading', name=re.compile(
            r'^(?:Log in|Sign in|Access denied|Forbidden|Service unavailable)$', re.I,
        )).first
        if (any(text in title for text in ('just a moment', 'access denied', 'attention required'))
                or await error_heading.is_visible()):
            raise FlowError(f'{action}后旧面板显示验证或拒绝页面')

        if matches_url(expected_url, self.target):
            ready = 'overview - zap-hosting' in title
        else:
            ready = await page.get_by_role('heading', name='Resource Monitor', exact=True).is_visible()
        if not ready:
            raise FlowError(f'{action}后未确认指定 VPS 页面已加载')

    async def read_vps_page(self, url, action):
        for attempt in range(1, LEGACY_NAV_ATTEMPTS + 1):
            print(f'[VPS] {action}（第 {attempt}/{LEGACY_NAV_ATTEMPTS} 次）', flush=True)
            try:
                response = await self.page.goto(url, wait_until='domcontentloaded', timeout=LEGACY_TIMEOUT_MS)
            except BrowserTimeout:
                location = self.legacy_location()
                if attempt == LEGACY_NAV_ATTEMPTS or location not in ('目标 Overview', 'Legacy 其他页面'):
                    raise FlowError(f'{action}超时（页面：{location}）') from None
                print(f'[VPS] {action}超时，重试一次只读页面加载', flush=True)
                continue
            await self.check_vps(self.page, response, action, expected_url=url)
            return

    async def visit_monitoring(self):
        try:
            await self.accept_cookies(wait_for_banner=True)
        except BrowserTimeout:
            raise FlowError('Legacy Panel Cookie 提示处理超时') from None
        monitoring = self.target.rstrip('/').rsplit('/', 1)[0] + '/monitoring/'
        await self.read_vps_page(monitoring, '打开 Monitoring')
        await self.read_vps_page(self.target, '返回 Overview')

    async def refresh(self, stay_duration):
        await asyncio.sleep(stay_duration)
        try:
            response = await self.page.reload(wait_until='domcontentloaded', timeout=LEGACY_TIMEOUT_MS)
        except BrowserTimeout:
            if self.legacy_location() != '目标 Overview':
                raise FlowError(f'刷新超时（页面：{self.legacy_location()}）') from None
            print('[VPS] 刷新超时，重试只读页面加载', flush=True)
            await self.read_vps_page(self.target, '刷新重试')
            return
        await self.check_vps(self.page, response, '刷新')
