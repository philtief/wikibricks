# WikiBricks

<p align="center">
  <img src="docs/images/overview.svg" alt="WikiBricks overview: coding agents connect over MCP to one local SQLite memory with an optional Lakebase archive" width="100%">
</p>

<p align="center">
  <a href="https://github.com/philtief/wikibricks/releases/tag/v0.22.0">Release v0.22.0</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="#install">Install</a> ·
  <a href="#whats-new">What's new</a> ·
  <a href="#project-handoffs-and-resume">Resume</a> ·
  <a href="#knowledge-graph-and-confidence-graphify">Knowledge graph</a> ·
  <a href="#browse-the-wiki">Browse</a> ·
  <a href="#optional-lakebase-curation">Remote curation</a> ·
  <a href="#license">License</a>
</p>

WikiBricks gives Codex, Claude Code, Cursor, Kimi, and other agent harnesses one
local memory. Each client connects through MCP and reads or writes the same
database. The shared WikiBricks skill tells the active agent when to recall and
save context. There is no separate WikiBricks agent.

Omnigent is the primary interface for choosing a harness and managing sessions,
but it is optional. A standalone Codex or Claude Code installation uses the
same memory and the same setup command.

The active memory is a SQLite database at `~/.wikibricks/wikibricks.db`.
Search, recall, writes, and maintenance work without Databricks, PostgreSQL,
credentials, or a network connection. Lakebase and a weekly Databricks job are
optional. They archive history and propose guarded cleanup patches for the
local database.

## What's new

Version 0.21 shows the remote curation job in the browser. Setup saves which
workspace and job you use, and Health lists the job's latest runs.

Version 0.20 made the browser useful for finding your way around:

- `wikibricks browse` opens on a map of your topics, their links and their
  sessions. Today shows where you left off, Projects shows 26 weeks of work, and
  Timeline is a calendar. See [Browse the wiki](#browse-the-wiki).
- `wikibricks setup lakebase` creates the remote archive and its weekly job in
  one command. The job now works through a large backlog in batches and carries
  on after a model timeout. See
  [Optional Lakebase curation](#optional-lakebase-curation).

Version 0.19 made the local store smaller and easier to run:

- Search stores each text once. A 3.3 GB store shrank to 1.6 GB, and queries ran
  two to nine times faster.
- `wikibricks install --daily` schedules the backup, capture, curation and sync as
  one job. See [Daily job](#daily-job).
- `wikibricks handoff` and `wikibricks resume` carry a project from one harness to
  another. See [Project handoffs and resume](#project-handoffs-and-resume).
- `wikibricks doctor` checks the whole installation, including failed syncs.
- `wikibricks install` also sets up Cursor without Omnigent.
- The local store is SQLite only. An older PostgreSQL store moves over with
  `wikibricks migrate-postgres`.

The [changelog](CHANGELOG.md) has every change.

## The architecture

```text
            Omnigent (optional)
        UI, sessions, runtime selection
                       |
 Codex  Claude  Debby  Goose  Hermes  Kimi
 Kiro   OpenCode  Pi   Polly  Qwen
                       |
       WikiBricks shared skill + MCP
                       |
                       v
            ~/.wikibricks/wikibricks.db
               SQLite + FTS5 + WAL
                       ^
                       |
     clients outside Omnigent via wikibricks-mcp

optional, once a week:

local SQLite <---- guarded manifests ----> Lakebase archive + remote search
                                                ^
                                                |
                                      Databricks curation job
```

After installation, the selected harness loads the WikiBricks skill and MCP
server from its user configuration. A Codex session can inform later Claude
Code, Kimi, or Goose work without selecting a memory agent or running a memory
command.

WikiBricks uses agent-driven curation. It stores findings, decisions,
comparisons, and reusable answers that the agent judges useful instead of
copying every message. This keeps the maintained wiki smaller than the chat
history and follows the LLM Wiki pattern.

The integration uses public client configuration and the Omnigent 0.11 harness
configuration. WikiBricks does not patch or import the Omnigent source tree.
Generic MCP has no portable session lifecycle, so WikiBricks does not claim
automatic transcript recording.

## Install

WikiBricks requires Python 3.10 or newer. SQLite is included with Python, so
there is no local database service to install.

```bash
uv tool install https://github.com/philtief/wikibricks/releases/download/v0.22.0/wikibricks-0.22.0-py3-none-any.whl
wikibricks install
```

`wikibricks install` initializes `~/.wikibricks/wikibricks.db`, installs the
shared memory skill, and detects supported clients on `PATH`. If Omnigent is
absent, it configures only the clients it finds. This is enough for a machine
that has only Codex or only Claude Code.

Two optional steps add the rest: `wikibricks install --daily` for
[backups and upkeep](#daily-job), and `wikibricks setup lakebase` for the
[remote archive and weekly job](#optional-lakebase-curation).

### Upgrade

To upgrade, rerun the install command with the new release URL and `--force`,
then run `wikibricks install` again. Running MCP servers keep the old version in
memory until they restart, so restart or reconnect your MCP clients afterwards.
A server that detects the upgrade answers tool calls with a restart notice.
Version 0.18 and older stop on a configuration key they do not know, so add the
new `daily` keys only after those servers have stopped. Later versions ignore
unknown keys with a warning.

Version 0.19.0 rebuilds the search index when the store is first opened, which
takes about 20 seconds for a 3 GB store. Stop running `wikibricks-mcp` processes
first, and run `wikibricks vacuum` afterwards to return the freed space.

### Daily job

```bash
wikibricks install --daily
```

This schedules `wikibricks daily` with launchd on macOS and prints the crontab
line on other systems. The scheduler calls it every hour, and it works once a
day: it backs up to one of seven weekday slots in `~/.wikibricks/backups`,
captures the enabled sources, curates, checks, syncs when `sync.profile` and
`sync.project` are set, and vacuums once a week. An existing job with the same
name is kept as `dev.wikibricks.daily.plist.bak`.

List your own commands in `~/.wikibricks/config.yml`. They run through the
shell, and a failing one is reported without stopping the rest:

```yaml
daily:
  before:
    - wikibricks import notes ~/.wikibricks/inbox/meetings --user-id "$USER"
  after:
    - wikibricks-curator digest --base-url https://WORKSPACE/ai-gateway/openai/v1 --profile PROFILE
    - wikibricks-curator merge --base-url https://WORKSPACE/ai-gateway/openai/v1 --profile PROFILE
```

### Claude Code without Omnigent

You do not need Omnigent to use WikiBricks. If Claude Code is your only agent
client, run:

```bash
claude --version
uv tool install https://github.com/philtief/wikibricks/releases/download/v0.22.0/wikibricks-0.22.0-py3-none-any.whl
wikibricks install
claude mcp get wikibricks
```

The installer registers `wikibricks-mcp` in Claude Code's user configuration
and installs the `wikibricks-memory` skill. Start Claude Code as usual:

```bash
claude
```

Claude Code starts the MCP server when it needs it. WikiBricks does not create
an Omnigent configuration or require a background daemon. On a Codex-only or
standalone Cursor machine, the same `wikibricks install` command detects and
configures that client (writing `~/.cursor/mcp.json` and
`~/.cursor/skills/wikibricks-memory/SKILL.md` for standalone Cursor while
preserving unrelated entries).

To test unreleased changes from `main`, replace the release command with:

```bash
uv tool install --force "wikibricks @ git+https://github.com/philtief/wikibricks.git"
```

### Omnigent

Install Omnigent 0.11.0 or newer with Homebrew, then run the same WikiBricks
installer:

```bash
brew tap omnigent-ai/tap
brew install omnigent-ai/tap/omnigent
omnigent --version

uv tool install https://github.com/philtief/wikibricks/releases/download/v0.22.0/wikibricks-0.22.0-py3-none-any.whl
wikibricks install
```

When Omnigent is present, the installer prepares all of its bundled harnesses:

```bash
omnigent claude
omnigent codex
omnigent debby
omnigent goose
omnigent hermes
omnigent kimi
omnigent kiro
omnigent opencode
omnigent pi
omnigent polly
omnigent qwen
```

Codex and Claude Code use their native user-level MCP commands. Goose, Hermes,
Kimi, Kiro, OpenCode, and Qwen use their standard configuration files. Pi gets
a user extension that forwards the same five tools over MCP. Debby and Polly
reuse Claude's user MCP settings. Small launch wrappers make WikiBricks visible
inside the isolated OpenCode and Hermes sessions created by Omnigent.

The installer validates existing JSON and YAML before writing, changes only
WikiBricks-owned keys, and preserves unrelated MCP servers and Omnigent
settings. Run it again after adding a client. `wikibricks install omnigent`
remains available as a compatibility alias that requires Omnigent.

Set `WIKIBRICKS_DATABASE_PATH` only when you want a non-default database path.
All configured clients use the same path.

### Other MCP clients

Clients outside Omnigent use the same installation. For an MCP client that the
installer does not detect, register `wikibricks-mcp` in its user configuration:

```json
{
  "mcpServers": {
    "wikibricks": {
      "command": "wikibricks-mcp"
    }
  }
}
```

Restart the client after registration. It will share the default database with
every other configured client.

## Memory model

WikiBricks keeps two layers:

1. Raw sessions are immutable evidence. Events are ordered, versioned, and
   tagged with their source session, runner, user, and workspace.
2. Wiki pages are maintained knowledge. Agents update topic, entity,
   comparison, guide, and synthesis pages instead of creating one summary per
   chat.

This follows Andrej Karpathy's
[LLM Wiki pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f):
search the existing wiki, integrate new evidence into the right pages, preserve
links to sources, and keep the result readable as ordinary files. Export with:

```bash
python -m wikibricks.export_karpathy ./wiki
```

The local store uses SQLite WAL for concurrent readers and writers. FTS5
indexes bounded chunks while the original event text remains intact. No
embedding model or vector database is required.

## Tools

The MCP server exposes one fixed contract to Omnigent and direct clients:

- `wiki_search` finds relevant pages and raw session evidence, supports
  optional `project` scoping and `mode="resume"` project briefings, expands
  1-hop graph links when direct matches are sparse, and flags active conflicts
  via `contradicted_by`.
- `wiki_read_full` reads one page (including `outgoing_links`, `incoming_links`,
  and age-aware confidence metadata) or reconstructs one session.
- `wiki_index` lists maintained pages.
- `wiki_write_page` creates or updates a page, with optional `expected_version`
  optimistic locking, `source_paths`, and `harness` metadata.
- `wiki_promote_answer` saves an answer and links it to its source pages.

Tool names and schemas remain backward-compatible and do not change between
harnesses.

## Project handoffs and resume

WikiBricks tracks project identity across workspace roots, Omnigent project
metadata, and explicit project keys while keeping older unscoped workflows
working. Save a guarded checkpoint from one harness and pick up in another
offline:

```bash
wikibricks handoff --project my-project --stdin <<'JSON'
{
  "expected_version": 0,
  "summary": "Finished migration compatibility check.",
  "decisions": ["Keep schema migrations immutable"],
  "open": ["Verify restore runbook"],
  "next_action": "Run backup restore rehearsal in Cursor",
  "harness": "claude-native"
}
JSON

wikibricks resume --project my-project
```

Paste the briefing into any harness, or let its agent read it through
`wiki_search` with `mode="resume"`.

Run `wikibricks doctor` (or `wikibricks doctor --json`) for a read-only offline
health check across the database, migrations, configured clients, capture
state, remote backlog, and optional tools. It exits `0` when the local store is
usable without actionable errors (including warnings for optional tools or
pending review), `1` on actionable errors, and `2` on invalid CLI usage.

### Knowledge graph and confidence (Graphify)

<p align="center">
  <img src="docs/images/map.png" alt="The WikiBricks map: groups of linked topics, with one topic selected and its connections in red" width="100%">
</p>

The picture shows a made-up wiki. Run `wikibricks browse` to see your own.

Knowledge-graph recall, edge confidence tiers, and deterministic topology
analytics follow patterns from
[Graphify](https://github.com/Graphify-Labs/graphify), implemented in the
standard library over SQLite without adding AST or graph dependencies:

- Typed edges carry confidence tiers (`EXTRACTED`, `INFERRED`, `AMBIGUOUS`).
  Repeated writes upgrade edge confidence rather than downgrading it and keep
  secondary origins in `also_seen`.
- `graph_neighbors` traverses up to three hops in either direction and caps
  high-degree hubs so transit nodes do not fan out into the whole wiki.
- `wikibricks curate` computes weighted label-propagation communities, degree
  hubs, Brandes betweenness bridges, and character-shingle near-duplicate
  candidates with numeric/version guards.
- Pages support optional `confidence`, `verified_at`, and `half_life_days`
  metadata; reads compute `effective_confidence` and `stale` dynamically without
  rewriting stored pages.

## Background maintenance

The MCP server starts a local scheduler when a configured harness launches it.
It performs a cheap due-work check every five minutes.
Deterministic local maintenance runs once a day and repairs search metadata,
rebuilds `_meta/index` with graph highlights, computes graph analytics
(communities, hub pages, Brandes betweenness bridges, and shingle-based
near-duplicate candidates), and reports stale, duplicate, or orphan pages. It
does not call a model.

These commands are available for diagnosis and recovery:

```bash
wikibricks doctor
wikibricks check
wikibricks curate
wikibricks backup ~/.wikibricks/backups/wikibricks.db
wikibricks vacuum
```

Incremental capture from local Omnigent SQLite (`capture.local`) or an Omnigent
server (`capture.omnigent_server`) is disabled by default. To opt in, enable
the desired source explicitly in `~/.wikibricks/config.yml` (set `enabled: false`
to disable it again):

```yaml
capture:
  interval_seconds: 300
  local:
    enabled: false
  omnigent_server:
    enabled: true
    server: https://example.cloud.databricks.com/api/2.0/omnigent
    profile: my-profile
    user_id: alex
```

`enabled: true` requires `user_id`. The `omnigent_server` source also requires
`server` and `profile`.

`wikibricks backup` builds SQLite backups in a temporary file first and omits
derived search data. A file ending in `.gz` is gzip-compressed. Restore detects
gzip by magic bytes and repairs search indexes immediately.

Session deletion is archive-gated. A retention run can remove an old session
only after every immutable event version has a committed archive receipt:

```bash
wikibricks curate --prune-archived-sessions-after-days 90
```

## Nightly curation (optional)

Sessions captured under container folders such as `~/code` do not identify their
topic. Before building the backlog, the curator asks the model to route those
sessions to an existing or new page, subject to `curation.generic_workspaces`.
Routing considers the last 7 days; use `--since-days` to reach further back after
backfilling older material, such as a batch of imported meeting notes.

`wikibricks-curator propose` asks one Databricks model for updates to the top
local backlog projects. It writes those proposals as a curation run, applies
low-risk groups with the safe policy, and leaves high-risk or conflicting
groups for review. Run it only when you intend to call the model:

```bash
wikibricks-curator propose \
  --database-path ~/.wikibricks/wikibricks.db \
  --base-url https://YOUR-DATABRICKS-WORKSPACE/serving-endpoints \
  --profile PROFILE
```

Use `--dry-run` to print proposals without writing. Use `--no-apply` to store
every run for inspection. `wiki_index` lists pending runs as
`_meta/curation-review`. Review and apply one group at a time with preview
verification:

```bash
wikibricks sync review RUN_ID GROUP_ID
wikibricks sync review RUN_ID GROUP_ID --action approve --preview-id PREVIEW_ID
wikibricks sync review RUN_ID GROUP_ID --action keep-local --preview-id PREVIEW_ID
wikibricks sync review RUN_ID GROUP_ID --action defer --preview-id PREVIEW_ID
```

### Readable pages

A page opens with a summary of at most 280 characters. A body of 1,000
characters or more starts with `## Key points`: three to seven bullets, one fact
each. `wikibricks curate` lists pages that break this layout as
`undigested_pages`. `wikibricks-curator digest` asks the model for a new summary
and key points for up to `--limit` of them, most recently updated first (default
10). It replaces only the summary and the key-points section, leaves the rest of
the body unchanged, and applies the update with the safe policy:

```bash
wikibricks-curator digest \
  --base-url https://YOUR-DATABRICKS-WORKSPACE/serving-endpoints \
  --profile PROFILE --limit 10
```

A page without a summary gets one. If both model replies are still too long, the
command shortens them itself: the summary to its last full sentence within 280
characters, or to the last whole word, and each key point to 200 characters. A
page is left for the next run only when the model returns no usable reply.

### Suggestions that no longer fit

A page can change before a suggestion from the weekly job reaches it. The local
page then wins. `wikibricks-curator merge` asks the model which facts of those
suggestions are still missing and adds them to the current page as small edits, so
the rest of the text stays exactly as it is:

```bash
wikibricks-curator merge \
  --base-url https://YOUR-DATABRICKS-WORKSPACE/serving-endpoints \
  --profile PROFILE --dry-run
```

`--dry-run` prints the changes without saving them. Low-risk merges apply at once;
the others wait in Review. It looks back `--since-days` (default 7) and handles up
to `--limit` pages (default 25).
`--dry-run` reports the pages without writing. The command exits with an error
only when every page in the run failed.

## Browse the wiki

`wikibricks browse` serves a read-only view of the local store at
`http://127.0.0.1:8765/`:

```bash
wikibricks browse            # --port 9000 to change the port
```

- `/` is a map of everything you know. Linked pages form groups, and the small
  dots around a page are its sessions. Search or click a dot to see its summary,
  its connections and its sessions, then follow them from topic to topic. Zoom in
  for more names. The list of groups holds the same pages as text. Sessions that
  are not filed under a page yet are not drawn, but search finds them.
- `/today` shows where you left off: your last pieces of work with the last thing
  you asked in each, what the wiki learned this week and which pages it linked,
  and busy projects that have gone quiet. `/digest` has the weekly summary.
- `/projects` draws the last 26 weeks of each project as a row of dots. Click a
  dot to read that week. `/project/<key>` holds the handoff, pages, sessions,
  meetings and a copyable resume command of one project.
- `/timeline` is a calendar of dots, one for each day. Click a day to read what
  you did, by project. Repeated runs of a scheduled job take one line.
- `/review` separates ready curation groups from stale or conflicting proposals,
  rendering escaped unified diffs and single-group `wikibricks sync review` CLI
  commands.
- `/health` renders the same read-only offline diagnostic report as
  `wikibricks doctor --json`. With a remote set up, it also lists the job's latest
  runs and links to them in Databricks, and Today shows the latest one.
- Search covers pages and sessions, and shows a page by its summary.
- A page shows its summary, any active contradiction callout, the rendered body,
  a "How did we learn this?" evidence section separating explicit citations from
  inferred associations (and preserving pruned or absent references), links in
  both directions with confidence chips, and version history.
- A session shows its user and assistant messages; tool output opens on request.

The browser opens the database read-only and never writes. It answers requests
only for its own host name. Its scripts, styles and fonts ship with WikiBricks,
so the pages work offline. Only the status of the remote job needs a connection.
It loads after the page, and the page says so when Databricks does not answer.

## Optional Lakebase curation

Local memory does not need Lakebase. Configure it only when you want a remote
archive and a weekly cleanup pass. Vectors are disposable remote indexes. They
are never copied to SQLite or required by an agent harness.

You need a Databricks workspace and a CLI login (`databricks auth login
--profile PROFILE`). Install WikiBricks with the Lakebase extra, then run one
command:

```bash
uv tool install --force "wikibricks[lakebase] @ https://github.com/philtief/wikibricks/releases/download/v0.22.0/wikibricks-0.22.0-py3-none-any.whl"
wikibricks setup lakebase --profile PROFILE
```

It checks that the model endpoints answer, creates the Lakebase project and
database if they are missing, creates the weekly job under your own user, writes
the connection, the workspace address and the job ID to
`~/.wikibricks/config.yml`, and runs the first sync. The project uses 0.5 to 2 compute units and suspends after five idle minutes. You can
run the command again: it updates what is there, including the job after an
upgrade. `wikibricks setup lakebase --help` lists the names you can change.

To see how the job is doing, run `wikibricks browse` and open Health. It shows the
schedule, the last five runs with their result and duration, and a link to the
job. This asks the Databricks Jobs API with your CLI login and does not connect to
the database, so it never wakes a suspended project. If you set up the job before
0.21, WikiBricks finds it by name. Run the setup again to save its ID.

`wikibricks doctor` works offline. It shows when the job last finished a batch and
how many messages it had not read at the last sync, and warns when the job is
overdue.

The local scheduler pushes immutable versions to Lakebase and pulls published
curation manifests. The Databricks job reads the archive and writes data-only
patches. It never connects to the laptop. Each run reads the new messages and
changed pages in batches of one model call each, and skips tool output.

When [Lakebase Search](https://docs.databricks.com/aws/en/oltp/projects/lakebase-search)
is enabled for the project, the weekly job performs these bounded steps:

1. Project page text and user or assistant session events into remote search
   documents. Tool output stays in the archive but is not embedded.
2. Generate 1,024-dimensional embeddings with the configured Databricks model
   endpoint. The default is `databricks-gte-large-en`.
3. Store and index those vectors with
   [`lakebase_vector`](https://docs.databricks.com/aws/en/oltp/projects/lakebase-vector),
   and index exact terms with
   [`lakebase_text`](https://docs.databricks.com/aws/en/oltp/projects/lakebase-text).
4. Combine vector and BM25 page ranks with Reciprocal Rank Fusion. The curator
   reads the candidate pages and decides whether to update text, add a typed
   link, merge a duplicate, or make no change.

`lakebase_vector` stores vectors and supplies the `lakebase_ann` index. The
embedding model endpoint generates the vectors. Repeated text reuses its remote
embedding by content hash.

Lakebase Search is a beta feature and must be enabled in the Lakebase project
settings. Enabling it restarts project compute and cannot be reversed. The
setup does not enable it. Without both search extensions, the job uses the
existing bounded curator and publishes the same guarded manifests. If an
enabled embedding or search call fails, the job records no processed watermark
and retries the evidence on its next run.

A patch updates a local page only when the page still has the content the patch was
written for. If the page changed locally, the local version wins and WikiBricks
records `keep_local`. Pull and apply are idempotent, and each patch group is
transactional. Remote errors never block local capture, recall, or writes.

To develop the job itself, use the bundle, which deploys it paused:

```bash
databricks bundle validate --strict -t staging --profile PROFILE
databricks bundle deploy -t staging --profile PROFILE
```

The embedding endpoint is called only for new content, within the policy limits in
`src/wikibricks_remote/resources/remote-policy.yml`.

The full protocol is in [`docs/curation-sync.md`](docs/curation-sync.md).

## Import and migration

Use JSONL when another system can export the versioned session contract:

```bash
wikibricks import jsonl examples/session-v1.jsonl
```

Meeting notes and transcripts are files in a drop folder. One file becomes one
session, so a note is evidence the curator can route to a topic page like any
other session:

```bash
wikibricks import notes ~/.wikibricks/inbox/meetings --user-id "$USER"
```

`.md` and `.txt` files are stored as one event. `.vtt` transcripts are stored as
one event per cue, with the speaker, start and end kept in event metadata. A
`YYYY-MM-DD` filename prefix sets the meeting date. An optional sidecar named
after the note (`2026-10-19--acme-pricing.json`) carries the rest:

```json
{
  "title": "Acme pricing follow-up",
  "platform": "gmeet",
  "started_at": "2026-10-19T15:00:00+00:00",
  "attendees": ["alex@example.com"],
  "source_uri": "https://meet.google.com/abc-defg-hij",
  "external_id": "gmeet-abc-defg-hij"
}
```

A markdown note can carry the same fields as YAML frontmatter instead, which is
how notes written in Obsidian arrive. The frontmatter is kept out of the body and
a `.json` sidecar wins if both exist. `examples/meeting-note.md` is a template:

```markdown
---
title: Acme pricing follow-up
platform: teams
started_at: 2026-10-21T15:00:00+00:00
attendees: [alex@example.com, first.last@customer.example]
---

## Decisions
```

Open the drop folder itself as an Obsidian vault and notes land where the
importer reads them. Files under dot folders are ignored, so Obsidian's own
`.obsidian` config and the `.trash` copies of notes you delete stay out.

Re-importing an unchanged note is a no-op. Set `external_id` when the platform
has a stable id, otherwise the path inside the drop folder is the identity and
renaming a note creates a second session.

Fetching notes from a meeting platform is a separate, opt-in step that only
writes files into the drop folder, so a fetcher can never break ingestion.
`scripts/notes/meet_drive_fetch.py` exports recent Google Meet "Notes by Gemini"
and transcript documents from Drive, plus transcripts shared as Word files, which
is how a Teams transcript usually reaches Drive. It uses the credentials `gcloud`
already holds (the Drive read-only scope is required):

```bash
python3 scripts/notes/meet_drive_fetch.py --dry-run
python3 scripts/notes/meet_drive_fetch.py --days 14
```

Microsoft Teams transcripts are only reachable through Graph for meetings hosted
in a tenant that has consented to `OnlineMeetingTranscript.Read.All`. For a
meeting hosted by someone else, write the minutes yourself.
`scripts/notes/note_from_calendar.py` takes the typing out of that: it reads the
event from Google Calendar, writes the note with title, time, attendees and
platform already in the frontmatter, and opens it so only the substance is left
to dictate or type.

```bash
wikibricks-note            # the meeting that just ended
wikibricks-note --list     # pick a different one
```

Running it again on the same meeting reopens that note instead of overwriting
it.

The Omnigent database importer is an optional, read-only recovery command. The
native integration does not poll `~/.omnigent/chat.db` during normal work.

```bash
wikibricks import omnigent --user-id "$USER"
```

For Omnigent 0.15 server sessions, use the explicit server importer. It uses
the Databricks profile only to obtain a bearer token and does not change the
server.

```bash
wikibricks import omnigent-server \
  --server https://omnigent.example \
  --profile workspace \
  --user-id "$USER"
```

Existing PostgreSQL installations can move to SQLite once:

```bash
wikibricks migrate-postgres \
  --source-url postgresql:///wikibricks \
  ~/.wikibricks/wikibricks.db
```

The local store is always SQLite. PostgreSQL is used only for the optional
Lakebase archive, and `database.url` is no longer accepted.

## Develop

```bash
git clone https://github.com/philtief/wikibricks.git
cd wikibricks
uv sync --extra dev
uv run ruff check src tests
uv run pytest -q
UV_OFFLINE=1 uv run pytest -q
uv build
```

The overnight-dev pre-commit hook runs Ruff and the full suite. Contributor
rules are in [`AGENTS.md`](AGENTS.md) and
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## License

Apache 2.0. See [`LICENSE`](LICENSE).
