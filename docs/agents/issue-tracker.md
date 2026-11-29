# Issue tracker

Use the GitHub Issues tracker for `wwending/agy-assistant`. Pass
`--repo wwending/agy-assistant` to `gh issue` commands so operations
target the same repository from every checkout.

- Fetch a ticket with `gh issue view <number>` and read its body, labels,
  and comments.
- List tickets with `gh issue list`, using state and label filters.
- Publish specs and tickets as GitHub issues. Use
  `gh issue create --title "<title>" --body-file <file>` for multiline bodies.
  Issue 的标题摘要、正文和小节标题使用简体中文，命令、代码标识符和原始报错保留原文。
- Apply triage labels using the mapping in `docs/agents/triage-labels.md`.
  Record the reason when closing an issue after triage.

## Agreed requirements

When the owner confirms a new requirement, search open issues for the same scope
and read a candidate's body and comments before reusing it. If none matches,
create an issue describing the problem or requested outcome, the agreed scope,
and testable acceptance criteria. A design is optional at this stage. Record
later scope clarifications in comments so the issue body retains the original
requirement.

## GitHub downtime

If GitHub access prevents recording the issue, pushing the branch, or opening
the PR, save or update a local Markdown record under gy-assistant-local-issues/`nin the directory returned by
`git rev-parse --path-format=absolute --git-common-dir`. Run it in the affected
checkout. This location is outside the working tree and shared by its linked
worktrees. Reuse the record for the same scope when resuming work.

- Give the record a unique local ID. Include the title, agreed scope, acceptance
  criteria, known GitHub issue URL if any, task branch if any, and pending
  synchronization steps.
- For authorized implementation without a known GitHub issue number, use a
  temporary task branch named for the local ID. Continue relevant local checks
  and record their results. Report the local record and any pending GitHub steps.
- On resuming the task with GitHub access, check for a matching issue before
  creating one, including after any uncertain create result. Record the verified
  GitHub issue URL locally. If a temporary branch was used, create the normal
  Issue-numbered branch at the same commit before publishing. Use the verified
  issue number in the Draft PR. Reuse the existing PR for that branch if one was
  opened. Record the PR link and clear the pending steps as they succeed.

## Ticket relationships

Use GitHub sub-issues for parent-child relationships and GitHub issue
dependencies for blockers. If either feature is unavailable, record the
relationship in the child issue as `Part of #<number>` or
`Blocked by: #<number>`. A ticket is ready to start when all blockers are closed.

## Wayfinding

Use a `wayfinder:map` issue for the map and sub-issues for its tickets.
Apply `wayfinder:<type>` to tickets. Pick the first unassigned ticket in
map order with no open blockers. Claim it by assigning it to yourself.
When resolving it, record the outcome on the ticket and link it from the map.

## Pull requests as a triage surface

**PRs as a request surface: no.**
