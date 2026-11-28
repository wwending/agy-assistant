# Agent instructions

## Repository changes

1. **Record the agreed requirement.** Once the owner confirms the need and scope, read [the issue tracker guide](docs/agents/issue-tracker.md), look for an open issue covering the same work, and reuse it or create an issue with the expected outcome and acceptance criteria. Record the requirement even if the design is still open.
2. **Implement when asked.** A clear request to implement or fix the agreed scope authorizes edits. In a requirements discussion, stop after recording the issue until the owner asks you to implement. Start edits on a dedicated task branch from the current base. For GitHub downtime, follow the local tracking procedure in the issue tracker guide.
3. **Deliver the change.** Run the checks in [the contribution guide](CONTRIBUTING.md#mandatory-pre-pr-checks), commit the scoped changes, push the task branch, and open or update a PR as a draft by default. Link the GitHub issue with `Refs #<number>`. Follow CI for the latest pushed commit and report the issue and PR links, local and CI results, and any remaining blocker. The owner decides when to merge and closes the issue after acceptance.

## Agent skills

### Issue tracker

Use GitHub Issues in `wwending/agy-assistant`. Before reading, creating, or
updating issues, read `docs/agents/issue-tracker.md`.

### Triage labels

Before triaging an issue, read `docs/agents/triage-labels.md`.

### Domain docs

This repository uses a single glossary and ADR directory. Before exploring
domain terminology or architecture, read `docs/agents/domain.md`.
