# Contributing to agy-assistant / 贡献指南

Thank you for contributing to **agy-assistant**! This guide defines our collaboration workflow, architectural rules, commit conventions, and local quality gates so every change lands cleanly and safely.

---

## 1. Workflow: GitHub Flow & Issue-First / 协作流程

We follow **GitHub Flow** with an **Issue-first** rule:

1. **Start with an Issue.** After the requirement is agreed, reuse or open an Issue before the first edit. Apply this to every repository change, including README-only changes. Use the [issue tracker guide](docs/agents/issue-tracker.md) for issue lookup, creation, and local tracking if GitHub is unavailable. Issue templates in `.github/ISSUE_TEMPLATE/` cover these cases.
   - **Bug Report** for defects or regressions
   - **Feature Request** for enhancements or new integrations
   - **RFC / ADR Proposal** for architectural changes, schema changes, or new domain terms
2. **Branch from `main`**: Always branch from an up-to-date `main` branch. Never commit or push directly to `main`.
   - Naming convention: `<type>/issue-<number>-<short-slug>`
   - Examples:
     - `chore/issue-1-engineering-ci-foundation`
     - `feat/issue-2-multi-channel-core`
     - `fix/issue-14-token-refresh-race`
3. **Open a Draft PR.** Keep each PR focused on one Issue where practical. Push the task branch, open or update the Draft PR, and link the Issue in the description using `Refs #<number>`. Follow CI for the latest pushed commit.
   - Issue 和 PR 的标题摘要、正文和小节标题使用简体中文。保留 Conventional Commits 前缀和 `Refs #<number>`。
4. **CI, review, and acceptance.** Every PR targeting `main` must pass the checks in `.github/workflows/ci.yml` before merging. The owner decides when to merge and closes the Issue after acceptance.

---

## 2. Docs-First Rule: `GLOSSARY.md` & ADRs / 文档先行规范

Architectural clarity is a first-class requirement of this repository:

- **Canonical Terminology (`GLOSSARY.md`)**: Reuse the canonical terms defined in [`GLOSSARY.md`](GLOSSARY.md) across code, tests, logs, and documentation (e.g., *Article*, *Capture*, *Enrichment*, *Session*, *Memory*, *Daily Log*, *Proactive Job*). If a change introduces or renames a domain concept, update `GLOSSARY.md` in the same PR (or in a preceding docs PR).
- **Architecture Decision Records (`docs/adr/`)**: Significant structural decisions — such as new transport layers, persistence migrations, plugin interfaces, or security boundary changes — must be recorded in `docs/adr/NNNN-short-title.md` **before or alongside** implementation.
- **4-Layer Boundary**: Keep responsibilities cleanly separated across:
  1. **Channel** — Messaging platform transport, auth, rate limiting, and capability declarations (Telegram, QQ Official Bot v2, etc.).
  2. **Plugin** — Lightweight host-side Python extensions loaded via `plugins/` or `entry_points`.
  3. **MCP** — Structured tool/data endpoints exposed to the isolated `agy` agent (`wechat-kb`, `agy-scheduler`).
  4. **Skill** — Agent-facing behavioral instructions and workflows inside the workspace.

---

## 3. Commit Convention (Conventional Commits) / 提交规范

Use [Conventional Commits](https://www.conventionalcommits.org/) for commit messages and PR titles:

```text
<type>(<optional-scope>): <summary>
```

提交信息的英文摘要使用小写祈使句。PR 标题使用同样的前缀，摘要使用简体中文，例如 `docs(workflow): 统一 Issue 和 PR 的撰写语言`。

Allowed types:

| Type | Purpose |
| --- | --- |
| `feat` | New user-facing or architectural feature |
| `fix` | Bug fix |
| `refactor` | Code restructuring without changing external behavior |
| `docs` | Documentation, `GLOSSARY.md`, ADRs, README updates |
| `test` | Adding or improving tests |
| `ci` | GitHub Actions workflows, issue/PR templates, CI tooling |
| `chore` | Maintenance, dependencies, repo housekeeping |
| `perf` | Performance improvements |

Examples:
- `ci: add GitHub templates, CI quality gates, and CD skeleton`
- `feat(channels): add native QQ Official Bot v2 WebSocket gateway`
- `fix(scheduler): fall back to Telegram when QQ proactive delivery fails`
- `docs(adr): add ADR-0007 for multi-channel and plugin architecture`

---

## 4. Local Development & Quality Gates / 本地开发与质量门禁

### Environment Setup

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

### Mandatory Pre-PR Checks

Run the exact same commands executed by `.github/workflows/ci.yml`:

```bash
# 1. Lint
ruff check .

# 2. Format check (auto-fix with: ruff format .)
ruff format --check .

# 3. Static type checking
mypy app

# 4. Unit & integration tests with coverage
pytest -v --cov=app --cov-report=term-missing
```

Run all four commands before opening or updating a Draft PR. Fix failures introduced by the change. A confirmed base-branch or environment failure may accompany a Draft PR if the description records the failing check, the evidence for the cause, and what was verified. All four checks must pass before requesting review.

---

## 5. Security & Public/Private Separation / 安全与公私隔离

- **Never commit secrets or private data**: `.env` / `.env.*` (except `.env.example`), `data/`, `private_overlay/`, tokens, AppSecrets, cookies, and personal chat/openid identifiers must never enter version control.
- **Preserve OS & subprocess isolation**: Any new channel secret (such as `TELEGRAM_BOT_TOKEN`, `QQ_BOT_APP_SECRET`, `WEB_PASSWORD`, `SESSION_SECRET`, `MCP_BEARER_TOKEN`) must be stripped from the environment before spawning the isolated `agy` subprocess, and covered by unit tests.
- **Safe defaults**: New integrations must default to least-privilege access (for example, private-only bot access with explicit allowlists).

---

## 6. Deployment & Releases / 发布与部署

- Deployment automation lives in `.github/workflows/deploy.yml` as a guarded CD skeleton triggered via `workflow_dispatch` (defaulting to `dry_run: true`) or release tags (`v*.*.*`).
- Production host addresses, SSH keys, and deployment paths must only be stored in GitHub Environment Secrets — never hardcoded in workflows or scripts.
