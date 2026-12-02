# ZAP-Hosting VPS 保活脚本

脚本在 [ZapX 登录页](https://zap-hosting.com/en/login) 输入邮箱，通过 QQ 邮箱或 Zoho Mail 的 IMAP 获取本次登录的六位验证码。进入 Dashboard 后，从 **My services → Open in Legacy Panel** 打开原 VPS 的旧面板。出现 Cookie 提示时选择 **Accept all**，访问 **Monitoring** 后返回 **Overview**，默认停留 10 秒再刷新。VPS 继续由 Legacy Panel 管理。[ZAP-Hosting 官方说明](https://zap-hosting.com/en/blog/legacy-panel-sign-in-only-through-zapx)

## 配置收件邮箱

当 `ZAP_ACCOUNT` 是 `@qq.com` 地址时，脚本使用同一个 QQ 邮箱登录 `imap.qq.com:993`。在 QQ 邮箱网页版开启 **IMAP/SMTP 服务**，生成客户端授权码并存入 `QQ_MAIL_AUTH_CODE`。[QQ 邮箱授权码设置](https://consumer.huawei.com/cn/support/content/zh-cn16108643/)

### Zoho Mail

在 `mail.zoho.com` 的邮箱设置中启用 IMAP，核对设置页列出的 IMAP 主机。自定义域名组织邮箱通常使用 `imappro.zoho.com`，个人邮箱使用 `imap.zoho.com`。将 Zoho 应用专用密码存到 `ZOHO_MAIL_APP_PASSWORD`。需要支持 IMAP 的 Zoho 套餐和组织策略。[Zoho IMAP 设置](https://www.zoho.com/mail/help/imap-access.html) · [应用专用密码](https://www.zoho.com/mail/help/adminconsole/two-factor-authentication.html)

脚本只读访问 `INBOX`，从提交登录前记录的邮件 UID 开始查找，保留邮件的未读状态。验证码邮件需要进入该收件箱，且邮件头保留 ZAP 登录邮箱作为收件地址。如果邮件被过滤到垃圾箱或其他文件夹，请检查邮箱的过滤规则。调试日志只记录阶段及错误类别。

## GitHub Actions

在仓库 **Settings → Secrets and variables → Actions** 添加或更新 Repository secrets。

| 名称 | 内容 |
| --- | --- |
| `ZAP_ACCOUNT` | ZAP 登录使用的邮箱。兼容旧的 `邮箱:密码` 格式，旧密码字段会被忽略。多个邮箱用逗号分隔。 |
| `QQ_MAIL_AUTH_CODE` | ZAP 登录使用 `@qq.com` 时填写该 QQ 邮箱的客户端授权码。 |
| `YESCAPTCHA_API_KEY` | 可选。配置后使用 YesCaptcha 获取登录页 Turnstile 验证结果，成功任务按服务商价格计费。 |
| `ZOHO_MAIL_APP_PASSWORD` | 使用 Zoho 收件时填写 Zoho IMAP 应用专用密码。 |
| `ZOHO_MAIL_USER` | 可选。默认使用当前 ZAP 登录邮箱。Zoho 实际收信账号不同、使用别名或转发时填写完整 Zoho 邮箱。 |
| `ZAP_PROXY_URL` | 可选。浏览器的 HTTP／HTTPS 代理或无需认证的 SOCKS5 代理。 |
| `SMTP_USERNAME` | QQ 发件邮箱。 |
| `SMTP_PASSWORD` | QQ 邮箱的 SMTP 授权码。 |
| `SMTP_TO` | 保活结果通知的收件邮箱。 |

可选的 Repository variables 如下。

| 名称 | 内容 |
| --- | --- |
| `ZOHO_MAIL_HOST` | 以 Zoho 设置页为准，默认 `imappro.zoho.com`。 |
| `ZAP_SERVICE_NAME` | 若 Dashboard 中有多个旧面板入口且链接不显示目标 VPS ID，填写目标 VPS 在服务卡片上的完整名称。 |

在 **Actions → ZAP Renew → Run workflow** 中选分支并手动运行。工作流的 `ZAP_VPS_URL` 指向当前 Legacy VPS overview。修改目标时使用目标 VPS 的完整 Legacy overview 地址，例如 `https://legacy.zap-hosting.com/en/customer/vserver/show/<id>/overview/`。

GitHub Actions 的每次执行均使用新浏览器会话。工作流在北京时间每周一 08:00 定时运行，每周三 08:00 检查周一的定时运行是否缺失或失败，并在需要时补跑。工作流也可以手动触发。运行成功表示已加载指定 VPS 的 Monitoring 并刷新 Overview。旧面板按钮没有打开新页时，脚本在同一浏览器会话中访问配置的 Overview 地址，并校验页面已通过认证。QQ SMTP 接受投递后，由邮件服务商负责投递到收件箱。独立的失败通知工作流会在主工作流失败或超时时发送运行链接。

## 本地和青龙面板

Python 3.10 或以上。在仓库目录安装依赖和浏览器。

```bash
pip install -r requirements.txt
playwright install chromium
```

用 `.env.example` 配置环境变量，再运行 `python zap-renew.py`。Bash 下可用 `set -a; source .env; set +a` 导入配置。青龙面板可以在「环境变量」中添加同名配置。设置 `ZAP_HEADLESS=0` 可在有桌面的环境中查看浏览器操作。脚本会在 `sessions/` 存储本地登录会话供下次使用。

如果 GitHub Actions 日志显示 ZAP 登录需要人机验证，可在桌面环境运行交互模式。这个模式使用环境中的 `ZAP_ACCOUNT` 和 `ZAP_VPS_URL`。

```bash
python zap-renew.py --interactive-login
```

在打开的 Chromium 窗口输入当前 ZAP 邮箱，按页面提示完成人机验证并请求邮件验证码。如果本机已设置 `QQ_MAIL_AUTH_CODE`，脚本会在验证码输入框出现后通过 QQ IMAP 读取本次登录的新邮件，并自动填写验证码。也可以在浏览器手动输入邮件验证码。GitHub 仓库的 Secret 仅在工作流中可用，本机需要单独配置。

进入 Dashboard 后，脚本会打开指定 VPS 的 Legacy Panel，访问 Monitoring，返回 Overview 并刷新。后续在同一台电脑运行可复用有效的本地会话。GitHub 托管运行器每次使用独立浏览器，遇到必须由本人完成的验证时会报告失败。

旧配置名 `ACCOUNTS_ZAP` 和 `ACCOUNTS` 仍可用，优先级低于 `ZAP_ACCOUNT`。如需处理多账号，验证码应进入对应的收件箱。各账号使用不同的邮箱凭据或目标 VPS 时分别运行脚本。

运行 `python -m unittest discover -s tests -v` 可以使用本地夹具验证新验证码、旧面板跳转、Monitoring 和 Overview 刷新。

## 许可

MIT License
