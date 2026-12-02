#!/usr/bin/env python3
"""ZAP-Hosting Lifetime VPS 保活脚本。

cron: 0 8 * * 1
new Env('zap-renew')
"""
import argparse
import asyncio
import hashlib
import json
import os
import smtplib
import ssl
import tempfile
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote, urlparse

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout
from playwright.async_api import async_playwright

from zapx import FlowError, ZapX, mailbox_for, valid_legacy_url
from yes_captcha import YesCaptchaError


SESSION_DIR = Path(__file__).parent / 'sessions'


def browser_proxy(proxy_url: str):
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    if (parsed.scheme not in ('http', 'https', 'socks5') or not parsed.hostname
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise ValueError('ZAP_PROXY_URL 必须是 HTTP/HTTPS 或无密码 SOCKS5 代理地址')
    try:
        parsed.port  # 检查端口格式；错误信息不包含凭据。
    except ValueError:
        raise ValueError('ZAP_PROXY_URL 的端口无效') from None
    if parsed.scheme == 'socks5' and (parsed.username or parsed.password):
        raise ValueError('浏览器不支持带认证的 SOCKS5 代理')
    config = {'server': f'{parsed.scheme}://{parsed.netloc.rsplit("@", 1)[-1]}'}
    if parsed.username is not None:
        config['username'] = unquote(parsed.username)
        config['password'] = unquote(parsed.password or '')
    return config


def send_email(title: str, content: str) -> bool:
    username = os.environ.get('SMTP_USERNAME', '')
    password = os.environ.get('SMTP_PASSWORD', '')
    recipient = os.environ.get('SMTP_TO', '')
    if not any((username, password, recipient)):
        return True  # 邮件通知为可选功能。
    if not all((username, password, recipient)):
        Logger.log('邮件', 'SMTP_USERNAME、SMTP_PASSWORD、SMTP_TO 配置不完整', 'ERROR')
        return False
    message = EmailMessage()
    message['Subject'] = title
    message['From'] = username
    message['To'] = recipient
    message.set_content(content)
    try:
        with smtplib.SMTP_SSL(
            os.environ.get('SMTP_HOST', 'smtp.qq.com'),
            int(os.environ.get('SMTP_PORT', '465')),
            context=ssl.create_default_context(), timeout=30,
        ) as smtp:
            smtp.login(username, password)
            refused = smtp.send_message(message)
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
        Logger.log('邮件', '通知已被邮件服务器接受', 'OK')
        return True
    except (OSError, smtplib.SMTPException, ValueError) as error:
        Logger.log('邮件', f'发送失败: {type(error).__name__}', 'ERROR')
        return False


# 青龙通知
try:
    from notify import send as notify_send
except ImportError:
    def notify_send(title, content): print(f"[通知] {title}: {content}")


class Logger:
    @staticmethod
    def log(step: str, msg: str, status: str = "INFO"):
        timestamp = datetime.now().strftime("%H:%M:%S")
        symbols = {"INFO": "ℹ", "OK": "✓", "WARN": "⚠", "ERROR": "✗", "WAIT": "⏳"}
        symbol = symbols.get(status, "•")
        print(f"[{timestamp}] [{step}] {symbol} {msg}")


def parse_accounts(value):
    # Old configurations may still include a Legacy password after the address.
    emails = (part.split(':', 1)[0].strip() for part in value.split(','))
    return list(dict.fromkeys(email for email in emails if email))


def read_session(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


async def save_session(context, path):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    state = await context.storage_state()
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(state, handle)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


async def run_account(browser, email, target, mailbox, stay_duration, otp_timeout, *, interactive_login):
    filename = hashlib.sha256(email.casefold().encode()).hexdigest() + '-zapx.json'
    session_file = SESSION_DIR / filename
    persist = os.environ.get('GITHUB_ACTIONS') != 'true'
    state = read_session(session_file) if persist else None
    try:
        context = await browser.new_context(storage_state=state)
    except (BrowserError, TypeError, ValueError):
        if state is None:
            raise
        context = await browser.new_context()
        state = None
    try:
        flow = ZapX(await context.new_page(), target)
        session_valid = False
        if state is not None:
            try:
                session_valid = await flow.has_session()
            except BrowserTimeout:
                if not interactive_login:
                    raise

        if session_valid:
            Logger.log('登录', '已复用本地 ZapX 会话', 'OK')
        elif interactive_login:
            start_uid = None
            try:
                if mailbox is not None and mailbox.password:
                    try:
                        await asyncio.to_thread(mailbox.connect)
                        start_uid = await asyncio.to_thread(mailbox.next_uid)
                    except FlowError as error:
                        Logger.log('收件', str(error), 'WARN')
                instruction = '脚本将通过 IMAP 填写邮件验证码' if start_uid is not None else '请手动填写邮件验证码'
                Logger.log('登录', f'请在打开的浏览器提交邮箱并完成网站验证，{instruction}', 'WAIT')
                await flow.wait_for_interactive_login(
                    email=email, mailbox=mailbox if start_uid is not None else None,
                    start_uid=start_uid, otp_timeout=otp_timeout,
                )
            finally:
                if mailbox is not None:
                    await asyncio.to_thread(mailbox.close)
            Logger.log('登录', '已进入 Dashboard', 'OK')
        else:
            Logger.log('登录', f'使用 {mailbox.provider} 收件箱接收 ZapX 验证码', 'WAIT')
            if os.environ.get('YESCAPTCHA_API_KEY', '').strip():
                Logger.log('验证', '已启用 YesCaptcha Turnstile 处理', 'WAIT')
            try:
                await asyncio.to_thread(mailbox.connect)
                await flow.login(
                    email, mailbox, otp_timeout,
                    solver_api_key=os.environ.get('YESCAPTCHA_API_KEY', '').strip(),
                )
            finally:
                await asyncio.to_thread(mailbox.close)
            Logger.log('登录', '已进入 Dashboard', 'OK')

        Logger.log('VPS', '从 My services 打开旧面板', 'WAIT')
        await flow.open_legacy(os.environ.get('ZAP_SERVICE_NAME', '').strip())
        await flow.visit_monitoring()
        Logger.log('保活', f'已查看 Monitoring 并返回 Overview，停留 {stay_duration} 秒后刷新', 'WAIT')
        await flow.refresh(stay_duration)
        if persist:
            try:
                await save_session(context, session_file)
            except OSError:
                Logger.log('会话', '本次会话未能保存', 'WARN')
        Logger.log('保活', '已刷新指定 VPS 详情页', 'OK')
    finally:
        await context.close()


async def main(*, interactive_login=False):
    if interactive_login and os.environ.get('GITHUB_ACTIONS') == 'true':
        Logger.log('配置', '交互登录需要本地可见的浏览器窗口', 'ERROR')
        return False

    accounts = parse_accounts(os.environ.get('ZAP_ACCOUNT') or os.environ.get('ACCOUNTS_ZAP')
                              or os.environ.get('ACCOUNTS', ''))
    target = os.environ.get('ZAP_VPS_URL', '').strip()
    if not accounts or not valid_legacy_url(target):
        Logger.log('配置', '请设置 ZAP_ACCOUNT 和有效的 ZAP_VPS_URL', 'ERROR')
        return False
    try:
        proxy = browser_proxy(os.environ.get('ZAP_PROXY_URL', '').strip())
        stay_duration = int(os.environ.get('STAY_DURATION', '10'))
        otp_timeout = int(os.environ.get('ZAP_OTP_TIMEOUT', '120'))
        if stay_duration < 0 or otp_timeout < 1:
            raise ValueError
    except ValueError:
        Logger.log('配置', '请检查 ZAP_PROXY_URL、STAY_DURATION 和 ZAP_OTP_TIMEOUT', 'ERROR')
        return False

    results = []
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                proxy=proxy, headless=not interactive_login and os.environ.get('ZAP_HEADLESS', '1') != '0',
            )
        except BrowserError:
            Logger.log('启动', 'Chromium 启动失败，请运行 playwright install chromium', 'ERROR')
            results.extend([False] * len(accounts))
        else:
            try:
                for index, email in enumerate(accounts, 1):
                    Logger.log('账号', f'处理账号 {index}/{len(accounts)}')
                    try:
                        try:
                            mailbox = mailbox_for(email, os.environ)
                        except FlowError as error:
                            if not interactive_login:
                                raise
                            Logger.log('收件', str(error), 'WARN')
                            mailbox = None
                        await run_account(
                            browser, email, target, mailbox, stay_duration, otp_timeout,
                            interactive_login=interactive_login,
                        )
                    except (FlowError, YesCaptchaError) as error:
                        Logger.log('结果', str(error), 'ERROR')
                        results.append(False)
                    except BrowserTimeout:
                        Logger.log('结果', '等待 ZapX 或旧面板页面控件超时', 'ERROR')
                        results.append(False)
                    except Exception as error:
                        Logger.log('结果', f'保活流程失败 ({type(error).__name__})', 'ERROR')
                        results.append(False)
                    else:
                        results.append(True)
            finally:
                await browser.close()

    succeeded = sum(results)
    outcome = '成功' if all(results) else '部分成功' if succeeded else '失败'
    title = f'ZAP 保活{outcome}'
    lines = [title, '', *(f'账号 {index}  {"成功" if ok else "失败"}'
                         for index, ok in enumerate(results, 1)),
             '', f'结果 {succeeded}/{len(results)} 成功', datetime.now().strftime('%Y-%m-%d %H:%M:%S')]
    message = '\n'.join(lines)
    notify_send(title, message)
    mail_sent = await asyncio.to_thread(send_email, title, message)
    return all(results) and mail_sent


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='打开并刷新 ZAP-Hosting Legacy VPS 页面')
    parser.add_argument('--interactive-login', action='store_true', help='在本地 Chromium 窗口手动完成 ZAP 登录')
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(main(interactive_login=args.interactive_login)) else 1)
