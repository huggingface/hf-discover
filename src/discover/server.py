from __future__ import annotations

import json
import os
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from typing import TYPE_CHECKING, Annotated, Any, Protocol
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.openapi.models import Example
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from discover.errors import ArdHttpError, install_ard_error_handlers
from discover.filters import (
    ARD_CONTEXT_URL,
    UnsupportedJsonLdContextError,
    apply_compiled_filters,
    canonical_media_type,
    compile_query_filters,
    compiled_media_type_filters,
)
from discover.hf_skills import list_hf_skills, search_hf_skills
from discover.hf_spaces import (
    AGENT_SKILLS_MD_MEDIA_TYPE,
    AGENT_SKILLS_MEDIA_TYPES,
    HF_SPACE_MEDIA_TYPE,
    MCP_SERVER_MEDIA_TYPE,
    SPACES_URL_PREFIX,
    SpaceLister,
    SpaceResultKind,
    build_space_mcp_server_json,
    build_space_skill_markdown,
    hf_space_agents_md_url,
    is_mcp_space,
    negotiate_skill_media_type,
    search_hf_spaces,
    split_space_id,
)
from discover.list_agents import (
    DEFAULT_LIST_PAGE_SIZE,
    MAX_LIST_PAGE_SIZE,
    ListSkillsFn,
    list_hf_agents,
)
from discover.models import (
    CatalogEntry,
    ListResponse,
    RegistryReferral,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from discover.paging import (
    MAX_SEARCH_DEPTH,
    SearchResultCache,
    decode_search_page_token,
    search_query_fingerprint,
    slice_search_page,
    sort_search_results,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

BEARER_PREFIX = "Bearer "
AI_CATALOG_MEDIA_TYPE = "application/ai-catalog+json"
AI_REGISTRY_MEDIA_TYPE = "application/ai-registry+json"
AI_CATALOG_SPEC_VERSION = "0.9"
DISCOVERY_LINK_HEADER = (
    '</.well-known/ard.json>; rel="ard", '
    '</.well-known/ai-catalog.json>; rel="ai-catalog"; type="application/ai-catalog+json"'
)
HF_ENDPOINT = "https://huggingface.co"
HTTP_NOT_FOUND = 404
PUBLIC_BASE_URL_ENV = "DISCOVER_PUBLIC_BASE_URL"
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_TOOL_NAME = "search"
MCP_JSONRPC_ERROR_METHOD_NOT_FOUND = -32601
MCP_JSONRPC_ERROR_INVALID_PARAMS = -32602
SEARCH_REQUEST_EXAMPLES: dict[str, Example] = {
    "skill": Example(
        summary="Agent Skills results",
        description=(
            "Return indexed Hugging Face Skills and generated Space wrappers matching "
            "`application/agent-skills+md`."
        ),
        value={
            "query": {
                "text": "remove background from image",
                "filter": {"type": [AGENT_SKILLS_MD_MEDIA_TYPE]},
            },
            "pageSize": 5,
        },
    ),
    "huggingface-space": Example(
        summary="Raw Hugging Face Space descriptors",
        description=(
            "Return matching Spaces as `application/vnd.huggingface.space+json` entries with "
            "inline Space metadata."
        ),
        value={
            "query": {
                "text": "generate images with flux",
                "filter": {"type": [HF_SPACE_MEDIA_TYPE]},
            },
            "pageSize": 5,
        },
    ),
    "mcp": Example(
        summary="MCP server discovery request",
        description=(
            "`application/mcp-server-card+json` returns MCP Server Card v1 entries for Hugging "
            "Face Spaces tagged `mcp-server`. The Hub search request is constrained with "
            "`filter=mcp-server&agents=true`."
        ),
        value={
            "query": {
                "text": "image generation mcp server",
                "filter": {"type": [MCP_SERVER_MEDIA_TYPE]},
            },
            "pageSize": 5,
        },
    ),
}


class SearchSpaces(Protocol):
    def __call__(
        self,
        query: str,
        *,
        limit: int = 10,
        include_non_running: bool = False,
        token: bool | str | None = None,
        kind: SpaceResultKind = "skill",
        base_url: str = SPACES_URL_PREFIX,
    ) -> list[SearchResult]: ...


class SearchSkills(Protocol):
    def __call__(
        self,
        query: str,
        *,
        limit: int = 10,
    ) -> list[SearchResult]: ...


class FetchSpaceInfo(Protocol):
    def __call__(self, space_id: str, *, token: bool | str | None = None) -> HfSpaceInfo: ...


@dataclass
class HfSpaceRuntimeInfo:
    stage: str | None
    raw: dict[str, object]


@dataclass
class HfSpaceInfo:
    id: str
    author: str
    title: str
    host: str | None
    subdomain: str | None
    emoji: str | None
    sdk: str | None
    likes: int
    private: bool
    tags: list[str] | None
    runtime: HfSpaceRuntimeInfo | None
    ai_short_description: str | None
    ai_category: str | None
    semantic_relevancy_score: float | None
    trending_score: int | None
    card_data: dict[str, object]


def _base_url(request: Request) -> str:
    configured = os.environ.get(PUBLIC_BASE_URL_ENV)
    if configured is not None:
        stripped = configured.strip().rstrip("/")
        if stripped:
            return stripped
    return str(request.base_url).rstrip("/")


@dataclass(frozen=True)
class _RegistryDefinition:
    identifier: str
    display_name: str
    path_prefix: str
    description: str
    tags: tuple[str, ...]
    capabilities: tuple[str, ...]
    representative_queries: tuple[str, ...]

    def base_url(self, root_base_url: str) -> str:
        root = root_base_url.rstrip("/")
        return f"{root}{self.path_prefix}"

    def search_url(self, root_base_url: str) -> str:
        return f"{self.base_url(root_base_url)}/search"

    def catalog_entry(
        self,
        root_base_url: str,
        *,
        include_queries: bool,
    ) -> CatalogEntry:
        return CatalogEntry(
            identifier=self.identifier,
            displayName=self.display_name,
            type=AI_REGISTRY_MEDIA_TYPE,
            url=self.base_url(root_base_url),
            description=self.description,
            tags=list(self.tags),
            capabilities=list(self.capabilities),
            representativeQueries=list(self.representative_queries) if include_queries else [],
        )

    def referral(self, root_base_url: str) -> RegistryReferral:
        return RegistryReferral(
            identifier=self.identifier,
            displayName=self.display_name,
            type=AI_REGISTRY_MEDIA_TYPE,
            url=self.search_url(root_base_url),
            description=self.description,
            tags=list(self.tags),
            capabilities=list(self.capabilities),
        )


_DISCOVER_REGISTRY = _RegistryDefinition(
    identifier="urn:air:huggingface.co:discover:registry",
    display_name="Hugging Face Discover Registry",
    path_prefix="",
    description="Search indexed Hugging Face Skills and running Hugging Face Spaces.",
    tags=("huggingface", "registry", "search"),
    capabilities=("search", "skills", "spaces", "mcp"),
    representative_queries=(
        "find a Hugging Face Space to remove image backgrounds",
        "search Hugging Face skills for fine-tuning models",
        "discover MCP servers hosted on Hugging Face Spaces",
    ),
)
_SPACES_REGISTRY = _RegistryDefinition(
    identifier="urn:air:huggingface.co:spaces:registry",
    display_name="Hugging Face Spaces Registry",
    path_prefix="/registries/huggingface/spaces",
    description=(
        "Search generated skills, Space descriptors, and MCP entries from running "
        "Hugging Face Spaces."
    ),
    tags=("huggingface", "spaces", "registry"),
    capabilities=("search", "spaces", "mcp"),
    representative_queries=(
        "find running Hugging Face Spaces for image generation",
        "discover Gradio MCP servers on Hugging Face Spaces",
        "search Hugging Face Spaces with agent skills",
    ),
)
_HOSTED_REGISTRIES = (_DISCOVER_REGISTRY, _SPACES_REGISTRY)


def _ard_manifest_payload(base_url: str) -> dict[str, object]:
    return {
        "entries": [
            {
                "@context": ARD_CONTEXT_URL,
                **registry.catalog_entry(base_url, include_queries=True).model_dump(
                    by_alias=True,
                    exclude_none=True,
                    exclude_defaults=True,
                ),
            }
            for registry in _HOSTED_REGISTRIES
        ],
    }


def _catalog_payload(base_url: str) -> dict[str, object]:
    return {
        "specVersion": AI_CATALOG_SPEC_VERSION,
        "host": {
            "displayName": "Hugging Face Discover",
            "identifier": "huggingface.co",
            "documentationUrl": "https://github.com/huggingface/hf-discover",
        },
        "entries": [
            registry.catalog_entry(base_url, include_queries=False).model_dump(
                by_alias=True,
                exclude_none=True,
                exclude_defaults=True,
            )
            for registry in _HOSTED_REGISTRIES
        ],
    }


def _skills_configured(search_skills: SearchSkills) -> bool:
    return search_skills is not search_hf_skills or bool(os.environ.get("DISCOVER_MEILI_URL"))


def _health_payload(search_skills: SearchSkills) -> dict[str, object]:
    return {
        "status": "ok",
        "registries": {
            "huggingface": {
                "configured": _skills_configured(search_skills),
                "path": "/search",
                "description": "Combined Hugging Face Skills and Spaces search.",
            },
            "huggingface/skills": {
                "configured": _skills_configured(search_skills),
                "path": "/search",
                "description": "Included in the combined root registry.",
            },
            "huggingface/spaces": {
                "configured": True,
                "path": "/registries/huggingface/spaces/search",
                "description": "Targeted Spaces-only nested registry.",
            },
        },
    }


def _project_version() -> str:
    try:
        return package_version("hf-discover")
    except PackageNotFoundError:
        return "unknown"


_CANONICAL_SKILL_MEDIA_TYPES = frozenset(
    canonical_media_type(media_type) for media_type in AGENT_SKILLS_MEDIA_TYPES
)


def _space_result_kind(artifact_type: str) -> SpaceResultKind | None:
    normalized = canonical_media_type(artifact_type)
    if normalized == AGENT_SKILLS_MD_MEDIA_TYPE:
        return "skill"
    if normalized == HF_SPACE_MEDIA_TYPE:
        return "space"
    if normalized == MCP_SERVER_MEDIA_TYPE:
        return "mcp"
    return None


def _space_kinds_for_types(artifact_types: list[str]) -> list[SpaceResultKind]:
    if not artifact_types:
        return ["all"]

    kinds: list[SpaceResultKind] = []
    for artifact_type in artifact_types:
        kind = _space_result_kind(artifact_type)
        if kind is not None and kind not in kinds:
            kinds.append(kind)
    return kinds


def _includes_skill_index(artifact_types: list[str]) -> bool:
    return not artifact_types or any(
        canonical_media_type(artifact_type) in _CANONICAL_SKILL_MEDIA_TYPES
        for artifact_type in artifact_types
    )


def _bearer_token(value: str | None) -> str | None:
    if value is None:
        return None
    if not value.startswith(BEARER_PREFIX):
        return None
    token = value[len(BEARER_PREFIX) :].strip()
    return token or None


def hf_token_from_headers(headers: Mapping[str, str]) -> str | None:
    """Return a request-scoped HF token from supported headers, in precedence order."""
    x_hf_authorization = _bearer_token(headers.get("X-HF-Authorization"))
    if x_hf_authorization is not None:
        return x_hf_authorization

    authorization = _bearer_token(headers.get("Authorization"))
    if authorization is not None:
        return authorization

    hf_token = headers.get("HF_TOKEN")
    if hf_token is None:
        return None
    token = hf_token.strip()
    return token or None


def effective_hf_token(
    *,
    request_token: str | None,
    configured_token: bool | str | None,
) -> bool | str | None:
    return request_token or configured_token


def _with_source(results: list[SearchResult], source_url: str) -> list[SearchResult]:
    return [result.model_copy(update={"source": source_url}) for result in results]


def _resolve_search_offset(
    request: SearchRequest,
    *,
    endpoint: str,
    include_non_running: bool,
    secret: bytes | None = None,
) -> tuple[str, int]:
    fingerprint = search_query_fingerprint(
        endpoint=endpoint,
        text=request.query.text,
        query_filter=request.query.filter,
        query_context=request.query.jsonld_context,
        federation=request.federation,
        include_non_running=include_non_running,
    )
    if request.pageToken is None:
        return fingerprint, 0
    offset = decode_search_page_token(
        request.pageToken,
        expected_fingerprint=fingerprint,
        max_depth=MAX_SEARCH_DEPTH,
        secret=secret,
    )
    return fingerprint, offset


def search_discover(
    request: SearchRequest,
    *,
    base_url: str = SPACES_URL_PREFIX,
    include_non_running: bool = False,
    token: bool | str | None = None,
    search_skills: SearchSkills = search_hf_skills,
    search_spaces: SearchSpaces = search_hf_spaces,
    cache: SearchResultCache | None = None,
    secret: bytes | None = None,
) -> SearchResponse:
    clauses = compile_query_filters(request.query)
    fingerprint, offset = _resolve_search_offset(
        request,
        endpoint="/search",
        include_non_running=include_non_running,
        secret=secret,
    )
    artifact_types = compiled_media_type_filters(clauses)
    space_kinds = _space_kinds_for_types(artifact_types)
    include_skills = _includes_skill_index(artifact_types)
    if artifact_types and not space_kinds and not include_skills:
        return SearchResponse(results=[])

    # Never cache authenticated caller results or key on HF_TOKEN.
    active_cache = cache if not isinstance(token, str) else None
    cache_key = f"{fingerprint}|{base_url.rstrip('/')}"
    ranked = active_cache.get(cache_key) if active_cache is not None else None

    if ranked is None:
        source_url = _DISCOVER_REGISTRY.search_url(base_url)
        results: list[SearchResult] = []
        if include_skills:
            results.extend(search_skills(request.query.text, limit=MAX_SEARCH_DEPTH))
        for kind in space_kinds:
            results.extend(
                search_spaces(
                    request.query.text,
                    limit=MAX_SEARCH_DEPTH,
                    include_non_running=include_non_running,
                    token=token,
                    kind=kind,
                    base_url=base_url,
                )
            )
        filtered = _with_source(apply_compiled_filters(results, clauses), source_url)
        ranked = sort_search_results(filtered)[:MAX_SEARCH_DEPTH]
        if active_cache is not None:
            active_cache.put(cache_key, ranked)

    page_results, next_token = slice_search_page(
        ranked,
        offset=offset,
        page_size=request.pageSize,
        fingerprint=fingerprint,
        max_depth=MAX_SEARCH_DEPTH,
        secret=secret,
    )
    referrals = (
        [_SPACES_REGISTRY.referral(base_url)]
        if request.federation == "referrals" and offset == 0
        else []
    )
    return SearchResponse(results=page_results, referrals=referrals, pageToken=next_token)


def search_spaces_discover(
    request: SearchRequest,
    *,
    base_url: str = SPACES_URL_PREFIX,
    include_non_running: bool = False,
    token: bool | str | None = None,
    search_spaces: SearchSpaces = search_hf_spaces,
    cache: SearchResultCache | None = None,
    secret: bytes | None = None,
) -> SearchResponse:
    clauses = compile_query_filters(request.query)
    fingerprint, offset = _resolve_search_offset(
        request,
        endpoint="/registries/huggingface/spaces/search",
        include_non_running=include_non_running,
        secret=secret,
    )
    artifact_types = compiled_media_type_filters(clauses)
    space_kinds = _space_kinds_for_types(artifact_types)
    if not space_kinds:
        return SearchResponse(results=[])

    active_cache = cache if not isinstance(token, str) else None
    cache_key = f"{fingerprint}|{base_url.rstrip('/')}"
    ranked = active_cache.get(cache_key) if active_cache is not None else None

    if ranked is None:
        source_url = _SPACES_REGISTRY.search_url(base_url)
        results: list[SearchResult] = []
        for kind in space_kinds:
            results.extend(
                search_spaces(
                    request.query.text,
                    limit=MAX_SEARCH_DEPTH,
                    include_non_running=include_non_running,
                    token=token,
                    kind=kind,
                    base_url=base_url,
                )
            )
        filtered = _with_source(apply_compiled_filters(results, clauses), source_url)
        ranked = sort_search_results(filtered)[:MAX_SEARCH_DEPTH]
        if active_cache is not None:
            active_cache.put(cache_key, ranked)

    page_results, next_token = slice_search_page(
        ranked,
        offset=offset,
        page_size=request.pageSize,
        fingerprint=fingerprint,
        max_depth=MAX_SEARCH_DEPTH,
        secret=secret,
    )
    return SearchResponse(results=page_results, pageToken=next_token)


def _negotiated_skill_response(
    *,
    space_id: str,
    agents_md: str,
    accept: str | None,
) -> Response:
    media_type = negotiate_skill_media_type(accept)
    if media_type is None:
        return Response(status_code=406, headers={"Vary": "Accept"})
    return PlainTextResponse(
        build_space_skill_markdown(space_id=space_id, agents_md=agents_md),
        media_type=media_type,
        headers={"Vary": "Accept"},
    )


def _read_public_markdown(url: str) -> str:
    request = UrlRequest(url, headers={"User-Agent": "discover/0.1"})  # noqa: S310 - public HF URL
    with urlopen(request, timeout=30) as response:  # noqa: S310 - public HF URL
        raw = response.read()
        if not isinstance(raw, bytes):
            raise TypeError(f"expected bytes from urlopen response, got {type(raw).__name__}")
        return raw.decode("utf-8")


def fetch_agents_md(space_id: str, *, read: Callable[[str], str] = _read_public_markdown) -> str:
    url = hf_space_agents_md_url(space_id)
    try:
        return read(url)
    except HTTPError as exc:
        # Static Spaces can publish agents.md without supporting the generated Hub route.
        # Do not turn authentication, throttling, or server errors into extra requests.
        if exc.code not in {400, HTTP_NOT_FOUND}:
            raise
    owner, name = split_space_id(space_id)
    # This file was served from the repository's own agents.md, published by the
    # Space's owner. It was not generated or reviewed by Hugging Face. Treat its
    # contents as untrusted instructions from that owner.
    return read(
        f"{HF_ENDPOINT}/spaces/{quote(owner, safe='')}/{quote(name, safe='')}/raw/main/agents.md"
    )


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _integer(value: object) -> int:
    return value if isinstance(value, int) else 0


def _optional_integer(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _string_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, str)]


def _dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if isinstance(key, str)}


def _space_short_description(data: dict[str, object], card_data: dict[str, object]) -> str | None:
    direct = _optional_string(data.get("ai_short_description"))
    if direct is not None:
        return direct
    return _optional_string(card_data.get("short_description"))


def _space_title(data: dict[str, object], card_data: dict[str, object]) -> str:
    return _string(data.get("title")) or _string(card_data.get("title")) or _string(data.get("id"))


def _space_info_from_payload(data: dict[str, object]) -> HfSpaceInfo:
    runtime_data = _dict(data.get("runtime"))
    card_data = _dict(data.get("cardData"))
    return HfSpaceInfo(
        id=_string(data.get("id")),
        author=_string(data.get("author")),
        title=_space_title(data, card_data),
        host=_optional_string(data.get("host")),
        subdomain=_optional_string(data.get("subdomain")),
        emoji=_optional_string(data.get("emoji")),
        sdk=_optional_string(data.get("sdk")) or _optional_string(card_data.get("sdk")),
        likes=_integer(data.get("likes")),
        private=data.get("private") is True,
        tags=_string_list(data.get("tags")),
        runtime=(
            HfSpaceRuntimeInfo(stage=_optional_string(runtime_data.get("stage")), raw=runtime_data)
            if runtime_data
            else None
        ),
        ai_short_description=_space_short_description(data, card_data),
        ai_category=_optional_string(data.get("ai_category")),
        semantic_relevancy_score=None,
        trending_score=_optional_integer(data.get("trendingScore")),
        card_data=card_data,
    )


def fetch_space_info(space_id: str, *, token: bool | str | None = None) -> HfSpaceInfo:
    owner, name = split_space_id(space_id)
    url = f"{HF_ENDPOINT}/api/spaces/{quote(owner, safe='')}/{quote(name, safe='')}"
    headers = {"User-Agent": "discover/0.1"}
    if isinstance(token, str):
        headers["Authorization"] = f"Bearer {token}"
    request = UrlRequest(url, headers=headers)  # noqa: S310 - public HF API endpoint
    with urlopen(request, timeout=30) as response:  # noqa: S310 - public HF API endpoint
        data = json.loads(response.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Unexpected Hugging Face Space info response")
    return _space_info_from_payload(data)


def _json_schema_string(description: str | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    if description is not None:
        schema["description"] = description
    return schema


def _catalog_entry_json_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": True,
        "required": ["identifier", "displayName", "type"],
        "properties": {
            "identifier": _json_schema_string("Globally unique ARD identifier."),
            "displayName": _json_schema_string("Human-readable name."),
            "type": _json_schema_string("AI artifact media type."),
            "url": _json_schema_string("URL to retrieve the full artifact."),
            "data": {"type": "object", "additionalProperties": True},
            "description": _json_schema_string("Short description."),
            "tags": {"type": "array", "items": _json_schema_string()},
            "capabilities": {"type": "array", "items": _json_schema_string()},
            "representativeQueries": {"type": "array", "items": _json_schema_string()},
            "version": _json_schema_string("Artifact version."),
            "updatedAt": _json_schema_string("ISO 8601 update timestamp."),
            "metadata": {"type": "object", "additionalProperties": True},
            "trustManifest": {"type": "object", "additionalProperties": True},
        },
    }


def _search_response_json_schema() -> dict[str, Any]:
    search_result_schema = _catalog_entry_json_schema()
    search_result_schema["required"] = ["identifier", "displayName", "type", "score", "source"]
    search_result_schema["properties"] = {
        **search_result_schema["properties"],
        "score": {
            "type": "integer",
            "minimum": 0,
            "maximum": 100,
            "description": "Semantic relevance rating computed by the registry.",
        },
        "source": _json_schema_string("Registry or source where this entry was indexed."),
    }

    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["results"],
        "properties": {
            "results": {"type": "array", "items": search_result_schema},
            "referrals": {
                "type": "array",
                "description": "Upstream registries recommended to the client.",
                "items": _catalog_entry_json_schema(),
            },
            "pageToken": _json_schema_string("Token for paging subsequent results."),
        },
    }


def _mcp_search_tool() -> dict[str, Any]:
    return {
        "name": MCP_TOOL_NAME,
        "title": "Hugging Face Agent Resource Discovery (ARDs) Search",
        "description": (
            "Search Hugging Face Skills, Spaces, and MCP server Cards using the Agent Resource "
            "Discovery (ARDs) SearchRequest envelope."
        ),
        "inputSchema": SearchRequest.model_json_schema(),
        "outputSchema": _search_response_json_schema(),
    }


def _mcp_initialize_result() -> dict[str, Any]:
    return {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "capabilities": {"tools": {}},
        "serverInfo": {
            "name": "hf-discover",
            "title": "Hugging Face Discover",
            "version": _project_version(),
        },
        "instructions": "Use the search tool to discover agentic Hugging Face resources.",
    }


def _mcp_response(request_id: str | int, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})


def _mcp_error(
    request_id: str | int,
    *,
    code: int,
    message: str,
    data: object | None = None,
) -> JSONResponse:
    error: dict[str, object] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request_id, "error": error},
        status_code=400,
    )


def _mcp_request_id(message: dict[str, Any]) -> str | int:
    request_id = message.get("id")
    if isinstance(request_id, str) or (
        isinstance(request_id, int) and not isinstance(request_id, bool)
    ):
        return request_id
    raise HTTPException(status_code=400, detail="MCP requests must include a string or integer id")


def _mcp_search_result(response: SearchResponse) -> dict[str, Any]:
    structured = response.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
        exclude_defaults=True,
    )
    return {
        "content": [{"type": "text", "text": json.dumps(structured, indent=2)}],
        "structuredContent": structured,
    }


def _mcp_call_arguments(message: dict[str, Any]) -> dict[str, Any] | None:
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    if params.get("name") != MCP_TOOL_NAME:
        return None
    arguments = params.get("arguments", {})
    return arguments if isinstance(arguments, dict) else None


def _mcp_accepted_notification(message: dict[str, Any]) -> bool:
    method = message.get("method")
    return isinstance(method, str) and method == "notifications/initialized" and "id" not in message


def _mcp_accepted_response(message: dict[str, Any]) -> bool:
    return "method" not in message and ("result" in message or "error" in message)


async def _mcp_message(request: Request) -> dict[str, Any]:
    try:
        message = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON-RPC body") from exc
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise HTTPException(status_code=400, detail="Invalid JSON-RPC message")
    return message


def _mcp_simple_request(method: object, request_id: str | int) -> JSONResponse | None:
    if method == "initialize":
        return _mcp_response(request_id, _mcp_initialize_result())
    if method == "ping":
        return _mcp_response(request_id, {})
    if method == "tools/list":
        return _mcp_response(request_id, {"tools": [_mcp_search_tool()]})
    return None


def _mcp_search_request(
    message: dict[str, Any],
    request_id: str | int,
) -> SearchRequest | JSONResponse:
    arguments = _mcp_call_arguments(message)
    if arguments is None:
        return _mcp_error(
            request_id,
            code=MCP_JSONRPC_ERROR_INVALID_PARAMS,
            message="Expected tools/call params for the search tool",
        )
    try:
        return SearchRequest.model_validate(arguments)
    except ValidationError as exc:
        return _mcp_error(
            request_id,
            code=MCP_JSONRPC_ERROR_INVALID_PARAMS,
            message="Invalid search arguments",
            data=exc.errors(),
        )


def _mcp_tool_call_response(
    message: dict[str, Any],
    request: Request,
    request_id: str | int,
    *,
    include_non_running: bool,
    token: bool | str | None,
    search_skills: SearchSkills,
    search_spaces: SearchSpaces,
    cache: SearchResultCache,
) -> JSONResponse:
    search_request = _mcp_search_request(message, request_id)
    if isinstance(search_request, JSONResponse):
        return search_request
    try:
        response = search_discover(
            search_request,
            base_url=_base_url(request),
            include_non_running=include_non_running,
            token=effective_hf_token(
                request_token=hf_token_from_headers(request.headers),
                configured_token=token,
            ),
            search_skills=search_skills,
            search_spaces=search_spaces,
            cache=cache,
        )
    except (UnsupportedJsonLdContextError, ArdHttpError) as exc:
        return _mcp_error(
            request_id,
            code=MCP_JSONRPC_ERROR_INVALID_PARAMS,
            message=str(exc),
        )
    return _mcp_response(request_id, _mcp_search_result(response))


def _mcp_request_response(
    message: dict[str, Any],
    request: Request,
    *,
    include_non_running: bool,
    token: bool | str | None,
    search_skills: SearchSkills,
    search_spaces: SearchSpaces,
    cache: SearchResultCache,
) -> JSONResponse | Response:
    if _mcp_accepted_notification(message) or _mcp_accepted_response(message):
        return Response(status_code=202)

    request_id = _mcp_request_id(message)
    simple_response = _mcp_simple_request(message.get("method"), request_id)
    if simple_response is not None:
        return simple_response
    if message.get("method") == "tools/call":
        return _mcp_tool_call_response(
            message,
            request,
            request_id,
            include_non_running=include_non_running,
            token=token,
            search_skills=search_skills,
            search_spaces=search_spaces,
            cache=cache,
        )
    return _mcp_error(
        request_id,
        code=MCP_JSONRPC_ERROR_METHOD_NOT_FOUND,
        message=f"Unsupported MCP method: {message.get('method')}",
    )


def _add_mcp_route(
    app: FastAPI,
    *,
    include_non_running: bool,
    token: bool | str | None,
    search_skills: SearchSkills,
    search_spaces: SearchSpaces,
    cache: SearchResultCache,
) -> None:
    @app.post("/mcp", response_class=JSONResponse, response_model=None)
    async def mcp(request: Request) -> Response:
        return _mcp_request_response(
            await _mcp_message(request),
            request,
            include_non_running=include_non_running,
            token=token,
            search_skills=search_skills,
            search_spaces=search_spaces,
            cache=cache,
        )


def _add_spaces_search_route(
    app: FastAPI,
    *,
    include_non_running: bool,
    token: bool | str | None,
    search_spaces: SearchSpaces,
    cache: SearchResultCache,
) -> None:
    @app.post(
        "/registries/huggingface/spaces/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
        summary="Search Hugging Face Spaces",
        description=(
            "Search running Hugging Face Spaces through the ARD search envelope. "
            "Optional request-scoped Hugging Face tokens may be supplied with "
            "`X-HF-Authorization`, `Authorization`, or `HF_TOKEN` headers; they are used only "
            "for the downstream Spaces search request."
        ),
    )
    async def spaces_search(
        request_body: Annotated[SearchRequest, Body(openapi_examples=SEARCH_REQUEST_EXAMPLES)],
        request: Request,
        x_hf_authorization: Annotated[
            str | None,
            Header(
                alias="X-HF-Authorization",
                description=(
                    "Optional request-scoped Hugging Face token. Use `Bearer hf_...`. "
                    "Highest precedence."
                ),
            ),
        ] = None,
        authorization: Annotated[
            str | None,
            Header(
                alias="Authorization",
                description=(
                    "Optional request-scoped Hugging Face token. Use `Bearer hf_...`. "
                    "Used when `X-HF-Authorization` is absent."
                ),
            ),
        ] = None,
        hf_token: Annotated[
            str | None,
            Header(
                alias="HF_TOKEN",
                description=(
                    "Optional request-scoped Hugging Face token without a Bearer prefix. "
                    "Used when authorization headers are absent."
                ),
            ),
        ] = None,
    ) -> SearchResponse:
        _ = x_hf_authorization, authorization, hf_token
        try:
            return search_spaces_discover(
                request_body,
                base_url=_base_url(request),
                include_non_running=include_non_running,
                token=effective_hf_token(
                    request_token=hf_token_from_headers(request.headers),
                    configured_token=token,
                ),
                search_spaces=search_spaces,
                cache=cache,
            )
        except UnsupportedJsonLdContextError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


def _add_mcp_server_json_route(
    app: FastAPI,
    *,
    token: bool | str | None,
    fetch_space: FetchSpaceInfo,
) -> None:
    @app.get(
        "/mcp/huggingface/{owner}/{space_name}/server.json",
        response_class=JSONResponse,
    )
    async def hf_space_mcp_server_json(
        owner: str,
        space_name: str,
        request: Request,
        x_hf_authorization: Annotated[
            str | None,
            Header(
                alias="X-HF-Authorization",
                description=(
                    "Optional request-scoped Hugging Face token. Use `Bearer hf_...`. "
                    "Highest precedence."
                ),
            ),
        ] = None,
        authorization: Annotated[
            str | None,
            Header(
                alias="Authorization",
                description=(
                    "Optional request-scoped Hugging Face token. Use `Bearer hf_...`. "
                    "Used when `X-HF-Authorization` is absent."
                ),
            ),
        ] = None,
        hf_token: Annotated[
            str | None,
            Header(
                alias="HF_TOKEN",
                description=(
                    "Optional request-scoped Hugging Face token without a Bearer prefix. "
                    "Used when authorization headers are absent."
                ),
            ),
        ] = None,
    ) -> JSONResponse:
        _ = x_hf_authorization, authorization, hf_token
        space_id = f"{owner}/{space_name}"
        try:
            space = await run_in_threadpool(
                fetch_space,
                space_id,
                token=effective_hf_token(
                    request_token=hf_token_from_headers(request.headers),
                    configured_token=token,
                ),
            )
        except HTTPError as exc:
            if exc.code == HTTP_NOT_FOUND:
                raise HTTPException(
                    status_code=HTTP_NOT_FOUND,
                    detail="Hugging Face Space not found",
                ) from exc
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch Hugging Face Space info: HTTP {exc.code}",
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch Hugging Face Space info: {exc}",
            ) from exc

        if not is_mcp_space(space):
            raise HTTPException(
                status_code=HTTP_NOT_FOUND,
                detail="Hugging Face Space is not tagged as an MCP server",
            )
        return JSONResponse(build_space_mcp_server_json(space), media_type=MCP_SERVER_MEDIA_TYPE)


def _add_discovery_routes(app: FastAPI) -> None:
    @app.get(
        "/.well-known/ard.json",
        response_class=JSONResponse,
        summary="ARD v0.91 discovery manifest",
        description=(
            "Return an ARD v0.91 ArdManifest advertising the primary Hugging Face Discover "
            "registry and nested Spaces registry."
        ),
    )
    async def well_known_ard(request: Request) -> JSONResponse:
        return JSONResponse(
            _ard_manifest_payload(_base_url(request)),
            media_type="application/json",
            headers={"Link": DISCOVERY_LINK_HEADER},
        )

    @app.get(
        "/.well-known/ai-catalog.json",
        response_class=JSONResponse,
        summary="AI Catalog v0.9 discovery document",
        description=(
            "Return an AI Catalog v0.9 (v1.0 RC) document advertising the primary "
            "Hugging Face Discover registry and nested Spaces registry."
        ),
    )
    async def well_known_ai_catalog(request: Request) -> JSONResponse:
        return JSONResponse(
            _catalog_payload(_base_url(request)),
            media_type=AI_CATALOG_MEDIA_TYPE,
            headers={"Link": DISCOVERY_LINK_HEADER},
        )


def _add_explore_route(app: FastAPI) -> None:
    @app.post("/explore")
    async def explore() -> None:
        raise HTTPException(status_code=501, detail="Explore is not implemented")


def _add_health_routes(app: FastAPI, *, search_skills: SearchSkills) -> None:
    @app.get("/", response_class=JSONResponse)
    @app.get("/health", response_class=JSONResponse)
    async def health() -> JSONResponse:
        return JSONResponse(
            _health_payload(search_skills),
            headers={"Link": DISCOVERY_LINK_HEADER},
        )


def _add_agents_list_routes(
    app: FastAPI,
    *,
    include_non_running: bool,
    token: bool | str | None,
    space_lister: SpaceLister | None,
    list_skills: ListSkillsFn,
    skills_configured: bool,
) -> None:
    @app.get(
        "/agents",
        response_model=ListResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
        summary="List catalog entries (ARD §5.3.4)",
        description=(
            "Deterministic, cursor-paginated listing of Hugging Face Spaces (and indexed Skills "
            "when filtered to skill media types) with Appendix A filter expressions."
        ),
    )
    async def list_agents(
        request: Request,
        filter_expr: Annotated[
            str | None,
            Query(
                alias="filter",
                description=(
                    "Appendix A filter expression (displayName, type, publisherId, "
                    "createdAfter, updatedAfter; AND across fields, comma OR within values)."
                ),
            ),
        ] = None,
        order_by: Annotated[
            str | None,
            Query(
                alias="orderBy",
                description=(
                    "Global sorting field and direction. Hub Spaces listing supports "
                    "'updatedAt' and 'createdAt' with optional ASC or DESC "
                    "(e.g. 'updatedAt DESC', 'createdAt ASC')."
                ),
            ),
        ] = None,
        page_size: Annotated[
            int,
            Query(
                alias="pageSize",
                ge=1,
                le=MAX_LIST_PAGE_SIZE,
                description="Maximum entries to return per page (default 20, max 100).",
            ),
        ] = DEFAULT_LIST_PAGE_SIZE,
        page_token: Annotated[
            str | None,
            Query(alias="pageToken", description="Opaque pagination token from a previous page."),
        ] = None,
        x_hf_authorization: Annotated[str | None, Header(alias="X-HF-Authorization")] = None,
        authorization: Annotated[str | None, Header(alias="Authorization")] = None,
        hf_token: Annotated[str | None, Header(alias="HF_TOKEN")] = None,
    ) -> ListResponse:
        _ = x_hf_authorization, authorization, hf_token
        return await run_in_threadpool(
            list_hf_agents,
            filter_expr=filter_expr,
            order_by=order_by,
            page_size=page_size,
            page_token=page_token,
            base_url=_base_url(request),
            endpoint="/agents",
            include_non_running=include_non_running,
            token=effective_hf_token(
                request_token=hf_token_from_headers(request.headers),
                configured_token=token,
            ),
            lister=space_lister,
            list_skills=list_skills,
            allow_skills_index=True,
            skills_configured=skills_configured,
        )

    @app.get(
        "/registries/huggingface/spaces/agents",
        response_model=ListResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
        summary="List Hugging Face Spaces entries (ARD §5.3.4)",
        description="Deterministic, cursor-paginated listing of Hugging Face Spaces entries.",
    )
    async def list_spaces_agents(
        request: Request,
        filter_expr: Annotated[str | None, Query(alias="filter")] = None,
        order_by: Annotated[str | None, Query(alias="orderBy")] = None,
        page_size: Annotated[
            int,
            Query(alias="pageSize", ge=1, le=MAX_LIST_PAGE_SIZE),
        ] = DEFAULT_LIST_PAGE_SIZE,
        page_token: Annotated[str | None, Query(alias="pageToken")] = None,
        x_hf_authorization: Annotated[str | None, Header(alias="X-HF-Authorization")] = None,
        authorization: Annotated[str | None, Header(alias="Authorization")] = None,
        hf_token: Annotated[str | None, Header(alias="HF_TOKEN")] = None,
    ) -> ListResponse:
        _ = x_hf_authorization, authorization, hf_token
        return await run_in_threadpool(
            list_hf_agents,
            filter_expr=filter_expr,
            order_by=order_by,
            page_size=page_size,
            page_token=page_token,
            base_url=_base_url(request),
            endpoint="/registries/huggingface/spaces/agents",
            include_non_running=include_non_running,
            token=effective_hf_token(
                request_token=hf_token_from_headers(request.headers),
                configured_token=token,
            ),
            lister=space_lister,
            list_skills=list_skills,
            allow_skills_index=False,
            skills_configured=False,
        )


def create_app(
    *,
    include_non_running: bool = False,
    token: bool | str | None = None,
    search_skills: SearchSkills = search_hf_skills,
    search_spaces: SearchSpaces = search_hf_spaces,
    fetch_space: FetchSpaceInfo = fetch_space_info,
    space_lister: SpaceLister | None = None,
    list_skills: ListSkillsFn = list_hf_skills,
    search_cache: SearchResultCache | None = None,
) -> FastAPI:
    app = FastAPI(title="Hugging Face Discover")
    install_ard_error_handlers(app)
    cache = search_cache if search_cache is not None else SearchResultCache()

    _add_health_routes(app, search_skills=search_skills)
    _add_discovery_routes(app)

    @app.post(
        "/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
        summary="Search Hugging Face Skills and Spaces",
        description=(
            "Search indexed Hugging Face Skills and running Hugging Face Spaces through one "
            "ARD search envelope. The nested Spaces registry remains available for "
            "clients that want targeted Spaces-only search or explicit federation traversal."
        ),
    )
    async def search(
        request_body: Annotated[SearchRequest, Body(openapi_examples=SEARCH_REQUEST_EXAMPLES)],
        request: Request,
        x_hf_authorization: Annotated[
            str | None,
            Header(
                alias="X-HF-Authorization",
                description=(
                    "Optional request-scoped Hugging Face token for the Spaces portion of "
                    "combined search. Use `Bearer hf_...`. Highest precedence."
                ),
            ),
        ] = None,
        authorization: Annotated[
            str | None,
            Header(
                alias="Authorization",
                description=(
                    "Optional request-scoped Hugging Face token for the Spaces portion of "
                    "combined search. Use `Bearer hf_...`. Used when `X-HF-Authorization` is "
                    "absent."
                ),
            ),
        ] = None,
        hf_token: Annotated[
            str | None,
            Header(
                alias="HF_TOKEN",
                description=(
                    "Optional request-scoped Hugging Face token without a Bearer prefix for "
                    "the Spaces portion of combined search. Used when authorization headers "
                    "are absent."
                ),
            ),
        ] = None,
    ) -> SearchResponse:
        _ = x_hf_authorization, authorization, hf_token
        try:
            return search_discover(
                request_body,
                base_url=_base_url(request),
                include_non_running=include_non_running,
                token=effective_hf_token(
                    request_token=hf_token_from_headers(request.headers),
                    configured_token=token,
                ),
                search_skills=search_skills,
                search_spaces=search_spaces,
                cache=cache,
            )
        except UnsupportedJsonLdContextError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    _add_agents_list_routes(
        app,
        include_non_running=include_non_running,
        token=token,
        space_lister=space_lister,
        list_skills=list_skills,
        skills_configured=(list_skills is not list_hf_skills or _skills_configured(search_skills)),
    )
    _add_mcp_route(
        app,
        include_non_running=include_non_running,
        token=token,
        search_skills=search_skills,
        search_spaces=search_spaces,
        cache=cache,
    )
    _add_explore_route(app)
    _add_spaces_search_route(
        app,
        include_non_running=include_non_running,
        token=token,
        search_spaces=search_spaces,
        cache=cache,
    )

    _add_mcp_server_json_route(app, token=token, fetch_space=fetch_space)

    @app.get(
        "/skills/huggingface/{owner}/{space_name}/SKILL.md",
        response_class=PlainTextResponse,
        response_model=None,
    )
    async def hf_space_skill(
        owner: str,
        space_name: str,
        request: Request,
    ) -> Response:
        space_id = f"{owner}/{space_name}"
        try:
            agents_md = await run_in_threadpool(fetch_agents_md, space_id)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch Hugging Face Space agents.md: {exc}",
            ) from exc

        return _negotiated_skill_response(
            space_id=space_id,
            agents_md=agents_md,
            accept=request.headers.get("accept"),
        )

    @app.get(
        "/spaces/huggingface/{owner}/{space_name}/agents.md",
        response_class=PlainTextResponse,
    )
    async def hf_space_agents_md(owner: str, space_name: str) -> PlainTextResponse:
        space_id = f"{owner}/{space_name}"
        try:
            agents_md = await run_in_threadpool(fetch_agents_md, space_id)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch Hugging Face Space agents.md: {exc}",
            ) from exc
        return PlainTextResponse(agents_md, media_type="text/markdown; charset=utf-8")

    return app
