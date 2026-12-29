# Curation sync protocol

Local SQLite owns the active WikiBricks pages. Lakebase stores immutable
history and publishes curation proposals. A remote process cannot update a
local page directly.

This boundary keeps recording, search, reads, writes, and local curation
available without Databricks or a network connection. It also preserves the
[LLM Wiki pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f):
sessions are evidence, while agents maintain a smaller set of linked pages.

## Data flow

```text
local page and session versions
            |
            | configured background archive push
            v
Lakebase immutable archive
            |
            | bounded weekly analysis
            v
immutable curation manifest
            |
            | background pull
            v
local durable inbox
            |
            | exact-base check and safe apply
            v
new local page versions and receipts
            |
            | normal archive outbox
            v
Lakebase acknowledgement history
```

A configured background cycle contacts Lakebase once a week. Each configured
harness starts the WikiBricks MCP server, which owns the scheduler. The
diagnostic `wikibricks sync lakebase` command can run the same exchange on
demand. Planning, application, and conflict resolution use local SQLite.

## Stored state

Migrations `0003_curation_patches.sql` through `0006_add_link.sql` add the
following records. The optional remote search schema lives separately in
`src/wikibricks_remote/sql/0001_lakebase_search.sql`.

| Record | Purpose |
|---|---|
| `sync_replicas` | Stores one stable identifier for the local database. |
| `curation_runs` | Stores each immutable manifest and its archive watermark. |
| `curation_patches` | Stores normalized operations grouped by transaction. |
| `curation_receipts` | Records the local result for every processed patch. |
| `curation_conflicts` | Stores base, local, and remote values for a failed group. |
| `page_aliases` | Resolves a superseded path to its canonical page. |
| `remote_maintenance_runs` | Records processed archive watermarks, including runs with no proposals. |

Pages remain stable entities with immutable versions. A page is either
`active` or `superseded`. Superseded pages retain their versions but do not
appear in the default index, search results, duplicate reports, or orphan
reports.

## Manifest contract

A curator publishes a complete manifest in one Lakebase transaction. The
manifest contains:

- `schema_version`
- `run_id`
- target `replica_id`
- `input_watermark`
- an ordered list of patches
- `manifest_hash`

Every patch has a stable patch ID and group ID, its position inside the group,
an allowlisted operation, a path, base version ID, base content hash, proposed
value and hash, evidence IDs, reason, and risk class. Create operations have no
base. All other operations require both the base version ID and content hash.

The publisher hashes canonical JSON. The local pull recalculates the manifest
and proposal hashes before inserting anything. A run ID cannot be reused with
different content.

The first schema supports six operations:

| Operation | Local effect |
|---|---|
| `create_page` | Creates a page only when the path is absent. |
| `update_page` | Writes a new version after an exact base match. |
| `add_link` | Adds an allowlisted typed edge after an exact source-base match. |
| `retarget_links` | Moves incoming and outgoing links to a canonical page. |
| `add_alias` | Preserves an old path. |
| `supersede_page` | Hides a duplicate and points it at the canonical entity. |

Patches contain data, never SQL or executable code.

## Background apply and recovery commands

The MCP process performs the normal flow without a user command. It pushes
pending versions, pulls matching manifests, applies low-risk
exact-base patch groups, and resolves divergent groups as `keep_local`. It
then runs local maintenance so search metadata and `_meta/index` match the
active pages.

The commands in this section expose the protocol for diagnostics and recovery.
A pull copies matching manifests into the local inbox without changing a page:

```bash
wikibricks sync lakebase \
  --profile PROFILE \
  --project PROJECT \
  --branch production \
  --endpoint primary \
  --database wikibricks \
  --pull-patches
```

Use `--apply-patches` instead to pull and then apply every pending run with the
configured `sync.apply_policy` (`safe` by default). This is the same exchange
the background automation runs, so a scheduled job can close the loop. A group
that conflicts with a newer local edit keeps the local page. A group with a
medium- or high-risk patch stays `review_required`: its run stays pending, every
pass reports it again, and `wiki_index` lists it as `_meta/curation-review`.

Inspect the stable local replica ID when configuring the remote publisher:

```bash
wikibricks sync replica
```

Plan a downloaded run without a remote connection:

```bash
wikibricks sync plan RUN_ID --policy safe
```

The safe policy processes low-risk groups. Any group containing a medium- or
high-risk patch remains `review_required`. An operator can apply such a group
with the all policy:

```bash
wikibricks backup backups/before-curation.dump
wikibricks sync apply RUN_ID --policy all
wikibricks curate
wikibricks check
```

Application takes a SQLite write lock and repeats the precondition checks.
Each group commits as one transaction. A failure rolls back page versions,
search rows, aliases, links, status changes, receipts, operation records, and
outbox events together.

The resulting page version records `created_by=remote-curator` and the source
patch ID. A receipt enters the normal archive outbox. Archive history therefore
records both the page version and the local decision, which prevents the next
weekly run from proposing the same work. Each sync also reports every retired page
once, so the weekly run skips pages that were retired without a patch.

## Conflict rules

| Proposal | Local state | Result |
|---|---|---|
| Create | Path absent | Apply. |
| Create | Proposed hash already present | Record `already_applied`. |
| Create | Different page exists | Conflict. |
| Update | Version ID and content hash match the base | Write a new version. |
| Update | Proposed hash already present | Record `already_applied`. |
| Update | Local page differs from base and proposal | Conflict; keep local active. |
| Add link | Source base matches and target is active | Insert the edge once. |
| Add link | Source changed or target is missing | Conflict; keep local active. |
| Cleanup group | Every page and target matches | Apply the whole group. |
| Cleanup group | Any participant changed | Apply none of the group. |
| Supersede | Page already points to the same canonical target | Record `already_applied`. |

WikiBricks does not use timestamps or last-write-wins. Exact IDs and hashes
decide whether the remote proposal still applies.

List conflicts locally:

```bash
wikibricks sync conflicts
```

Each conflict stores the common base identifiers, current local page, proposed
remote value, evidence, and reason. Four decisions are available:

```bash
wikibricks sync resolve RUN_ID GROUP_ID --action keep_local
wikibricks sync resolve RUN_ID GROUP_ID --action accept_remote
wikibricks sync resolve RUN_ID GROUP_ID --action defer
wikibricks sync resolve RUN_ID GROUP_ID --action merged
```

`accept_remote` writes another local version and preserves the divergent
version in history. For `merged`, edit the page through the ordinary MCP or
Python API first, then record the resolution. `defer` leaves the conflict open.
The background policy records `keep_local`, so normal operation does not leave
pending conflicts or require a user decision.

The remote job avoids most conflicts itself. Each batch reads the newest archived
pages, whatever the age of its messages, and sees the low-risk suggestions that
earlier batches published and the machine has not answered yet. Their updates form
a chain that applies in order. A base matches on the content hash alone, and a link
needs only two active pages, because it does not depend on the text.

`wikibricks-curator merge` recovers page suggestions that still end as
`keep_local`. It leaves alone the groups you declined yourself.

## Duplicate cleanup

A duplicate merge is one patch group:

1. Update the canonical page with the consolidated text and evidence.
2. Retarget the duplicate's graph links.
3. Add the duplicate path as an alias.
4. Mark the duplicate page as superseded.

All participating page hashes must match the archive snapshot. A local edit to
either page rejects the entire group. WikiBricks never hard-deletes a page
during remote curation.

Default reads resolve the old path through its alias. Search and local
maintenance inspect active pages only. Raw sessions remain searchable evidence
but stay outside the curated `_meta/index` page.

## Local and remote maintenance schedule

Local hygiene runs without Databricks:

- The write path prevents identical versions and updates FTS5 search chunks.
- The active agent searches before writing and updates existing pages.
- A daily `wikibricks curate` repairs search metadata and reports active
  duplicates and orphans. The MCP process schedules this automatically, and
  `wikibricks install --daily` runs it with a backup when no client is open.
- Retention removes a session only after every immutable event version has a
  committed archive acknowledgement.

The weekly remote job reads the archive in batches, with bounded policy values
from `src/wikibricks_remote/resources/remote-policy.yml`. A batch holds user
and assistant messages, each cut to `max_event_chars`, and the newest version of
each changed page. Tool calls, tool output, and lifecycle events make up most of
the archive and are skipped, and text that repeats an earlier message is read once. Each batch is one model call: the job validates the
output against the proposal contract and publishes at most one immutable
manifest. A run reads up to `max_batches_per_replica` batches per replica,
starts no batch after `max_run_seconds`, and reports the archive sequences it
has not reached as `pending_sequences`. A batch's model call takes about two
minutes, so the client waits up to the model's `timeout_seconds` for an answer.
If a call fails or the reply is cut off, the job asks once more, then continues
with a quarter of the batch. Each finished batch is saved, so a run that stops
early loses at most the batch it was working on. A batch
with no proposals records its watermark, so the next run does not analyze the
same evidence again. Batches in one run do not see each other's proposals. When
two of them change the same page, the second conflicts with the first on apply
and the safe policy keeps the local page. Remote analysis never connects to the
local database.

With Lakebase Search enabled, the job projects bounded page and conversation
chunks into `remote_search_documents`. A Databricks embedding endpoint creates
the vectors. `lakebase_vector` stores them and supplies ANN search, while
`lakebase_text` supplies BM25 keyword search. Reciprocal Rank Fusion combines
the two ranked lists. These ranks select pages for the curator; they do not
authorize a patch or prove that two pages are duplicates.

Remote embeddings are keyed by model and content hash and reused for repeated
text. They are derived data and never enter a manifest. Search queries include
only the selected replica, the latest page version at the fixed watermark, and
pages that have not been superseded. If either extension is unavailable, the
job uses its bounded page-selection fallback. An enabled search failure aborts
the run before its watermark is recorded.

The weekly job reads the Lakebase archive directly. It does not require a
second storage system.

The local scheduler checks the archive once a week. Missing credentials, a
suspended endpoint, or a network failure does not delay local search or agent
work.

## Recovery properties

- Pull is idempotent by run ID and manifest hash.
- Apply is idempotent by patch receipt and proposed content hash.
- Concurrent apply commands serialize through the local store's write lock.
- A crash before group commit leaves no partial page or cleanup state.
- A lost connection after the remote archive commit retries the existing
  archive batch by immutable event ID.
- Remote unavailability does not affect local reads or writes.

`wikibricks setup lakebase` creates the job with an active schedule. When you
change the job itself, deploy it to an isolated Lakebase Autoscaling branch first.
Run the publisher against copied archive data, pull its manifest into a staging
local database, and compare page hashes, aliases, links, search results, and
receipts before enabling the production weekly schedule.

## References

1. [Andrej Karpathy, LLM Wiki pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
2. [SQLite, FTS5](https://www.sqlite.org/fts5.html)
3. [Databricks, Lakebase Search](https://docs.databricks.com/aws/en/oltp/projects/lakebase-search)
4. [Databricks, lakebase_vector](https://docs.databricks.com/aws/en/oltp/projects/lakebase-vector)
5. [Databricks, lakebase_text](https://docs.databricks.com/aws/en/oltp/projects/lakebase-text)
