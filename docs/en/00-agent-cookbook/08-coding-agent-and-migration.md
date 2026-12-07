# 08. Coding agent quickstart & migration guide

Most teams build and migrate agents with a coding agent (Claude Code, Cursor, Antigravity). This guide gives you copy-pasteable prompts and the exact architectural guardrails so your coding agent scaffolds the right structure on the first try.

---

## 1. Non-negotiable architectural guardrails

Before asking a coding agent to write code, anchor it on these six rules:

1. **One process, one `AgentRuntime`, one `RelayApp`.** Only the coordinator sits on `AgentRuntime`. Specialists (sub-agents) are registered via `assemble()` and never mounted directly on a channel.
2. **Lean System Prompt + dynamic injection.** `app/agents/main/instructions.md` defines persona, boundaries, and delegation habits—never hardcode changing lists of clients, games, or projects.
3. **Obsidian-style Markdown Vault for knowledge.** Store domain knowledge, playbooks, and drafts in a local Markdown Vault (synced with S3/COS in prod), exposed via `WorkspaceToolkit` with read/write `WorkspaceMount` permissions. See [08 Vault knowledge architecture](../01-foundations/08-vault-knowledge-architecture.md).
4. **Postgres is for runtime state only.** Use Postgres for `agno_*` history, harness sessions, and `agno_harness_background_tasks`—never duplicate business knowledge into ad-hoc ORM tables.
5. **Never fly blind: enable Langfuse / OTLP from Day 1.** Call `setup_otlp()` and register `ObservabilityModule` in `runtime_factory.py` so every multi-step and sub-agent trace is inspectable.
6. **Local-first single Python repo.** Develop and test locally with `agno-harness init . --channel cli` (or `web`) before wiring Teams/Lark or container deployment.

---

## 2. Prompt A: Start a brand-new agent

Run `agno-harness init . --channel teams` (or `cli` / `web` / `lark`), then give this prompt to your coding agent:

```text
We are building a new enterprise AI agent on `agno-harness` (v0.3.18).

Before writing code, read:
1. README.md and AGENTS.md in this repo (and agno-harness docs: 01-architecture.md, 08-vault-knowledge-architecture.md, 04-observability.md).

Our agent's goal:
- Target users: <who uses it, e.g. Games BU PMs in Microsoft Teams>
- Core jobs to be done: <2-3 concrete tasks>
- Live data sources / tools needed: <e.g. BigQuery, HubSpot, internal API>

Follow these architectural rules strictly:
1. Keep `app/agents/main/instructions.md` lean. Put domain knowledge and SOPs in an Obsidian-style Markdown Vault (`data/vault/` with `1-context/`, `2-playbooks/`, `3-knowledge/`, `4-journal/`, `5-learning/`).
2. Mount the Vault using `WorkspaceToolkit` with `WorkspaceMount` (read-only for context/playbooks, writable only where the agent creates drafts/reports).
3. Put specialized multi-step workflows into `app/agents/main/skills/<name>/SKILL.md` (loaded on demand) or specialist sub-agents under `app/agents/<specialist>/` registered via `assemble()`.
4. Keep Postgres strictly for agno-harness runtime tables (sessions, Agno history, background tasks).
5. Wire `setup_otlp()` + `ObservabilityModule` in `app/runtime_factory.py` so Langfuse traces work out of the box when `LANGFUSE_*` env vars are set.
6. Start with a working local CLI + pytest smoke tests before adding channel deployment details.

Propose the folder layout, tool list, and Vault structure first, then implement after I confirm.
```

---

## 3. Prompt B: Migrate an existing script / single-tool bot

If you already have a working prototype (e.g. a Cloud Run webhook, a single-tool-call script, or a custom FastAPI bot) and want to move it onto `agno-harness` without losing your business logic:

### Step 1: Write a 1-page inventory
Before migrating, ask your coding agent to summarize your existing repo into `MIGRATION_BRIEF.md`:
- Existing tools & external APIs (keep these!)
- Existing prompts, playbooks, and domain rules
- Current pain points (e.g. no multi-step loop, no session isolation, no Langfuse trace, hard to test locally)

### Step 2: Run the migration prompt

```text
We are migrating an existing agent into `agno-harness` (v0.3.18).

Context:
- Legacy codebase / brief: <path to legacy repo or MIGRATION_BRIEF.md>
- Target scaffold: this repository (initialized with `agno-harness init`)

Migration rules:
1. Preserve all working domain tools and deterministic calculation code—wrap them cleanly as Agno Toolkits under `app/agents/<name>/tools/` and shared services under `app/services/`.
2. Do NOT port custom webhook plumbing, ad-hoc chat history tables, or manual compression code—use `agno-harness` `AgentRuntime`, `RelayApp`, `SessionManager`, and channel mounts instead.
3. Convert static prompt dumps and business context into an Obsidian-style Markdown Vault (`data/vault/`) mounted via `WorkspaceToolkit(mounts=[...])`.
4. Move long-running workflows (>30s) onto `agno_harness.background_task` with confirmation/status cards instead of blocking the chat turn.
5. Enable Langfuse tracing via `setup_otlp()` + `ObservabilityModule`.
6. Create 3–5 real regression test cases (from past user questions) so we can A/B compare the migrated agent against the old version before cutover.

First output a migration plan mapping every legacy module to its new location (or marking it "deleted — replaced by harness"), then execute step by step.
```

---

## 4. Production readiness checklist

Before opening your agent to colleagues or customers, verify these six items:

- [ ] **Pinned install:** `pyproject.toml` pins a specific `agno-harness` version (e.g. `>=0.3.18`).
- [ ] **Identity & auth:** Replaced the default local resolver in `app/identity.py` with real Teams/Lark/SSO identity resolution.
- [ ] **Tracing live:** A real multi-step run appears in Langfuse with parent + sub-agent spans, token counts, and tool arguments.
- [ ] **Storage split clean:** Postgres holds only runtime tables; domain knowledge lives in the Markdown Vault (with S3/COS sync in prod).
- [ ] **Regression set:** 3–5 documented real user questions in `tests/` to A/B test prompt, tool, and model upgrades.
- [ ] **Quarterly model check:** Model ID is configured via env (`AGNO_HARNESS_LLM_MODEL`) and reviewed at least once per quarter against newer releases.
