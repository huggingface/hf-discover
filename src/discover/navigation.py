from __future__ import annotations

import json
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, build_opener
from urllib.request import Request as UrlRequest

from pydantic import ValidationError
from typing_extensions import override

from discover.filters import (
    CompiledFilterClause,
    UnsupportedJsonLdContextError,
    canonical_media_type,
    compile_query_filters,
    matches_compiled_filters,
)
from discover.hf_spaces import SpaceResultKind, filter_for_kind
from discover.models import (
    AiCatalogEntry,
    CatalogEntry,
    CatalogSearchResult,
    JsonLdContext,
    NavigationSearchResponse,
    RegistryReferral,
    RemoteListResponse,
    RemoteSearchResponse,
    RemoteSearchResult,
    SearchQuery,
    SearchRequest,
    check_publisher_authority_binding,
    synthesize_display_name,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

AI_CATALOG_MEDIA_TYPES = ("application/ai-catalog+json", "application/ai-catalog")
AI_REGISTRY_MEDIA_TYPES = ("application/ai-registry+json", "application/ai-registry")
MANIFEST_ACCEPT_HEADER = "application/ld+json, application/ai-catalog+json, application/json"
PAGE_ACCEPT_HEADER = (
    "text/html, application/ld+json;q=0.9, application/ai-catalog+json;q=0.9, "
    "application/json;q=0.8"
)
NavigationStatus = Literal["ok", "warning", "error", "skipped"]
MAX_RESPONSE_BYTES = 2_000_000
JSON_MANIFEST_MEDIA_TYPES = frozenset(
    {"application/json", "application/ld+json", *AI_CATALOG_MEDIA_TYPES}
)
SUPPORTED_AI_CATALOG_MAJORS = frozenset({0, 1})

ManifestEntry = CatalogEntry | AiCatalogEntry


@dataclass(frozen=True)
class DiscoveredResource:
    kind: Literal["catalog", "registry"]
    url: str
    status: NavigationStatus = "ok"
    detail: str = ""


@dataclass(frozen=True)
class ParsedSearchResponse:
    response: RemoteSearchResponse
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedManifest:
    entries: list[ManifestEntry]
    warnings: tuple[str, ...] = ()


@dataclass
class NavigationReport:
    response: NavigationSearchResponse
    discovered: list[DiscoveredResource] = field(default_factory=list)

    def model_dump(self) -> dict[str, object]:
        return {
            "discovered": [resource.__dict__ for resource in self.discovered],
            **self.response.model_dump(by_alias=True, exclude_none=True, exclude_defaults=True),
        }

    def model_dump_json(self) -> str:
        return json.dumps(self.model_dump(), ensure_ascii=False)


class _OriginScopedRedirectHandler(HTTPRedirectHandler):
    @override
    def redirect_request(
        self,
        req: UrlRequest,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> UrlRequest | None:
        old_origin = _url_origin(req.full_url)
        try:
            new_origin = _url_origin(newurl)
        except ValueError as exc:
            raise URLError(f"Refusing redirect to non-http(s) URL: {newurl}") from exc
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and new_origin != old_origin:
            redirected.remove_header("Authorization")
        return redirected


class _HtmlDiscoveryParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ard_links: list[str] = []
        self.ai_catalog_links: list[str] = []
        self.jsonld_blocks: list[str] = []
        self._in_jsonld = False
        self._current_block: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {key: value or "" for key, value in attrs}
        if tag == "link":
            self._handle_link_tag(attr_map)
        elif tag == "script" and _is_jsonld_type(attr_map.get("type", "")):
            self._in_jsonld = True
            self._current_block = []

    @override
    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._current_block.append(data)

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            content = "".join(self._current_block).strip()
            if content:
                self.jsonld_blocks.append(content)
            self._current_block = []

    def _handle_link_tag(self, attr_map: dict[str, str]) -> None:
        href = attr_map.get("href", "").strip()
        if not href:
            return
        rels = {token.lower() for token in attr_map.get("rel", "").split()}
        if "ard" in rels:
            self.ard_links.append(href)
        if "ai-catalog" in rels:
            self.ai_catalog_links.append(href)


def _is_jsonld_type(media_type: str) -> bool:
    return media_type.split(";", 1)[0].strip().lower() == "application/ld+json"


def _url_origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must be an absolute http(s) URL")
    return parsed.scheme.lower(), parsed.netloc.lower()


def well_known_url(url: str, filename: str) -> str:
    scheme, netloc = _url_origin(url)
    return f"{scheme}://{netloc}/.well-known/{filename}"


def registry_search_url(registry_base_url: str) -> str:
    """Append `/search` to a manifest/catalog registry base URL path per ARD v0.91 §5.3."""
    _url_origin(registry_base_url)
    parts = urlsplit(registry_base_url)
    search_path = f"{parts.path.rstrip('/')}/search"
    return urlunsplit((parts.scheme, parts.netloc, search_path, parts.query, parts.fragment))


def _split_quoted(text: str, delimiter: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    in_quotes = False
    in_angle = False
    escaped = False
    for char in text:
        if not escaped and not in_quotes and not in_angle and char == delimiter:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
        if escaped:
            escaped = False
        elif in_quotes and char == "\\":
            escaped = True
        elif char == '"':
            in_quotes = not in_quotes
        elif not in_quotes and char in "<>":
            in_angle = char == "<"
    parts.append("".join(current))
    return parts


def _unquote_param_value(raw: str) -> str:
    stripped = raw.strip()
    min_quoted_len = 2
    if len(stripped) >= min_quoted_len and stripped[0] == '"' and stripped[-1] == '"':
        inner = stripped[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return stripped


def _parse_link_item(item: str, base_url: str) -> tuple[str | None, set[str]]:
    segments = _split_quoted(item.strip(), ";")
    target = segments[0].strip()
    if not (target.startswith("<") and target.endswith(">")):
        return None, set()
    uri = target[1:-1].strip()
    if not uri:
        return None, set()
    rels: set[str] = set()
    for param in segments[1:]:
        name, sep, value = param.partition("=")
        if sep and name.strip().lower() == "rel":
            rels.update(token.lower() for token in _unquote_param_value(value).split())
    return urljoin(base_url, uri), rels


def parse_link_headers(headers: Iterable[str], base_url: str) -> tuple[list[str], list[str]]:
    ard_urls: list[str] = []
    ai_catalog_urls: list[str] = []
    for header in headers:
        for item in _split_quoted(header, ","):
            resolved, rels = _parse_link_item(item, base_url)
            if resolved is None:
                continue
            if "ard" in rels:
                ard_urls.append(resolved)
            if "ai-catalog" in rels:
                ai_catalog_urls.append(resolved)
    return ard_urls, ai_catalog_urls


def _parse_ai_catalog_major(spec_version: object) -> int | None:
    if not isinstance(spec_version, str):
        return None
    expected_parts = 2
    parts = spec_version.split(".")
    if len(parts) != expected_parts or not all(part.isascii() and part.isdigit() for part in parts):
        return None
    return int(parts[0])


def _short_validation_reason(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "validation error"
    first = errors[0]
    loc = ".".join(str(part) for part in first.get("loc", ()))
    msg = str(first.get("msg", "invalid"))
    return f"{loc}: {msg}" if loc else msg


def _validate_manifest_entries(
    raw_entries: list[Any],
    *,
    is_ai_catalog: bool,
) -> ParsedManifest:
    entries: list[ManifestEntry] = []
    warnings: list[str] = []
    for index, item in enumerate(raw_entries):
        try:
            if is_ai_catalog:
                entries.append(AiCatalogEntry.model_validate(item))
            else:
                entries.append(CatalogEntry.model_validate(item))
        except ValidationError as exc:
            warnings.append(f"skipped invalid entry [{index}]: {_short_validation_reason(exc)}")
    return ParsedManifest(entries=entries, warnings=tuple(warnings))


def parse_manifest_payload(
    payload: object,
    *,
    is_ai_catalog: bool,
) -> ParsedManifest:
    if not isinstance(payload, dict):
        raise ValueError("manifest must be a JSON object with an `entries` list")
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise ValueError("manifest must be a JSON object with an `entries` list")
    if is_ai_catalog:
        spec_version = payload.get("specVersion")
        if _parse_ai_catalog_major(spec_version) not in SUPPORTED_AI_CATALOG_MAJORS:
            raise ValueError(f"unsupported AI Catalog specVersion: {spec_version!r}")
    return _validate_manifest_entries(raw_entries, is_ai_catalog=is_ai_catalog)


def _parse_manifest_payload(
    payload: object,
    *,
    is_ai_catalog: bool,
) -> list[ManifestEntry]:
    return parse_manifest_payload(payload, is_ai_catalog=is_ai_catalog).entries


def _parse_search_results(raw_results: list[Any]) -> tuple[list[RemoteSearchResult], list[str]]:
    results: list[RemoteSearchResult] = []
    warnings: list[str] = []
    for index, item in enumerate(raw_results):
        try:
            results.append(RemoteSearchResult.model_validate(item))
        except ValidationError as exc:
            warnings.append(f"skipped invalid result [{index}]: {_short_validation_reason(exc)}")
    return results, warnings


def _parse_search_referrals(raw_referrals: object) -> tuple[list[RegistryReferral], list[str]]:
    if raw_referrals is None:
        return [], []
    if not isinstance(raw_referrals, list):
        return [], ["skipped invalid referrals field: expected a list"]
    referrals: list[RegistryReferral] = []
    warnings: list[str] = []
    for index, item in enumerate(raw_referrals):
        try:
            referrals.append(RegistryReferral.model_validate(item))
        except ValidationError as exc:
            warnings.append(f"skipped invalid referral [{index}]: {_short_validation_reason(exc)}")
    return referrals, warnings


def parse_remote_search_response(raw_body: str) -> ParsedSearchResponse:
    """Validate an ARD SearchResponse envelope item-by-item, keeping valid items."""
    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise ValueError(f"invalid JSON search response: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ValueError("search response must be a JSON object with a `results` list")

    results, result_warnings = _parse_search_results(payload["results"])
    referrals, referral_warnings = _parse_search_referrals(payload.get("referrals"))
    warnings = [*result_warnings, *referral_warnings]

    raw_page_token = payload.get("pageToken")
    page_token = raw_page_token if isinstance(raw_page_token, str) else None
    if raw_page_token is not None and page_token is None:
        warnings.append("ignored non-string pageToken")

    return ParsedSearchResponse(
        response=RemoteSearchResponse(
            results=results,
            referrals=referrals,
            pageToken=page_token,
        ),
        warnings=tuple(warnings),
    )


def _merge_jsonld_contexts(parent: object, child: object) -> list[object]:
    parent_items = parent if isinstance(parent, list) else [parent]
    child_items = child if isinstance(child, list) else [child]
    return [*parent_items, *child_items]


def _with_parent_context(item: object, parent_context: object) -> object:
    if parent_context is None or not isinstance(item, dict):
        return item
    child_context = item.get("@context")
    if child_context is None:
        return {"@context": parent_context, **item}
    return {**item, "@context": _merge_jsonld_contexts(parent_context, child_context)}


def extract_jsonld_entries(blocks: Iterable[str]) -> ParsedManifest:
    entries: list[ManifestEntry] = []
    warnings: list[str] = []
    for block in blocks:
        try:
            parsed = json.loads(block)
        except ValueError:
            continue
        if isinstance(parsed, list):
            result = _validate_manifest_entries(parsed, is_ai_catalog=False)
        elif isinstance(parsed, dict):
            parent_context = parsed.get("@context")
            graph = parsed.get("@graph")
            if isinstance(graph, list):
                candidates = [_with_parent_context(node, parent_context) for node in graph]
                result = _validate_manifest_entries(candidates, is_ai_catalog=False)
            else:
                result = _validate_manifest_entries([parsed], is_ai_catalog=False)
        else:
            continue
        entries.extend(result.entries)
        warnings.extend(result.warnings)
    return ParsedManifest(entries=entries, warnings=tuple(warnings))


def _extract_jsonld_entries(blocks: Iterable[str]) -> list[ManifestEntry]:
    return extract_jsonld_entries(blocks).entries


def open_guarded_url(request: UrlRequest, *, timeout: float) -> Any:
    opener = build_opener(_OriginScopedRedirectHandler())
    return opener.open(request, timeout=timeout)


def read_bounded_bytes(response: Any, max_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    body = response.read(max_bytes + 1)
    if not isinstance(body, bytes):
        raise TypeError(f"expected bytes from response.read(), got {type(body).__name__}")
    if len(body) > max_bytes:
        raise ValueError(f"response exceeds {max_bytes} bytes")
    return body


def _request_headers(
    url: str,
    *,
    accept: str,
    content_type: str | None = None,
    token: str | None = None,
    auth_origin: tuple[str, str] | None = None,
) -> dict[str, str]:
    origin = _url_origin(url)
    headers = {"Accept": accept, "User-Agent": "discover/0.1"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    if token is not None and auth_origin is not None and origin == auth_origin:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_json(
    url: str,
    *,
    timeout: float,
    accept: str = MANIFEST_ACCEPT_HEADER,
    token: str | None = None,
    auth_origin: tuple[str, str] | None = None,
) -> tuple[dict[str, Any], str, str]:
    request = UrlRequest(  # noqa: S310 - validated http(s) URL.
        url,
        headers=_request_headers(url, accept=accept, token=token, auth_origin=auth_origin),
    )
    with open_guarded_url(request, timeout=timeout) as response:
        final_url = response.geturl()
        content_type = response.headers.get_content_type()
        body = read_bounded_bytes(response)
    value = json.loads(body.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value, final_url, content_type


@dataclass
class _PageDiscovery:
    final_url: str
    direct_entries: list[ManifestEntry] | None = None
    direct_warnings: tuple[str, ...] = ()
    http_ard_urls: list[str] = field(default_factory=list)
    html_ard_urls: list[str] = field(default_factory=list)
    inline_entries: list[ManifestEntry] = field(default_factory=list)
    inline_warnings: tuple[str, ...] = ()
    http_ai_urls: list[str] = field(default_factory=list)
    html_ai_urls: list[str] = field(default_factory=list)


def _discover_from_target(
    url: str,
    *,
    timeout: float,
    token: str | None = None,
    auth_origin: tuple[str, str] | None = None,
) -> _PageDiscovery:
    request = UrlRequest(  # noqa: S310 - validated http(s) URL.
        url,
        headers=_request_headers(
            url,
            accept=PAGE_ACCEPT_HEADER,
            token=token,
            auth_origin=auth_origin,
        ),
    )
    try:
        with open_guarded_url(request, timeout=timeout) as response:
            final_url = response.geturl()
            link_headers = response.headers.get_all("Link") or []
            content_type = response.headers.get_content_type()
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except OSError:
        return _PageDiscovery(final_url=url)

    http_ard_urls, http_ai_urls = parse_link_headers(link_headers, final_url)
    discovery = _PageDiscovery(
        final_url=final_url,
        http_ard_urls=http_ard_urls,
        http_ai_urls=http_ai_urls,
    )
    if len(body) > MAX_RESPONSE_BYTES:
        return discovery

    if content_type in {"text/html", "application/xhtml+xml"}:
        parser = _HtmlDiscoveryParser()
        parser.feed(body.decode("utf-8", errors="replace"))
        discovery.html_ard_urls = [urljoin(final_url, href) for href in parser.ard_links]
        discovery.html_ai_urls = [urljoin(final_url, href) for href in parser.ai_catalog_links]
        parsed_inline = extract_jsonld_entries(parser.jsonld_blocks)
        discovery.inline_entries = parsed_inline.entries
        discovery.inline_warnings = parsed_inline.warnings
    elif content_type in JSON_MANIFEST_MEDIA_TYPES:
        try:
            payload = json.loads(body.decode("utf-8"))
            is_ai = content_type in AI_CATALOG_MEDIA_TYPES
            parsed_direct = parse_manifest_payload(payload, is_ai_catalog=is_ai)
            discovery.direct_entries = parsed_direct.entries
            discovery.direct_warnings = parsed_direct.warnings
        except ValueError:
            pass
    return discovery


def search_registry_with_diagnostics(
    search_url: str,
    request_body: SearchRequest,
    *,
    timeout: float,
    token: str | None = None,
    auth_origin: tuple[str, str] | None = None,
) -> ParsedSearchResponse:
    request = UrlRequest(  # noqa: S310 - validated http(s) URL.
        search_url,
        data=request_body.model_dump_json(
            by_alias=True,
            exclude_none=True,
            exclude_defaults=True,
        ).encode("utf-8"),
        headers=_request_headers(
            search_url,
            accept="application/json",
            content_type="application/json",
            token=token,
            auth_origin=auth_origin,
        ),
        method="POST",
    )
    with open_guarded_url(request, timeout=timeout) as response:
        raw_body = read_bounded_bytes(response)
    return parse_remote_search_response(raw_body.decode("utf-8"))


def search_registry(
    search_url: str,
    request_body: SearchRequest,
    *,
    timeout: float,
    token: str | None = None,
    auth_origin: tuple[str, str] | None = None,
) -> RemoteSearchResponse:
    return search_registry_with_diagnostics(
        search_url,
        request_body,
        timeout=timeout,
        token=token,
        auth_origin=auth_origin,
    ).response


def _resolved_entry_display_name(entry: ManifestEntry) -> str:
    if isinstance(entry, AiCatalogEntry):
        return entry.resolved_display_name()
    return entry.displayName or synthesize_display_name(entry.identifier)


def _entry_haystack(entry: ManifestEntry) -> str:
    values = [
        _resolved_entry_display_name(entry),
        entry.description or "",
        " ".join(entry.tags),
        " ".join(entry.capabilities),
        " ".join(entry.representativeQueries),
    ]
    return " ".join(values).casefold()


def _static_result(
    entry: ManifestEntry,
    *,
    query: str,
    source: str,
) -> CatalogSearchResult | None:
    terms = query.casefold().split()
    haystack = _entry_haystack(entry)
    if terms and not any(term in haystack for term in terms):
        return None
    payload = {
        **entry.model_dump(by_alias=True, exclude_none=True),
        "displayName": _resolved_entry_display_name(entry),
        "score": 50,
        "source": source,
    }
    if entry.url is not None:
        payload["url"] = urljoin(source, entry.url)
    return CatalogSearchResult.model_validate(payload)


def _trust_binding_warnings(
    items: Iterable[ManifestEntry | CatalogSearchResult],
) -> list[str]:
    warnings: list[str] = []
    for item in items:
        binding = check_publisher_authority_binding(item.identifier, item.trustManifest)
        if binding is not None and not binding.aligned:
            warnings.append(f"{item.identifier}: {binding.reason}")
    return warnings


def _resource_with_warnings(
    kind: Literal["catalog", "registry"],
    url: str,
    warnings: list[str],
) -> DiscoveredResource:
    if warnings:
        return DiscoveredResource(kind, url, "warning", "; ".join(warnings))
    return DiscoveredResource(kind, url)


def _deduplicate_referrals(
    referrals: Sequence[RegistryReferral],
) -> list[RegistryReferral]:
    seen: set[tuple[str, str]] = set()
    unique: list[RegistryReferral] = []
    for referral in referrals:
        key = (referral.identifier, referral.url)
        if key not in seen:
            seen.add(key)
            unique.append(referral)
    return unique


def _deduplicate_results(results: Sequence[CatalogSearchResult]) -> list[CatalogSearchResult]:
    by_identifier: dict[str, CatalogSearchResult] = {}
    for result in results:
        existing = by_identifier.get(result.identifier)
        if existing is None or (result.score or 0) > (existing.score or 0):
            by_identifier[result.identifier] = result
    return list(by_identifier.values())


def _rank_by_source(results: list[CatalogSearchResult]) -> list[list[CatalogSearchResult]]:
    by_source: dict[str | None, list[CatalogSearchResult]] = {}
    for result in results:
        by_source.setdefault(result.source, []).append(result)
    return [
        sorted(source_results, key=lambda item: item.score or 0, reverse=True)
        for source_results in by_source.values()
    ]


def merge_navigation_results(
    results: Sequence[CatalogSearchResult], *, limit: int, max_per_source: int
) -> list[CatalogSearchResult]:
    ranked_sources = _rank_by_source(_deduplicate_results(results))
    selected: list[CatalogSearchResult] = []
    for index in range(max_per_source):
        for source_results in ranked_sources:
            if len(selected) >= limit:
                return selected
            if index < len(source_results):
                selected.append(source_results[index])
    return selected


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, URLError):
        return str(exc.reason)
    return str(exc)


def _filter_static_results(
    results: list[CatalogSearchResult],
    clauses: tuple[CompiledFilterClause, ...],
) -> list[CatalogSearchResult]:
    if not clauses:
        return results
    matched: list[CatalogSearchResult] = []
    for result in results:
        try:
            if matches_compiled_filters(result, clauses):
                matched.append(result)
        except UnsupportedJsonLdContextError:
            continue
    return matched


def _is_registry_media_type(media_type: str) -> bool:
    return canonical_media_type(media_type) in AI_REGISTRY_MEDIA_TYPES


def _is_catalog_media_type(media_type: str) -> bool:
    return canonical_media_type(media_type) in AI_CATALOG_MEDIA_TYPES


DEFAULT_MAX_PAGES_PER_REGISTRY = 10


def parse_remote_list_response(raw_body: str | bytes) -> tuple[RemoteListResponse, tuple[str, ...]]:
    """Parse a GET /agents ListResponse item-by-item, skipping invalid items with warnings."""
    payload = json.loads(raw_body)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("ListResponse must be a JSON object with an 'items' list")

    valid_items: list[CatalogSearchResult] = []
    warnings: list[str] = []
    for index, raw_item in enumerate(payload["items"]):
        try:
            valid_items.append(CatalogSearchResult.model_validate(raw_item))
        except ValidationError as exc:
            warnings.append(f"skipped invalid list item[{index}]: {exc.error_count()} error(s)")

    raw_total = payload.get("total")
    total = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else None
    raw_token = payload.get("pageToken")
    page_token = raw_token if isinstance(raw_token, str) and raw_token else None
    return RemoteListResponse(items=valid_items, total=total, pageToken=page_token), tuple(warnings)


def navigate(  # noqa: C901, PLR0912, PLR0913, PLR0915 - bounded discovery traversal loop.
    url: str,
    query: str,
    *,
    kind: SpaceResultKind = "all",
    query_filter: dict[str, Any] | None = None,
    query_context: JsonLdContext | None = None,
    limit: int = 10,
    max_depth: int = 2,
    max_registries: int = 3,
    max_per_source: int = 3,
    max_pages_per_registry: int = DEFAULT_MAX_PAGES_PER_REGISTRY,
    follow_referrals: bool = False,
    timeout: float = 10.0,
    token: str | None = None,
) -> NavigationReport:
    auth_origin = _url_origin(url)
    effective_filter: dict[str, Any] = (
        dict(query_filter) if query_filter is not None else filter_for_kind(kind)
    )
    query_payload: dict[str, Any] = {"text": query, "filter": effective_filter}
    if query_context is not None:
        query_payload["@context"] = query_context
    search_query = SearchQuery.model_validate(query_payload)
    compiled_clauses = compile_query_filters(search_query)
    target_per_registry = min(limit, max_per_source)
    page_size = max(1, min(limit, max_per_source, 100))
    request_body = SearchRequest(
        query=search_query,
        federation="referrals" if follow_referrals else "none",
        pageSize=page_size,
    )
    discovered: list[DiscoveredResource] = []
    static_results: list[CatalogSearchResult] = []
    remote_results: list[CatalogSearchResult] = []
    referrals: list[RegistryReferral] = []
    nested_queue: list[tuple[str, int]] = []
    attempted_manifests: set[str] = set()
    visited_registries: set[str] = set()

    def _trim_oversized_page(
        items: list[RemoteSearchResult],
        warnings_out: list[str],
    ) -> list[RemoteSearchResult]:
        if len(items) > page_size:
            warnings_out.append(
                f"oversized page: returned {len(items)} results for pageSize={page_size}, trimmed"
            )
            return items[:page_size]
        return items

    def _follow_registry_pages(
        search_url: str,
        initial_token: str | None,
        collected: list[RemoteSearchResult],
        registry_referrals: list[RegistryReferral],
        registry_warnings: list[str],
    ) -> None:
        seen_tokens: set[str] = set()
        next_token = initial_token
        pages_fetched = 1
        while len(collected) < target_per_registry and next_token is not None:
            if next_token in seen_tokens:
                registry_warnings.append(
                    f"pagination loop detected: repeated pageToken {next_token!r}"
                )
                return
            if pages_fetched >= max_pages_per_registry:
                registry_warnings.append(
                    f"pagination stopped at max_pages_per_registry ({max_pages_per_registry})"
                )
                return
            seen_tokens.add(next_token)
            pages_fetched += 1
            followup_request = request_body.model_copy(update={"pageToken": next_token})
            try:
                followup_parsed = search_registry_with_diagnostics(
                    search_url,
                    followup_request,
                    timeout=timeout,
                    token=token,
                    auth_origin=auth_origin,
                )
            except (OSError, ValueError) as exc:
                registry_warnings.append(
                    f"follow-up page {pages_fetched} failed: {_error_detail(exc)}"
                )
                return
            registry_warnings.extend(followup_parsed.warnings)
            followup_items = _trim_oversized_page(
                followup_parsed.response.results,
                registry_warnings,
            )
            registry_warnings.extend(_trust_binding_warnings(followup_items))
            collected.extend(followup_items)
            registry_referrals.extend(followup_parsed.response.referrals)
            next_token = followup_parsed.response.pageToken

    def visit_registry(search_url: str, *, depth: int = 0) -> None:
        if search_url in visited_registries or len(visited_registries) >= max_registries:
            return
        visited_registries.add(search_url)
        try:
            parsed = search_registry_with_diagnostics(
                search_url,
                request_body,
                timeout=timeout,
                token=token,
                auth_origin=auth_origin,
            )
        except (OSError, ValueError) as exc:
            discovered.append(
                DiscoveredResource("registry", search_url, "error", _error_detail(exc))
            )
            return

        response = parsed.response
        registry_warnings = [*parsed.warnings]
        page_items = _trim_oversized_page(response.results, registry_warnings)
        registry_warnings.extend(_trust_binding_warnings(page_items))
        collected: list[RemoteSearchResult] = list(page_items)
        registry_referrals: list[RegistryReferral] = list(response.referrals)
        _follow_registry_pages(
            search_url,
            response.pageToken,
            collected,
            registry_referrals,
            registry_warnings,
        )
        discovered.append(_resource_with_warnings("registry", search_url, registry_warnings))
        for item in collected[:target_per_registry]:
            remote_results.append(item.model_copy(update={"source": item.source or search_url}))
        referrals.extend(registry_referrals)
        if follow_referrals and depth < max_depth:
            for referral in registry_referrals:
                visit_registry(referral.url, depth=depth + 1)

    def process_nested_catalog(entry: ManifestEntry, *, source_url: str, depth: int) -> None:
        if entry.url is not None:
            try:
                nested_url = urljoin(source_url, entry.url)
                _url_origin(nested_url)
            except ValueError as exc:
                discovered.append(
                    DiscoveredResource("catalog", entry.url, "error", _error_detail(exc))
                )
            else:
                nested_queue.append((nested_url, depth + 1))
            return
        try:
            parsed_nested = parse_manifest_payload(entry.data, is_ai_catalog=True)
        except ValueError as exc:
            discovered.append(
                DiscoveredResource(
                    "catalog",
                    f"{source_url}#{entry.identifier}",
                    "warning",
                    f"skipped invalid nested catalog: {exc}",
                )
            )
            return
        nested_warnings = [
            *parsed_nested.warnings,
            *_trust_binding_warnings(parsed_nested.entries),
        ]
        if nested_warnings:
            discovered.append(
                _resource_with_warnings(
                    "catalog",
                    f"{source_url}#{entry.identifier}",
                    nested_warnings,
                )
            )
        process_entries(parsed_nested.entries, source_url=source_url, depth=depth + 1)

    def process_entries(entries: list[ManifestEntry], *, source_url: str, depth: int) -> None:
        for entry in entries:
            if _is_registry_media_type(entry.type) and entry.url is not None:
                try:
                    target_search_url = registry_search_url(urljoin(source_url, entry.url))
                except ValueError as exc:
                    discovered.append(
                        DiscoveredResource("registry", entry.url, "error", _error_detail(exc))
                    )
                else:
                    visit_registry(target_search_url, depth=0)
            elif _is_catalog_media_type(entry.type) and depth < max_depth:
                process_nested_catalog(entry, source_url=source_url, depth=depth)
            else:
                result = _static_result(entry, query=query, source=source_url)
                if result is not None:
                    static_results.append(result)

    def try_manifest(
        candidate_url: str,
        *,
        depth: int,
        is_ai_catalog: bool,
    ) -> tuple[bool, Exception | None]:
        if candidate_url in attempted_manifests:
            return False, None
        attempted_manifests.add(candidate_url)
        try:
            payload, final_url, content_type = fetch_json(
                candidate_url,
                timeout=timeout,
                token=token,
                auth_origin=auth_origin,
            )
            attempted_manifests.add(final_url)
            if is_ai_catalog and content_type not in JSON_MANIFEST_MEDIA_TYPES:
                raise ValueError(f"unexpected content-type for AI Catalog: {content_type!r}")
            parsed_manifest = parse_manifest_payload(
                payload,
                is_ai_catalog=is_ai_catalog or content_type in AI_CATALOG_MEDIA_TYPES,
            )
        except (OSError, ValueError) as exc:
            return False, exc
        manifest_warnings = [
            *parsed_manifest.warnings,
            *_trust_binding_warnings(parsed_manifest.entries),
        ]
        discovered.append(_resource_with_warnings("catalog", final_url, manifest_warnings))
        process_entries(parsed_manifest.entries, source_url=final_url, depth=depth)
        return True, None

    page = _discover_from_target(url, timeout=timeout, token=token, auth_origin=auth_origin)
    last_failure: tuple[str, Exception] | None = None

    if page.direct_entries is not None:
        attempted_manifests.add(url)
        attempted_manifests.add(page.final_url)
        direct_warnings = [
            *page.direct_warnings,
            *_trust_binding_warnings(page.direct_entries),
        ]
        discovered.append(_resource_with_warnings("catalog", page.final_url, direct_warnings))
        process_entries(page.direct_entries, source_url=page.final_url, depth=0)

    for candidate in [*page.http_ard_urls, *page.html_ard_urls]:
        ok, exc = try_manifest(candidate, depth=0, is_ai_catalog=False)
        if not ok and exc is not None:
            last_failure = (candidate, exc)

    if page.inline_entries or page.inline_warnings:
        inline_warnings = [
            *page.inline_warnings,
            *_trust_binding_warnings(page.inline_entries),
        ]
        discovered.append(_resource_with_warnings("catalog", page.final_url, inline_warnings))
        process_entries(page.inline_entries, source_url=page.final_url, depth=0)

    ard_wk = well_known_url(page.final_url, "ard.json")
    ok, exc = try_manifest(ard_wk, depth=0, is_ai_catalog=False)
    if not ok and exc is not None:
        last_failure = (ard_wk, exc)

    if not discovered:
        ai_candidates = [
            *page.http_ai_urls,
            *page.html_ai_urls,
            well_known_url(page.final_url, "ai-catalog.json"),
        ]
        for candidate in ai_candidates:
            ok, exc = try_manifest(candidate, depth=0, is_ai_catalog=True)
            if ok:
                last_failure = None
                break
            if exc is not None:
                last_failure = (candidate, exc)

    if not discovered and last_failure is not None:
        failed_url, failed_exc = last_failure
        discovered.append(
            DiscoveredResource("catalog", failed_url, "error", _error_detail(failed_exc))
        )

    while nested_queue:
        nested_url, depth = nested_queue.pop(0)
        ok, exc = try_manifest(nested_url, depth=depth, is_ai_catalog=True)
        if not ok and exc is not None:
            discovered.append(
                DiscoveredResource("catalog", nested_url, "error", _error_detail(exc))
            )

    filtered_static = _filter_static_results(static_results, compiled_clauses)
    merged = merge_navigation_results(
        [*filtered_static, *remote_results],
        limit=limit,
        max_per_source=max_per_source,
    )
    return NavigationReport(
        response=NavigationSearchResponse(
            results=merged,
            referrals=_deduplicate_referrals(referrals),
        ),
        discovered=discovered,
    )
