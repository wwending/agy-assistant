---
name: memory-distill
description: >-
  Consolidate today's Daily Log (memory/YYYY-MM-DD.md) into curated evergreen
  Memory (MEMORY.md) during the nightly 23:45 Asia/Shanghai Proactive Job while
  staying silent (HEARTBEAT_OK) unless urgent user attention is needed.
---

# Nightly Memory Distillation Procedure

Follow these steps strictly during the nightly consolidation run:

1. **Inspect today's Daily Log**:
   - Identify today's Beijing date (`YYYY-MM-DD`) and check `memory/YYYY-MM-DD.md`.
   - If the file does not exist, is empty, or contains no new durable facts/preferences/milestones beyond what is already in `MEMORY.md`, skip edits and respond with **only** `HEARTBEAT_OK`.
2. **Separate evergreen Memory from ephemeral Daily Log**:
   - **Promote to `MEMORY.md`**: stable new preferences, completed technical/life milestones, shifts in active projects, newly established routines or study plans.
   - **Keep only in `memory/YYYY-MM-DD.md`**: one-off debugging details, transient moods, single-day errands, temporary links.
   - **Never delete** core identity, long-term personal commitments, or established health/lifestyle rules in `MEMORY.md`.
3. **Update `MEMORY.md` cleanly**:
   - Make minimal, well-structured edits to `MEMORY.md` while keeping the total file size strictly **under 6 KB** (prune stale items under `近期活跃项目与动态` if needed).
   - Optionally append a brief `## 夜间蒸馏记录` section to `memory/YYYY-MM-DD.md` noting what was promoted.
4. **Silent completion rule (`HEARTBEAT_OK`)**:
   - This job runs at 23:45 when the user is winding down for sleep.
   - Unless there is a genuinely urgent reminder for tomorrow morning, end your final output with **strictly** `HEARTBEAT_OK` (no extra prose) so the Telegram bridge suppresses late-night notifications.
