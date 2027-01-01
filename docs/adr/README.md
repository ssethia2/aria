# Architecture Decision Records

Each ADR captures one significant decision: the **context** that forced a choice, the **decision** itself, and the **consequences** we accepted. ADRs are immutable once accepted — to reverse a decision, add a new ADR that supersedes the old one (don't edit history).

Use these when the *why* would otherwise live only in a code comment or someone's memory.

| # | Title | Status |
|---|-------|--------|
| [0001](0001-claude-gemini-fallback.md) | Claude → Gemini model fallback router | Accepted |
| [0002](0002-3tier-memory.md) | 3-tier OS-style memory architecture | Accepted (Tier 3 superseded by 0008) |
| [0003](0003-gmail-scope-restriction.md) | Restricted Gmail scopes + GCS allowlist | Accepted |
| [0004](0004-polling-engine-over-webhooks.md) | Polling proactivity engine over push webhooks | Accepted |
| [0005](0005-local-allowlist-fallback.md) | Local allow.json fallback for the send allowlist | Accepted (amends 0003) |
| [0006](0006-calendar-connector-scopes.md) | Google Calendar connector and its scopes | Accepted |
| [0007](0007-per-tenant-gmail-custody.md) | Per-tenant Gmail custody (guest account connect) | Accepted |
| [0008](0008-retire-cold-storage-tier.md) | Retire the cold-storage tier: one uncapped, dated semantic store | Accepted (supersedes 0002 Tier 3) |
| [0009](0009-moments-and-one-gate.md) | Proactivity as an engine: moments, legwork first, one gate | Accepted (builds on 0004) |
| [0010](0010-conversations-are-memory.md) | Conversations are memory: every exchange is compacted nightly | Accepted (extends 0002/0008) |
| [0011](0011-sheets-and-docs-drive-file.md) | Google Sheets and Docs, with drive.file only, on a token of its own | Accepted (reading widened by 0012) |
| [0012](0012-read-their-own-docs-and-sheets.md) | Reading the user's own Google Docs and Sheets, read-only | Accepted (widens 0011) |
| [0013](0013-google-files-through-workspace-mcp.md) | Google Sheets, Docs and Drive through Google's Workspace MCP servers | Accepted (transport for 0011/0012) |
| [0014](0014-applications-sent-by-the-users-tap.md) | Job applications: she fills them in, the user's tap sends them | Accepted |
| [0015](0015-daily-jobs-on-the-owners-subscription.md) | The few bigger background jobs run on the owner's Claude subscription | Accepted (extends 0001) |
| [0016](0016-sealed-or-local-never-a-free-tier.md) | Memory search on this machine; the backup model on sealed hardware | Accepted (extends 0001, 0002) |
| [0017](0017-mail-is-evidence-never-orders.md) | Mail is evidence from a proven sender, and never orders | Accepted (extends 0003, 0004) |
| [0018](0018-one-sealed-model-for-everything.md) | One sealed model for everything, and a second look at what it does | Accepted (extends 0001, 0016, 0017) |

## Writing a new ADR

Copy the shape of an existing one. Number sequentially, use a short kebab-case slug, and keep it to: Status / Context / Decision / Consequences.
