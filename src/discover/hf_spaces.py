from __future__ import annotations

import itertools
import json
import re
from typing import TYPE_CHECKING, Literal, Protocol
from urllib.parse import quote

from discover.hf_search import HfSemanticSpaceSearcher, SpaceListPage
from discover.models import CatalogEntry, SearchResult

if TYPE_CHECKING:
    from collections.abc import Iterable

AGENT_SKILLS_MD_MEDIA_TYPE = "application/agent-skills+md"
AGENT_SKILLS_ZIP_MEDIA_TYPE = "application/agent-skills+zip"
AGENT_SKILLS_GZIP_MEDIA_TYPE = "application/agent-skills+gzip"
AGENT_SKILLS_JSON_MEDIA_TYPE = "application/agent-skills+json"
AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE = 'text/markdown; profile="urn:air:agent-skills"'
AGENT_SKILLS_MEDIA_TYPES: tuple[str, ...] = (
    AGENT_SKILLS_MD_MEDIA_TYPE,
    AGENT_SKILLS_ZIP_MEDIA_TYPE,
    AGENT_SKILLS_GZIP_MEDIA_TYPE,
    AGENT_SKILLS_JSON_MEDIA_TYPE,
    AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE,
)
MCP_SERVER_MEDIA_TYPE = "application/mcp-server-card+json"
MCP_SERVER_SCHEMA_URL = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"
HF_SPACE_MEDIA_TYPE = "application/vnd.huggingface.space+json"
SERVER_CARD_MAX_TEXT_LENGTH = 100
SPACES_URL_PREFIX = "https://huggingface-hf-discover.hf.space"
HF_SOURCE = f"{SPACES_URL_PREFIX}/search"
DEFAULT_BASE_URL = SPACES_URL_PREFIX
MCP_SERVER_TAG = "mcp-server"

SpaceResultKind = Literal["all", "skill", "space", "mcp"]
KIND_MEDIA_TYPES: dict[str, tuple[str, ...]] = {
    "skill": AGENT_SKILLS_MEDIA_TYPES,
    "mcp": (MCP_SERVER_MEDIA_TYPE,),
    "space": (HF_SPACE_MEDIA_TYPE,),
}


def filter_for_kind(kind: SpaceResultKind) -> dict[str, list[str]]:
    if kind == "all":
        return {}
    return {"type": list(KIND_MEDIA_TYPES[kind])}


def _parse_q_value(params: list[str]) -> float:
    for param in params:
        if param.lower().startswith("q="):
            try:
                q = float(param[2:].strip())
            except ValueError:
                return 0.0
            return q if 0.0 <= q <= 1.0 else 0.0
    return 1.0


def _range_specificity(media_range: str, media_type: str) -> int:
    if media_range == media_type:
        return 2
    if media_range == f"{media_type.split('/', 1)[0]}/*":
        return 1
    if media_range == "*/*":
        return 0
    return -1


def _accept_quality(accept: str, media_type: str) -> float:
    best_spec = -1
    best_q = -1.0
    for raw_item in accept.split(","):
        parts = [part.strip() for part in raw_item.split(";") if part.strip()]
        if not parts:
            continue
        spec = _range_specificity(parts[0].lower(), media_type)
        if spec < 0:
            continue
        q = _parse_q_value(parts[1:])
        if spec > best_spec or (spec == best_spec and q > best_q):
            best_spec, best_q = spec, q
    return best_q


def negotiate_skill_media_type(accept: str | None) -> str | None:
    if accept is None or not accept.strip():
        return f"{AGENT_SKILLS_MD_MEDIA_TYPE}; charset=utf-8"
    skill_q = _accept_quality(accept, AGENT_SKILLS_MD_MEDIA_TYPE)
    md_q = _accept_quality(accept, "text/markdown")
    if skill_q <= 0.0 and md_q <= 0.0:
        return None
    if md_q > skill_q:
        return "text/markdown; charset=utf-8"
    return f"{AGENT_SKILLS_MD_MEDIA_TYPE}; charset=utf-8"


class SpaceRuntimeLike(Protocol):
    @property
    def stage(self) -> str | None: ...


class SpaceSearchResultLike(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def author(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def host(self) -> str | None: ...

    @property
    def subdomain(self) -> str | None: ...

    @property
    def emoji(self) -> str | None: ...

    @property
    def sdk(self) -> str | None: ...

    @property
    def likes(self) -> int: ...

    @property
    def private(self) -> bool: ...

    @property
    def tags(self) -> list[str] | None: ...

    @property
    def runtime(self) -> SpaceRuntimeLike | None: ...

    @property
    def ai_short_description(self) -> str | None: ...

    @property
    def ai_category(self) -> str | None: ...

    @property
    def semantic_relevancy_score(self) -> float | None: ...

    @property
    def trending_score(self) -> int | None: ...


class SpaceSearcher(Protocol):
    def search_spaces(
        self,
        query: str,
        *,
        filter: str | Iterable[str] | None = None,
        sdk: str | list[str] | None = None,
        include_non_running: bool = False,
        token: bool | str | None = None,
        agents: bool = True,
    ) -> Iterable[SpaceSearchResultLike]: ...


class SpaceLister(Protocol):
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
    ) -> SpaceListPage: ...


def hf_space_url(space_id: str) -> str:
    return f"https://huggingface.co/spaces/{space_id}"


def hf_space_agents_md_url(space_id: str) -> str:
    split_space_id(space_id)
    return f"{hf_space_url(space_id)}/agents.md"


def hf_space_app_url(space_id: str) -> str:
    slug = space_id.replace("/", "-").replace("_", "-").replace(".", "-").lower()
    return f"https://{slug}.hf.space"


def hf_space_mcp_url(space_id: str, *, app_url: str | None = None) -> str:
    return f"{(app_url or hf_space_app_url(space_id)).rstrip('/')}/gradio_api/mcp/"


def hf_space_identifier(space_id: str) -> str:
    return f"urn:air:huggingface.co:spaces/{space_id}:space"


def hf_space_skill_identifier(space_id: str) -> str:
    return f"urn:air:huggingface.co:spaces/{space_id}:skill"


def hf_space_mcp_identifier(space_id: str) -> str:
    return f"urn:air:huggingface.co:spaces/{space_id}:mcp"


def split_space_id(space_id: str) -> tuple[str, str]:
    owner, separator, name = space_id.partition("/")
    if not separator or not owner or not name:
        raise ValueError(f"Invalid Hugging Face Space id: {space_id!r}")
    return owner, name


def skill_name_for_space(space_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", space_id.lower()).strip("-")
    return f"hf-space-{slug}"


def skill_url_for_space(space_id: str, *, base_url: str = DEFAULT_BASE_URL) -> str:
    owner, name = split_space_id(space_id)
    base = base_url.rstrip("/")
    return f"{base}/skills/huggingface/{quote(owner, safe='')}/{quote(name, safe='')}/SKILL.md"


def mcp_server_json_url_for_space(space_id: str, *, base_url: str = DEFAULT_BASE_URL) -> str:
    owner, name = split_space_id(space_id)
    base = base_url.rstrip("/")
    return f"{base}/mcp/huggingface/{quote(owner, safe='')}/{quote(name, safe='')}/server.json"


def _space_tags(space: SpaceSearchResultLike) -> list[str]:
    tags = ["huggingface", "space"]
    if space.sdk is not None and space.sdk:
        tags.append(space.sdk)
    if space.ai_category is not None and space.ai_category:
        tags.append(space.ai_category)
    tags.extend(space.tags or [])
    return list(dict.fromkeys(tags))


def _score(space: SpaceSearchResultLike) -> int:
    if space.semantic_relevancy_score is None:
        return 0
    return round(min(100.0, max(0.0, space.semantic_relevancy_score * 100)))


def _runtime_stage(space: SpaceSearchResultLike) -> str | None:
    return space.runtime.stage if space.runtime is not None else None


def _is_running_space(space: SpaceSearchResultLike) -> bool:
    return _runtime_stage(space) == "RUNNING"


def is_mcp_space(space: SpaceSearchResultLike) -> bool:
    return MCP_SERVER_TAG in (space.tags or [])


def _runtime_domain(space: SpaceSearchResultLike) -> str | None:
    domains: object = None
    if space.runtime is None:
        return None
    raw = getattr(space.runtime, "raw", None)
    if isinstance(raw, dict):
        domains = raw.get("domains")
    if not isinstance(domains, list):
        return None
    domain_values = (domain.get("domain") for domain in domains if isinstance(domain, dict))
    return next((value for value in domain_values if isinstance(value, str) and value), None)


def _host_url(host: str) -> str:
    if host.startswith(("http://", "https://")):
        return host.rstrip("/")
    return f"https://{host.rstrip('/')}"


def _subdomain_url(subdomain: str, *, sdk: str | None) -> str:
    host = subdomain.rstrip("/")
    if host.endswith(".hf.space"):
        return f"https://{host}"
    if sdk == "static" and host and "." not in host:
        return f"https://{host}.static.hf.space"
    return f"https://{host}.hf.space"


def _space_app_url(space: SpaceSearchResultLike) -> str:
    domain = _runtime_domain(space)
    if domain is not None:
        return f"https://{domain}"
    if space.host is not None:
        return _host_url(space.host)
    if space.subdomain is not None:
        return _subdomain_url(space.subdomain, sdk=space.sdk)
    return hf_space_app_url(space.id)


def _space_optional_timestamp(space: SpaceSearchResultLike, attr: str) -> str | None:
    value = getattr(space, attr, None)
    return value if isinstance(value, str) and value.strip() else None


def _space_metadata(space: SpaceSearchResultLike) -> dict[str, object]:
    meta: dict[str, object] = {
        "spaceId": space.id,
        "author": space.author,
        "emoji": space.emoji,
        "sdk": space.sdk,
        "hubUrl": hf_space_url(space.id),
        "agentsMdUrl": hf_space_agents_md_url(space.id),
        "appUrl": _space_app_url(space),
        "category": space.ai_category,
        "likes": space.likes,
        "private": space.private,
        "runtimeStage": _runtime_stage(space),
        "trendingScore": space.trending_score,
    }
    created_at = _space_optional_timestamp(space, "created_at")
    if created_at is not None:
        meta["createdAt"] = created_at
    return meta


def space_to_space_result(
    space: SpaceSearchResultLike,
    *,
    base_url: str = DEFAULT_BASE_URL,
) -> SearchResult:
    return SearchResult(
        identifier=hf_space_identifier(space.id),
        displayName=space.title or space.id,
        type=HF_SPACE_MEDIA_TYPE,
        data=_space_metadata(space),
        description=space.ai_short_description,
        tags=_space_tags(space),
        updatedAt=_space_optional_timestamp(space, "updated_at"),
        metadata={"sourceType": "huggingface-space"},
        score=_score(space),
        source=f"{base_url.rstrip('/')}/search",
    )


def space_to_skill_result(
    space: SpaceSearchResultLike,
    *,
    base_url: str = DEFAULT_BASE_URL,
) -> SearchResult:
    return SearchResult(
        identifier=hf_space_skill_identifier(space.id),
        displayName=space.title or space.id,
        type=AGENT_SKILLS_MD_MEDIA_TYPE,
        url=skill_url_for_space(space.id, base_url=base_url),
        description=space.ai_short_description,
        tags=_space_tags(space),
        updatedAt=_space_optional_timestamp(space, "updated_at"),
        metadata={
            "sourceType": "huggingface-space",
            **_space_metadata(space),
        },
        score=_score(space),
        source=f"{base_url.rstrip('/')}/search",
    )


def space_to_mcp_result(
    space: SpaceSearchResultLike,
    *,
    base_url: str = DEFAULT_BASE_URL,
) -> SearchResult:
    return SearchResult(
        identifier=hf_space_mcp_identifier(space.id),
        displayName=f"{space.title or space.id} MCP Server",
        type=MCP_SERVER_MEDIA_TYPE,
        url=mcp_server_json_url_for_space(space.id, base_url=base_url),
        description=space.ai_short_description,
        tags=_space_tags(space),
        updatedAt=_space_optional_timestamp(space, "updated_at"),
        metadata={
            "sourceType": "huggingface-space",
            **_space_metadata(space),
            "mcpUrl": hf_space_mcp_url(space.id, app_url=_space_app_url(space)),
        },
        score=_score(space),
        source=f"{base_url.rstrip('/')}/search",
    )


def space_to_search_result(
    space: SpaceSearchResultLike,
    *,
    kind: SpaceResultKind = "skill",
    base_url: str = DEFAULT_BASE_URL,
) -> SearchResult:
    if kind == "space":
        return space_to_space_result(space, base_url=base_url)
    if kind == "mcp":
        return space_to_mcp_result(space, base_url=base_url)
    return space_to_skill_result(space, base_url=base_url)


def _filters_for_kind(filters: list[str] | None, kind: SpaceResultKind) -> list[str] | None:
    if kind != "mcp":
        return filters
    if filters is None:
        return [MCP_SERVER_TAG]
    if MCP_SERVER_TAG in filters:
        return filters
    return [*filters, MCP_SERVER_TAG]


def is_running_space(space: SpaceSearchResultLike) -> bool:
    return _is_running_space(space)


def _results_for_space(
    space: SpaceSearchResultLike,
    *,
    kind: SpaceResultKind,
    base_url: str,
) -> list[SearchResult]:
    if kind == "all":
        results = [space_to_skill_result(space, base_url=base_url)]
        if is_mcp_space(space):
            results.append(space_to_mcp_result(space, base_url=base_url))
        return results
    if kind == "mcp" and not is_mcp_space(space):
        return []
    return [space_to_search_result(space, kind=kind, base_url=base_url)]


def search_result_to_catalog_entry(result: SearchResult) -> CatalogEntry:
    """Convert a SearchResult to a CatalogEntry (stripping score and source)."""
    data = result.model_dump(by_alias=True, exclude={"score", "source"})
    return CatalogEntry.model_validate(data)


def catalog_entries_for_space(
    space: SpaceSearchResultLike,
    *,
    kind: SpaceResultKind,
    base_url: str,
) -> list[CatalogEntry]:
    """Generate ARD CatalogEntry items for a Space using the same converters as search."""
    return [
        search_result_to_catalog_entry(item)
        for item in _results_for_space(space, kind=kind, base_url=base_url)
    ]


def search_hf_spaces(
    query: str,
    *,
    limit: int = 10,
    sdk: list[str] | None = None,
    filters: list[str] | None = None,
    include_non_running: bool = False,
    token: bool | str | None = None,
    searcher: SpaceSearcher | None = None,
    kind: SpaceResultKind = "skill",
    base_url: str = DEFAULT_BASE_URL,
) -> list[SearchResult]:
    api = searcher or HfSemanticSpaceSearcher()
    results = api.search_spaces(
        query=query,
        filter=_filters_for_kind(filters, kind),
        sdk=sdk,
        include_non_running=include_non_running,
        token=token,
        agents=True,
    )
    running_results = (space for space in results if _is_running_space(space))
    search_results = itertools.chain.from_iterable(
        _results_for_space(space, kind=kind, base_url=base_url) for space in running_results
    )
    return list(itertools.islice(search_results, limit))


def _yaml_string(value: str) -> str:
    return json.dumps(value)


def build_space_skill_markdown(
    *,
    space_id: str,
    agents_md: str,
    title: str | None = None,
    description: str | None = None,
) -> str:
    skill_name = skill_name_for_space(space_id)
    skill_description = description or f"Use the Hugging Face Space {space_id}."
    heading = title or space_id

    return f"""---
name: {_yaml_string(skill_name)}
description: {_yaml_string(skill_description)}
metadata:
  source: huggingface-space
  spaceId: {_yaml_string(space_id)}
  hubUrl: {hf_space_url(space_id)}
  agentsMdUrl: {hf_space_agents_md_url(space_id)}
  appUrl: {hf_space_app_url(space_id)}
---

# Hugging Face Space: {heading}

Use this skill when the user wants to use the Hugging Face Space `{space_id}`.

- Space page: {hf_space_url(space_id)}
- App URL: {hf_space_app_url(space_id)}
- Source instructions: {hf_space_agents_md_url(space_id)}

## Space agent instructions

{agents_md.strip()}
"""


class SpaceCardLike(SpaceSearchResultLike, Protocol):
    @property
    def card_data(self) -> dict[str, object]: ...


def _non_empty_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def _server_json_description(space: SpaceCardLike) -> str:
    return (
        _non_empty_text(space.ai_short_description)
        or _non_empty_text(space.card_data.get("short_description"))
        or f"MCP server exposed by the Hugging Face Space {space.id}."
    )


def truncate_server_card_text(value: str) -> str:
    cleaned = " ".join(value.split())
    if len(cleaned) <= SERVER_CARD_MAX_TEXT_LENGTH:
        return cleaned
    return f"{cleaned[: SERVER_CARD_MAX_TEXT_LENGTH - 1].rstrip()}…"


def build_space_mcp_server_json(space: SpaceCardLike) -> dict[str, object]:
    card_data = space.card_data
    app_url = _space_app_url(space)
    title = (
        _non_empty_text(card_data.get("title"))
        or _non_empty_text(space.title)
        or f"{space.id} MCP Server"
    )
    space_meta: dict[str, object] = {
        "source": "huggingface-space",
        "spaceId": space.id,
        "hubUrl": hf_space_url(space.id),
        "appUrl": app_url,
        "sdk": space.sdk,
        "tags": space.tags or [],
        "runtimeStage": _runtime_stage(space),
    }
    license_name = _non_empty_text(card_data.get("license"))
    sdk_version = _non_empty_text(card_data.get("sdk_version"))
    if license_name is not None:
        space_meta["license"] = license_name
    if sdk_version is not None:
        space_meta["sdkVersion"] = sdk_version
    return {
        "$schema": MCP_SERVER_SCHEMA_URL,
        "name": f"huggingface.co/{skill_name_for_space(space.id)}",
        "title": truncate_server_card_text(title),
        "description": truncate_server_card_text(_server_json_description(space)),
        "version": "1.0.0",
        "remotes": [
            {
                "type": "streamable-http",
                "url": hf_space_mcp_url(space.id, app_url=app_url),
            }
        ],
        "websiteUrl": hf_space_url(space.id),
        "_meta": {"huggingface.co/space": space_meta},
    }
