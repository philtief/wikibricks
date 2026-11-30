"""Databricks serverless wheel entry point for weekly remote maintenance."""

from __future__ import annotations

import argparse
import json
import re
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from psycopg.conninfo import make_conninfo

from wikibricks.postgres_store import PostgresStore
from wikibricks_remote.maintenance import run_maintenance
from wikibricks_remote.resources import RemotePolicy, load_policy
from wikibricks_remote.search import CandidateSelection, LakebaseHybridSearch

_OPEN_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*")
_CLOSE_FENCE = re.compile(r"\s*```$")
_PROPOSALS_PREFIX = re.compile(r'^\s*\{\s*"proposals"\s*:\s*\[')
_DEFAULT_TOKEN_TTL_SECONDS = 1800.0


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = _OPEN_FENCE.sub("", stripped, count=1)
        stripped = _CLOSE_FENCE.sub("", stripped, count=1)
    return stripped.strip()


def _salvage_proposals(text: str) -> dict[str, Any] | None:
    match = _PROPOSALS_PREFIX.match(text)
    if match is None:
        return None
    decoder = json.JSONDecoder()
    salvaged: list[dict[str, Any]] = []
    idx = match.end()
    length = len(text)
    while idx < length:
        while idx < length and text[idx] in " \t\r\n":
            idx += 1
        if idx >= length or text[idx] == "]":
            break
        try:
            item, end = decoder.raw_decode(text, idx)
        except ValueError:
            break
        if not isinstance(item, dict):
            return None
        salvaged.append(item)
        idx = end
        while idx < length and text[idx] in " \t\r\n":
            idx += 1
        if idx < length and text[idx] == ",":
            idx += 1
        else:
            break
    return {"proposals": salvaged} if salvaged else None


def _database_url(workspace: Any, args: argparse.Namespace) -> str:
    endpoint_name = (
        f"projects/{args.project}/branches/{args.branch}/endpoints/{args.endpoint}"
    )
    endpoint = workspace.postgres.get_endpoint(endpoint_name)
    credential = workspace.postgres.generate_database_credential(endpoint_name)
    user = workspace.current_user.me().user_name
    return make_conninfo(
        host=endpoint.status.hosts.host,
        port=5432,
        dbname=args.database,
        user=user,
        password=credential.token,
        sslmode="require",
    )


def _open_store(
    workspace: Any,
    args: argparse.Namespace,
    *,
    ttl_seconds: float = _DEFAULT_TOKEN_TTL_SECONDS,
) -> Any:
    issued_at = time.monotonic()
    store = PostgresStore(_database_url(workspace, args))
    original_connection = getattr(store, "connection", None)
    if callable(original_connection):
        @contextmanager
        def refreshing_connection():
            nonlocal issued_at
            if time.monotonic() - issued_at >= ttl_seconds:
                store.database_url = _database_url(workspace, args)
                issued_at = time.monotonic()
            with original_connection() as conn:
                yield conn

        store.connection = refreshing_connection
    return store


def _json_content(response: Any) -> dict[str, Any]:
    if not response.choices or not response.choices[0].message:
        raise RuntimeError("curation model returned no message")
    content = response.choices[0].message.content
    if isinstance(content, list):
        # Reasoning models return content blocks; the answer is in the text blocks.
        content = "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") in {"text", "output_text"}
        )
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("curation model returned empty content")
    text = _strip_fence(content)
    try:
        value, _ = json.JSONDecoder().raw_decode(text)
    except ValueError as exc:
        salvaged = _salvage_proposals(text)
        if salvaged is not None:
            return salvaged
        finish = getattr(response.choices[0], "finish_reason", None)
        raise RuntimeError(
            f"curation model output is not valid JSON ({exc}); "
            f"{len(text)} characters, finish_reason={finish}"
        ) from exc
    if not isinstance(value, dict):
        raise RuntimeError("curation model output must be a JSON object")
    return value


def _proposer(workspace: Any, endpoint: str, policy: RemotePolicy):
    def propose(
        system_prompt: str,
        request: dict[str, Any],
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        from databricks.sdk.service.serving import ChatMessage, ChatMessageRole

        response = workspace.serving_endpoints.query(
            name=endpoint,
            messages=[
                ChatMessage(
                    role=ChatMessageRole.SYSTEM,
                    content=(
                        f"{system_prompt}\n\nReturn JSON matching this schema:\n"
                        f"{json.dumps(schema, separators=(',', ':'))}"
                    ),
                ),
                ChatMessage(
                    role=ChatMessageRole.USER,
                    content=json.dumps(request, ensure_ascii=False),
                ),
            ],
            temperature=policy.temperature,
            max_tokens=policy.max_output_tokens,
        )
        return _json_content(response)

    return propose


def _embedder(workspace: Any, endpoint: str):
    def embed(texts: list[str]) -> list[list[float]]:
        response = workspace.serving_endpoints.query(
            name=endpoint,
            input=texts,
        )
        data = response.data
        if data is None:
            raise RuntimeError("embedding model returned no data")
        ordered = sorted(data, key=lambda item: item.index)
        return [list(item.embedding) for item in ordered]

    return embed


def _candidate_provider(search: LakebaseHybridSearch, embedder, policy: RemotePolicy):
    def provide(replica_id, watermark, evidence) -> CandidateSelection:
        if not search.available():
            return CandidateSelection("unavailable", (), (), 0, 0, 0)
        projected = search.project(
            replica_id,
            watermark,
            evidence,
            max_pages=policy.max_index_pages,
        )
        embedded = search.embed_missing(
            embedder,
            maximum=policy.max_embedding_documents,
            batch_size=policy.embedding_batch_size,
        )
        selection = search.candidates(
            replica_id,
            watermark,
            evidence,
            maximum_queries=policy.max_query_documents,
            pages_per_query=policy.pages_per_query,
        )
        return replace(
            selection,
            projected_documents=projected,
            embedded_documents=embedded,
        )

    return provide


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wikibricks-remote-maintenance")
    parser.add_argument("--project", required=True)
    parser.add_argument("--branch", default="production")
    parser.add_argument("--endpoint", default="primary")
    parser.add_argument("--database", default="wikibricks")
    parser.add_argument("--model-endpoint", required=True)
    parser.add_argument(
        "--embedding-endpoint",
        default="databricks-gte-large-en",
    )
    parser.add_argument("--policy")
    return parser


def main(argv: list[str] | None = None) -> int:
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.config import Config

    args = build_parser().parse_args(argv)
    policy = load_policy(args.policy)
    workspace = WorkspaceClient(config=Config(http_timeout_seconds=policy.model_timeout_seconds))
    store = _open_store(workspace, args)
    search = LakebaseHybridSearch(
        store,
        embedding_model=args.embedding_endpoint,
        embedding_dimension=policy.embedding_dimension,
        max_chunk_chars=policy.max_search_chunk_chars,
    )
    result = run_maintenance(
        store,
        policy=policy,
        proposer=_proposer(workspace, args.model_endpoint, policy),
        candidate_provider=_candidate_provider(
            search,
            _embedder(workspace, args.embedding_endpoint),
            policy,
        ),
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
