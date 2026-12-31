from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from typing_extensions import override

from discover import cli, server
from discover.hf_search import HfSemanticSpaceSearcher
from discover.hf_skills import _bucket_uri_to_resolve_url, _search_result_from_hit, search_hf_skills

if TYPE_CHECKING:
    from collections.abc import Iterable

from discover.filters import ARD_CONTEXT_URL
from discover.hf_spaces import (
    AGENT_SKILLS_GZIP_MEDIA_TYPE,
    AGENT_SKILLS_MD_MEDIA_TYPE,
    AGENT_SKILLS_MEDIA_TYPES,
    AGENT_SKILLS_ZIP_MEDIA_TYPE,
    HF_SPACE_MEDIA_TYPE,
    MCP_SERVER_MEDIA_TYPE,
    MCP_SERVER_SCHEMA_URL,
    SPACES_URL_PREFIX,
    SpaceResultKind,
    SpaceSearcher,
    SpaceSearchResultLike,
    build_space_mcp_server_json,
    build_space_skill_markdown,
    hf_space_agents_md_url,
    hf_space_app_url,
    hf_space_mcp_url,
    mcp_server_json_url_for_space,
    search_hf_spaces,
    space_to_search_result,
)
from discover.models import SearchQuery, SearchRequest, SearchResult
from discover.server import (
    create_app,
    effective_hf_token,
    hf_token_from_headers,
    search_discover,
    search_spaces_discover,
)

SEARCH_BODY = {
    "query": {"text": "image editing", "filter": {"type": list(AGENT_SKILLS_MEDIA_TYPES)}},
    "pageSize": 5,
}
SEARCH_RESPONSE = b"""[
  {
    "id": "alice/mcp",
    "author": "alice",
    "title": "MCP Space",
    "sdk": "gradio",
    "likes": 1,
    "private": false,
    "tags": ["gradio", "mcp-server"],
    "runtime": {"stage": "RUNNING"},
    "ai_short_description": "Use an MCP Space.",
    "ai_category": "Agents",
    "semanticRelevancyScore": 0.5,
    "trendingScore": 2
  }
]"""


class SearchRequestRecorder:
    path: str | None = None
    authorization: str | None = None


class RegistryRequestRecorder:
    path: str | None = None
    authorization: str | None = None
    body: dict[str, object] | None = None


class MeiliRequestRecorder:
    path: str | None = None
    authorization: str | None = None
    body: dict[str, object] | None = None


class SearchHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        SearchRequestRecorder.path = self.path
        SearchRequestRecorder.authorization = self.headers.get("Authorization")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(SEARCH_RESPONSE)

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


class RegistrySearchHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        RegistryRequestRecorder.path = self.path
        RegistryRequestRecorder.authorization = self.headers.get("Authorization")
        content_length = int(self.headers["Content-Length"])
        RegistryRequestRecorder.body = json.loads(self.rfile.read(content_length))
        response = {
            "results": [
                {
                    "identifier": "urn:air:example.com:image:skill",
                    "displayName": "Image Skill",
                    "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                    "url": "https://example.com/SKILL.md",
                    "description": "Edit images.",
                    "score": 42,
                    "source": "test-registry",
                }
            ]
        }

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(response).encode("utf-8"))

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


class MeiliSearchHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        MeiliRequestRecorder.path = self.path
        MeiliRequestRecorder.authorization = self.headers.get("Authorization")
        content_length = int(self.headers["Content-Length"])
        MeiliRequestRecorder.body = json.loads(self.rfile.read(content_length))
        response = {
            "hits": [
                {
                    "id": "hf-cli-low",
                    "skill": "hf-cli",
                    "skill_name": "hf-cli",
                    "skill_description": "Use the Hugging Face CLI.",
                    "path": "skills/hf-cli/SKILL.md",
                    "url": "https://github.com/huggingface/skills/blob/main/skills/hf-cli/SKILL.md",
                    "title": "Authentication",
                    "_rankingScore": 0.7,
                },
                {
                    "id": "hf-cli-high",
                    "skill": "hf-cli",
                    "skill_name": "hf-cli",
                    "skill_description": "Use the Hugging Face CLI.",
                    "path": "skills/hf-cli/SKILL.md",
                    "url": "https://github.com/huggingface/skills/blob/main/skills/hf-cli/SKILL.md",
                    "title": "Repository uploads",
                    "_rankingScore": 0.95,
                },
            ]
        }

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(response).encode("utf-8"))

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


@dataclass
class Runtime:
    stage: str | None
    raw: dict[str, object] | None = None


@dataclass
class Space:
    id: str
    author: str = "alice"
    title: str = "Image Tool"
    host: str | None = None
    subdomain: str | None = None
    emoji: str | None = "🎨"
    sdk: str | None = "gradio"
    likes: int = 12
    private: bool = False
    tags: list[str] | None = None
    runtime: Runtime | None = None
    ai_short_description: str | None = "Generate and edit images."
    ai_category: str | None = "Image Editing"
    semantic_relevancy_score: float | None = 0.91
    trending_score: int | None = 7


class Searcher:
    def __init__(self, spaces: list[Space]) -> None:
        self.spaces = spaces
        self.filters: list[str | Iterable[str] | None] = []
        self.agents: list[bool] = []

    def search_spaces(
        self,
        query: str,
        *,
        filter: str | Iterable[str] | None = None,
        sdk: str | list[str] | None = None,
        include_non_running: bool = False,
        token: bool | str | None = None,
        agents: bool = True,
    ) -> Iterable[SpaceSearchResultLike]:
        self.filters.append(filter)
        self.agents.append(agents)
        return iter(self.spaces)


class RecordingSearch:
    def __init__(self) -> None:
        self.tokens: list[bool | str | None] = []
        self.queries: list[tuple[str, int, SpaceResultKind, str]] = []

    def __call__(
        self,
        query: str,
        *,
        limit: int = 10,
        include_non_running: bool = False,
        token: bool | str | None = None,
        kind: SpaceResultKind = "skill",
        base_url: str = "http://127.0.0.1:8080",
    ) -> list[SearchResult]:
        self.tokens.append(token)
        self.queries.append((query, limit, kind, base_url))
        media_type = MCP_SERVER_MEDIA_TYPE if kind == "mcp" else AGENT_SKILLS_MD_MEDIA_TYPE
        url = (
            f"{base_url}/mcp/huggingface/alice/image-tool/server.json"
            if kind == "mcp"
            else f"{base_url}/skills/huggingface/alice/image-tool/SKILL.md"
        )
        return [
            SearchResult(
                identifier="urn:air:huggingface.co:spaces/alice/image-tool:skill",
                displayName="Image Tool",
                type=media_type,
                url=url,
                description="Edit images with a Space.",
                metadata={"sourceType": "huggingface-space"},
                score=91,
                source="https://huggingface.co",
            )
        ]


class RecordingSkillsSearch:
    def __init__(self) -> None:
        self.queries: list[tuple[str, int]] = []

    def __call__(self, query: str, *, limit: int = 10) -> list[SearchResult]:
        self.queries.append((query, limit))
        return [
            SearchResult(
                identifier="urn:air:github.com:huggingface/skills/hf-cli:skill",
                displayName="hf-cli",
                type=AGENT_SKILLS_MD_MEDIA_TYPE,
                url="https://github.com/huggingface/skills/blob/main/skills/hf-cli/SKILL.md",
                description="Use the Hugging Face CLI.",
                score=98,
                source="https://github.com/huggingface/skills",
            )
        ]


class RecordingFetchSpaceInfo:
    def __init__(self, space: server.HfSpaceInfo) -> None:
        self.space = space
        self.calls: list[tuple[str, bool | str | None]] = []

    def __call__(self, space_id: str, *, token: bool | str | None = None) -> server.HfSpaceInfo:
        self.calls.append((space_id, token))
        return self.space


def space_info(
    *,
    tags: list[str] | None = None,
    runtime: server.HfSpaceRuntimeInfo | None = None,
) -> server.HfSpaceInfo:
    return server.HfSpaceInfo(
        id="mcp-tools/FLUX.1-Kontext-Dev",
        author="mcp-tools",
        title="FLUX.1 Kontext",
        host="https://mcp-tools-flux-1-kontext-dev.hf.space",
        subdomain="mcp-tools-flux-1-kontext-dev",
        emoji="⚡",
        sdk="gradio",
        likes=12,
        private=False,
        tags=tags or ["gradio", "mcp-server", "region:us"],
        runtime=runtime
        or server.HfSpaceRuntimeInfo(
            stage="RUNNING",
            raw={
                "stage": "RUNNING",
                "domains": [
                    {
                        "domain": "mcp-tools-flux-1-kontext-dev.hf.space",
                        "stage": "READY",
                    }
                ],
            },
        ),
        ai_short_description="Kontext image editing on FLUX[dev]",
        ai_category=None,
        semantic_relevancy_score=None,
        trending_score=None,
        card_data={
            "title": "FLUX.1 Kontext",
            "short_description": "Kontext image editing on FLUX[dev]",
            "license": "mit",
            "sdk_version": "5.49.1",
        },
    )


def test_space_to_search_result_defaults_to_skill_wrapper() -> None:
    space = Space(id="alice/cool.space", tags=["image-to-image"], runtime=Runtime(stage="RUNNING"))
    result = space_to_search_result(cast("SpaceSearchResultLike", space))

    assert result.identifier == "urn:air:huggingface.co:spaces/alice/cool.space:skill"
    assert result.displayName == "Image Tool"
    assert result.type == AGENT_SKILLS_MD_MEDIA_TYPE
    assert result.url == (f"{SPACES_URL_PREFIX}/skills/huggingface/alice/cool.space/SKILL.md")
    assert result.description == "Generate and edit images."
    assert result.score == 91
    assert result.source == f"{SPACES_URL_PREFIX}/search"
    assert result.metadata["spaceId"] == "alice/cool.space"
    assert result.metadata["runtimeStage"] == "RUNNING"
    assert (
        result.metadata["agentsMdUrl"] == "https://huggingface.co/spaces/alice/cool.space/agents.md"
    )
    assert "image-to-image" in result.tags


def test_space_search_result_score_is_clamped_to_relevance_percentage() -> None:
    high_score = Space(
        id="alice/high-score",
        runtime=Runtime(stage="RUNNING"),
        semantic_relevancy_score=1.5,
    )
    negative_score = Space(
        id="alice/negative-score",
        runtime=Runtime(stage="RUNNING"),
        semantic_relevancy_score=-0.1,
    )

    assert space_to_search_result(cast("SpaceSearchResultLike", high_score)).score == 100
    assert space_to_search_result(cast("SpaceSearchResultLike", negative_score)).score == 0


def test_space_to_search_result_can_return_generic_space_descriptor() -> None:
    space = Space(id="alice/cool.space")
    result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="space")

    assert result.identifier == "urn:air:huggingface.co:spaces/alice/cool.space:space"
    assert result.type == HF_SPACE_MEDIA_TYPE
    assert result.url is None
    assert result.data is not None
    assert result.data["spaceId"] == "alice/cool.space"
    assert result.data["hubUrl"] == "https://huggingface.co/spaces/alice/cool.space"


def test_hf_space_app_url_is_best_effort_hf_space_subdomain() -> None:
    assert hf_space_app_url("Alice/Cool.Space") == "https://alice-cool-space.hf.space"


def test_space_results_prefer_hub_host_for_app_and_mcp_urls() -> None:
    space = Space(id="alice/mcp", host="https://runtime-host.hf.space")

    raw_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="space")
    mcp_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="mcp")

    assert raw_result.data is not None
    assert raw_result.data["appUrl"] == "https://runtime-host.hf.space"
    assert mcp_result.url == f"{SPACES_URL_PREFIX}/mcp/huggingface/alice/mcp/server.json"
    assert mcp_result.metadata["mcpUrl"] == "https://runtime-host.hf.space/gradio_api/mcp/"


def test_space_results_use_hub_subdomain_before_best_effort_slug() -> None:
    space = Space(id="owner/name-with-ambiguous-host", subdomain="canonical-space-subdomain")

    raw_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="space")
    mcp_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="mcp")

    assert raw_result.data is not None
    assert raw_result.data["appUrl"] == "https://canonical-space-subdomain.hf.space"
    assert mcp_result.url == (
        f"{SPACES_URL_PREFIX}/mcp/huggingface/owner/name-with-ambiguous-host/server.json"
    )
    assert mcp_result.metadata["mcpUrl"] == (
        "https://canonical-space-subdomain.hf.space/gradio_api/mcp/"
    )


def test_hf_space_mcp_url_uses_gradio_mcp_endpoint() -> None:
    assert (
        hf_space_mcp_url("Alice/Cool.Space") == "https://alice-cool-space.hf.space/gradio_api/mcp/"
    )


def test_mcp_server_json_url_for_space_points_at_discover_materializer() -> None:
    assert (
        mcp_server_json_url_for_space(
            "Alice/Cool.Space",
            base_url="https://discover.example",
        )
        == "https://discover.example/mcp/huggingface/Alice/Cool.Space/server.json"
    )


def test_build_space_mcp_server_json_uses_space_info_and_remote_endpoint() -> None:
    payload = build_space_mcp_server_json(space_info())

    assert payload["$schema"] == MCP_SERVER_SCHEMA_URL
    assert payload["name"] == "huggingface.co/hf-space-mcp-tools-flux-1-kontext-dev"
    assert payload["title"] == "FLUX.1 Kontext"
    assert payload["description"] == "Kontext image editing on FLUX[dev]"
    assert payload["version"] == "1.0.0"
    assert payload["websiteUrl"] == "https://huggingface.co/spaces/mcp-tools/FLUX.1-Kontext-Dev"
    assert payload["remotes"] == [
        {
            "type": "streamable-http",
            "url": "https://mcp-tools-flux-1-kontext-dev.hf.space/gradio_api/mcp/",
        }
    ]
    meta = cast("dict[str, object]", payload["_meta"])
    space_meta = cast("dict[str, object]", meta["huggingface.co/space"])
    assert space_meta["spaceId"] == "mcp-tools/FLUX.1-Kontext-Dev"
    assert space_meta["runtimeStage"] == "RUNNING"
    assert space_meta["license"] == "mit"
    assert space_meta["sdkVersion"] == "5.49.1"


def test_build_space_mcp_server_json_truncates_and_normalizes_blank_fields() -> None:
    long_text = "word " * 40
    info = space_info()
    info.title = long_text
    info.ai_short_description = long_text
    info.card_data = {"title": long_text}
    payload = build_space_mcp_server_json(info)

    assert isinstance(payload["title"], str) and 1 <= len(payload["title"]) <= 100
    assert isinstance(payload["description"], str) and 1 <= len(payload["description"]) <= 100

    blank_info = space_info()
    blank_info.title = "   "
    blank_info.ai_short_description = " \t\n "
    blank_info.card_data = {"title": "  ", "short_description": "  "}
    blank_payload = build_space_mcp_server_json(blank_info)
    assert blank_payload["title"] == "mcp-tools/FLUX.1-Kontext-Dev MCP Server"
    assert isinstance(blank_payload["description"], str) and len(blank_payload["description"]) >= 1


def test_mcp_server_json_route_fetches_space_info_and_synthesizes_descriptor() -> None:
    fetch_space = RecordingFetchSpaceInfo(space_info())
    client = TestClient(create_app(fetch_space=fetch_space))

    response = client.get(
        "/mcp/huggingface/mcp-tools/FLUX.1-Kontext-Dev/server.json",
        headers={"X-HF-Authorization": "Bearer hf_test-token"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(MCP_SERVER_MEDIA_TYPE)
    assert fetch_space.calls == [("mcp-tools/FLUX.1-Kontext-Dev", "hf_test-token")]
    payload = response.json()
    assert payload["name"] == "huggingface.co/hf-space-mcp-tools-flux-1-kontext-dev"
    assert payload["remotes"][0]["url"] == (
        "https://mcp-tools-flux-1-kontext-dev.hf.space/gradio_api/mcp/"
    )


def test_mcp_server_json_route_rejects_non_mcp_spaces() -> None:
    fetch_space = RecordingFetchSpaceInfo(space_info(tags=["gradio"]))
    client = TestClient(create_app(fetch_space=fetch_space))

    response = client.get("/mcp/huggingface/mcp-tools/FLUX.1-Kontext-Dev/server.json")

    assert response.status_code == 404
    assert response.json() == {
        "errorCode": "NOT_FOUND",
        "message": "Hugging Face Space is not tagged as an MCP server",
    }


def test_hf_space_agents_md_url_uses_space_agents_path() -> None:
    assert (
        hf_space_agents_md_url("alice/cool.space")
        == "https://huggingface.co/spaces/alice/cool.space/agents.md"
    )


def test_space_results_prefer_runtime_domain_for_app_and_mcp_urls() -> None:
    runtime = Runtime(
        stage="RUNNING",
        raw={"domains": [{"domain": "custom-runtime-domain.hf.space", "stage": "READY"}]},
    )
    space = Space(id="alice/mcp", tags=["mcp-server"], runtime=runtime)

    raw_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="space")
    mcp_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="mcp")

    assert raw_result.data is not None
    assert raw_result.data["appUrl"] == "https://custom-runtime-domain.hf.space"
    assert mcp_result.url == f"{SPACES_URL_PREFIX}/mcp/huggingface/alice/mcp/server.json"
    assert mcp_result.metadata["mcpUrl"] == "https://custom-runtime-domain.hf.space/gradio_api/mcp/"


def test_search_hf_spaces_uses_supplied_searcher_and_limit() -> None:
    searcher = Searcher(
        [
            Space(id="alice/one", runtime=Runtime(stage="RUNNING")),
            Space(id="alice/two", runtime=Runtime(stage="RUNNING")),
        ]
    )
    results = search_hf_spaces("image editing", limit=1, searcher=cast("SpaceSearcher", searcher))

    assert [result.metadata["spaceId"] for result in results] == ["alice/one"]


def test_search_hf_spaces_only_returns_running_spaces() -> None:
    searcher = Searcher(
        [
            Space(id="alice/building", runtime=Runtime(stage="BUILDING")),
            Space(id="alice/running", runtime=Runtime(stage="RUNNING")),
            Space(id="alice/unknown"),
            Space(id="alice/stopped", runtime=Runtime(stage="STOPPED")),
            Space(id="alice/running-two", runtime=Runtime(stage="RUNNING")),
        ]
    )
    results = search_hf_spaces(
        "image editing",
        limit=2,
        include_non_running=True,
        searcher=cast("SpaceSearcher", searcher),
    )

    assert [result.metadata["spaceId"] for result in results] == [
        "alice/running",
        "alice/running-two",
    ]


def test_search_hf_spaces_requests_agent_spaces_by_default() -> None:
    searcher = Searcher([Space(id="alice/one", runtime=Runtime(stage="RUNNING"))])

    search_hf_spaces("image editing", searcher=cast("SpaceSearcher", searcher))

    assert searcher.agents == [True]


def test_search_hf_spaces_adds_mcp_filter_for_mcp_results() -> None:
    searcher = Searcher(
        [Space(id="alice/mcp", tags=["mcp-server"], runtime=Runtime(stage="RUNNING"))]
    )
    results = search_hf_spaces(
        "image editing",
        searcher=cast("SpaceSearcher", searcher),
        kind="mcp",
    )

    assert searcher.filters == [["mcp-server"]]
    assert [result.type for result in results] == [MCP_SERVER_MEDIA_TYPE]
    assert results[0].url == f"{SPACES_URL_PREFIX}/mcp/huggingface/alice/mcp/server.json"
    assert results[0].metadata["mcpUrl"] == "https://alice-mcp.hf.space/gradio_api/mcp/"


def test_search_hf_spaces_returns_skill_and_mcp_for_unfiltered_search() -> None:
    searcher = Searcher(
        [Space(id="alice/mcp", tags=["mcp-server"], runtime=Runtime(stage="RUNNING"))]
    )

    results = search_hf_spaces(
        "image editing",
        limit=2,
        searcher=cast("SpaceSearcher", searcher),
        kind="all",
    )

    assert [result.type for result in results] == [
        AGENT_SKILLS_MD_MEDIA_TYPE,
        MCP_SERVER_MEDIA_TYPE,
    ]


def test_cli_search_response_forwards_kind_to_search_stub() -> None:
    searcher = Searcher(
        [Space(id="alice/mcp", tags=["mcp-server"], runtime=Runtime(stage="RUNNING"))]
    )

    response = cli._search_response(
        "image editing",
        limit=1,
        sdk=None,
        filters=None,
        include_non_running=False,
        token=None,
        base_url="http://127.0.0.1:8080",
        kind="mcp",
        searcher=cast("SpaceSearcher", searcher),
    )

    assert [result.type for result in response.results] == [MCP_SERVER_MEDIA_TYPE]


def test_cli_search_response_defaults_to_all_result_kinds() -> None:
    searcher = Searcher(
        [Space(id="alice/mcp", tags=["mcp-server"], runtime=Runtime(stage="RUNNING"))]
    )

    response = cli._search_response(
        "image editing",
        limit=2,
        sdk=None,
        filters=None,
        include_non_running=False,
        token=None,
        base_url="http://127.0.0.1:8080",
        searcher=cast("SpaceSearcher", searcher),
    )

    assert [result.type for result in response.results] == [
        AGENT_SKILLS_MD_MEDIA_TYPE,
        MCP_SERVER_MEDIA_TYPE,
    ]


def test_cli_result_type_and_endpoint_support_referenced_mcp_results() -> None:
    space = Space(id="alice/mcp", tags=["mcp-server"], runtime=Runtime(stage="RUNNING"))
    mcp_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="mcp")
    space_result = space_to_search_result(cast("SpaceSearchResultLike", space), kind="space")

    assert cli._result_type(mcp_result) == "mcp"
    assert cli._result_endpoint(mcp_result) == (
        f"{SPACES_URL_PREFIX}/mcp/huggingface/alice/mcp/server.json"
    )
    assert cli._result_type(space_result) == "space"
    assert cli._result_endpoint(space_result) == "https://alice-mcp.hf.space"


def test_cli_registry_search_posts_ard_request_to_registry_url() -> None:
    RegistryRequestRecorder.path = None
    RegistryRequestRecorder.authorization = None
    RegistryRequestRecorder.body = None
    httpd = HTTPServer(("127.0.0.1", 0), RegistrySearchHandler)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        bearer_value = "registry-token"
        response = cli._registry_search_response(
            f"http://127.0.0.1:{httpd.server_port}",
            "image editing",
            limit=3,
            kind="skill",
            token=bearer_value,
        )
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()

    assert RegistryRequestRecorder.path == "/search"
    assert RegistryRequestRecorder.authorization == "Bearer registry-token"
    assert RegistryRequestRecorder.body == {
        "query": {"text": "image editing", "filter": {"type": list(AGENT_SKILLS_MEDIA_TYPES)}},
        "pageSize": 3,
    }
    assert response.results[0].displayName == "Image Skill"


def test_hf_skills_search_queries_meili_and_groups_section_hits_by_skill() -> None:
    MeiliRequestRecorder.path = None
    MeiliRequestRecorder.authorization = None
    MeiliRequestRecorder.body = None
    httpd = HTTPServer(("127.0.0.1", 0), MeiliSearchHandler)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        results = search_hf_skills(
            "upload files",
            limit=5,
            meili_url=f"http://127.0.0.1:{httpd.server_port}",
            index="hf_skills",
            api_key="meili-key",
        )
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()

    assert MeiliRequestRecorder.path == "/indexes/hf_skills/search"
    assert MeiliRequestRecorder.authorization == "Bearer meili-key"
    assert MeiliRequestRecorder.body == {
        "q": "upload files",
        "limit": 15,
        "showRankingScore": True,
        "showRankingScoreDetails": False,
    }
    assert len(results) == 1
    assert results[0].identifier == "urn:air:huggingface.co:skills/hf-cli:skill"
    assert results[0].url == (
        "https://raw.githubusercontent.com/huggingface/skills/main/skills/hf-cli/SKILL.md"
    )
    assert results[0].metadata["sourceUrl"] == (
        "https://github.com/huggingface/skills/tree/main/skills/hf-cli"
    )
    assert results[0].score == 95
    assert results[0].metadata["path"] == "skills/hf-cli"
    assert results[0].metadata["title"] == "Repository uploads"


def test_hf_skills_search_result_prefers_bucket_distribution_archive() -> None:
    result = _search_result_from_hit(
        {
            "id": "gradio-hit",
            "skill": "huggingface-gradio",
            "skill_name": "huggingface-gradio",
            "path": "skills/huggingface-gradio/SKILL.md",
            "url": (
                "https://github.com/huggingface/skills/blob/main/skills/huggingface-gradio/SKILL.md"
            ),
            "_rankingScore": 0.9,
        },
        {
            "huggingface-gradio": {
                "name": "huggingface-gradio",
                "type": "archive",
                "url": "skill://huggingface-gradio.tar.gz",
                "digest": "sha256:test",
            }
        },
    )

    assert result is not None
    assert result.url == (
        "https://huggingface.co/buckets/huggingface/skills/resolve/"
        "distribution%2Flatest%2Fhuggingface-gradio.tar.gz"
    )
    assert result.metadata["sourceUrl"] == (
        "https://github.com/huggingface/skills/tree/main/skills/huggingface-gradio"
    )
    assert result.type == AGENT_SKILLS_GZIP_MEDIA_TYPE
    assert result.metadata["agentSkillsType"] == "archive"
    assert result.metadata["digest"] == "sha256:test"


def test_hf_skills_archive_query_string_and_unsafe_urn_encoding() -> None:
    result = _search_result_from_hit(
        {
            "id": "space-hit",
            "skill": "vision/my skill:v1",
            "skill_name": "My Skill",
            "path": "skills/vision/SKILL.md",
            "_rankingScore": 0.8,
        },
        {
            "vision/my skill:v1": {
                "name": "vision/my skill:v1",
                "type": "archive",
                "url": "https://cdn.example/skill.tar.gz?download=1",
            }
        },
    )

    assert result is not None
    assert result.identifier == "urn:air:huggingface.co:skills/vision/my%20skill%3Av1:skill"
    assert result.type == AGENT_SKILLS_GZIP_MEDIA_TYPE
    assert result.url == "https://cdn.example/skill.tar.gz?download=1"

    unknown_ext = _search_result_from_hit(
        {
            "id": "unknown-ext",
            "skill": "plain-skill",
            "path": "skills/plain-skill/SKILL.md",
            "_rankingScore": 0.7,
        },
        {
            "plain-skill": {
                "name": "plain-skill",
                "type": "archive",
                "url": "https://cdn.example/bundle.bin",
                "digest": "sha256:rejected-archive",
            }
        },
    )
    assert unknown_ext is not None
    assert unknown_ext.type == AGENT_SKILLS_MD_MEDIA_TYPE
    assert unknown_ext.url == (
        "https://raw.githubusercontent.com/huggingface/skills/main/skills/plain-skill/SKILL.md"
    )
    assert "digest" not in unknown_ext.metadata
    assert "agentSkillsType" not in unknown_ext.metadata
    assert "artifactUrl" not in unknown_ext.metadata


def test_hf_skills_search_result_normalizes_legacy_bucket_uri_base_url() -> None:
    assert _bucket_uri_to_resolve_url("hf://buckets/huggingface/skills/distribution/latest") == (
        "https://huggingface.co/buckets/huggingface/skills/resolve/distribution%2Flatest"
    )


def test_hf_skills_search_clamps_ranking_score_to_relevance_percentage() -> None:
    result = _search_result_from_hit(
        {
            "id": "hf-cli-high",
            "skill": "hf-cli",
            "skill_name": "hf-cli",
            "path": "skills/hf-cli/SKILL.md",
            "_rankingScore": 1.5,
        }
    )

    assert result is not None
    assert result.score == 100


def test_hf_skills_skips_unstable_keys_unresolvable_paths_and_non_string_dist_types() -> None:
    assert (
        _search_result_from_hit({"id": "ephemeral-1", "title": "No key", "_rankingScore": 0.9})
        is None
    )
    assert (
        _search_result_from_hit({"id": "no-path", "skill": "orphan-skill", "_rankingScore": 0.9})
        is None
    )

    fallback = _search_result_from_hit(
        {
            "id": "list-type",
            "skill": "list-type-skill",
            "path": "skills/list-type-skill/SKILL.md",
            "_rankingScore": 0.8,
        },
        {
            "list-type-skill": {
                "name": "list-type-skill",
                "type": ["archive"],
                "url": "https://cdn.example/skill.tar.gz",
                "digest": "sha256:bad",
            }
        },
    )
    assert fallback is not None
    assert fallback.type == AGENT_SKILLS_MD_MEDIA_TYPE
    assert "digest" not in fallback.metadata
    assert "agentSkillsType" not in fallback.metadata


def test_hf_semantic_space_searcher_sends_agents_filter_and_token() -> None:
    SearchRequestRecorder.path = None
    SearchRequestRecorder.authorization = None
    httpd = HTTPServer(("127.0.0.1", 0), SearchHandler)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    configured = "configured-token"

    try:
        searcher = HfSemanticSpaceSearcher(endpoint=f"http://127.0.0.1:{httpd.server_port}")
        results = list(
            searcher.search_spaces(
                "image editing",
                filter=["mcp-server"],
                include_non_running=True,
                token=configured,
            )
        )
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()

    assert [space.id for space in results] == ["alice/mcp"]
    assert SearchRequestRecorder.path is not None
    query = parse_qs(urlparse(SearchRequestRecorder.path).query)
    assert query == {
        "q": ["image editing"],
        "filter": ["mcp-server"],
        "includeNonRunning": ["true"],
        "agents": ["true"],
    }
    assert SearchRequestRecorder.authorization == f"Bearer {configured}"


def test_search_reports_the_hub_query_limit_for_spaces() -> None:
    with HTTPServer(("127.0.0.1", 0), SearchHandler) as httpd:
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            searcher = HfSemanticSpaceSearcher(endpoint=f"http://127.0.0.1:{httpd.server_port}")
            client = TestClient(
                create_app(
                    search_skills=lambda query, *, limit=10: [],
                    search_spaces=partial(search_hf_spaces, searcher=searcher),
                )
            )
            valid = client.post("/search", json={"query": {"text": "a" * 250}})
            SearchRequestRecorder.path = None
            invalid = client.post("/search", json={"query": {"text": "a" * 251}})
        finally:
            httpd.shutdown()
            thread.join(timeout=5)

    assert valid.status_code == 200
    assert invalid.status_code == 400
    assert invalid.json()["errorCode"] == "INVALID_ARGUMENT"
    assert "250" in invalid.json()["message"]
    assert SearchRequestRecorder.path is None


def test_discover_search_rejects_unsupported_media_type() -> None:
    response = search_discover(
        SearchRequest(
            query=SearchQuery(
                text="image editing",
                filter={"type": ["application/a2a-agent-card+json"]},
            ),
            pageSize=5,
        )
    )

    assert response.results == []


def test_nested_spaces_registry_routes_mcp_media_type_to_mcp_results() -> None:
    searcher = Searcher(
        [Space(id="alice/mcp", tags=["mcp-server"], runtime=Runtime(stage="RUNNING"))]
    )

    response = search_spaces_discover(
        SearchRequest(
            query=SearchQuery(text="image editing", filter={"type": [MCP_SERVER_MEDIA_TYPE]}),
            pageSize=5,
        ),
        search_spaces=lambda query, **kwargs: search_hf_spaces(
            query,
            searcher=cast("SpaceSearcher", searcher),
            **kwargs,
        ),
    )

    assert [result.type for result in response.results] == [MCP_SERVER_MEDIA_TYPE]


def test_discover_search_combines_skills_and_spaces_for_skill_requests() -> None:
    search_skills = RecordingSkillsSearch()
    search_spaces = RecordingSearch()

    response = search_discover(
        SearchRequest(
            query=SearchQuery(text="dataset upload", filter={"type": [AGENT_SKILLS_MD_MEDIA_TYPE]}),
            pageSize=3,
        ),
        base_url="https://discover.hf.space",
        search_skills=search_skills,
        search_spaces=search_spaces,
    )

    assert search_skills.queries == [("dataset upload", 250)]
    assert search_spaces.queries == [("dataset upload", 250, "skill", "https://discover.hf.space")]
    assert [result.displayName for result in response.results] == ["hf-cli", "Image Tool"]


def test_discover_search_routes_mcp_media_type_to_spaces_only() -> None:
    search_skills = RecordingSkillsSearch()
    search_spaces = RecordingSearch()

    response = search_discover(
        SearchRequest(
            query=SearchQuery(text="tool server", filter={"type": [MCP_SERVER_MEDIA_TYPE]}),
            pageSize=3,
        ),
        search_skills=search_skills,
        search_spaces=search_spaces,
    )

    assert search_skills.queries == []
    assert search_spaces.queries == [("tool server", 250, "mcp", SPACES_URL_PREFIX)]
    assert [result.displayName for result in response.results] == ["Image Tool"]
    assert [result.type for result in response.results] == [MCP_SERVER_MEDIA_TYPE]


def test_discover_search_supports_all_agent_skills_media_types_and_query_context() -> None:
    def search_skills(query: str, *, limit: int = 10) -> list[SearchResult]:
        return [
            SearchResult.model_validate(
                {
                    "@context": {"hf": "https://huggingface.co/ns#"},
                    "identifier": "urn:air:github.com:huggingface/skills/vision/train:skill",
                    "displayName": "Vision Train",
                    "type": AGENT_SKILLS_ZIP_MEDIA_TYPE,
                    "url": "https://huggingface.co/buckets/huggingface/skills/vision.zip",
                    "hf:sdk": "gradio",
                    "score": 93,
                    "source": "https://github.com/huggingface/skills",
                }
            )
        ]

    spaces_calls: list[str] = []

    def tracking_spaces(query: str, **kwargs: object) -> list[SearchResult]:
        spaces_calls.append(query)
        return []

    client = TestClient(create_app(search_skills=search_skills, search_spaces=tracking_spaces))
    response = client.post(
        "/search",
        json={
            "query": {
                "@context": {"hub": "https://huggingface.co/ns#"},
                "text": "train vision",
                "filter": {
                    "type": [AGENT_SKILLS_ZIP_MEDIA_TYPE],
                    "hub:sdk": ["gradio"],
                },
            },
            "pageSize": 5,
        },
    )

    assert response.status_code == 200
    assert spaces_calls == []
    results = response.json()["results"]
    assert [item["identifier"] for item in results] == [
        "urn:air:github.com:huggingface/skills/vision/train:skill"
    ]

    bad_context = client.post(
        "/search",
        json={
            "query": {
                "@context": "https://untrusted.example/context.jsonld",
                "text": "train vision",
                "filter": {"type": [AGENT_SKILLS_ZIP_MEDIA_TYPE]},
            }
        },
    )
    assert bad_context.status_code == 400


def test_discover_search_applies_scalar_publisher_and_metadata_filters() -> None:
    search_spaces = RecordingSearch()

    response = search_discover(
        SearchRequest(
            query=SearchQuery(
                text="tool server",
                filter={
                    "type": MCP_SERVER_MEDIA_TYPE,
                    "publisher": "huggingface.co",
                    "metadata.sourceType": "huggingface-space",
                },
            ),
            pageSize=3,
        ),
        search_skills=lambda query, *, limit=10: [],
        search_spaces=search_spaces,
    )

    assert [result.type for result in response.results] == [MCP_SERVER_MEDIA_TYPE]


def test_discover_search_filters_by_capability_array_values() -> None:
    def search_spaces(query: str, **kwargs: object) -> list[SearchResult]:
        return [
            SearchResult(
                identifier="urn:air:huggingface.co:spaces/alice/image-tool:mcp",
                displayName="Image Tool",
                type=MCP_SERVER_MEDIA_TYPE,
                url="https://example.com/server.json",
                capabilities=["ImageTool", "EditTool"],
                score=91,
                source="https://huggingface.co",
            )
        ]

    response = search_discover(
        SearchRequest(
            query=SearchQuery(text="image editing", filter={"capabilities": ["EditTool"]}),
            pageSize=3,
        ),
        search_skills=lambda query, *, limit=10: [],
        search_spaces=search_spaces,
    )

    assert [result.displayName for result in response.results] == ["Image Tool"]


def test_discover_search_returns_spaces_referral_when_requested() -> None:
    response = search_discover(
        SearchRequest(
            query=SearchQuery(
                text="image editing",
                filter={"type": [AGENT_SKILLS_MD_MEDIA_TYPE]},
            ),
            federation="referrals",
            pageSize=5,
        ),
        base_url="https://discover.hf.space",
        search_skills=lambda query, *, limit=10: [],
        search_spaces=lambda query, **kwargs: [],
    )

    assert response.results == []
    assert [referral.identifier for referral in response.referrals] == [
        "urn:air:huggingface.co:spaces:registry"
    ]
    assert (
        response.referrals[0].url
        == "https://discover.hf.space/registries/huggingface/spaces/search"
    )


def test_generated_skill_markdown_has_required_frontmatter() -> None:
    markdown = build_space_skill_markdown(
        space_id="mcp-tools/FLUX.1-Kontext-Dev",
        agents_md="# Use this Space\n\nCall the Space as documented.",
        title="FLUX.1 Kontext Dev",
        description="Use FLUX.1 Kontext Dev for image generation and editing.",
    )

    assert 'name: "hf-space-mcp-tools-flux-1-kontext-dev"' in markdown
    assert 'description: "Use FLUX.1 Kontext Dev for image generation and editing."' in markdown
    assert 'spaceId: "mcp-tools/FLUX.1-Kontext-Dev"' in markdown
    assert "# Use this Space" in markdown


def test_search_response_omits_null_and_default_fields() -> None:
    client = TestClient(create_app())
    response = client.post(
        "/search",
        json={
            "query": {"text": "x", "filter": {"type": ["application/a2a-agent-card+json"]}},
            "pageSize": 5,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"results": []}


def test_primary_server_exposes_ard_and_ai_catalog_well_known_documents() -> None:
    client = TestClient(create_app())

    ard_response = client.get("/.well-known/ard.json")
    assert ard_response.status_code == 200
    assert 'rel="ard"' in ard_response.headers["link"]
    assert 'rel="ai-catalog"' in ard_response.headers["link"]
    ard_body = ard_response.json()
    assert "@context" not in ard_body
    assert all(entry["@context"] == ARD_CONTEXT_URL for entry in ard_body["entries"])
    assert [entry["identifier"] for entry in ard_body["entries"]] == [
        "urn:air:huggingface.co:discover:registry",
        "urn:air:huggingface.co:spaces:registry",
    ]
    assert all(2 <= len(entry["representativeQueries"]) <= 5 for entry in ard_body["entries"])
    assert all(entry["capabilities"] for entry in ard_body["entries"])

    response = client.get("/.well-known/ai-catalog.json")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/ai-catalog+json")
    assert 'rel="ard"' in response.headers["link"]
    assert 'rel="ai-catalog"' in response.headers["link"]
    body = response.json()
    assert body["specVersion"] == "0.9"
    assert body["host"]["identifier"] == "huggingface.co"

    entries = body["entries"]
    assert all("type" in entry for entry in entries)
    assert all("mediaType" not in entry for entry in entries)
    assert entries == [
        {
            "identifier": "urn:air:huggingface.co:discover:registry",
            "displayName": "Hugging Face Discover Registry",
            "type": "application/ai-registry+json",
            "url": "http://testserver",
            "description": "Search indexed Hugging Face Skills and running Hugging Face Spaces.",
            "tags": ["huggingface", "registry", "search"],
            "capabilities": ["search", "skills", "spaces", "mcp"],
        },
        {
            "identifier": "urn:air:huggingface.co:spaces:registry",
            "displayName": "Hugging Face Spaces Registry",
            "type": "application/ai-registry+json",
            "url": "http://testserver/registries/huggingface/spaces",
            "description": (
                "Search generated skills, Space descriptors, and MCP entries from running "
                "Hugging Face Spaces."
            ),
            "tags": ["huggingface", "spaces", "registry"],
            "capabilities": ["search", "spaces", "mcp"],
        },
    ]


def test_public_base_url_config_controls_advertised_registry_urls() -> None:
    previous = os.environ.get("DISCOVER_PUBLIC_BASE_URL")
    os.environ["DISCOVER_PUBLIC_BASE_URL"] = " https://discover.example/base/ "
    try:
        client = TestClient(
            create_app(
                search_skills=lambda query, *, limit=10: [],
                search_spaces=lambda query, **kwargs: [],
            )
        )

        catalog_response = client.get("/.well-known/ai-catalog.json")
        search_response = client.post(
            "/search",
            json={
                "query": {"text": "image editing"},
                "federation": "referrals",
                "pageSize": 1,
            },
        )
    finally:
        if previous is None:
            os.environ.pop("DISCOVER_PUBLIC_BASE_URL", None)
        else:
            os.environ["DISCOVER_PUBLIC_BASE_URL"] = previous

    assert catalog_response.status_code == 200
    assert [entry["url"] for entry in catalog_response.json()["entries"]] == [
        "https://discover.example/base",
        "https://discover.example/base/registries/huggingface/spaces",
    ]

    assert search_response.status_code == 200
    assert (
        search_response.json()["referrals"][0]["url"]
        == "https://discover.example/base/registries/huggingface/spaces/search"
    )
    assert "metadata" not in search_response.json()["referrals"][0]


def test_primary_server_explore_returns_not_implemented() -> None:
    client = TestClient(create_app())

    response = client.post("/explore", json={"query": {}, "resultType": {"facets": []}})

    assert response.status_code == 501


def test_hf_token_from_headers_uses_precedence_order() -> None:
    selected = hf_token_from_headers(
        {
            "X-HF-Authorization": "Bearer x-hf-value",
            "Authorization": "Bearer auth-value",
            "HF_TOKEN": "hf-value",
        }
    )

    assert selected == "x-hf-value"


def test_hf_token_from_headers_uses_authorization_before_hf_token() -> None:
    selected = hf_token_from_headers({"Authorization": "Bearer auth-value", "HF_TOKEN": "hf-value"})

    assert selected == "auth-value"


def test_hf_token_from_headers_accepts_hf_token_header_without_bearer() -> None:
    assert hf_token_from_headers({"HF_TOKEN": " hf-value "}) == "hf-value"


def test_hf_token_from_headers_ignores_malformed_or_empty_headers() -> None:
    selected = hf_token_from_headers(
        {
            "X-HF-Authorization": "Token x-hf-value",
            "Authorization": "Bearer   ",
            "HF_TOKEN": "hf-value",
        }
    )

    assert selected == "hf-value"


def test_effective_hf_token_prefers_request_token() -> None:
    configured = "configured-token"
    request_value = "request-token"

    assert (
        effective_hf_token(request_token=request_value, configured_token=configured)
        == request_value
    )
    assert effective_hf_token(request_token=None, configured_token=configured) == configured


def test_search_route_forwards_effective_hf_token_to_search_stub() -> None:
    configured = "configured-token"
    search = RecordingSearch()
    client = TestClient(create_app(token=configured, search_spaces=search))

    first_response = client.post(
        "/registries/huggingface/spaces/search",
        json=SEARCH_BODY,
        headers={"HF_TOKEN": "hf-token"},
    )
    second_response = client.post("/registries/huggingface/spaces/search", json=SEARCH_BODY)

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert search.tokens == ["hf-token", configured]


def test_primary_search_route_forwards_effective_hf_token_to_spaces_search() -> None:
    configured = "configured-token"
    search = RecordingSearch()
    client = TestClient(
        create_app(
            token=configured,
            search_skills=lambda query, *, limit=10: [],
            search_spaces=search,
        )
    )

    first_response = client.post("/search", json=SEARCH_BODY, headers={"HF_TOKEN": "hf-token"})
    second_response = client.post("/search", json=SEARCH_BODY)

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert search.tokens == ["hf-token", configured]


def test_openapi_documents_search_auth_headers() -> None:
    client = TestClient(create_app(search_spaces=RecordingSearch()))
    response = client.get("/openapi.json")

    assert response.status_code == 200
    search_operation = response.json()["paths"]["/registries/huggingface/spaces/search"]["post"]
    parameter_names = {parameter["name"] for parameter in search_operation["parameters"]}

    assert {"X-HF-Authorization", "Authorization", "HF_TOKEN"} <= parameter_names


def test_openapi_search_request_examples_hint_at_media_types() -> None:
    client = TestClient(create_app(search_spaces=RecordingSearch()))
    response = client.get("/openapi.json")

    assert response.status_code == 200
    search_operation = response.json()["paths"]["/search"]["post"]
    examples = search_operation["requestBody"]["content"]["application/json"]["examples"]

    assert examples["skill"]["value"]["query"]["filter"]["type"] == [AGENT_SKILLS_MD_MEDIA_TYPE]
    assert examples["huggingface-space"]["value"]["query"]["filter"]["type"] == [
        "application/vnd.huggingface.space+json"
    ]
    assert examples["mcp"]["value"]["query"]["filter"]["type"] == [
        "application/mcp-server-card+json"
    ]


def test_agents_md_route_fetches_in_threadpool(monkeypatch) -> None:
    calls: list[tuple[object, tuple[object, ...]]] = []

    async def fake_run_in_threadpool(func, *args):
        calls.append((func, args))
        return func(*args)

    def fake_fetch_agents_md(space_id: str) -> str:
        return f"# Agents\n\n{space_id}"

    monkeypatch.setattr(server, "run_in_threadpool", fake_run_in_threadpool)
    monkeypatch.setattr(server, "fetch_agents_md", fake_fetch_agents_md)

    client = TestClient(create_app())
    response = client.get("/spaces/huggingface/alice/cool-space/agents.md")

    assert response.status_code == 200
    assert response.text == "# Agents\n\nalice/cool-space"
    assert calls == [(fake_fetch_agents_md, ("alice/cool-space",))]
