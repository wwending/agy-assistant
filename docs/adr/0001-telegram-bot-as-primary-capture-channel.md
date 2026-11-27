---
status: accepted
---

# Use Telegram Bot (Plus Generic Webhook) as the Primary Capture Channel

Empirical testing from `server-122` confirmed that public `mp.weixin.qq.com/s/...` URLs return full article HTML, Official Account metadata, and image URLs directly via standard HTTP without WeChat authentication. Because WeChat-native login is unnecessary for extraction, we select Telegram Bot as the primary v1 Capture channel (behind a decoupled Capture HTTP API) rather than Enterprise WeChat or unofficial personal WeChat/QQ protocols.

## Considered Options

- **Personal WeChat Hook / iPad Protocol (WeChatFerry, Gewechat, Wechaty)**: Disrupted by Tencent's January 2026 DMCA takedowns and carries severe account-ban risk.
- **Enterprise WeChat (WeCom) Self-Built App**: Compliant and zero-ban, but personal WeChat hides WeCom plugin apps from the native share sheet, and it adds XML encryption, static IP whitelist, and weaker reply-threading UX.
- **QQ Bot (NapCat / OneBot / AstrBot)**: Familiar chat habit, but unofficial QQ protocols still require session maintenance and risk-control management, and WeChat likewise blocks direct card forwarding to QQ.
- **Telegram Bot + Generic HTTP Webhook (Chosen)**: 100% official free Bot API with zero ban risk, works immediately via `server-122`'s existing `mihomo` proxy (`127.0.0.1:7890`), supports rich Markdown cards, inline action buttons, and native reply-to-message targeting for binding Annotations to any historical Article.

## Consequences

- Bot adapters stay thin and decoupled from the core HTTP Capture API, allowing WeCom or QQ Bot adapters to be added later without modifying storage, enrichment, or MCP layers.
- Mobile Capture from WeChat uses copy-link-and-send to Telegram (or an optional iOS Shortcut / Android Share webhook calling the same Capture API).
