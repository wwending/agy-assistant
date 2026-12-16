---
status: accepted
---

# Separate Public Workspace Template from Gitignored Private Overlay

We open-source this repository (`agy-assistant`) while continuing to deploy and operate a deeply personalized assistant from the same working tree. Rather than stripping personal customization permanently or maintaining a private fork, we keep sanitized, generic templates in `workspace_template/` (tracked by Git) and place personal persona, memory, and skills in `private_overlay/` (permanently gitignored).

## Considered Options

- **Private Fork / Two Branches (`public` vs `private`)**: Causes recurring merge conflicts whenever `workspace_template/` or deploy scripts evolve, and increases accidental leak risk when cherry-picking.
- **Edit Live Server Files Directly Only**: Loses local backup and reproducibility for personal persona changes.
- **Public `workspace_template/` + Gitignored `private_overlay/` (Chosen)**: Single clean repository history with zero personal data, while `deploy/setup_assistant_host.sh` automatically prefers `private_overlay/` when present and never overwrites an existing live `GEMINI.md` or `MEMORY.md` with generic public templates.

## Consequences

- `workspace_template/GEMINI.md`, `workspace_template/MEMORY.md`, and `workspace_template/.agents/skills/` contain strictly generic, reusable blueprints with no private identity, domains, or personal history.
- `private_overlay/` is ignored in `.gitignore` and holds personal overrides (`GEMINI.md`, `MEMORY.md`, optional `skills/`, additive `mcp_config.json` and `settings.json` permission rules, and any private historical exports).
- Assistant display name in Telegram UI is externalized to the `ASSISTANT_NAME` environment variable (defaulting to `Assistant`) rather than hardcoded in source code.
