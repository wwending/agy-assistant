## Linked Issue / 关联 Issue

Refs #<issue-number>

## Summary / 变更摘要

<!-- Describe what this PR changes and why. Keep it concise and reviewer-friendly. -->

## Type of Change / 变更类型

- [ ] `feat`: New feature / 新功能
- [ ] `fix`: Bug fix / 缺陷修复
- [ ] `refactor`: Code refactoring without behavior change / 重构
- [ ] `docs`: Documentation, `GLOSSARY.md`, or ADR updates / 文档与架构记录
- [ ] `test`: Adding or updating tests / 测试补充
- [ ] `ci`: GitHub Actions, templates, or build tooling / CI 与工程化
- [ ] `chore`: Maintenance or dependency updates / 维护性变更

## Quality Gates / 本地质量校验

Run all local checks before opening or updating the Draft PR. Record any confirmed baseline or environment failure and what was verified. Verify all checks pass before requesting review.

- [ ] `ruff check .` passes with no warnings/errors
- [ ] `ruff format --check .` passes
- [ ] `mypy app` passes
- [ ] `pytest -v --cov=app --cov-report=term-missing` passes

## Architecture, Docs & Security Checklist / 架构、文档与安全检查

- [ ] Architectural or domain-model changes update `GLOSSARY.md` and/or `docs/adr/`
- [ ] Changes preserve backward compatibility (or include idempotent SQLite migration + tests)
- [ ] No secrets, `.env` / `.env.*` (except `.env.example`), `data/`, or `private_overlay/` files are committed
- [ ] Sensitive credentials remain stripped from isolated `agy` subprocess environments
- [ ] Relevant documentation (`README.md`, `.env.example`, deploy docs) is updated if user-facing behavior or config changed
