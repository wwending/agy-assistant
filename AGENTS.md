# Agent instructions

## Repository changes

Apply these steps to every repository edit, including a one-file README or docs change. A request to change only one file limits the diff.

1. **Record the requirement first.** A clear implementation request establishes agreement on its stated scope. Read [the issue tracker guide](docs/agents/issue-tracker.md), search GitHub Issues for matching work, then reuse or create the Issue and verify its URL. Capture the outcome and acceptance criteria even when the design is open. In a requirements discussion, stop after recording the Issue until the owner requests implementation.
2. **Check before editing.** Before changing the first repository file, run `git fetch origin` (and fast-forward local `main` when safe, e.g., `git fetch origin main:main`), confirm the Issue URL, and verify that the checkout is on a dedicated task branch based on the latest `origin/main` (if behind `origin/main`, switch to or rebase onto a task branch based on `origin/main` first). Use the Issue number in the branch name. If a GitHub attempt fails, record the local ID and use the temporary branch procedure in the tracker guide. Wait for any requested tool approval at this step.
3. **Deliver.** Run the [local checks](CONTRIBUTING.md#mandatory-pre-pr-checks), commit the scoped changes, push the task branch, and open or update a PR as a draft by default. Use `Refs #<number>` in the PR. Wait for CI on the latest commit, then report the Issue and PR URLs, local and CI results, and any remaining blocker. The owner decides when to merge and closes the Issue after acceptance.

## GitHub 写作语言

AGY 创建或更新 Issue 和 PR（MR）时，标题中的摘要和正文（含小节标题、清单及测试说明）均使用简体中文。保留 Conventional Commits 前缀、`Refs #<number>`、命令、代码标识符和原始报错。提交前检查即将发布的标题和正文。

## Agent skills

### Issue tracker

Use GitHub Issues in `wwending/agy-assistant`. Before reading, creating, or
updating issues, read `docs/agents/issue-tracker.md`.

### Triage labels

Before triaging an issue, read `docs/agents/triage-labels.md`.

### Domain docs

This repository uses a single glossary and ADR directory. Before exploring
domain terminology or architecture, read `docs/agents/domain.md`.
