# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

The person whose agents WikiBricks records: a technical professional who works with several coding agents across many customers and projects. They open the browser to find out what they already know about a topic, where it came up, and what it is connected to. They explore their own sessions and knowledge; presenting the wiki to other people is a secondary use.

## Product Purpose

WikiBricks keeps one local memory for every agent harness. It stores each session as evidence, curates pages from those sessions, and links pages that belong together. The browser succeeds when its reader gets from a half-remembered topic to the pages, sessions, and neighbouring topics behind it in a few clicks.

## Positioning

Every page traces back to the agent sessions it came from, across Claude Code, Codex, Cursor, and other harnesses, in one file on the reader's own machine.

## Operating Context

- `wikibricks browse` serves the pages on 127.0.0.1 from a local SQLite file, on a laptop, alongside editors and agent terminals.
- Agents write and curate pages. The reader reviews medium and high risk changes from the terminal, never in the browser.
- A mature store holds hundreds of pages, thousands of sessions, and hundreds of links. A new store holds none.

## Capabilities and Constraints

- The browser is read-only: it never writes to the store.
- The map of all topics and sessions, with search on top, is the first screen (confirmed 2026-12-28).
- It loads nothing from the internet. Scripts, if any, ship inside the package.
- Every page and search result must stay readable without the map: the map adds a way in and does not replace the text.
- Terms: page, topic, project, guide, synthesis, session, link, review.
- Link types: related, extends, contradicts, supersedes, cites, and mentions.

## Brand Commitments

The name is WikiBricks. Wording is plain, precise, and short.

## Evidence on Hand

The reader's own store is the content. Demonstrations and screenshots in the public repository use synthetic data only; `scripts/` and `tests/` contain it.

## Product Principles

1. Show connections first, then text, then evidence.
2. Every claim leads back to a session.
3. A large store stays legible: show less with readable names before showing everything.
4. Local and read-only by default.

## Accessibility & Inclusion

Everything the map offers is reachable by keyboard and as text. Reduced motion is honoured.
