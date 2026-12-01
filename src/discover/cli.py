from __future__ import annotations

import json
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request as UrlRequest

import typer
import uvicorn
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape as escape_markup
from rich.table import Table

from discover.challenge import create_challenge_app
from discover.errors import ArdHttpError
from discover.filters import UnsupportedJsonLdContextError, canonical_media_type
from discover.hf_skills import search_hf_skills
from discover.hf_spaces import (
    AGENT_SKILLS_MEDIA_TYPES,
    DEFAULT_BASE_URL,
    HF_SPACE_MEDIA_TYPE,
    MCP_SERVER_MEDIA_TYPE,
    SPACES_URL_PREFIX,
    SpaceResultKind,
    SpaceSearcher,
    build_space_mcp_server_json,
    filter_for_kind,
    is_mcp_space,
    search_hf_spaces,
    split_space_id,
)
from discover.list_agents import (
    DEFAULT_LIST_PAGE_SIZE,
    list_hf_agents,
)
from discover.models import (
    CatalogEntry,
    CatalogSearchResult,
    ListResponse,
    NavigationSearchResponse,
    RegistryReferral,
    RemoteListResponse,
    RemoteSearchResponse,
    RemoteSearchResult,
    SearchQuery,
    SearchRequest,
    SearchResponse,
    SearchResult,
    synthesize_display_name,
)
from discover.navigation import (
    DEFAULT_MAX_PAGES_PER_REGISTRY,
    NavigationReport,
    navigate,
    open_guarded_url,
    parse_remote_list_response,
    parse_remote_search_response,
    read_bounded_bytes,
)
from discover.paging import SearchResultCache
from discover.server import FetchSpaceInfo, create_app, fetch_space_info, search_discover
from discover.validate import ValidationReport, validate_target

console = Console()
PACKAGE_NAME = "hf-discover"
DEFAULT_REGISTRY_URL = SPACES_URL_PREFIX
ERROR_FIELD_PREVIEW_LIMIT = 5
HTTP_NOT_FOUND = 404
_CANONICAL_SKILL_MEDIA_TYPES = frozenset(
    canonical_media_type(media_type) for media_type in AGENT_SKILLS_MEDIA_TYPES
)
SPEC_HELP = """Find agent-ready Hugging Face Skills, Spaces, Servers.

Search the registry and output ARD results as JSON or human readable tables.

Find background removal MCP Servers:
hf-discover search "remove image background" --json --kind mcp

Find AI Skills or MCP Servers to train a vision model:
hf-discover search "train a vision model" --json

Use --kind skill|space|mcp to search for a specific result view:
  skill: AI skills, including indexed Hugging Face Skills and generated Space SKILL.md wrappers
  space: raw Hugging Face Space descriptors
  mcp: MCP server entries for Spaces tagged mcp-server
Use hf-discover search --help for more information.

"""

app = typer.Typer(
    help=f"ARD registry adapters.\n\n{SPEC_HELP}",
    add_completion=False,
    invoke_without_command=True,
    no_args_is_help=True,
)
challenge_app = typer.Typer(
    help=(
        "Run and query deterministic ARD v0.91 challenge & torture-test fixtures.\n\n"
        "The challenge server exercises ARD v0.91 and AI Catalog v0.9 features:\n"
        "- /.well-known/ard.json (passes official conformance) & /.well-known/ai-catalog.json\n"
        "- /page HTML landing page with <link rel='ard'>, HTTP Link headers, and JSON-LD @graph\n"
        "- /torture/ard.json manifest & /registries/torture/search: @context prefix aliasing, "
        "array contexts, unknown remote context URIs, aligned & misaligned trustManifests, "
        "equivalent skill media types, URN kind/case/percent-encoding variants, unicode & "
        "long text\n"
        "- Inline AI Catalog bundles with missing displayName, non-urn:air IDs, non-object data, "
        "and nested catalog-in-catalog\n"
        "- /registries/broken-items/search (invalid results/referrals mixed with valid ones), "
        "/registries/custom-endpoint/query (non-/search referral), cycles (cycle-a <-> cycle-b), "
        "deep chain (chain-1..chain-4), and Appendix B errors (rate-limited 429, "
        "server-error 500)"
    ),
    add_completion=False,
)
app.add_typer(challenge_app, name="challenge")

VersionOpt = Annotated[
    bool,
    typer.Option(
        "--version",
        help="Show the installed hf-discover version and exit.",
        is_eager=True,
    ),
]
QueryArg = Annotated[str, typer.Argument(help="Natural-language ARD search query.")]
SpaceIdArg = Annotated[
    str,
    typer.Argument(help="Hugging Face Space id in owner/name form, for example alice/mcp."),
]
FederationMode = Literal["auto", "referrals", "none"]
MAX_CLI_PAGES = 25
LimitOpt = Annotated[
    int,
    typer.Option(
        "--limit",
        "-n",
        min=1,
        max=500,
        help="Total maximum results to collect across pages.",
    ),
]
PageSizeOpt = Annotated[
    int,
    typer.Option(
        "--page-size",
        min=1,
        max=100,
        help="Maximum results requested per page (default 10, max 100).",
    ),
]
PageTokenOpt = Annotated[
    str | None,
    typer.Option(
        "--page-token",
        help="Start from an opaque pageToken (fetches a single page and prints next pageToken).",
    ),
]
SdkOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--sdk", help="Local Spaces search only. Filter by Space SDK. May be passed multiple times."
    ),
]
SpaceTagOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--space-tag",
        help="Local Spaces search only. Filter by Space tag. May be passed multiple times.",
    ),
]
ArdFilterOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--filter",
        help=(
            "ARD query.filter constraint in key=value form. Repeat the same key for OR, "
            "or pass different keys for AND."
        ),
    ),
]
ArdTypeOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--type",
        help="Artifact media type filter (repeatable). Combined with --kind when both are given.",
    ),
]
ArdContextOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--context",
        help="JSON-LD @context prefix binding in prefix=IRI form (repeatable).",
    ),
]
TokenOpt = Annotated[
    str | None,
    typer.Option(
        "--token",
        help=(
            "Registry Bearer token. Also used as a Hugging Face token for local Spaces search "
            "or compatible hosted Spaces registries."
        ),
    ),
]
RegistryUrlOpt = Annotated[
    str,
    typer.Option(
        "--registry-url",
        help=(
            "ARD registry URL to query. May be a registry base URL or its /search "
            "endpoint. Defaults to the hosted hf-discover deployment."
        ),
    ),
]
IncludeNonRunningOpt = Annotated[
    bool,
    typer.Option(
        "--include-non-running", help="Local Spaces search only. Include non-running Spaces."
    ),
]
LocalOpt = Annotated[
    bool,
    typer.Option(
        "--local",
        help="Search directly from this process instead of using an ARD registry URL.",
    ),
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Emit ARD JSON response.")]
DEFAULT_NAVIGATE_URL = "https://huggingface.co/"
NavigateArgs = Annotated[
    list[str],
    typer.Argument(
        help=(f"QUERY, or URL QUERY. When URL is omitted, defaults to {DEFAULT_NAVIGATE_URL}.")
    ),
]
FederationOpt = Annotated[
    FederationMode,
    typer.Option(
        "--federation",
        case_sensitive=False,
        help=(
            "ARD federation mode to send in SearchRequest: auto, referrals, or none. "
            "Use referrals to ask registries for registry referrals that a client can search next."
        ),
    ),
]
BaseUrlOpt = Annotated[
    str,
    typer.Option(
        "--base-url",
        help=(
            "Hidden compatibility option for local in-process search. Base URL used for "
            "generated skill URLs."
        ),
        hidden=True,
    ),
]
KindOpt = Annotated[
    SpaceResultKind,
    typer.Option(
        "--kind",
        case_sensitive=False,
        help=(
            "Result view: skill (AI skills: indexed Hugging Face Skills plus generated Space "
            "SKILL.md wrappers), space (raw Hugging Face Space descriptors), mcp (MCP server "
            "entries for Spaces tagged mcp-server), or all. The 'all' kind can return both "
            "skill and MCP entries for one Space."
        ),
    ),
]


@dataclass(frozen=True)
class RegistrySearchResult:
    response: RemoteSearchResponse
    raw_body: str
    warnings: tuple[str, ...] = ()


def _append_unique(values: list[str], item: str) -> None:
    if item not in values:
        values.append(item)


def _add_filter_entry(
    query_filter: dict[str, Any],
    type_values: list[str],
    raw_filter: str,
) -> None:
    key, sep, value = raw_filter.partition("=")
    key = key.strip()
    if not sep or not key:
        raise ValueError(f"invalid --filter {raw_filter!r}; expected key=value")
    if key == "type":
        _append_unique(type_values, value)
        return
    existing = query_filter.get(key)
    if existing is None:
        query_filter[key] = value
    elif isinstance(existing, list):
        existing.append(value)
    else:
        query_filter[key] = [existing, value]


def _parse_context_bindings(contexts: list[str] | None) -> dict[str, str]:
    bindings: dict[str, str] = {}
    for raw_context in contexts or []:
        prefix, sep, iri = raw_context.partition("=")
        prefix = prefix.strip()
        iri = iri.strip()
        if not sep or not prefix or not iri:
            raise ValueError(f"invalid --context {raw_context!r}; expected prefix=IRI")
        bindings[prefix] = iri
    return bindings


def build_search_query(
    text: str,
    *,
    kind: SpaceResultKind = "all",
    types: list[str] | None = None,
    filters: list[str] | None = None,
    contexts: list[str] | None = None,
) -> SearchQuery:
    """Build an ARD SearchQuery from CLI --kind, --type, --filter, and --context options."""
    query_filter: dict[str, Any] = {}
    type_values: list[str] = list(filter_for_kind(kind).get("type", []))

    for raw_type in types or []:
        cleaned = raw_type.strip()
        if not cleaned:
            raise ValueError("--type value must not be empty")
        _append_unique(type_values, cleaned)

    for raw_filter in filters or []:
        _add_filter_entry(query_filter, type_values, raw_filter)

    if type_values:
        query_filter["type"] = type_values

    query_context = _parse_context_bindings(contexts)
    payload: dict[str, Any] = {"text": text, "filter": query_filter}
    if query_context:
        payload["@context"] = query_context
    return SearchQuery.model_validate(payload)


def _missing_field_locations(exc: ValidationError) -> list[str]:
    return [
        ".".join(str(part) for part in error["loc"])
        for error in exc.errors()
        if error["type"] == "missing"
    ]


def _registry_response_error_message(exc: ValidationError) -> str:
    missing_locations = _missing_field_locations(exc)
    missing_preview = missing_locations[:ERROR_FIELD_PREVIEW_LIMIT]
    missing_summary = ", ".join(missing_preview)
    if len(missing_locations) > ERROR_FIELD_PREVIEW_LIMIT:
        missing_summary = f"{missing_summary}, ... ({len(missing_locations)} total)"

    if missing_summary:
        return (
            "registry returned a response that is not an ARD v0.91 SearchResponse: "
            f"missing required field(s): {missing_summary}."
        )

    return (
        "registry returned a response that is not an ARD v0.91 SearchResponse: "
        f"{exc.error_count()} validation error(s)."
    )


def _project_version() -> str:
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError:
        return "unknown"


def _print_version() -> None:
    console.print(f"hf-discover {_project_version()}")


def parse_navigate_args(args: list[str]) -> tuple[str, str]:
    if not args:
        raise ValueError("provide QUERY, or URL QUERY")
    url = args[0] if len(args) > 1 else DEFAULT_NAVIGATE_URL
    query = " ".join(args[1:] if len(args) > 1 else args)
    return url, query


@app.callback()
def main(version_requested: VersionOpt = False) -> None:
    """ARD v0.91 & AI Catalog v0.9 registry adapters."""
    if version_requested:
        _print_version()
        raise typer.Exit


@app.command("version")
def version_command() -> None:
    """Show the installed hf-discover version."""
    _print_version()


def _registry_search_url(registry_url: str) -> str:
    normalized = registry_url.rstrip("/")
    if normalized.endswith("/search"):
        return normalized
    return urljoin(f"{normalized}/", "search")


def _post_registry_search_page(
    endpoint_url: str,
    request_body: SearchRequest,
    *,
    headers: dict[str, str],
) -> tuple[RemoteSearchResponse, str, tuple[str, ...]]:
    request = UrlRequest(  # noqa: S310 - user-supplied registry URL is the point.
        endpoint_url,
        data=request_body.model_dump_json(
            by_alias=True,
            exclude_none=True,
            exclude_defaults=True,
        ).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with open_guarded_url(request, timeout=30) as response:
        raw_body = read_bounded_bytes(response).decode("utf-8")
        parsed = parse_remote_search_response(raw_body)
        return parsed.response, raw_body, parsed.warnings


def _dedupe_referrals(referrals: list[RegistryReferral]) -> list[RegistryReferral]:
    seen: set[tuple[str, str]] = set()
    unique: list[RegistryReferral] = []
    for referral in referrals:
        key = (referral.identifier, referral.url)
        if key not in seen:
            seen.add(key)
            unique.append(referral)
    return unique


def _registry_search(  # noqa: C901, PLR0912, PLR0913, PLR0915 - multi-page CLI search.
    registry_url: str,
    query: str,
    *,
    limit: int,
    page_size: int = 10,
    page_token: str | None = None,
    kind: SpaceResultKind = "all",
    types: list[str] | None = None,
    filters: list[str] | None = None,
    contexts: list[str] | None = None,
    federation: FederationMode = "auto",
    token: str | None = None,
) -> RegistrySearchResult:
    try:
        search_query = build_search_query(
            query,
            kind=kind,
            types=types,
            filters=filters,
            contexts=contexts,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    request_page_size = page_size if page_token is not None else min(page_size, limit)
    request_body = SearchRequest(
        query=search_query,
        federation=federation,
        pageSize=request_page_size,
        pageToken=page_token,
    )
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "discover/0.1",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"

    endpoint_url = _registry_search_url(registry_url)
    try:
        first_resp, first_raw, first_warnings = _post_registry_search_page(
            endpoint_url,
            request_body,
            headers=headers,
        )
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise typer.BadParameter(
            f"registry search failed with HTTP {exc.code}: {detail}",
            param_hint="--registry-url",
        ) from exc
    except ValidationError as exc:
        raise typer.BadParameter(
            _registry_response_error_message(exc),
            param_hint="--registry-url",
        ) from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise typer.BadParameter(
            f"registry search failed: {exc}",
            param_hint="--registry-url",
        ) from exc

    if page_token is not None:
        return RegistrySearchResult(
            response=first_resp,
            raw_body=first_raw,
            warnings=first_warnings,
        )

    warnings: list[str] = [*first_warnings]
    first_items = first_resp.results
    trimmed = False
    if len(first_items) > request_page_size:
        warnings.append(
            f"oversized page: returned {len(first_items)} results "
            f"for pageSize={request_page_size}, trimmed"
        )
        first_items = first_items[:request_page_size]
        trimmed = True

    collected: list[RemoteSearchResult] = list(first_items)
    referrals: list[RegistryReferral] = list(first_resp.referrals)
    next_token = first_resp.pageToken
    seen_tokens: set[str] = set()
    pages_fetched = 1

    while len(collected) < limit and next_token is not None:
        if next_token in seen_tokens:
            warnings.append(f"pagination loop detected: repeated pageToken {next_token!r}")
            break
        if pages_fetched >= MAX_CLI_PAGES:
            warnings.append(f"pagination stopped at max pages ({MAX_CLI_PAGES})")
            break
        seen_tokens.add(next_token)
        pages_fetched += 1
        followup_body = request_body.model_copy(update={"pageToken": next_token})
        try:
            page_resp, _, page_warnings = _post_registry_search_page(
                endpoint_url,
                followup_body,
                headers=headers,
            )
        except (HTTPError, URLError, TimeoutError, ValueError, ValidationError) as exc:
            detail = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else str(exc)
            warnings.append(f"follow-up page {pages_fetched} failed: {detail}")
            next_token = None
            break
        warnings.extend(page_warnings)
        page_items = page_resp.results
        if len(page_items) > request_page_size:
            warnings.append(
                f"oversized page: returned {len(page_items)} results "
                f"for pageSize={request_page_size}, trimmed"
            )
            page_items = page_items[:request_page_size]
        collected.extend(page_items)
        referrals.extend(page_resp.referrals)
        next_token = page_resp.pageToken

    if pages_fetched == 1 and not trimmed and len(collected) <= limit:
        return RegistrySearchResult(
            response=first_resp,
            raw_body=first_raw,
            warnings=tuple(warnings),
        )

    merged = RemoteSearchResponse(
        results=collected[:limit],
        referrals=_dedupe_referrals(referrals),
        pageToken=next_token,
    )
    raw_merged = merged.model_dump_json(
        by_alias=True,
        exclude_none=True,
        exclude_defaults=True,
    )
    return RegistrySearchResult(
        response=merged,
        raw_body=raw_merged,
        warnings=tuple(warnings),
    )


def _registry_search_response(
    registry_url: str,
    query: str,
    *,
    limit: int,
    kind: SpaceResultKind = "all",
    federation: FederationMode = "auto",
    token: str | None = None,
) -> RemoteSearchResponse:
    return _registry_search(
        registry_url,
        query,
        limit=limit,
        kind=kind,
        federation=federation,
        token=token,
    ).response


def _search_response(
    query: str,
    *,
    limit: int,
    sdk: list[str] | None,
    filters: list[str] | None,
    include_non_running: bool,
    token: str | None,
    base_url: str,
    kind: SpaceResultKind = "all",
    searcher: SpaceSearcher | None = None,
) -> SearchResponse:
    return SearchResponse(
        results=search_hf_spaces(
            query,
            limit=limit,
            sdk=sdk,
            filters=filters,
            include_non_running=include_non_running,
            token=token,
            base_url=base_url,
            kind=kind,
            searcher=searcher,
        )
    )


def _local_search_response(  # noqa: PLR0913 - forwards local CLI search options.
    search_query: SearchQuery,
    *,
    limit: int,
    page_size: int = 10,
    page_token: str | None = None,
    federation: FederationMode = "auto",
    sdk: list[str] | None = None,
    space_tags: list[str] | None = None,
    include_non_running: bool = False,
    token: bool | str | None = None,
    base_url: str = DEFAULT_BASE_URL,
) -> SearchResponse:
    def _search_spaces(
        query: str,
        *,
        limit: int = 10,
        include_non_running: bool = False,
        token: bool | str | None = None,
        kind: SpaceResultKind = "skill",
        base_url: str = SPACES_URL_PREFIX,
    ) -> list[SearchResult]:
        return search_hf_spaces(
            query,
            limit=limit,
            sdk=sdk,
            filters=space_tags,
            include_non_running=include_non_running,
            token=token,
            kind=kind,
            base_url=base_url,
        )

    cache = SearchResultCache()
    if page_token is not None:
        return search_discover(
            SearchRequest(
                query=search_query,
                federation=federation,
                pageSize=page_size,
                pageToken=page_token,
            ),
            base_url=base_url,
            include_non_running=include_non_running,
            token=token,
            search_skills=search_hf_skills,
            search_spaces=_search_spaces,
            cache=cache,
        )

    request_page_size = min(page_size, limit)
    collected: list[SearchResult] = []
    referrals: list[RegistryReferral] = []
    current_token: str | None = None
    next_token: str | None = None

    for _ in range(MAX_CLI_PAGES):
        page = search_discover(
            SearchRequest(
                query=search_query,
                federation=federation,
                pageSize=request_page_size,
                pageToken=current_token,
            ),
            base_url=base_url,
            include_non_running=include_non_running,
            token=token,
            search_skills=search_hf_skills,
            search_spaces=_search_spaces,
            cache=cache,
        )
        collected.extend(page.results)
        referrals.extend(page.referrals)
        next_token = page.pageToken
        if len(collected) >= limit or next_token is None:
            break
        current_token = next_token

    return SearchResponse(
        results=collected[:limit],
        referrals=_dedupe_referrals(referrals),
        pageToken=next_token,
    )


def _result_type(result: SearchResult | CatalogSearchResult) -> str:
    if result.type is None:
        return ""
    normalized = canonical_media_type(result.type)
    if normalized in _CANONICAL_SKILL_MEDIA_TYPES:
        return "skill"
    labels = {
        MCP_SERVER_MEDIA_TYPE: "mcp",
        HF_SPACE_MEDIA_TYPE: "space",
    }
    return labels.get(normalized, result.type)


def _string_data_value(result: SearchResult | CatalogSearchResult, key: str) -> str:
    if not isinstance(result.data, dict):
        return ""
    value = result.data.get(key)
    return value if isinstance(value, str) else ""


def _result_endpoint(result: SearchResult | CatalogSearchResult) -> str:
    if result.url is not None:
        return result.url
    return (
        _string_data_value(result, "url")
        or _string_data_value(result, "appUrl")
        or _string_data_value(result, "hubUrl")
    )


def _print_results(
    response: SearchResponse | RemoteSearchResponse | NavigationSearchResponse,
    *,
    title: str = "Search Results",
    warnings: tuple[str, ...] = (),
) -> None:
    table = Table(title=escape_markup(title))
    table.add_column("#", justify="right")
    table.add_column("Score", justify="right")
    table.add_column("Type")
    table.add_column("Name")
    table.add_column("SDK")
    table.add_column("Stage")
    table.add_column("Endpoint")
    table.add_column("Description")

    for index, result in enumerate(response.results, 1):
        sdk = result.metadata.get("sdk")
        stage = result.metadata.get("runtimeStage")
        score = str(result.score) if result.score is not None else "-"
        table.add_row(
            str(index),
            score,
            escape_markup(_result_type(result)),
            escape_markup(result.displayName or synthesize_display_name(result.identifier)),
            escape_markup(sdk) if isinstance(sdk, str) else "",
            escape_markup(stage) if isinstance(stage, str) else "",
            escape_markup(_result_endpoint(result)),
            escape_markup(result.description or ""),
        )
    console.print(table)

    if response.referrals:
        ref_table = Table(title="Referrals")
        ref_table.add_column("Identifier")
        ref_table.add_column("Name")
        ref_table.add_column("URL")
        for referral in response.referrals:
            ref_table.add_row(
                escape_markup(referral.identifier),
                escape_markup(referral.displayName),
                escape_markup(referral.url),
            )
        console.print(ref_table)

    if response.pageToken is not None and response.pageToken:
        console.print(f"Next pageToken: {response.pageToken}", markup=False)

    if warnings:
        console.print("Diagnostics / Warnings", markup=False)
        for warning in warnings:
            console.print(f"- [warning] {warning}", markup=False)


def _print_raw_json(raw_body: str) -> None:
    console.file.write(raw_body)
    console.file.write("\n")


def _print_navigation_discovery(report: NavigationReport) -> None:
    console.print("Discovered ARD resources", markup=False)
    for resource in report.discovered:
        detail = f" ({resource.detail})" if resource.detail else ""
        console.print(f"- {resource.kind} [{resource.status}] {resource.url}{detail}", markup=False)


def _print_validation_report(report: ValidationReport) -> None:
    status = "VALID" if report.valid else "INVALID"
    console.print(
        f"[{status}] {report.source} ({report.manifest_kind}): "
        f"{report.valid_entry_count}/{report.entry_count} valid entries, "
        f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)",
        markup=False,
    )
    for issue in report.errors:
        loc = f"entry[{issue.entry_index}]" if issue.entry_index is not None else "manifest"
        ident = (
            f" ({issue.identifier})" if issue.identifier is not None and issue.identifier else ""
        )
        console.print(f"- [error] {loc}{ident} {issue.code}: {issue.message}", markup=False)
    for issue in report.warnings:
        loc = f"entry[{issue.entry_index}]" if issue.entry_index is not None else "manifest"
        ident = (
            f" ({issue.identifier})" if issue.identifier is not None and issue.identifier else ""
        )
        console.print(f"- [warning] {loc}{ident} {issue.code}: {issue.message}", markup=False)


def _mcp_server_json_for_space(
    space_id: str,
    *,
    token: str | None = None,
    fetch_space: FetchSpaceInfo = fetch_space_info,
) -> dict[str, object]:
    split_space_id(space_id)
    try:
        space = fetch_space(space_id, token=token)
    except HTTPError as exc:
        if exc.code == HTTP_NOT_FOUND:
            raise typer.BadParameter(
                f"Hugging Face Space not found: {space_id}",
                param_hint="SPACE_ID",
            ) from exc
        raise typer.BadParameter(
            f"failed to fetch Hugging Face Space info for {space_id}: HTTP {exc.code}",
            param_hint="SPACE_ID",
        ) from exc
    except (URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        raise typer.BadParameter(
            f"failed to fetch Hugging Face Space info for {space_id}: {exc}",
            param_hint="SPACE_ID",
        ) from exc

    if not is_mcp_space(space):
        raise typer.BadParameter(
            f"Hugging Face Space is not tagged as an MCP server: {space_id}",
            param_hint="SPACE_ID",
        )
    return build_space_mcp_server_json(space)


@app.command("mcp-server-json")
def mcp_server_json(
    space_id: SpaceIdArg,
    token: TokenOpt = None,
) -> None:
    """Fetch Space info and print a synthesized MCP Registry server.json."""
    payload = _mcp_server_json_for_space(space_id, token=token)
    console.file.write(json.dumps(payload, ensure_ascii=False, indent=2))
    console.file.write("\n")


def _registry_agents_url(registry_url: str) -> str:
    normalized = registry_url.rstrip("/")
    if normalized.endswith("/agents"):
        return normalized
    if normalized.endswith("/search"):
        normalized = normalized[: -len("/search")]
    return urljoin(f"{normalized}/", "agents")


@dataclass(frozen=True)
class RegistryListResult:
    response: RemoteListResponse
    raw_body: str
    warnings: tuple[str, ...] = ()


def _get_registry_list_page(
    endpoint_url: str,
    *,
    filter_expr: str | None,
    order_by: str | None,
    page_size: int,
    page_token: str | None,
    headers: dict[str, str],
) -> tuple[RemoteListResponse, str, tuple[str, ...]]:
    params: list[tuple[str, str]] = [("pageSize", str(page_size))]
    if filter_expr is not None and filter_expr:
        params.append(("filter", filter_expr))
    if order_by is not None and order_by:
        params.append(("orderBy", order_by))
    if page_token is not None and page_token:
        params.append(("pageToken", page_token))
    url = f"{endpoint_url}?{urlencode(params)}"
    request = UrlRequest(url, headers=headers, method="GET")  # noqa: S310 - user-supplied registry URL.
    with open_guarded_url(request, timeout=30) as response:
        raw_body = read_bounded_bytes(response).decode("utf-8")
        parsed, warnings = parse_remote_list_response(raw_body)
        return parsed, raw_body, warnings


def _registry_list(  # noqa: C901, PLR0912, PLR0915 - multi-page CLI GET /agents.
    registry_url: str,
    *,
    filter_expr: str | None = None,
    order_by: str | None = None,
    limit: int = DEFAULT_LIST_PAGE_SIZE,
    page_size: int = DEFAULT_LIST_PAGE_SIZE,
    page_token: str | None = None,
    token: str | None = None,
) -> RegistryListResult:
    headers = {
        "Accept": "application/json",
        "User-Agent": "discover/0.1",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"

    endpoint_url = _registry_agents_url(registry_url)
    request_page_size = page_size if page_token is not None else min(page_size, limit)
    try:
        first_resp, first_raw, first_warnings = _get_registry_list_page(
            endpoint_url,
            filter_expr=filter_expr,
            order_by=order_by,
            page_size=request_page_size,
            page_token=page_token,
            headers=headers,
        )
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise typer.BadParameter(
            f"registry list failed with HTTP {exc.code}: {detail}",
            param_hint="--registry-url",
        ) from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise typer.BadParameter(
            f"registry list failed: {exc}",
            param_hint="--registry-url",
        ) from exc

    if page_token is not None:
        return RegistryListResult(
            response=first_resp,
            raw_body=first_raw,
            warnings=first_warnings,
        )

    warnings: list[str] = [*first_warnings]
    first_items = first_resp.items
    trimmed = False
    if len(first_items) > request_page_size:
        warnings.append(
            f"oversized page: returned {len(first_items)} items "
            f"for pageSize={request_page_size}, trimmed"
        )
        first_items = first_items[:request_page_size]
        trimmed = True

    collected: list[CatalogSearchResult] = list(first_items)
    next_token = first_resp.pageToken
    seen_tokens: set[str] = set()
    pages_fetched = 1

    while len(collected) < limit and next_token is not None:
        if next_token in seen_tokens:
            warnings.append(f"pagination loop detected: repeated pageToken {next_token!r}")
            break
        if pages_fetched >= MAX_CLI_PAGES:
            warnings.append(f"pagination stopped at max pages ({MAX_CLI_PAGES})")
            break
        seen_tokens.add(next_token)
        pages_fetched += 1
        try:
            page_resp, _, page_warnings = _get_registry_list_page(
                endpoint_url,
                filter_expr=filter_expr,
                order_by=order_by,
                page_size=request_page_size,
                page_token=next_token,
                headers=headers,
            )
        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            detail = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else str(exc)
            warnings.append(f"follow-up page {pages_fetched} failed: {detail}")
            next_token = None
            break
        warnings.extend(page_warnings)
        page_items = page_resp.items
        if len(page_items) > request_page_size:
            warnings.append(
                f"oversized page: returned {len(page_items)} items "
                f"for pageSize={request_page_size}, trimmed"
            )
            page_items = page_items[:request_page_size]
        collected.extend(page_items)
        next_token = page_resp.pageToken

    if pages_fetched == 1 and not trimmed and len(collected) <= limit:
        return RegistryListResult(
            response=first_resp,
            raw_body=first_raw,
            warnings=tuple(warnings),
        )

    merged = RemoteListResponse(
        items=collected[:limit],
        total=first_resp.total,
        pageToken=next_token,
    )
    return RegistryListResult(
        response=merged,
        raw_body=merged.model_dump_json(
            by_alias=True,
            exclude_none=True,
            exclude_defaults=True,
        ),
        warnings=tuple(warnings),
    )


def _local_list_response(
    *,
    filter_expr: str | None = None,
    order_by: str | None = None,
    limit: int = DEFAULT_LIST_PAGE_SIZE,
    page_size: int = DEFAULT_LIST_PAGE_SIZE,
    page_token: str | None = None,
    include_non_running: bool = False,
    token: bool | str | None = None,
    base_url: str = DEFAULT_BASE_URL,
) -> ListResponse:
    if page_token is not None:
        return list_hf_agents(
            filter_expr=filter_expr,
            order_by=order_by,
            page_size=page_size,
            page_token=page_token,
            base_url=base_url,
            include_non_running=include_non_running,
            token=token,
        )

    request_page_size = min(page_size, limit)
    collected: list[CatalogEntry] = []
    current_token: str | None = None
    next_token: str | None = None
    total: int | None = None

    for _ in range(MAX_CLI_PAGES):
        page = list_hf_agents(
            filter_expr=filter_expr,
            order_by=order_by,
            page_size=request_page_size,
            page_token=current_token,
            base_url=base_url,
            include_non_running=include_non_running,
            token=token,
        )
        if total is None:
            total = page.total
        collected.extend(page.items)
        next_token = page.pageToken
        if len(collected) >= limit or next_token is None:
            break
        current_token = next_token

    return ListResponse(items=collected[:limit], total=total, pageToken=next_token)


def _list_item_type_label(raw_type: str | None) -> str:
    if raw_type is None or not raw_type:
        return ""
    normalized = canonical_media_type(raw_type)
    if normalized in _CANONICAL_SKILL_MEDIA_TYPES:
        return "skill"
    labels = {
        MCP_SERVER_MEDIA_TYPE: "mcp",
        HF_SPACE_MEDIA_TYPE: "space",
    }
    return labels.get(normalized, raw_type)


def _list_item_endpoint(item: CatalogEntry | CatalogSearchResult) -> str:
    if item.url is not None and item.url:
        return item.url
    if isinstance(item.data, dict):
        return str(item.data.get("appUrl") or item.data.get("hubUrl") or "")
    return ""


def _print_list_results(
    response: ListResponse | RemoteListResponse,
    *,
    title: str = "Agents",
    warnings: tuple[str, ...] = (),
) -> None:
    table = Table(title=escape_markup(title))
    table.add_column("#", justify="right")
    table.add_column("Type")
    table.add_column("Name")
    table.add_column("Updated")
    table.add_column("Endpoint")
    table.add_column("Description")

    for index, item in enumerate(response.items, 1):
        table.add_row(
            str(index),
            escape_markup(_list_item_type_label(item.type)),
            escape_markup(item.displayName or synthesize_display_name(item.identifier)),
            escape_markup(item.updatedAt or ""),
            escape_markup(_list_item_endpoint(item)),
            escape_markup(item.description or ""),
        )
    console.print(table)

    if response.pageToken is not None and response.pageToken:
        console.print(f"Next pageToken: {response.pageToken}", markup=False)

    if warnings:
        console.print("Diagnostics / Warnings", markup=False)
        for warning in warnings:
            console.print(f"- [warning] {warning}", markup=False)


@app.command("search")
def search_alias(  # noqa: PLR0913, PLR0917 - Typer command surface intentionally maps CLI options.
    query: QueryArg,
    limit: LimitOpt = 10,
    page_size: PageSizeOpt = 10,
    page_token: PageTokenOpt = None,
    sdk: SdkOpt = None,
    space_tag: SpaceTagOpt = None,
    ard_filter: ArdFilterOpt = None,
    artifact_type: ArdTypeOpt = None,
    context: ArdContextOpt = None,
    include_non_running: IncludeNonRunningOpt = False,
    token: TokenOpt = None,
    registry_url: RegistryUrlOpt = DEFAULT_REGISTRY_URL,
    local: LocalOpt = False,
    federation: FederationOpt = "auto",
    json_output: JsonOpt = False,
    base_url: BaseUrlOpt = DEFAULT_REGISTRY_URL,
    kind: KindOpt = "all",
) -> None:
    """Search a registry (default Hugging Face).

    By default, POSTs an ARD SearchRequest to the hosted hf-discover registry and follows
    pageTokens until --limit is reached or no token remains (pass --page-token for a single
    page). Use --registry-url for any compatible registry, or --local for in-process combined
    Skills and Spaces search. With --json, a single-page fetch prints the raw SearchResponse
    verbatim; multi-page fetches print a merged SearchResponse JSON object.
    """
    warnings: tuple[str, ...] = ()
    if local:
        try:
            search_query = build_search_query(
                query,
                kind=kind,
                types=artifact_type,
                filters=ard_filter,
                contexts=context,
            )
            response: SearchResponse | RemoteSearchResponse = _local_search_response(
                search_query,
                limit=limit,
                page_size=page_size,
                page_token=page_token,
                federation=federation,
                sdk=sdk,
                space_tags=space_tag,
                include_non_running=include_non_running,
                token=token,
                base_url=base_url,
            )
        except (ValueError, UnsupportedJsonLdContextError, ArdHttpError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        raw_body = response.model_dump_json(
            by_alias=True,
            exclude_none=True,
            exclude_defaults=True,
        )
        title = "Hugging Face Skills and Spaces"
    else:
        registry_result = _registry_search(
            registry_url,
            query,
            limit=limit,
            page_size=page_size,
            page_token=page_token,
            kind=kind,
            types=artifact_type,
            filters=ard_filter,
            contexts=context,
            federation=federation,
            token=token,
        )
        response = registry_result.response
        raw_body = registry_result.raw_body
        warnings = registry_result.warnings
        title = registry_url

    if json_output:
        _print_raw_json(raw_body)
    else:
        _print_results(response, title=title, warnings=warnings)


@app.command("list")
def list_command(  # noqa: PLR0913, PLR0917 - Typer command surface maps ARD GET /agents options.
    registry_url: RegistryUrlOpt = DEFAULT_REGISTRY_URL,
    local: LocalOpt = False,
    filter_expr: Annotated[
        str | None,
        typer.Option(
            "--filter",
            help=(
                "ARD Appendix A filter expression (e.g. "
                "type = 'application/mcp-server-card+json' AND updatedAfter > '2026-01-01')."
            ),
        ),
    ] = None,
    order_by: Annotated[
        str | None,
        typer.Option(
            "--order-by",
            help=(
                "Sort field and direction (Hub Spaces supports 'updatedAt' and 'createdAt' "
                "with optional ASC/DESC; static/challenge registries also support "
                "'displayName' and 'identifier')."
            ),
        ),
    ] = None,
    page_size: Annotated[
        int,
        typer.Option(
            "--page-size",
            min=1,
            max=100,
            help="Maximum entries requested per page (default 20, max 100).",
        ),
    ] = DEFAULT_LIST_PAGE_SIZE,
    page_token: PageTokenOpt = None,
    limit: Annotated[
        int,
        typer.Option(
            "--limit",
            "-n",
            min=1,
            max=500,
            help="Total maximum entries to collect across pages (default 20).",
        ),
    ] = DEFAULT_LIST_PAGE_SIZE,
    include_non_running: IncludeNonRunningOpt = False,
    token: TokenOpt = None,
    base_url: BaseUrlOpt = DEFAULT_REGISTRY_URL,
    json_output: JsonOpt = False,
) -> None:
    """Browse catalog entries deterministically via ARD §5.3.4 GET /agents."""
    warnings: tuple[str, ...] = ()
    if local:
        try:
            response: ListResponse | RemoteListResponse = _local_list_response(
                filter_expr=filter_expr,
                order_by=order_by,
                limit=limit,
                page_size=page_size,
                page_token=page_token,
                include_non_running=include_non_running,
                token=token,
                base_url=base_url,
            )
        except (ValueError, ArdHttpError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        raw_body = response.model_dump_json(
            by_alias=True,
            exclude_none=True,
            exclude_defaults=True,
        )
        title = "Hugging Face Agents"
    else:
        list_result = _registry_list(
            registry_url,
            filter_expr=filter_expr,
            order_by=order_by,
            limit=limit,
            page_size=page_size,
            page_token=page_token,
            token=token,
        )
        response = list_result.response
        raw_body = list_result.raw_body
        warnings = list_result.warnings
        title = registry_url

    if json_output:
        _print_raw_json(raw_body)
    else:
        _print_list_results(response, title=title, warnings=warnings)


@app.command("navigate")
def navigate_command(  # noqa: PLR0913, PLR0917 - Typer command surface maps user-facing options.
    args: NavigateArgs,
    limit: LimitOpt = 10,
    kind: KindOpt = "all",
    ard_filter: ArdFilterOpt = None,
    artifact_type: ArdTypeOpt = None,
    context: ArdContextOpt = None,
    token: TokenOpt = None,
    follow_referrals: Annotated[
        bool,
        typer.Option(
            "--follow-referrals/--no-follow-referrals",
            help="Follow registry referrals returned by discovered search endpoints.",
        ),
    ] = False,
    max_depth: Annotated[
        int,
        typer.Option("--max-depth", min=0, max=5, help="Maximum ai-catalog recursion depth."),
    ] = 2,
    max_registries: Annotated[
        int,
        typer.Option(
            "--max-registries", min=1, max=50, help="Maximum registry endpoints to query."
        ),
    ] = 3,
    max_per_source: Annotated[
        int,
        typer.Option(
            "--max-per-source",
            min=1,
            max=100,
            help="Maximum results to keep from each discovered catalog or registry.",
        ),
    ] = 3,
    max_pages_per_registry: Annotated[
        int,
        typer.Option(
            "--max-pages-per-registry",
            min=1,
            max=50,
            help="Maximum pages to follow per discovered registry.",
        ),
    ] = DEFAULT_MAX_PAGES_PER_REGISTRY,
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=1.0, max=60.0, help="HTTP timeout per request in seconds."),
    ] = 10.0,
    json_output: JsonOpt = False,
) -> None:
    """Resolve a website's ARD manifest or AI Catalog and search discovered registries."""
    try:
        url, query = parse_navigate_args(args)
        search_query = build_search_query(
            query,
            kind=kind,
            types=artifact_type,
            filters=ard_filter,
            contexts=context,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="ARGS") from exc
    try:
        report = navigate(
            url,
            query,
            kind=kind,
            query_filter=search_query.filter,
            query_context=search_query.jsonld_context,
            limit=limit,
            follow_referrals=follow_referrals,
            max_depth=max_depth,
            max_registries=max_registries,
            max_per_source=max_per_source,
            max_pages_per_registry=max_pages_per_registry,
            timeout=timeout,
            token=token,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="URL") from exc

    if json_output:
        _print_raw_json(report.model_dump_json())
    else:
        _print_navigation_discovery(report)
        _print_results(report.response, title="Navigated Search Results")


@app.command("validate")
def validate_command(
    target: Annotated[
        str,
        typer.Argument(
            help="Local manifest file path, manifest URL, or domain to validate per ARD §5.1 / D.2."
        ),
    ],
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=1.0, max=60.0, help="HTTP timeout per request in seconds."),
    ] = 10.0,
    token: TokenOpt = None,
    json_output: JsonOpt = False,
) -> None:
    """Validate an ARD manifest (or resolve a domain per §5.1) against ARD v0.91 D.2 checks."""
    report = validate_target(target, timeout=timeout, token=token)
    if json_output:
        _print_raw_json(report.model_dump_json())
    else:
        _print_validation_report(report)
    if not report.valid:
        raise typer.Exit(code=1)


@challenge_app.command("search")
def challenge_search(  # noqa: PLR0913, PLR0917 - mirrors search command options for challenge server.
    query: QueryArg,
    registry_url: Annotated[
        str,
        typer.Option(
            "--registry-url",
            help=(
                "Challenge registry URL. May be the server base URL or a nested /search URL "
                "such as http://127.0.0.1:8090/registries/tools/search."
            ),
        ),
    ] = "http://127.0.0.1:8090",
    limit: LimitOpt = 10,
    page_size: PageSizeOpt = 10,
    page_token: PageTokenOpt = None,
    kind: KindOpt = "all",
    ard_filter: ArdFilterOpt = None,
    artifact_type: ArdTypeOpt = None,
    context: ArdContextOpt = None,
    federation: FederationOpt = "referrals",
    json_output: JsonOpt = False,
) -> None:
    """Query a running challenge server.

    Defaults to the local `hf-discover challenge serve` endpoint and requests referrals.
    Supports --limit, --page-size, and --page-token. Reading agents should use --json to
    see the raw SearchResponse, follow referrals and application/ai-registry+json result
    URLs, fetch url artifacts, and parse inline data.
    """
    registry_result = _registry_search(
        registry_url,
        query,
        limit=limit,
        page_size=page_size,
        page_token=page_token,
        kind=kind,
        types=artifact_type,
        filters=ard_filter,
        contexts=context,
        federation=federation,
    )
    if json_output:
        _print_raw_json(registry_result.raw_body)
    else:
        _print_results(
            registry_result.response,
            title=registry_url,
            warnings=registry_result.warnings,
        )


@app.command("serve")
def serve(
    host: Annotated[str, typer.Option("--host", help="Host to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Port to bind.")] = 8080,
    include_non_running: IncludeNonRunningOpt = False,
    token: TokenOpt = None,
) -> None:
    """Start the ARD server."""
    uvicorn.run(
        create_app(include_non_running=include_non_running, token=token),
        host=host,
        port=port,
    )


@challenge_app.command("serve")
def challenge_serve(
    host: Annotated[str, typer.Option("--host", help="Host to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Port to bind.")] = 8090,
) -> None:
    """Start ARD test server with challenge fixtures."""
    uvicorn.run(create_challenge_app(), host=host, port=port)
