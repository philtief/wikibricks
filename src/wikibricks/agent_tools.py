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

        Returns:
            ``{"path": <path>, "status": "ok"}``.
        """
        content = {"summary": summary, "body": body}
        client.write_page(
            path, title, content,
            page_type=page_type,
            created_by=created_by,
            tags=tags or [],
        )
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
