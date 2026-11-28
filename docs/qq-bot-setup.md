# 接入 QQ 官方机器人

## 1. 在 QQ 开放平台创建机器人

1. 登录 QQ 开放平台，按实际情况选择个人或企业主体并完成认证。在机器人管理页点「创建机器人」，填写头像、昵称和简介。个人与企业账号可用的服务范围不同，以你的机器人管理台为准。
2. 打开机器人的开发设置，复制 Bot AppID 和机器人密钥（AppSecret）。将它们分别填入部署环境的 `QQ_BOT_APP_ID` 和 `QQ_BOT_APP_SECRET`。从 `.env.example` 复制配置时，只在部署环境的 `.env` 中填写真实密钥。
3. 在「事件订阅与回调地址」选择 WebSocket，确认账号开放了单聊事件 `C2C_MESSAGE_CREATE`。应用主动连接 QQ 网关，无需公网回调地址或域名。若配置了服务器 IP 白名单，将部署机器的公网出口 IP 加入白名单。

[QQ 机器人官方接入指南](https://bot.q.qq.com/wiki/)

## 2. 配置单聊白名单并验证

1. 在管理台将自己的测试 QQ 账号加入「内部体验号码」白名单。若使用沙箱，在管理台配置对应的沙箱单聊账号，并设置 `QQ_BOT_SANDBOX=true`。沙箱与正式环境分别使用各自的 API 和网关，切回正式环境时改为 `false`。
2. 从该机器人的测试单聊事件中取得 `author.user_openid`。可在受控开发环境用调试器查看事件的该字段。将 OpenID 填入 `ALLOWED_QQ_USER_OPENIDS`，多个值用英文逗号分隔。此处使用机器人事件里的 OpenID，管理台的体验白名单使用 QQ 号码。应用的单聊白名单为空时会拒绝所有单聊消息。
3. 保持 `QQ_GATEWAY_INTENTS=33554432`，这是 QQ 群聊和单聊事件的订阅位。重启服务后，用白名单账号给机器人发送 `/help` 验证收发。

[QQ 机器人开发文档](https://github.com/tencent-connect/bot-docs/blob/main/docs/README.md)

## 3. 按需启用群聊和外发链接

- 群聊默认关闭。若确有需要，在管理台开放群聊场景及 `GROUP_AT_MESSAGE_CREATE`，设置 `QQ_ALLOW_GROUP_CHAT=true`，并将事件中的 `group_openid` 填入 `ALLOWED_QQ_GROUP_OPENIDS`。群白名单为空时拒绝所有群消息。用户白名单有值时，群成员事件中的 `author.member_openid` 也必须在其中。用户白名单为空时，白名单群内任何成员都可通过 @ 触发机器人。
- 群会话按群共享，群成员可见回复。私人助手建议保持默认的单聊模式，避免把个人信息发到群里。
- `QQ_ALLOW_OUTBOUND_URLS` 默认是 `false`。外发链接会自动变为不可点击的文本，例如 `https://example.com/article` 会显示为 `example[.]com/article`。只有在机器人获准发送链接且你希望保留可点击链接时，才将该值设为 `true`。
- `QQ_ENABLE_MARKDOWN` 默认是 `false`，此时出站消息会自动将 Markdown 语法转为整洁的纯文本。若你的机器人已开通 QQ 原生 Markdown 权限，可设为 `true` 使用 `msg_type=2` 原生渲染；若个别消息或环境不支持原生 Markdown，应用会自动降级为纯文本重发。

## 4. 配置主动任务投递

将主动任务目标设为 `qq:c2c:<用户 OpenID>`，群目标格式为 `qq:group:<群 OpenID>`。每次任务先投递到指定的 QQ 会话。所有分段发送成功时，任务在 QQ 完成投递。QQ 投递失败时，应用尝试向 `ALLOWED_TELEGRAM_USER_IDS` 中首个有效 ID 对应的 Telegram 会话回退一次。若 QQ 只成功发送了部分分段，Telegram 回退仍会发送完整任务结果。
