---
status: accepted
---

# Support Explicit Multi-Target Proactive Job Delivery

We extend `ProactiveScheduler` and `ChannelRegistry` with opt-in multi-target delivery (`delivery_targets`) so a single **Proactive Job**—in particular **Morning Check-in** (`morning-brief`)—can execute its AI turn once and deliver identical output across multiple explicitly configured **Channels** (such as Telegram and QQ Official Bot v2), while preserving single-target routing (ADR-0007) as the default.

## Context

Under ADR-0007, every **Proactive Job** targeted a single `target_session_key` and never broadcast automatically to all channels. For users active on both Telegram and QQ, this created a trade-off for `morning-brief`:

- Routing `morning-brief` only to Telegram left QQ without the daily check-in.
- Creating a second independent `Proactive Job` for QQ ran the AI turn twice per morning, doubling cost/latency and producing two different messages.
- Automatic blind broadcasting would violate ADR-0007 by exposing private reminders or group jobs outside their intended destination, and would unexpectedly consume QQ proactive push quota (noted in ADR-0011).

## Decision

1. **Opt-in `delivery_targets` on `ScheduledJob`**:
   - Add a JSON-serialized `delivery_targets` column (`TEXT NOT NULL DEFAULT ''`) to `proactive_jobs` via additive zero-downtime migration, storing a deduplicated list of canonical **Session Keys**.
   - Keep `target_session_key` equal to `delivery_targets[0]` and `chat_id` synced with `target_session_key` for full backward compatibility with legacy callers and queries.
   - `list_jobs(target_session_key=...)` matches any job whose `delivery_targets` contains the canonicalized target.
2. **Per-target delivery and duplicate-free fallback (`ChannelRegistry.send_proactive_many`)**:
   - Execute the **Proactive Job** once, then iterate through `delivery_targets` in order, applying each **Channel**'s **Channel Capabilities** independently (`allows_plain_urls`, `supports_markdown`, `max_message_len`) and isolating per-target failures.
   - Only trigger a single `primary_telegram_session_key` fallback if **every** target failed **and** none of the explicit targets was already on the `telegram` channel—preventing both Telegram group leaks and duplicate `[Fallback from qq]` messages when Telegram is already an explicit target.
3. **`MORNING_BRIEF_TARGET_SESSION_KEYS` config and startup sync**:
   - Add optional `MORNING_BRIEF_TARGET_SESSION_KEYS` (comma-separated **Session Keys**, blank by default). When blank, `morning-brief` preserves single-target default seeding. When set, `seed_default_jobs()` creates or updates `morning-brief`'s `delivery_targets` to match the configured list.
4. **Scheduler MCP compatibility**:
   - Extend `create_reminder` and `create_recurring_job` with an optional `delivery_targets` array parameter without changing the existing 4-tool surface.

## Consequences

- Existing single-target deployments and `daily-briefing` (ADR-0011) behavior remain unchanged unless explicitly opted in.
- Multi-target `morning-brief` executes once and guarantees identical message content across Telegram and QQ (with each **Channel** formatting Markdown/plain text and defanging URLs according to its own capabilities).
- Enabling QQ alongside Telegram for `morning-brief` adds one QQ proactive push per day on top of `daily-briefing`, which remains an explicit operator choice documented in `docs/qq-bot-setup.md`.
