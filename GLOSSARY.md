# Personal AI Assistant & WeChat Article Knowledge Base

A self-hosted personal AI assistant and private WeChat Official Account article archive with persistent Memory, Proactive Jobs, and permanent offline article preservation, available through multiple messaging Channels and extensible through Plugins and pluggable AI Backends.

## Language

**Article**:
A single WeChat Official Account publication captured into the archive, comprising its preserved text, localized media, and source metadata.
_Avoid_: Post, link, bookmark, clipping

**Official Account**:
A WeChat publishing identity that authors Articles, serving as a first-class grouping dimension for browsing and management.
_Avoid_: Feed, channel, subscription, blogger

**Capture**:
The permanent archiving of an **Article**'s text, media, and source metadata after a user submits it.
_Avoid_: Forward, pull, sync, scrape

**Re-capture**:
A subsequent Capture of an already-archived Article, recorded by incrementing its capture count and timestamp rather than creating a duplicate copy, signaling stronger personal resonance.
_Avoid_: Duplicate, repost, repeat

**Enrichment**:
The automated generation of a structured summary, key takeaways, tags, reuse contexts, and a topic for an archived **Article**.
_Avoid_: Analysis, digestion, tagging

**Re-enrichment**:
A new **Enrichment** attempt for an archived **Article** after an earlier attempt. If the attempt fails, the archived **Article** and any usable metadata from prior **Enrichment** are preserved.
_Avoid_: Re-capture, re-import

**Annotation**:
A personal note written by the user and bound to one **Article** to record thoughts or reuse intent. For an **Annotation** submitted through a **Channel**, a reply identifies the intended **Article**; a standalone note defaults to the most recently captured **Article** in the shared **Knowledge Base**.
_Avoid_: Comment, memo, remark

**Knowledge Base**:
The private, searchable collection of preserved Articles, Annotations, and classifications that supports both direct reading and on-demand agent retrieval.
_Avoid_: Favorites, collection, inbox

## Personal Assistant

**Assistant**:
The always-on personal AI companion backed by a dedicated server workspace, combining conversational reasoning, Memory, Knowledge Base access, and Proactive Jobs.
_Avoid_: Chatbot, wrapper, plugin

**AI Backend**:
A pluggable execution engine powering Assistant reasoning and Article Enrichment (such as a CLI agent, direct LLM API, or disabled pure-archive mode), decoupled from Channels and the Knowledge Base.
_Avoid_: Hardcoded CLI, runner, model wrapper, agy

**Session**:
A continuous short-term conversational thread between the user and the Assistant, which can be compacted or reset without losing long-term Memory.
_Avoid_: Context, window, chat log

**Memory**:
Curated evergreen facts, preferences, and active projects persisted across Sessions so the Assistant retains long-term personal continuity.
_Avoid_: History, cache, prompt

**Daily Log**:
An append-only, date-partitioned journal of events, thoughts, and completed work for a single day, consulted on demand and periodically distilled into Memory.
_Avoid_: Transcript, dump, diary

**Proactive Job**:
A persisted one-shot reminder or recurring schedule that wakes the **Assistant** without user prompting and delivers actionable output to the user.
_Avoid_: Cron, alarm, notification

**Morning Check-in**:
A brief, personal daily greeting generated from **Memory**, recent **Daily Logs**, recent **Knowledge Base** **Articles**, and today's **Proactive Jobs** (implemented by the `morning-brief` skill).
_Avoid_: Daily briefing, news digest

**Daily Briefing**:
A persisted, long-form daily edition covering recent external news, technology, engineering updates, and a daily learning concept, archived for full reading and paired with a concise single-message teaser for chat delivery.
_Avoid_: Newsletter, digest, news dump, morning-brief

**Workspace Template**:
The version-controlled, sanitized blueprint of system rules, hooks, skills, and placeholder Memory shipped in the repository for any self-hoster to bootstrap a new Assistant workspace.
_Avoid_: Defaults, boilerplate, seed dump

**Private Overlay**:
The gitignored local layer of personal persona rules, Memory, custom skills, and optional additive MCP server and permission configs (`mcp_config.json`, `settings.json`) applied on top of the Workspace Template during private deployment without ever entering version control.
_Avoid_: Secret config, fork, patch

## Multi-Channel & Extensions

**Channel**:
A native messaging transport connecting an external chat platform to the Assistant, translating platform events into unified messages and declaring platform capabilities.
_Avoid_: Platform, client, bot, frontend

**Channel Capabilities**:
The explicit set of transport features supported by a Channel, such as streaming message edits, outbound plain URLs, or proactive push, driving graceful degradation.
_Avoid_: Feature flags, platform hacks

**Plugin**:
An in-process host extension discovered at startup that intercepts messages, registers deterministic commands, or hooks into lifecycle events without modifying Assistant core logic.
_Avoid_: Middleware, hook script, module

**Session Key**:
A channel-scoped canonical string identifier, such as `telegram:<id>` or `qq:c2c:<openid>`, binding a Session or Proactive Job to its exact originating destination.
_Avoid_: Chat ID, user key, thread ID

**Channel Runtime Config**:
Persisted, hot-reloadable configuration for a Channel managed through the Web UI, overriding bootstrap defaults without restarting the host process.
_Avoid_: Dynamic settings, env override, db config

**Pairing Session**:
A time-limited, single-use authorization window initiated by the owner to bind an external sender to a Channel's Allowlist via a one-time Pairing Code or verified onboarding scan.
_Avoid_: Bind token, invite code, auth session

**Allowlist**:
The explicit set of external sender identities authorized to interact with the Assistant through a Channel.
_Avoid_: Whitelist, approved users, friend list

**Blocked Attempt**:
A redacted summary of an unauthorized inbound message rejected by a Channel's Allowlist, recording sender identity and timestamps without retaining message content.
_Avoid_: Pending user, rejected log, audit dump

**Inbound Coalescing**:
The channel-neutral aggregation of consecutive user messages within a Session—across brief idle bursts and busy-period follow-ups—into a single coherent Assistant turn without interrupting an in-progress reply.
_Avoid_: Batch queue, message buffer, debounce hack
