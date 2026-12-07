# 接入 QQ 官方机器人

本项目原生集成 **QQ 开放平台官方 Bot v2**（不支持第三方 OneBot / NapCat 协议栈），应用启动后可直接在网页端 **`/settings/qq`** 完成扫码绑定、凭证管理、C2C 用户配对与状态排障，无需手动修改 `.env` 或重启容器。

## 1. 网页端一键扫码接入（推荐）

1. 启动服务并登录网页知识库，打开 **设置 → 配置与配对 QQ 通道**（`/settings/qq`）。
2. 在「官方扫码一键接入」卡片点击 **生成腾讯官方扫码绑定二维码**，使用手机 QQ 扫码确认。
3. 确认后，系统会自动解密并获取 `AppID`、`AppSecret` 以及你的单聊 `user_openid`，使用基于 `SESSION_SECRET` 派生的 AES-256-GCM 密钥加密写入 `DATA_DIR/kb.sqlite3`，并立即热重载连接 QQ 网关。

> 说明：如因腾讯官方扫码接口变动或网络原因无法扫码，可直接在同页的「手工配置凭证（兜底入口）」填入 QQ 开放平台复制的 `AppID` / `AppSecret` 并保存热重载。

## 2. `.env` 初始默认配置与持久化语义

- `.env` 中的 `QQ_BOT_APP_ID`、`QQ_BOT_APP_SECRET`、`QQ_BOT_SANDBOX`、`ALLOWED_QQ_USER_OPENIDS`、`QQ_ALLOW_OUTBOUND_URLS`、`QQ_ENABLE_MARKDOWN` 仅作为**初始默认配置（bootstrap）**，网页端永远不会改写 `.env`。
- 首次在网页端保存凭证、扫码绑定或修改白名单后，系统会将当前生效配置与白名单物化进 `DATA_DIR/kb.sqlite3`（全量覆盖模式），后续容器重建后仍持续生效；如需退回 `.env`，可在 `/settings/qq` 点击 **恢复为 .env 默认配置**。
- 若轮换了 `SESSION_SECRET`，已有加密 `AppSecret` 将无法解密，服务仍正常启动并在 `/settings/qq` 提示重新扫码或重新输入密钥。

## 3. C2C 单聊双轨配对向导

由于单聊白名单默认拒绝未授权消息，可在 `/settings/qq` 的「C2C 单聊白名单与双轨配对向导」快速添加自己的 QQ 账号：

1. **双轨配对模式**：点击 **开启 5 分钟配对模式**，页面将展示 6 位一次性配对码及（可用的）机器人分享二维码。
   - 方式 A：页面提示支持自动配对时，在手机 QQ 扫描机器人分享二维码添加好友（触发 `FRIEND_ADD` 回调自动入白）。若页面提示二维码用于打开名片，扫码后继续按方式 B 发送配对码。
   - 方式 B：直接向机器人单聊发送该 6 位配对码（或 `/pair <配对码>`），验证通过后自动加入白名单并即时生效，无需重启网关。
2. **拦截记录一键放行**：用未授权 QQ 给机器人发一条单聊消息后，该 `user_openid` 会出现在页面底部「最近拦截的未授权尝试」中（仅内存保存最近 20 条元数据，不记录消息正文），点击 **一键允许** 即可放行。
3. **群聊限制**：群聊默认关闭。网页端的单聊白名单独立生效，群成员继续使用 `.env` 的 `ALLOWED_QQ_USER_OPENIDS` 校验。网页端对群聊拦截记录仅作只读展示。

## 4. 代理隔离与常见排障

- **自动代理隔离**：所有 QQ 鉴权、网关发现、WebSocket 连接、消息发送与扫码绑定请求均强制使用直连（`trust_env=False` / `proxy=None`），自动绕过宿主机 `HTTP_PROXY` / `HTTPS_PROXY`，避免出口 IP 漂移触发腾讯 IP 白名单拦截。
- **实时状态诊断**：`/settings/qq` 顶部卡片会展示实时连接状态、最近连接/断开时间、WebSocket 关闭码、重连次数及脱敏错误提示（如 `11298` / `40023002` IP 白名单未配置），并支持一键重连与启停切换。

[QQ 机器人官方接入指南](https://bot.q.qq.com/wiki/) · [QQ 机器人开发文档](https://github.com/tencent-connect/bot-docs/blob/main/docs/README.md)

## 5. 按需启用群聊、外发链接与主动任务投递

- **群聊（可选 `.env` 配置）**：若确有需要，在 QQ 开放平台开放 `GROUP_AT_MESSAGE_CREATE`，在 `.env` 设置 `QQ_ALLOW_GROUP_CHAT=true` 并将 `group_openid` 填入 `ALLOWED_QQ_GROUP_OPENIDS`。群会话按群共享，私人助手建议保持默认单聊模式。
- **外发链接与原生 Markdown**：可在 `/settings/qq` 或 `.env` 切换 `QQ_ALLOW_OUTBOUND_URLS`（默认关闭，自动将链接脱敏为 `example[.]com`）与 `QQ_ENABLE_MARKDOWN`（默认关闭，开启后使用 `msg_type=2` 原生渲染，失败时自动降级纯文本）。
- **主动任务投递**：将主动任务目标设为 `qq:c2c:<用户 OpenID>`（或 `qq:group:<群 OpenID>`）。若 QQ 投递失败，系统会自动向 `ALLOWED_TELEGRAM_USER_IDS` 中的首个有效 Telegram 会话回退一次。
- **双端同步推送（如早安问候 `morning-brief`）**：可在 `.env` 中设置 `MORNING_BRIEF_TARGET_SESSION_KEYS=telegram:<用户 ID>,qq:c2c:<用户 OpenID>`，让 `morning-brief` 每日生成一次后将同一份内容同步投递至 Telegram 与 QQ（当目标列表中已包含 Telegram 时，QQ 失败不会重复向 Telegram 发送回退消息）。请注意 QQ 官方机器人单聊主动推送受平台限频/月额度约束，建议结合 `daily-briefing`（每日 `06:00`）评估每日主动推送次数。
