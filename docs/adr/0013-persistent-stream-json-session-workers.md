---
status: accepted
---

# Reuse Per-Session Persistent `stream-json` Workers in `AgyRunner`

We amend ADR-0004 for interactive **Sessions** by maintaining a bounded, idle-evicted pool of long-lived `agy --input-format stream-json --output-format stream-json` worker subprocesses keyed by canonical **Session Key**, while retaining isolated one-shot invocations for background **Proactive Jobs**, **Enrichment**, **Daily Briefing**, one-off model overrides (`/deep`), and `/compact`.

## Context

Under ADR-0004, every interactive turn spawned a fresh `agy` CLI process and exited when the turn completed. That choice avoided keeping a 24/7 `agy acp` daemon resident when host memory headroom was tight and avoided `agy acp`'s model restrictions.

Production traces on the live host (`agy 1.5.18`) showed two problems with per-turn process teardown:

1. **Cold-start auth/config latency**: local process startup and the three local MCP handshakes take only `~0.10–0.15s`, but each new process repeats four serialized remote Cloud Code Assist RPCs (`loadCodeAssist`, `fetchAvailableModels`, `aicode.googleapis.com:fetchConfig`), adding **`6–8s`** of fixed overhead per turn and injecting `server restart` on every message.
2. **Changed runtime trade-offs**: the host has ample available memory (`~2.65 GiB` free), and `agy 1.5.18` natively supports multi-turn headless streaming via `--input-format stream-json --output-format stream-json` without `acp` model restrictions. Live testing verified that Turn 2+ on a warm worker skips all startup RPCs (`~3.34s` turn time vs `13.25s` cold first turn) and supports resuming prior conversations with `--conversation <id>`.

## Decision

1. **Per-Session Persistent Worker Pool (`AGY_PERSISTENT_SESSIONS=true`)**:
   - Normal interactive **Sessions** launch `agy [--conversation <id>] --input-format stream-json --output-format stream-json --model <model> --print-timeout 0s` and keep `stdin` open across turns, sending one `{"event": "user", "message": {"content": "<prompt>"}}` NDJSON line per turn.
   - `init` is emitted once per worker process; `result` events report cumulative `num_turns`, `duration_seconds`, and `usage` counters over the life of the conversation, so `AgyRunner` measures per-turn wall-clock `duration_seconds` and computes per-turn token deltas against the worker's prior cumulative counters.
   - Per-turn timeouts are enforced in Python (`asyncio.wait_for`) rather than `--print-timeout`.

2. **Bounded Footprint via Idle TTL & LRU Cap**:
   - `AGY_SESSION_IDLE_TTL_SECONDS` (default `1200` seconds) closes `stdin` to gracefully shut down an idle worker after inactivity; the next message resumes seamlessly via `--conversation <id>`.
   - `AGY_MAX_PERSISTENT_SESSIONS` (default `2`) bounds resident workers via LRU eviction of the oldest idle worker; if all slots are busy with active turns, the overflow turn falls back cleanly to an isolated one-shot process.

3. **Exclusive Conversation Ownership & Safe Lifecycle Hooks**:
   - `/new` (`reset_session`), `/model` (`set_model` when switching models), `/deep` / one-off `model_override`, and `/compact` (`compact_session`) evict any warm worker for that **Session Key** before proceeding, preventing concurrent writes to the same `conversation_id`.
   - `/stop` (`cancel_chat`) tracks only actively executing turns in `_active_procs` so idle warm workers never cause `/stop` to report an active turn.
   - If a reused warm worker dies silently (EOF or broken pipe) before emitting any output for the new turn, `AgyRunner` evicts it and respawns once with `--conversation <id>`.
   - FastAPI lifespan shutdown invokes `runner.shutdown()` to terminate all resident workers cleanly.
   - Non-interactive `stateless=True` turns (**Proactive Jobs**, **Enrichment**, **Daily Briefing**) continue using isolated one-shot invocations.

4. **Security & Isolation Unchanged**:
   - Workers continue running as the non-root `assistant` user with `STRIPPED_SECRET_ENV_KEYS` removed, `AGY_CLI_DISABLE_AUTO_UPDATE=true`, proxy env preserved, and per-session `asyncio.Lock` serialization.

## Consequences

- Interactive Turn 2+ latency drops by `6–8s` per message without `server restart` interruptions, while idle memory automatically returns to zero after `AGY_SESSION_IDLE_TTL_SECONDS`.
- Operators can revert immediately to per-turn one-shot execution by setting `AGY_PERSISTENT_SESSIONS=false`.
