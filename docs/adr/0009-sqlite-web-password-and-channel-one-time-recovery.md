---
status: accepted
---

# Persist Web UI Password State in SQLite with Trusted-Channel One-Time Recovery

We persist Web UI password overrides as salted Python stdlib `hashlib.scrypt` hashes alongside a monotonic `session_version` epoch inside `DATA_DIR`'s SQLite database (`kb.sqlite3`) rather than mutating `.env`. The environment variable `WEB_PASSWORD` acts strictly as an initial bootstrap password only when no database hash is present (and blank passwords are rejected). A dedicated `/settings` page supports password updates, revoking all other browser sessions, and viewing read-only runtime status, while forgotten-password lockouts are solved through allowlisted Telegram and QQ Channels via `/weblogin` one-time login tokens—backed by a link-preview-safe GET-confirm / POST-consume flow, a plain-text short-code fallback, a 10-minute passwordless password-reset window, and an offline `python -m app.cli set-password` command.

## Considered Options

- **Mutate `.env` from the Web UI on Password Change**: Keeps a single plaintext source of truth, but breaks container immutability, fails when `.env` is read-only or managed outside Docker, and leaves credentials in plaintext on disk.
- **Keep `.env`-Only Passwords with SSH Restart for Resets**: Avoids database auth state, but forces mobile or browser-only users to SSH into the server whenever they forget or want to rotate the Web UI password, and cannot revoke compromised browser cookies without rotating `WEB_SESSION_SECRET`.
- **Direct Single-Click `GET /login/one-time?token=...` Consumption**: Saves one tap on mobile, but chat clients and link-preview crawlers prefetch URLs via `GET`, silently burning single-use tokens before the user opens the page.
- **SQLite `scrypt` Hash + `session_version` + `/weblogin` (GET Confirm / POST Consume) + CLI Fallback (Chosen)**: Survives container rebuilds inside persistent `DATA_DIR`, uses zero external crypto dependencies, supports immediate cross-device web logout without disrupting Channels or MCP, and recovers forgotten passwords safely across URL-restricted Channels.

## Consequences

- Once a password is saved in `web_auth_state`, verification checks only the SQLite `scrypt` hash and ignores `.env` `WEB_PASSWORD`; until then, weak `change-me*` bootstrap passwords surface a non-blocking warning in the Web UI.
- Updating the password or clicking "log out all other devices" increments `session_version`, invalidating all other 30-day `kb_session` cookies immediately while reissuing a fresh cookie for the active browser; Telegram Bot, QQ Bot, `/mcp`, and `/api/capture` Bearer authentication remain unaffected.
- `/weblogin` on allowlisted Channels mints a 5-minute single-use token and 8-character fallback code stored only as SHA-256 hashes in `web_one_time_tokens`, returning both a clickable link (when Channel capabilities and config allow outbound URLs) and the plain-text code for `/login`.
- `GET /login/one-time?token=...` only peeks at token validity and renders a confirmation form; `POST /login/one-time` (or `POST /login/code`) atomically consumes the token and grants a 10-minute recovery window in `/settings` to set a new password without the old one.
- Operators locked out of both the Web UI and messaging Channels can always recover offline via `docker compose exec app python -m app.cli set-password` (or `python -m app.cli set-password` locally).
