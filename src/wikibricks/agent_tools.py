"""Harness-neutral write tools backed by local SQLite.

Register the returned Python callables with Codex, Claude Code, LangChain,
LlamaIndex, or any MCP implementation that supports Python tools.

Usage::

    from wikibricks import make_agent_tools

    tools = make_agent_tools()
    tools["wiki_promote_answer"](
        question="How does local curation stay safe?",
        answer="It checks immutable base versions before applying a patch.",
        source_paths=["topics/local-curation", "topics/version-history"],
    )
"""

from pathlib import Path

from wikibricks.client import WikiClient


def make_agent_tools(
    database_path: str | Path | None = None,
    *,
    database_url: str | None = None,
    client: WikiClient | None = None,
) -> dict:
    """Return a dict of write-capable agent tools bound to a WikiClient.

    Each value is a plain Python callable whose docstring describes the
    tool contract. Agent frameworks can wrap these into their native tool specs.

    Returns:
        ``{"wiki_write_page": callable, "wiki_promote_answer": callable}``.
    """
    if client is None:
        client = WikiClient(database_path, database_url=database_url)

    def wiki_write_page(
        path: str,
        title: str,
        summary: str,
        body: str,
        page_type: str = "concept",
        tags: list[str] | None = None,
        created_by: str = "agent",
        expected_version: int | None = None,
        source_paths: list[str] | None = None,
        harness: str | None = None,
    ) -> dict:
        """Create or update a wiki page (archives previous version to history).

        Args:
            path: Wiki page path. Must contain a slash, e.g. ``topics/my-topic``.
            title: Human-readable title.
            summary: At most 280 characters: what the page covers and its state.
            body: Full page body (markdown). From 1,000 characters, open with
                ``## Key points``: three to seven one-fact bullets.
            page_type: One of ``entity``, ``concept``, ``synthesis``, ``comparison``.
            tags: Optional list of tag strings.
            created_by: Attribution recorded on the page.
            expected_version: Optional optimistic concurrency version guard
                (required for ``projects/<key>/handoff`` checkpoints; 0 for new).
            source_paths: Optional list of up to 5 referenced memory paths.
            harness: Optional runtime attribution recorded on checkpoints.

        Returns:
            ``{"path": <path>, "status": "ok"}`` for ordinary writes, or a
            guarded write acknowledgment for checkpoints and versioned writes.
        """
        from wikibricks.continuity import SYNC_NOTICE, is_checkpoint_path, write_checkpoint_page

        if is_checkpoint_path(path):
            return write_checkpoint_page(
                client,
                path=path,
                title=title,
                summary=summary,
                body=body,
                page_type=page_type,
                tags=tags,
                created_by=created_by,
                expected_version=expected_version,
                source_paths=source_paths,
                harness=harness,
            )

        content: dict = {"summary": summary, "body": body}
        if harness is not None:
            content["harness"] = harness
        validated_sources: list[str] = []
        curated_pages: list[dict] = []
        if source_paths is not None:
            from wikibricks.continuity import _validate_source_paths

            validated_sources, curated_pages, _sessions = _validate_source_paths(
                client.store, source_paths
            )
            if validated_sources:
                content["source_paths"] = validated_sources

        message = client.write_page(
            path,
            title,
            content,
            page_type=page_type,
            created_by=created_by,
            tags=tags or [],
            source_ids=validated_sources or None,
            expected_version=expected_version,
        )
        if curated_pages:
            state = client.store.current_page_state(path)
            if state:
                client.commit_edges(
                    [
                        {
                            "source_page_id": state["page_id"],
                            "target_page_id": target["page_id"],
                            "link_type": "cites",
                            "origin": "manual",
                        }
                        for target in curated_pages
                        if target["page_id"] != state["page_id"]
                    ]
                )
        if expected_version is not None:
            state = client.store.current_page_state(path)
            return {
                "path": path,
                "status": "unchanged" if message.startswith("Wiki page unchanged:") else "ok",
                "version": int(state["version"]) if state else 1,
                "sync_note": SYNC_NOTICE,
            }
        return {"path": path, "status": "ok"}

    def wiki_promote_answer(
        question: str,
        answer: str,
        source_paths: list[str] | None = None,
        created_by: str = "agent",
    ) -> dict:
        """Promote a chat answer to a canonical synthesis page with ``cites`` edges.

        Resolves each ``source_paths`` entry to a page id and links the new
        synthesis page back to it.

        Args:
            question: The user question.
            answer: The synthesized answer.
            source_paths: Wiki page paths the answer cites. Unknown paths are
                silently skipped.
            created_by: Attribution recorded on the promoted page.

        Returns:
            ``{"path": <promoted_path>, "cited": <n>}``.
        """
        source_pages = []
        session_sources = []
        for p in source_paths or []:
            page = client.read_page(p)
            if not page:
                continue
            if page.get("page_type") == "session":
                session_sources.append(page["path"])
            elif page.get("page_id") and page.get("page_type") != "archive":
                source_pages.append(page)
        body = answer
        if session_sources:
            sources_md = "\n".join(f"- `{source_path}`" for source_path in session_sources)
            body = f"{answer.rstrip()}\n\n## Sources\n\n{sources_md}"
        path = client.promote_answer(
            question, body, source_pages, created_by=created_by,
        )
        return {"path": path, "cited": len(source_pages)}

    return {
        "wiki_write_page": wiki_write_page,
        "wiki_promote_answer": wiki_promote_answer,
    }
