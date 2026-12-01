from __future__ import annotations

import json
import socket
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from discover import cli
from discover.challenge import create_challenge_app
from discover.errors import ArdHttpError
from discover.hf_search import (
    SpaceListPage,
    SpaceSearchResult,
    parse_next_cursor_from_link_header,
)
from discover.hf_spaces import (
    AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE,
    AGENT_SKILLS_MD_MEDIA_TYPE,
    MCP_SERVER_MEDIA_TYPE,
    SpaceResultKind,
)
from discover.list_agents import (
    list_hf_agents,
    parse_list_filter,
    parse_order_by,
)
from discover.models import CatalogEntry, SearchResult
from discover.navigation import navigate
from discover.paging import (
    MAX_SEARCH_DEPTH,
    SearchResultCache,
    decode_search_page_token,
    encode_search_page_token,
    search_query_fingerprint,
    slice_search_page,
    sort_search_results,
)
from discover.server import create_app

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

TEST_SECRET = b"unit-test-page-token-secret"
runner = CliRunner()


def _make_search_result(idx: int, *, score: int, kind: str = "skill") -> SearchResult:
    media_type = MCP_SERVER_MEDIA_TYPE if kind == "mcp" else AGENT_SKILLS_MD_MEDIA_TYPE
    return SearchResult(
        identifier=f"urn:air:huggingface.co:spaces/org/item-{idx:03d}:{kind}",
        displayName=f"Item {idx:03d}",
        type=media_type,
        url=f"https://example.org/items/{idx:03d}",
        description=f"Test item {idx:03d}",
        tags=["huggingface", kind],
        score=score,
        source="https://testserver/search",
    )


def _make_space_data(
    idx: int,
    *,
    stage: str = "RUNNING",
    mcp: bool = False,
    author: str = "alice",
    created_at: str = "2026-02-01T00:00:00Z",
    updated_at: str = "2026-03-01T12:00:00Z",
) -> SpaceSearchResult:
    tags = ["gradio", "mcp-server"] if mcp else ["gradio"]
    return SpaceSearchResult(
        {
            "id": f"{author}/space-{idx:03d}",
            "author": author,
            "title": f"Space {idx:03d}",
            "sdk": "gradio",
            "likes": 100 - idx,
            "private": False,
            "tags": tags,
            "runtime": {"stage": stage},
            "ai_short_description": f"Description for space {idx:03d}",
            "createdAt": created_at,
            "lastModified": updated_at,
        }
    )


class _StubSpaceLister:
    def __init__(self, pages: dict[str | None, SpaceListPage]) -> None:
        self._pages = pages
        self.calls: list[dict[str, Any]] = []

    def list_spaces(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
        search: str | None = None,
        author: str | None = None,
        filter: str | Iterable[str] | None = None,
        sort: str | None = None,
        direction: int | None = None,
        token: bool | str | None = None,
    ) -> SpaceListPage:
        self.calls.append(
            {
                "limit": limit,
                "cursor": cursor,
                "search": search,
                "author": author,
                "filter": filter,
                "sort": sort,
                "direction": direction,
                "token": token,
            }
        )
        return self._pages.get(cursor, SpaceListPage(spaces=[], next_cursor=None))


@pytest.fixture(scope="module")
def challenge_server_url() -> Iterator[str]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(
        create_challenge_app(),
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 1. Token round-trip, tamper/mismatch rejection, slicing, cap, deterministic ordering
# ---------------------------------------------------------------------------


def test_page_token_round_trip_and_rejection_cases() -> None:
    fp = search_query_fingerprint(
        endpoint="/search",
        text="image tools",
        query_filter={"type": [AGENT_SKILLS_MD_MEDIA_TYPE]},
        query_context=None,
        federation="auto",
        include_non_running=False,
    )
    token = encode_search_page_token(offset=20, fingerprint=fp, secret=TEST_SECRET)
    assert decode_search_page_token(token, expected_fingerprint=fp, secret=TEST_SECRET) == 20

    # Tampered signature
    body_part, sig_part = token.split(".")
    flipped = ("A" if sig_part[0] != "A" else "B") + sig_part[1:]
    with pytest.raises(ArdHttpError) as exc_tamper:
        decode_search_page_token(
            f"{body_part}.{flipped}", expected_fingerprint=fp, secret=TEST_SECRET
        )
    assert exc_tamper.value.status_code == 400
    assert exc_tamper.value.error_code == "INVALID_ARGUMENT"

    # Malformed token
    with pytest.raises(ArdHttpError) as exc_bad:
        decode_search_page_token("not-a-valid-token", expected_fingerprint=fp, secret=TEST_SECRET)
    assert exc_bad.value.status_code == 400

    # Mismatched query fingerprint
    other_fp = search_query_fingerprint(
        endpoint="/search",
        text="different query",
        query_filter={},
        query_context=None,
        federation="auto",
        include_non_running=False,
    )
    with pytest.raises(ArdHttpError) as exc_mismatch:
        decode_search_page_token(token, expected_fingerprint=other_fp, secret=TEST_SECRET)
    assert exc_mismatch.value.status_code == 400
    assert "does not match" in exc_mismatch.value.message

    # Over-cap offset
    over_cap = encode_search_page_token(offset=MAX_SEARCH_DEPTH, fingerprint=fp, secret=TEST_SECRET)
    with pytest.raises(ArdHttpError) as exc_cap:
        decode_search_page_token(over_cap, expected_fingerprint=fp, secret=TEST_SECRET)
    assert exc_cap.value.status_code == 400


def test_deterministic_sort_and_slice_cap() -> None:
    # Tied scores must sort by identifier ascending
    items = [
        _make_search_result(3, score=80),
        _make_search_result(1, score=80),
        _make_search_result(2, score=95),
    ]
    ranked = sort_search_results(items)
    assert [r.identifier for r in ranked] == [
        "urn:air:huggingface.co:spaces/org/item-002:skill",
        "urn:air:huggingface.co:spaces/org/item-001:skill",
        "urn:air:huggingface.co:spaces/org/item-003:skill",
    ]

    # Cap enforced: 12 items with max_depth=10 produces no token after offset 5, page_size 5
    many = [_make_search_result(i, score=90 - i) for i in range(12)]
    fp = "fp-cap"
    page1, tok1 = slice_search_page(
        many, offset=0, page_size=5, fingerprint=fp, max_depth=10, secret=TEST_SECRET
    )
    assert len(page1) == 5
    assert tok1 is not None
    page2, tok2 = slice_search_page(
        many, offset=5, page_size=5, fingerprint=fp, max_depth=10, secret=TEST_SECRET
    )
    assert len(page2) == 5
    assert tok2 is None


# ---------------------------------------------------------------------------
# 2. Search paging E2E (full page-through, no duplicates/gaps, cache, referrals)
# ---------------------------------------------------------------------------


def test_http_search_pages_through_full_merged_set_without_duplicates_or_gaps() -> None:
    skill_items = [_make_search_result(i, score=90 - i, kind="skill") for i in range(1, 16)]
    space_items = [_make_search_result(i, score=95 - i, kind="mcp") for i in range(1, 13)]
    calls = {"skills": 0, "spaces": 0}

    def stub_skills(query: str, *, limit: int = 10) -> list[SearchResult]:
        _ = query
        calls["skills"] += 1
        return skill_items[:limit]

    def stub_spaces(
        query: str,
        *,
        limit: int = 10,
        include_non_running: bool = False,
        token: bool | str | None = None,
        kind: SpaceResultKind = "skill",
        base_url: str = "",
    ) -> list[SearchResult]:
        _ = query, include_non_running, token, kind, base_url
        calls["spaces"] += 1
        return space_items[:limit]

    client = TestClient(
        create_app(
            search_skills=stub_skills,
            search_spaces=stub_spaces,
            search_cache=SearchResultCache(ttl_seconds=60.0),
        )
    )

    collected_ids: list[str] = []
    token: str | None = None
    for page_num in range(1, 10):
        body: dict[str, Any] = {
            "query": {"text": "test"},
            "federation": "referrals",
            "pageSize": 7,
            **({"pageToken": token} if token is not None else {}),
        }
        resp = client.post("/search", json=body)
        assert resp.status_code == 200
        payload = resp.json()
        assert (
            (len(payload.get("referrals", [])) == 1)
            if page_num == 1
            else ("referrals" not in payload)
        )
        collected_ids.extend(item["identifier"] for item in payload["results"])
        raw_token = payload.get("pageToken")
        assert raw_token is None or isinstance(raw_token, str)
        token = raw_token
        if token is None:
            break

    expected_total = len(skill_items) + len(space_items)
    assert len(collected_ids) == expected_total
    assert len(set(collected_ids)) == expected_total
    # Subsequent pages were served from the in-process TTL cache
    assert calls["skills"] == 1
    assert calls["spaces"] == 1

    # Authenticated request bypasses the shared cache
    auth_resp = client.post(
        "/search",
        json={"query": {"text": "test"}, "federation": "referrals", "pageSize": 7},
        headers={"Authorization": "Bearer hf_ephemeral_test_token"},
    )
    assert auth_resp.status_code == 200
    assert calls["spaces"] == 2

    # Token from /search is rejected on nested /registries/huggingface/spaces/search
    p1 = client.post("/search", json={"query": {"text": "test"}, "pageSize": 5}).json()
    cross_resp = client.post(
        "/registries/huggingface/spaces/search",
        json={"query": {"text": "test"}, "pageSize": 5, "pageToken": p1["pageToken"]},
    )
    assert cross_resp.status_code == 400
    assert cross_resp.json()["errorCode"] == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# 3. Appendix A filter parsing & orderBy
# ---------------------------------------------------------------------------


def test_appendix_a_filter_and_order_by_parsing() -> None:
    parsed = parse_list_filter(
        f"type = '{MCP_SERVER_MEDIA_TYPE}, {AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE}' "
        "AND publisherId = 'alice,bob' "
        "AND displayName = 'image' "
        "AND createdAfter > '2026-01-01' "
        "AND updatedAfter >= '2026-02-01T00:00:00Z'"
    )
    assert parsed.display_name_terms == ("image",)
    assert parsed.type_groups == ((MCP_SERVER_MEDIA_TYPE, AGENT_SKILLS_MD_MEDIA_TYPE),)
    assert parsed.publisher_groups == (("alice", "bob"),)
    assert len(parsed.created_after) == 1
    assert len(parsed.updated_after) == 1

    # Invalid filter cases -> 400 INVALID_ARGUMENT
    for bad in [
        "unknownField = 'x'",
        "displayName > 'abc'",
        "type = 'unterminated",
        "type = 'application/mcp-server-card+json' AND",
        "createdAfter > 'not-a-date'",
        "type != 'application/mcp-server-card+json'",
        "displayName",
    ]:
        with pytest.raises(ArdHttpError) as exc:
            parse_list_filter(bad)
        assert exc.value.status_code == 400
        assert exc.value.error_code == "INVALID_ARGUMENT"

    # Valid and invalid orderBy
    order_asc = parse_order_by("displayName")
    assert order_asc is not None
    assert order_asc.direction == "ASC"
    order_desc = parse_order_by("updatedAt DESC")
    assert order_desc is not None
    assert order_desc.field == "updatedAt"
    assert order_desc.direction == "DESC"

    for bad_order in ["unknownField", "displayName SIDEWAYS", "a b c"]:
        with pytest.raises(ArdHttpError) as exc:
            parse_order_by(bad_order)
        assert exc.value.status_code == 400


def test_parse_next_cursor_from_link_header() -> None:
    header = (
        '<https://huggingface.co/api/spaces?limit=20&cursor=abc123%3D%3D>; rel="next", '
        '<https://huggingface.co/api/spaces?limit=20>; rel="prev"'
    )
    assert parse_next_cursor_from_link_header(header) == "abc123=="
    assert parse_next_cursor_from_link_header(None) is None
    assert (
        parse_next_cursor_from_link_header('<https://huggingface.co/api/spaces>; rel="prev"')
        is None
    )


# ---------------------------------------------------------------------------
# 4. GET /agents List paging via stub Hub lister (Link cursors, running-only, MCP 2x)
# ---------------------------------------------------------------------------


def test_get_agents_cursor_paging_running_filter_and_no_raw_urls() -> None:
    page1 = SpaceListPage(
        spaces=[
            _make_space_data(
                1, stage="RUNNING", mcp=True, author="alice"
            ),  # yields skill + mcp (2)
            _make_space_data(
                2, stage="SLEEPING", mcp=False, author="alice"
            ),  # skipped (not running)
            _make_space_data(3, stage="RUNNING", mcp=False, author="bob"),  # yields skill (1)
        ],
        next_cursor="hub-cursor-page-2",
    )
    page2 = SpaceListPage(
        spaces=[
            _make_space_data(4, stage="RUNNING", mcp=False, author="carol"),
        ],
        next_cursor=None,
    )
    lister = _StubSpaceLister({None: page1, "hub-cursor-page-2": page2})
    client = TestClient(create_app(space_lister=lister))

    # Page through with pageSize=2 (total 4 entries across 2 upstream pages)
    all_ids: list[str] = []
    tokens: list[str] = []
    next_token: str | None = None
    while True:
        params: dict[str, Any] = {"pageSize": 2}
        if next_token is not None:
            params["pageToken"] = next_token
        resp = client.get("/agents", params=params)
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) <= 2
        all_ids.extend(item["identifier"] for item in body["items"])
        raw_token = body.get("pageToken")
        assert raw_token is None or isinstance(raw_token, str)
        next_token = raw_token
        if next_token is None:
            break
        # Must never expose raw upstream URLs in pageToken
        assert "huggingface.co" not in next_token
        tokens.append(next_token)

    assert all_ids == [
        "urn:air:huggingface.co:spaces/alice/space-001:skill",
        "urn:air:huggingface.co:spaces/alice/space-001:mcp",
        "urn:air:huggingface.co:spaces/bob/space-003:skill",
        "urn:air:huggingface.co:spaces/carol/space-004:skill",
    ]
    assert len(tokens) == 1

    # Tampered token on GET /agents -> 400 INVALID_ARGUMENT
    bad_resp = client.get("/agents", params={"pageToken": "tampered.token"})
    assert bad_resp.status_code == 400
    assert bad_resp.json()["errorCode"] == "INVALID_ARGUMENT"

    # Nested Spaces registry GET /registries/huggingface/spaces/agents works identically
    nested_resp = client.get(
        "/registries/huggingface/spaces/agents",
        params={"filter": f"type = '{MCP_SERVER_MEDIA_TYPE}'", "pageSize": 10},
    )
    assert nested_resp.status_code == 200
    assert [i["identifier"] for i in nested_resp.json()["items"]] == [
        "urn:air:huggingface.co:spaces/alice/space-001:mcp"
    ]


def test_get_agents_hub_spaces_order_by_validation_and_forwarding() -> None:
    page = SpaceListPage(
        spaces=[_make_space_data(1, stage="RUNNING", author="alice")],
        next_cursor=None,
    )
    lister = _StubSpaceLister({None: page})
    client = TestClient(create_app(space_lister=lister))

    # Supported global Hub sorts are forwarded accurately
    ok_updated = client.get("/agents", params={"orderBy": "updatedAt ASC"})
    assert ok_updated.status_code == 200
    assert lister.calls[-1]["sort"] == "lastModified"
    assert lister.calls[-1]["direction"] == 1

    ok_created = client.get("/agents", params={"orderBy": "createdAt DESC"})
    assert ok_created.status_code == 200
    assert lister.calls[-1]["sort"] == "createdAt"
    assert lister.calls[-1]["direction"] == -1

    # Non-globally-sortable fields are rejected with 400 naming supported fields
    for unsupported in ("displayName", "displayName DESC", "identifier"):
        resp = client.get("/agents", params={"orderBy": unsupported})
        assert resp.status_code == 400
        err = resp.json()
        assert err["errorCode"] == "INVALID_ARGUMENT"
        assert "updatedAt" in err["message"]
        assert "createdAt" in err["message"]


def test_list_hf_agents_routes_skill_type_to_skills_index_when_configured() -> None:
    entries = [
        CatalogEntry(
            identifier=f"urn:air:huggingface.co:skills/skill-{i:02d}:skill",
            displayName=f"Skill {i:02d}",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url=f"https://example.org/skills/{i:02d}/SKILL.md",
        )
        for i in range(1, 6)
    ]

    def stub_list_skills(*, offset: int = 0, limit: int = 20) -> tuple[list[CatalogEntry], bool]:
        return entries[offset : offset + limit], offset + limit < len(entries)

    p1 = list_hf_agents(
        filter_expr=f"type = '{AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE}'",
        page_size=2,
        list_skills=stub_list_skills,
        allow_skills_index=True,
        skills_configured=True,
        secret=TEST_SECRET,
    )
    assert [e.identifier for e in p1.items] == [
        "urn:air:huggingface.co:skills/skill-01:skill",
        "urn:air:huggingface.co:skills/skill-02:skill",
    ]
    assert p1.pageToken is not None

    p2 = list_hf_agents(
        filter_expr=f"type = '{AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE}'",
        page_size=2,
        page_token=p1.pageToken,
        list_skills=stub_list_skills,
        allow_skills_index=True,
        skills_configured=True,
        secret=TEST_SECRET,
    )
    assert [e.identifier for e in p2.items] == [
        "urn:air:huggingface.co:skills/skill-03:skill",
        "urn:air:huggingface.co:skills/skill-04:skill",
    ]


# ---------------------------------------------------------------------------
# 5. CLI & navigate E2E against live in-process challenge server
# ---------------------------------------------------------------------------


def test_cli_search_and_list_follow_page_tokens_against_challenge_server(
    challenge_server_url: str,
) -> None:
    # Multi-page search following pageTokens
    res = runner.invoke(
        cli.app,
        [
            "search",
            "paged",
            "--registry-url",
            f"{challenge_server_url}/registries/paged/search",
            "--limit",
            "35",
            "--page-size",
            "12",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    ids = [r["identifier"] for r in data["results"]]
    assert len(ids) == 35
    assert len(set(ids)) == 35
    assert data.get("pageToken")

    # Single-page fetch with --page-token prints Next pageToken in human mode
    single = runner.invoke(
        cli.app,
        [
            "search",
            "paged",
            "--registry-url",
            f"{challenge_server_url}/registries/paged/search",
            "--page-size",
            "5",
            "--page-token",
            data["pageToken"],
        ],
    )
    assert single.exit_code == 0, single.output
    assert "Next pageToken:" in single.stdout

    # CLI `list` command with Appendix A filter + orderBy + multi-page following
    list_res = runner.invoke(
        cli.app,
        [
            "list",
            "--registry-url",
            f"{challenge_server_url}/registries/paged",
            "--filter",
            f"type = '{MCP_SERVER_MEDIA_TYPE}'",
            "--order-by",
            "displayName DESC",
            "--limit",
            "25",
            "--page-size",
            "10",
            "--json",
        ],
    )
    assert list_res.exit_code == 0, list_res.output
    list_data = json.loads(list_res.stdout)
    assert len(list_data["items"]) == 25
    names = [item["displayName"] for item in list_data["items"]]
    assert names == sorted(names, reverse=True)
    assert all(item["type"] == MCP_SERVER_MEDIA_TYPE for item in list_data["items"])

    # `challenge search` supports --page-size and --limit
    chal_res = runner.invoke(
        cli.app,
        [
            "challenge",
            "search",
            "paged",
            "--registry-url",
            f"{challenge_server_url}/registries/paged/search",
            "--limit",
            "22",
            "--page-size",
            "10",
            "--json",
        ],
    )
    assert chal_res.exit_code == 0, chal_res.output
    chal_data = json.loads(chal_res.stdout)
    assert len(chal_data["results"]) == 22


def test_navigate_handles_pagination_torture_fixtures(challenge_server_url: str) -> None:
    report = navigate(
        f"{challenge_server_url}/torture/ard.json",
        "paged",
        follow_referrals=True,
        max_depth=2,
        max_registries=25,
        max_per_source=15,
        max_pages_per_registry=5,
        limit=100,
    )
    by_url = {d.url: d for d in report.discovered}

    # Loop fixture detected and stopped cleanly with a warning
    loop_res = by_url[f"{challenge_server_url}/registries/paged-loop/search"]
    assert loop_res.status == "warning"
    assert "pagination loop detected" in loop_res.detail

    # Bad-token fixture kept page 1 results and logged a follow-up warning
    bad_tok = by_url[f"{challenge_server_url}/registries/paged-bad-token/search"]
    assert bad_tok.status == "warning"
    assert "follow-up page 2 failed" in bad_tok.detail
    result_ids = {r.identifier for r in report.response.results}
    assert "urn:air:discover.dev:challenge/bad-token-page1:skill" in result_ids

    # Oversize fixture coped/trimmed with warning
    oversize = by_url[f"{challenge_server_url}/registries/paged-oversize/search"]
    assert oversize.status == "warning"
    assert "oversized page" in oversize.detail

    # Empty page 1 with token followed to page 2 and collected results
    assert "urn:air:discover.dev:challenge/after-empty-page-1:skill" in result_ids
    assert "urn:air:discover.dev:challenge/after-empty-page-2:skill" in result_ids
