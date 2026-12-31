from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

from discover.errors import ArdHttpError

if TYPE_CHECKING:
    from collections.abc import Iterable

HF_ENDPOINT = "https://huggingface.co"
SEMANTIC_SEARCH_PATH = "/api/spaces/semantic-search"
MAX_SEMANTIC_QUERY_LENGTH = 250
SPACES_LIST_PATH = "/api/spaces"
USER_AGENT = "discover/0.1"
_SPACES_LIST_EXPAND_FIELDS: tuple[str, ...] = (
    "author",
    "cardData",
    "createdAt",
    "lastModified",
    "likes",
    "private",
    "runtime",
    "sdk",
    "subdomain",
    "tags",
)
_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*[^,]*\brel="next"', re.IGNORECASE)


@dataclass
class SpaceRuntime:
    stage: str | None
    raw: dict[str, object]


@dataclass(frozen=True)
class SpaceListPage:
    spaces: list[SpaceSearchResult]
    next_cursor: str | None = None


def parse_next_cursor_from_link_header(link_header: str | None) -> str | None:
    """Extract only the opaque `cursor` query parameter from a Hub Link rel="next" header."""
    if link_header is None or not link_header:
        return None
    match = _LINK_NEXT_RE.search(link_header)
    if match is None:
        return None
    next_url = match.group(1).strip()
    query = parse_qs(urlsplit(next_url).query)
    cursors = query.get("cursor")
    if cursors is None or not cursors or not cursors[0]:
        return None
    return cursors[0]


class SpaceSearchResult:
    def __init__(self, data: dict[str, object]) -> None:
        runtime = data.get("runtime")
        runtime_data = cast("dict[str, object]", runtime) if isinstance(runtime, dict) else None
        card = data.get("cardData")
        card_data = cast("dict[str, object]", card) if isinstance(card, dict) else {}
        self.id = _string(data.get("id"))
        self.author = _string(data.get("author"))
        self.title = _string(data.get("title")) or _string(card_data.get("title"))
        self.host = _optional_string(data.get("host"))
        self.subdomain = _optional_string(data.get("subdomain"))
        self.emoji = _optional_string(data.get("emoji")) or _optional_string(card_data.get("emoji"))
        self.sdk = _optional_string(data.get("sdk"))
        self.likes = _integer(data.get("likes"))
        self.private = data.get("private") is True
        self.tags = _string_list(data.get("tags"))
        self.runtime = (
            SpaceRuntime(stage=_optional_string(runtime_data.get("stage")), raw=runtime_data)
            if runtime_data is not None
            else None
        )
        self.ai_short_description = _optional_string(
            data.get("ai_short_description")
        ) or _optional_string(card_data.get("short_description"))
        self.ai_category = _optional_string(data.get("ai_category"))
        self.semantic_relevancy_score = _optional_float(data.get("semanticRelevancyScore"))
        self.trending_score = _optional_integer(data.get("trendingScore"))
        self.created_at = _optional_string(data.get("createdAt"))
        self.updated_at = _optional_string(data.get("lastModified"))


def _validate_semantic_query(query: str) -> None:
    if len(query) > MAX_SEMANTIC_QUERY_LENGTH:
        raise ArdHttpError(
            400,
            f"Spaces search accepts at most {MAX_SEMANTIC_QUERY_LENGTH} characters per query.",
        )


class HfSemanticSpaceSearcher:
    def __init__(self, *, endpoint: str = HF_ENDPOINT) -> None:
        self.endpoint = endpoint.rstrip("/")

    def search_spaces(
        self,
        query: str,
        *,
        filter: str | Iterable[str] | None = None,
        sdk: str | list[str] | None = None,
        include_non_running: bool = False,
        token: bool | str | None = None,
        agents: bool = True,
    ) -> list[SpaceSearchResult]:
        _validate_semantic_query(query)
        params: dict[str, object] = {"q": query}
        if filter is not None:
            params["filter"] = filter
        if sdk is not None:
            params["sdk"] = sdk
        if include_non_running:
            params["includeNonRunning"] = "true"
        if agents:
            params["agents"] = "true"

        url = f"{self.endpoint}{SEMANTIC_SEARCH_PATH}?{urlencode(params, doseq=True)}"
        headers = {"User-Agent": USER_AGENT}
        if isinstance(token, str):
            headers["Authorization"] = f"Bearer {token}"

        request = Request(url, headers=headers)  # noqa: S310 - public HF API endpoint
        with urlopen(request, timeout=30) as response:  # noqa: S310 - public HF API endpoint
            data = json.loads(response.read().decode("utf-8"))

        if not isinstance(data, list):
            return []
        return [SpaceSearchResult(item) for item in data if isinstance(item, dict)]


class HfSpaceLister:
    """Cursor-paginated client for the Hugging Face Hub `/api/spaces` listing endpoint."""

    def __init__(self, *, endpoint: str = HF_ENDPOINT) -> None:
        self.endpoint = endpoint.rstrip("/")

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
        params = _spaces_list_params(
            limit=limit,
            cursor=cursor,
            search=search,
            author=author,
            filter=filter,
            sort=sort,
            direction=direction,
        )
        url = f"{self.endpoint}{SPACES_LIST_PATH}?{urlencode(params)}"
        headers = {"User-Agent": USER_AGENT}
        if isinstance(token, str):
            headers["Authorization"] = f"Bearer {token}"

        request = Request(url, headers=headers)  # noqa: S310 - public HF API endpoint
        with urlopen(request, timeout=30) as response:  # noqa: S310 - public HF API endpoint
            next_cursor = parse_next_cursor_from_link_header(response.headers.get("Link"))
            data = json.loads(response.read().decode("utf-8"))

        if not isinstance(data, list):
            return SpaceListPage(spaces=[], next_cursor=None)
        spaces = [SpaceSearchResult(item) for item in data if isinstance(item, dict)]
        return SpaceListPage(spaces=spaces, next_cursor=next_cursor)


def _spaces_list_params(
    *,
    limit: int,
    cursor: str | None,
    search: str | None,
    author: str | None,
    filter: str | Iterable[str] | None,
    sort: str | None,
    direction: int | None,
) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = [("limit", str(limit))]
    params.extend(("expand[]", field_name) for field_name in _SPACES_LIST_EXPAND_FIELDS)
    optional_fields = (
        ("cursor", cursor),
        ("search", search),
        ("author", author),
        ("sort", sort),
        ("direction", str(direction) if direction is not None else None),
    )
    params.extend((key, val) for key, val in optional_fields if val is not None and val)
    if isinstance(filter, str):
        params.append(("filter", filter))
    elif filter is not None:
        params.extend(("filter", item) for item in filter)
    return params


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _integer(value: object) -> int:
    return value if isinstance(value, int) else 0


def _optional_integer(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _optional_float(value: object) -> float | None:
    if isinstance(value, int | float):
        return float(value)
    return None


def _string_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, str)]
