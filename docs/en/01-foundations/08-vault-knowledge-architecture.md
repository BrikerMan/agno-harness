# 08. Vault knowledge architecture

Most teams start building an enterprise agent by setting up a vector database, chunking pipelines, and complex ORM tables for business knowledge. In practice, that slows iteration to a crawl.

`agno-harness` recommends an **Obsidian-style Markdown Vault** as the default knowledge layer for agents.

---

## 1. Why a Markdown Vault?

1. **Markdown is the native language of LLMs.** No API round-trips to Notion/Google Docs, no brittle HTML/JSON conversions, and zero chunking artifacts that break tables or lists.
2. **Local disk search beats remote APIs and premature embeddings.** Searching 1,000+ local Markdown files with `WorkspaceToolkit` takes milliseconds. Modern frontier models retrieve and reason over structured Markdown files accurately without an extra embedding layer—only add embeddings when full-text + structured navigation genuinely hits a ceiling.
3. **Humans and agents share the same source of truth.** Domain experts can open the exact same folder in Obsidian, VS Code, or Git, fix a typo or update a playbook, and the agent sees it on the very next turn.
4. **Local-first development.** Locally it is just a folder on disk. In production (Kubernetes), it is the exact same folder synced to S3 / COS.

---

## 2. Obsidian-inspired design principles

Borrow four habits from Obsidian vaults so the folder stays clean as it grows from 10 notes to 5,000:

1. **Frontmatter for lightweight structure.** Put stable metadata in YAML frontmatter (`type`, `title`, `updated`, `owner`, `status`, `tags`) so both humans and tools can filter without a business database.
2. **Single Source of Truth + `[[wiki-links]]`.** Define each entity (client, product, policy, metric) in one canonical file. Reference it from other notes via `[[entity-name]]` instead of duplicating facts that will drift apart.
3. **Never hardcode changing entities in the System Prompt.** Keep `app/agents/main/instructions.md` lean: tell the agent *where the vault lives and how it is organized*, not the contents of every project or customer.
4. **Separate stable rules from dated facts.** Playbooks and SOPs change slowly; meeting logs and weekly snapshots accumulate daily. Keep them in separate layers so old logs never drown out current rules.

---

## 3. Recommended Vault template

Use this baseline directory structure when starting a new agent. Trim folders you do not need—do not create empty folders just for ceremony.

```text
vault/
├── 0-inbox/                    # Raw captures, incoming notes, unverified drafts
├── 1-context/                  # Stable org/domain context (glossary, team, policies)
│   ├── glossary.md
│   └── team.md
├── 2-playbooks/                # SOPs, decision trees, rules for querying live databases
│   ├── data-verification.md
│   └── escalation-rules.md
├── 3-knowledge/                # Canonical domain entities (one folder or file per entity)
│   ├── accounts/               # e.g., acme-corp.md
│   ├── projects/               # e.g., project-alpha/brief.md
│   └── reports/                # e.g., weekly/2026-W50/summary.md
├── 4-journal/                  # Dated logs & meeting notes (YYYY-MM-DD-<slug>.md)
│   └── meetings/
└── 5-learning/                 # Agent self-improvement (managed by LearningStore/Toolkit)
    ├── mistakes.md
    └── playbook.md
```

### Example entity note

```markdown
---
type: account
title: Acme Corp
owner: Alice
status: active
updated: 2026-12-07
tags: [enterprise, partner]
---

# Acme Corp

## Current status
Active Q4 rollout. Primary contact: [[Jane Doe]].

## Key rules
- Always verify live usage in BigQuery via `query_metrics` before quoting numbers.
- Escalate pricing changes to [[Alice]].
```

---

## 4. Per-folder permissions with `WorkspaceMount`

In production, you rarely want an agent to overwrite curated policies while it drafts working notes. `WorkspaceToolkit` supports **multi-mount folders** with independent read/write permissions:

```python
from pathlib import Path
from agno_harness.tools.workspace import WorkspaceMount, WorkspaceToolkit

VAULT_ROOT = Path("data/vault")

workspace = WorkspaceToolkit(
    mounts=[
        WorkspaceMount(
            prefix="context",
            root=VAULT_ROOT / "1-context",
            allow_write=False,
            description="Read-only company context, glossary, and policies.",
        ),
        WorkspaceMount(
            prefix="playbooks",
            root=VAULT_ROOT / "2-playbooks",
            allow_write=False,
            description="Read-only SOPs and data-query playbooks.",
        ),
        WorkspaceMount(
            prefix="knowledge",
            root=VAULT_ROOT / "3-knowledge",
            allow_write=True,
            description="Domain entities, drafts, and generated reports.",
        ),
        WorkspaceMount(
            prefix="journal",
            root=VAULT_ROOT / "4-journal",
            allow_write=False,
            description="Dated meeting notes and historical logs.",
        ),
    ]
)
```

`WorkspaceToolkit` automatically blocks credential files (`.env`, `*.pem`, `*.key`, etc.) and enforces `allow_write=False` at the tool boundary.

---

## 5. Architecture boundaries: Vault vs. Postgres vs. Live DBs

| Layer | What belongs here | What does NOT belong here |
| :--- | :--- | :--- |
| **Markdown Vault** (`local disk ↔ S3/COS`) | Domain knowledge, entity profiles, playbooks, drafts, meeting summaries, agent learnings (`LearningStore`). | High-frequency transactional rows, secrets, chat session plumbing. |
| **Postgres** (`agno_*`, `*_sessions`, `agno_harness_background_tasks`) | **Runtime state only**: chat history, session/thread mapping, background task queues, channel conversation refs. | Business knowledge blobs or CMS tables. If you wipe Postgres, only chat history resets—the agent's knowledge stays intact. |
| **Live Databases / APIs** (BigQuery, CRM, ERP) | Real-time metrics, billing, live deal state, inventory. | Static prose. Instead, put a rule in `2-playbooks/` telling the agent *which tool to call* to fetch live figures. |

> **When to keep knowledge in Postgres instead of Markdown:** When strict per-document row-level confidentiality / ACL enforcement is a hard compliance requirement and the domain schema is already stable.

---

## 6. Production deployment: S3 + Local Disk Full-Mirror Pattern (Speed + Safety)

When deploying a Vault-backed agent to Kubernetes or a server, **do not read files directly over S3 APIs or S3 FUSE mounts during agent runs**—network round-trips turn a 20-step agent loop into a multi-minute wait, and FUSE mounts add fragile failure modes.

The recommended production pattern is **S3 / COS as Source of Truth + Local Disk Full Mirror** (key-for-key replica on container local disk):

### Why this is the best balance of speed and safety

| Dimension | How the Full-Mirror pattern solves it |
| :--- | :--- |
| **Speed (Local NVMe/SSD)** | On startup, the container pulls a full mirror of the Vault from S3/COS to local disk (`STORAGE_DIR/{env}/vault/...`). Every `search_files`, `grep`, and `read_file` call hits local disk in milliseconds. |
| **Durability & Recovery** | S3/COS remains the single source of truth. Turn on **S3 Bucket Versioning** so accidental overwrites or bad agent edits can always be rolled back. If a pod crashes or scales, a fresh pod re-mirrors cleanly with zero data loss. |
| **Write-Through Safety** | In `mirror` mode, writes go to S3/COS first (or immediately via `WorkspaceMount.on_write`) and then update the local copy, while a lightweight periodic sync pulls any external edits (e.g. from human Trainers or another pod). |
| **Env Isolation (`dev/` vs `prod/`)** | Prefix all keys with `{env}/` (`dev/vault/...`, `prod/vault/...`). Enforce in code that **only a `prod` process may write to `prod/`**. Local development runs in `local` mode (with optional read-only fallback to remote data), so a developer machine can never corrupt production knowledge. |

### Minimal lifecycle flow

1. **Pod startup:** Full-sync `s3://<bucket>/{env}/vault/` → local disk `data/vault/`.
2. **During runs:** `WorkspaceToolkit` searches and reads local disk at full speed (never blocks on S3).
3. **On write:** Write-through to S3/COS + update local mirror (or sync via `on_write` hook / sidecar).
4. **Periodic pull:** Lightweight background sync (or webhook/cron) pulls external human edits from S3/COS to local disk.

One container still handles all users as a stateless-compute / mirrored-disk API: the agent never installs packages or mutates application code on disk.

---

## 7. Pair Vault with Skills (JIT) and Continuous Learning

- **Vault** holds *what the agent knows* (facts, entities, playbooks).
- **Skills** (`app/agents/<name>/skills/<skill>/SKILL.md`) hold *how to execute a specialized workflow*, loaded on demand via `load_skill` so instructions never bloat every turn. See [07 Skills and JIT](../02-interactions/07-skills-and-jit.md).
- **LearningStore / LearningDigestor** captures recurring mistakes and user corrections into `5-learning/` so the agent improves across sessions without manual prompt editing. See [09 Continuous learning](../02-interactions/09-learning-and-playbook.md).
