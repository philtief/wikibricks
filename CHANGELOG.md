# Changelog

## 0.22.1 - 2026-12-29

- The sync tells the weekly remote job about every retired page. The job used to miss
  pages retired without a review group and kept suggesting to clean them up, and the
  page updates in the same group were rejected with it.
- A clean-up of a retired page is rejected with "page is already superseded" instead of
  "local page changed after the remote base".
- Health, `wikibricks doctor` and the review count no longer count a group that was
  already applied or merged as waiting.

## 0.22.0 - 2026-12-29

- The weekly remote job writes its suggestions against the newest archived pages.
  It used to read each page as it was when the messages were captured, so most
  updates from a backlog were rejected on arrival.
- Batches build on the low-risk suggestions of earlier batches, so several updates
  to one page apply in order.
- `wikibricks-curator merge` adds the facts of rejected page suggestions to the
  current page. Run it daily through `daily.after`.
- A suggested link applies even when the page text has changed since.
- The remote job's search covers up to 2,000 pages, up from 500.

## 0.21.0 - 2026-12-28

- Health shows the remote curation job: its schedule, the last five runs and a link
  to Databricks. Today shows the latest run in one line. Both load after the page
  and use the Jobs API, so the pages stay fast, work offline and never wake the
  Lakebase project.
- `wikibricks setup lakebase` saves the workspace address and the job ID as
  `sync.workspace_url` and `sync.job_id`, and counts the messages that wait for the
  job. Jobs from an earlier setup are found by name.
- `wikibricks doctor --json` reports the job's address and when the waiting messages
  were counted, and an overdue job's remedy links to it.
- The browser tab of `wikibricks browse` shows the WikiBricks icon.

## 0.20.0 - 2026-12-28

- `wikibricks browse` opens on a map of all pages, their links and their
  sessions, with search on top. Select a topic to see its summary, connections
  and sessions, and follow them from there. It works on a phone and in dark mode.
- The map replaces `/graph`, along with its filters for project, harness, date
  and confidence and its lists of hubs, bridges and near-duplicates.
  `wikibricks curate` still reports those lists. Old `/graph?focus=` links open
  the topic on the map. Today moved from `/` to `/today`.
- Today shows where you left off, with the last thing you asked in each session,
  what the wiki learned this week, and projects that have gone quiet.
- Projects shows 26 weeks of work for each project, and Timeline is a calendar of
  days. Click a week or a day to read what you did. Repeated runs of a scheduled
  job count once.
- Removed the harness and event-type filters from Timeline and the runtime
  activity table from Today. Timeline dates are local instead of UTC.
- Added `wikibricks setup lakebase --profile PROFILE`: one command creates the
  Lakebase project, the database and the weekly job, writes the configuration
  and runs the first sync. Running it again updates the job after an upgrade.
- The weekly remote job catches up with a large archive. It looks up the current
  pages once per batch, reads repeated text once, asks the model again after a
  timeout and then splits the batch, and handles up to 40 batches per run.
- `wikibricks doctor` shows the job's last finished batch and the messages it has
  not read, and warns when the job is overdue.
- The `lakebase` extra needs `databricks-sdk` 0.85 or later.

## 0.19.0 - 2026-12-28

- Sync failures are visible: `wikibricks sync lakebase` records every outcome,
  so `wikibricks doctor` reports an expired login or an unreachable archive even
  when the profile and project come from command-line flags.
- Stale review groups close on their own: a medium or high risk proposal whose
  page has changed since can no longer be approved, so the next sync records
  `keep_local` instead of listing it for review forever.
- Search stores each text once: migration `0006_compact_search.sql` replaces the
  chunk copies with a contentless full-text index. On a 3.3 GB store the file
  shrank to 1.6 GB after `wikibricks vacuum`, and queries ran two to nine times
  faster with the same results. Stop running MCP servers before upgrading: a
  server on the old version cannot search the new index.
- Faster backups and starts: `wikibricks backup` compresses at gzip level 1, and
  commands no longer wait for the write lock when the schema is current.
- `wikibricks restore` accepts backups from the previous schema.
- Added `wikibricks daily` and `wikibricks install --daily`: one scheduled job for
  the backup, capture, curation, checks, archive sync, and weekly vacuum, with
  your own commands in `daily.before` and `daily.after`.
- Unknown configuration keys are ignored with a warning. From this version on, a
  key added by a later release does not stop a server that has not restarted.
- Added `wikibricks --version`.
- `wikibricks install` keeps an existing Codex or Claude Code entry that already
  points to the installed server, with settings such as `startup_timeout_sec`.
- `wikibricks curate` compiles its link patterns once per page instead of once
  per pair of pages.
- The local store is SQLite only. A PostgreSQL `database.url` or
  `WIKIBRICKS_DATABASE_URL` now stops with the `wikibricks migrate-postgres`
  command to run. PostgreSQL stays in use for the Lakebase archive.
- Removed `wikibricks sync lakebase --pull-curated`: nothing published the
  snapshots it looked for, and the local store never read them.
- Project identity and scoped recall: added immutable schema migrations
  (`0005_projects.sql` for SQLite and `0008_projects.sql` for PostgreSQL) with a
  shared project resolver across workspace roots, Omnigent project metadata,
  explicit project keys, and unfiled session tracking. Search, page reads, and
  graph neighbors accept optional project scoping while preserving existing
  unscoped workflows.
- Cross-harness handoffs and guarded resume briefings: added
  `wikibricks handoff --stdin` and `wikibricks resume` for offline project
  checkpoints and briefings. Guarded transactional writes support
  `expected_version` optimistic locking and idempotent replay across both SQLite
  and PostgreSQL. Kept the exact five MCP tool names (`wiki_search`,
  `wiki_read_full`, `wiki_index`, `wiki_write_page`, `wiki_promote_answer`),
  extending `wiki_search` with optional `project` and `mode="resume"` and
  `wiki_write_page` with `expected_version`, `source_paths`, and `harness`.
- Standalone Cursor support: `wikibricks install` detects standalone Cursor
  (`~/.cursor/mcp.json` and `~/.cursor/skills/wikibricks-memory/SKILL.md`),
  preserves unrelated or malformed entries, and distinguishes standalone
  `cursor` from Omnigent's `cursor-native`.
- Opt-in bounded incremental capture: added disabled-by-default `capture.local`
  and `capture.omnigent_server` configuration with per-source SQLite leases,
  bounded list pagination, overlap deduplication, cursor preservation, backoff
  retry state, and independent archive sync retries.
- Shared offline diagnostics (`wikibricks doctor` and `/health`): added a
  read-only SQLite diagnostic report covering database access, schema
  migrations, configured clients, incremental capture state, remote sync
  backlog, and optional tools, with secret and path redaction and exit codes
  `0` (usable without actionable errors, including optional warnings), `1`
  (actionable errors), and `2` (invalid CLI usage).
- Personal browser views and evidence attribution: upgraded `wikibricks browse`
  with a read-only Today dashboard (`/`), `/digest`, `/projects`,
  `/project/<key>`, keyset-paginated `/timeline`, `/health`, and "How did we
  learn this?" evidence panels on `/page/<path>` that separate explicit
  citations from inferred associations and preserve pruned or absent source
  references without exposing raw transcripts by default.
- Focused interactive project graph: upgraded `/graph` with project scoping,
  depth/kind/confidence/harness/date filters, a 40-node bound with explicit
  truncation reporting, honest edge-creation dates, a selected-node evidence
  panel, link-driven recentering with browser history support, parity between
  Graphviz and pure-Python SVG renderers, and an accessible list view.
- Safe single-group review decisions: added deterministic group `preview_id`
  fingerprints, bounded escaped unified diffs, and transactional
  `wikibricks sync review RUN_ID GROUP_ID` (`approve`, `keep-local`, `defer`)
  with interactive confirmation and concurrent-edit conflict protection.
  Updated `/review` and `_meta/curation-review` to separate ready proposals from
  stale or conflicting groups and emit single-group CLI commands only.
- Pre-release fixes from a real-store install: running MCP servers keep the
  packaged defaults they started with and answer tool calls with a restart
  notice after an upgrade, and `wikibricks install` prints a `restart_note`.
  The README capture example now loads, and a test checks every README config
  example. The Today view skips the SQLite integrity scan, `/health` runs it only
  on request (`/health?integrity=1`), and Today builds the project catalog once.
  Omnigent project names come from the server's project list, with
  `Omnigent project <id prefix>` as fallback. `doctor` counts client sessions
  across runtime names, and its note matches the count. The curator router
  rejects a topic route when the session text never mentions the target.

## 0.18.0 - 2026-12-01

- Graphify-inspired recall and maintenance
  ([Graphify](https://github.com/Graphify-Labs/graphify)): `wiki_read_full`
  returns `outgoing_links` and `incoming_links` with link type, origin, and
  confidence metadata. `graph_neighbors` supports bounded bidirectional
  traversal with hub capping. `wiki_search` expands 1-hop graph links when
  direct matches are sparse and flags active conflicts with `contradicted_by`.
  Edge writes upgrade confidence tiers (`EXTRACTED`, `INFERRED`, `AMBIGUOUS`)
  without downgrading existing links and keep secondary origins in `also_seen`.
  `wikibricks curate` computes communities, hub pages, Brandes betweenness
  bridges, and shingle-based near-duplicate candidates, and `_meta/index`
  includes graph highlights. `wikibricks browse` adds `/graph` with an inline
  SVG overview (Graphviz when available, pure-Python SVG fallback otherwise),
  hubs, bridges, topic clusters, and near-duplicates, while page views display
  link confidence tiers and a contradiction callout.
- Age-aware page confidence: pages support `confidence`, `verified_at`, and
  `half_life_days` metadata. Read paths compute `effective_confidence` and
  `stale` dynamically without rewriting stored versions, and `wikibricks curate`
  reports `stale_pages`.
- Remote maintenance and local store reliability: salvage valid groups from
  truncated JSON replies, strip code fences safely, enforce a cross-group
  proposal cap, serialize remote runs with a PostgreSQL advisory lock, and
  refresh expired Lakebase tokens automatically. Isolated SQLite outbox batch
  failures, brought SQLite `pull_curated_snapshot` and session pruning to parity
  with PostgreSQL, offloaded MCP server work to worker threads with client
  caching, enabled session sources in `wiki_promote_answer`, guarded against
  self-supersede and transitive alias cycles, and fixed meeting-note frontmatter
  and collision handling.

## 0.17.2 - 2026-11-06

- One bad model answer no longer fails the weekly remote job. The manual run on
  5 November failed in both attempts: once on an `add_link` to a page the request
  did not supply, once on a JSON reply cut off at character 16,839. The job now
  drops any group the validator rejects, for any reason, and keeps the rest of
  the answer; the batch report records each dropped group and its reason. A reply
  that cannot be read is retried once, and its error names the reply length and
  the model's `finish_reason`.

## 0.17.1 - 2026-11-02

- Every page gets a summary within the limit. `wikibricks curate` reports an
  empty summary as `summary_missing`, and `wikibricks-curator digest` writes one.
  When both model replies are still over a limit, `digest` shortens them: the
  summary to its last full sentence within 280 characters, or to the last whole
  word, and each key point to 200 characters. A page waits for the next run only
  when the model returns no usable reply.

## 0.17.0 - 2026-11-02

- `wikibricks browse` serves a read-only web view of the local store at
  `http://127.0.0.1:8765/`. The home page lists pages created or changed in the
  last seven days by their summaries, the meetings imported, and the curation
  groups waiting for review with their commands. Search shows pages by summary
  and hides sessions unless included. A page shows its summary, rendered body,
  links in both directions, and version history. A session shows its messages
  with tool output collapsed. The view opens SQLite read-only, answers only its
  own host name, runs no scripts, and adds no dependency.

## 0.16.0 - 2026-11-02

- Pages have a reader-facing layout. A summary is at most 280 characters. A body
  of 1,000 characters or more opens with `## Key points`, three to seven
  one-fact bullets, below an optional `# Title` line. The layout is in the MCP
  instructions, the `wiki_write_page` schema, the skill, and the local and
  remote curation prompts. Living project pages put `## Key points` before
  `## Current state`.
- `wikibricks curate` reports pages that break the layout as `undigested_pages`.
- `wikibricks-curator digest --limit N` gives up to N of those pages, most
  recently updated first, a new summary and key points from one model call each.
  It replaces only the summary and the key-points section, keeps the rest of the
  body, and applies the update with the safe policy. A reply over a limit is
  retried once with its measured lengths.
- Run `wikibricks install` again to refresh the installed skill text.

## 0.15.2 - 2026-11-02

- `wikibricks curate` no longer holds the SQLite write lock to rebuild the
  full-text indexes. Every run deleted and reinserted both indexes in one write
  transaction, 36 seconds on a 1.9 GB store, and any concurrent import or MCP
  write failed with `database is locked` after the 5-second busy timeout. On
  2 November an MCP server's background curate overlapped the daily import that
  way. An index is now rebuilt only when its row count differs from its chunks,
  and the check runs on a read connection. On a copy of that store a full curate
  took 9 seconds instead of about two minutes.

## 0.15.1 - 2026-11-02

- The weekly remote job waits for a curation answer. The first batched run, on
  1 November, failed in both attempts: a batch's Sonnet call took 110 seconds, the
  Databricks SDK's 60-second read timeout fired, and the SDK retried the whole
  call until its 300-second limit. The workspace client now uses the new
  `model.timeout_seconds` (600) as its HTTP timeout.
- A run starts no batch after the new `selection.max_run_seconds` (2,700), so 24
  batches of about two minutes each stay below the job's 3,600-second timeout.
  The rest of the archive is reported as `pending_sequences`.
- A custom `--policy` file needs both new keys.

## 0.15.0 - 2026-10-31

- The weekly remote maintenance job catches up with the archive. It made one
  model call over the oldest unread events, and tool output is about 90% of the
  archive, so a run read 20 to 41 events and the watermark stood at 131 of
  110,324 sequences. A batch now holds user and assistant messages, each cut to
  `max_event_chars` (2,000), and the newest version of each changed page; the
  watermark moves past tool calls, tool output and lifecycle events. A run reads
  up to `max_batches_per_replica` (24) batches, one model call each, and reports
  `batches` and `pending_sequences`. A window with no messages advances without
  a model call.
- Remote policy: `max_input_chars` 200,000 (was 120,000), `max_events_per_replica`
  500 (was 200), `max_output_tokens` 16,000 (was 8,192). A custom `--policy` file
  needs the new `selection.max_batches_per_replica` and `selection.max_event_chars`
  keys.

## 0.14.8 - 2026-10-27

- One miscited proposal no longer discards a curation answer. A group with a
  proposal citing evidence the request did not supply is dropped and counted as
  `dropped_groups`, in the remote maintenance job and in the local curator; the
  rest of the answer is applied as before.
- The remote curation model no longer sees UUIDs it may not cite: the events'
  entity, version and hash IDs, the pages' base versions, the search document IDs
  and the replica ID. It had cited an event's `entity_id` as evidence, which
  failed the weekly run.

## 0.14.7 - 2026-10-27

- `wikibricks sync lakebase --apply-patches` downloads the remote curation
  manifests and applies them with the configured `sync.apply_policy` (`safe` by
  default). Before, only the MCP server's background loop applied them, and only
  when `sync.profile` and `sync.project` were set in the config, so a scheduled
  `sync lakebase` downloaded manifests that were never applied. A group that
  conflicts with a newer local edit keeps the local page. A high-risk group waits
  for review, and its run is reported on every pass.
- `scripts/notes/meet_drive_fetch.py` also imports meeting transcripts shared as
  Word files, which is how a Teams transcript usually reaches Drive.

## 0.14.6 - 2026-10-27

- Topic routing reads past a long first line. Notes from a large meeting open with
  every attendee on one line, so the router saw only names and dropped or misrouted
  the meeting. Each excerpt line is now capped at 200 characters and blank lines are
  skipped.
- A routed topic that has no page yet is offered to the router as a candidate, so a
  later session on the same subject reuses it instead of inventing a sibling name.
  Retired pages are still not offered.
- The router prompt asks for the account or product rather than the meeting, prefers
  a broader existing topic for the same customer, and treats a meeting, workshop, bug
  bash or training with substance as worth keeping.

## 0.14.5 - 2026-10-27

- `wikibricks-curator propose --since-days N` sets how far back topic routing
  looks for unrouted sessions. The default stays 7 days, so the nightly run is
  unchanged. Use a wider window once after backfilling older material: a
  session dated before the window, such as an imported meeting note, was never
  routed and never reached a topic page.
- New `scripts/notes/note_from_calendar.py` writes a meeting note with title,
  time, attendees and platform taken from the Google Calendar event, then
  opens it for the minutes.

## 0.14.4 - 2026-10-22

- A meeting note written in an editor can carry its fields as YAML frontmatter
  instead of a JSON sidecar, which is how notes written in Obsidian arrive. The
  frontmatter is kept out of the note body, and a sidecar still wins if both exist.
- `import notes` skips files under dot folders, so Obsidian's own `.obsidian`
  config and the `.trash` copies of deleted notes stay out of the store.
- New `scripts/notes/meet_drive_fetch.py` exports recent Google Meet notes and
  transcript documents from Drive into the note drop folder. It is opt-in, keeps no
  state, and never touches the database.

## 0.14.3 - 2026-10-20

- The topic router no longer routes a session to a page named after a per-run
  folder: an existing `topics/<generated-id>` page is not offered as a candidate,
  and the model cannot propose one as a new topic.
- New `wikibricks import notes <dir> --user-id <id>`: meeting notes and
  transcripts in a drop folder become sessions. Markdown and text files are one
  event, `.vtt` transcripts one event per cue with the speaker in event metadata,
  and an optional JSON sidecar carries title, platform, attendees, source URI and
  a stable external ID. The meeting has no workspace, so the curator routes it by
  content.

## 0.14.2 - 2026-10-15

- Remote maintenance runs on `databricks-claude-sonnet-5-5`: it reads text from
  content-block replies, and the remote policy leaves `temperature` unset by default.
- Sessions in folders named by a generated ID (hex or UUID), such as per-run
  agent folders, are routed to topics by content instead of becoming `topics/<id>` pages.

## 0.14.1 - 2026-10-01

- Internal simplification with no behavior change: shared page-write, title,
  snippet and archive-row helpers, and fewer duplicate code paths.
- Removed unused API surface: `WikiClient.sync_index`, `index_row_count`,
  `reconcile_vs_source`, `list_recent_by_cwd_tag`, the ignored `search`
  keywords, `run_background_worker`, and `export_karpathy --limit`.

## 0.14.0 - 2026-09-29

- Group curation sessions by routed topic pages instead of workspace folder names.
  The nightly curator asks the model which topic each container-folder session is
  about before building the backlog.
- Label pages and links written by the local curator as `local-curator`.

## 0.13.0 - 2026-09-29

- Added optional `wikibricks-curator propose` for local backlog curation. It
  stores one model-generated run, auto-applies low-risk groups under the safe
  policy, leaves other groups for review, and lists pending review runs in
  `wiki_index`.

## 0.12.3 - 2026-09-29

- Local curation now reports the newest projects whose sessions are newer than
  any covering page, and `wiki_index` surfaces that bounded backlog to agents.
- `curate` links pages that mention another page's path or title.

## 0.12.2 - 2026-09-28

- Search now reserves room for matched curated pages and returns pages before
  recorded sessions.

## 0.12.1 - 2026-09-28

- SQLite backups now build in a temporary file, omit derived search rows, are
  vacuumed, pass an integrity check, and atomically replace the destination.
  `.gz` output is gzip-compressed. Restore detects gzip by magic bytes and
  repairs search indexes.
- Retry Omnigent server session listing once with a freshly resolved token
  after HTTP 401 or 403.

## 0.12.0 - 2026-09-26

- Added `wikibricks import omnigent-server` for explicit, opt-in imports from
  Omnigent 0.15 server sessions. `wikibricks check` now reports capture
  staleness as a warning, and `wiki_index` surfaces that warning without
  changing the tool schema.
- Ranked SQLite search results by FTS5 relevance, grouped one hit per session,
  and returned bounded snippets instead of full page or event text.
- Applied the same snippet result shape to the PostgreSQL compatibility store.
- Ranked FTS chunks in materialized CTEs and aggregated per page and session in
  SQL. On a 16,000-chunk store, queries take 20-190 ms instead of up to 8 s.
- CI now tests Python 3.10, 3.12 and 3.14, enforces 80% coverage, and fails
  when a released migration file changes.

## 0.11.1 - 2026-09-26

- Fixed a migration bug where five tables (`links`, `sources`, `operations`,
  `background_leases`, `sync_state`) were retroactively added to `0001_core.sql`
  after real databases had already applied that migration. Added
  `0003_backfill_late_tables.sql` to create all five tables on existing
  databases. `IF NOT EXISTS` keeps fresh installs unaffected.

## 0.11.0 - 2026-09-02

- Added `wikibricks install` as the primary setup command. It configures a
  standalone Codex or Claude Code installation without requiring Omnigent.
- Connected all eleven Omnigent 0.11 harnesses to one shared SQLite database:
  Claude, Codex, Debby, Goose, Hermes, Kimi, Kiro, OpenCode, Pi, Polly, and
  Qwen.
- Added a Pi MCP adapter and launch wrappers for the isolated OpenCode and
  Hermes runtimes.
- Replaced the Omnigent companion agent with one shared memory skill and native
  MCP configuration. Installation preserves unrelated client settings and
  removes the recognized legacy agent profile.
- Made SQLite with FTS5 and WAL the default active store. Local recall, writes,
  and daily maintenance require no database service, network, or Databricks
  credentials.
- Added optional weekly Lakebase archive and curation sync. Patch application
  is transactional and idempotent, and local edits win conflicts.
- Kept the Omnigent importer as an optional recovery command and added a
  PostgreSQL-to-SQLite migration path. Normal work does not poll Omnigent's
  conversation database.

## 0.9.0 - 2026-09-01

- Added background automation for daily local maintenance and optional weekly
  Lakebase push, pull, and safe apply.
- Local edits now win background curation conflicts automatically.
- Made SQLite with WAL the default local store and added PostgreSQL-to-SQLite
  migration.
- Made MCP instructions responsible for context retrieval at the start of an
  agent task.
- Made the weekly remote schedule opt-in for every bundle target.
- Replaced historical implementation material with installation and
  contributor guidance for the current architecture.

## 0.8.0

- PostgreSQL is the authoritative local store for pages, sessions, history,
  search, and maintenance.
- The stdio MCP server supports Codex, Claude Code, Omnigent, and other MCP
  clients with five harness-neutral tools.
- Session import supports Omnigent and the versioned JSONL contract.
- Deterministic local curation repairs indexes and gates retention on archive
  acknowledgements.
- Explicit, idempotent Lakebase sync archives immutable versions.
- The optional weekly Lakeflow Job publishes guarded curation manifests for
  local review and conflict-aware application.
