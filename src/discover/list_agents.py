from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from discover.errors import ArdHttpError
from discover.filters import canonical_media_type
from discover.hf_search import HfSpaceLister
from discover.hf_skills import list_hf_skills
from discover.hf_spaces import (
    AGENT_SKILLS_MD_MEDIA_TYPE,
    AGENT_SKILLS_MEDIA_TYPES,
    DEFAULT_BASE_URL,
    HF_SPACE_MEDIA_TYPE,
    MCP_SERVER_MEDIA_TYPE,
    MCP_SERVER_TAG,
    SpaceLister,
    SpaceResultKind,
    catalog_entries_for_space,
    is_running_space,
)
from discover.models import CatalogEntry, ListResponse, extract_urn_air_publisher
from discover.paging import (
    decode_page_token,
    encode_page_token,
    list_query_fingerprint,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_LIST_PAGE_SIZE = 20
MAX_LIST_PAGE_SIZE = 100
MAX_UPSTREAM_LIST_PAGES = 5

_CANONICAL_SKILL_MEDIA_TYPES = frozenset(
    canonical_media_type(media_type) for media_type in AGENT_SKILLS_MEDIA_TYPES
)

OrderField = Literal["displayName", "updatedAt", "createdAt", "identifier"]
OrderDirection = Literal["ASC", "DESC"]

_ORDER_FIELD_ALIASES: dict[str, OrderField] = {
    "displayname": "displayName",
    "name": "displayName",
    "updatedat": "updatedAt",
    "updated_at": "updatedAt",
    "createdat": "createdAt",
    "created_at": "createdAt",
    "identifier": "identifier",
}


class ListSkillsFn(Protocol):
    def __call__(
        self,
        *,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[CatalogEntry], bool]: ...


@dataclass(frozen=True)
class OrderBySpec:
    field: OrderField
    direction: OrderDirection


@dataclass(frozen=True)
class ListFilter:
    display_name_terms: tuple[str, ...] = ()
    type_groups: tuple[tuple[str, ...], ...] = ()
    publisher_groups: tuple[tuple[str, ...], ...] = ()
    created_after: tuple[tuple[str, datetime], ...] = ()
    updated_after: tuple[tuple[str, datetime], ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (
            self.display_name_terms
            or self.type_groups
            or self.publisher_groups
            or self.created_after
            or self.updated_after
        )


def _parse_iso_timestamp(raw: str, *, field_name: str) -> datetime:
    cleaned = raw.strip()
    if not cleaned:
        raise ArdHttpError(
            400,
            f"Empty ISO 8601 timestamp for {field_name}",
            error_code="INVALID_ARGUMENT",
        )
    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ArdHttpError(
            400,
            f"Invalid ISO 8601 timestamp for {field_name}: {raw!r}",
            error_code="INVALID_ARGUMENT",
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _try_parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


_FILTER_SPECIAL_CHARS = frozenset({"=", ":", ">", "'", '"', "(", ")", "<", "!"})


def _scan_quoted_literal(expr: str, start: int) -> tuple[str, int]:
    quote_char = expr[start]
    i = start + 1
    n = len(expr)
    buf: list[str] = []
    while i < n and expr[i] != quote_char:
        if expr[i] == "\\" and i + 1 < n and expr[i + 1] in {quote_char, "\\"}:
            buf.append(expr[i + 1])
            i += 2
        else:
            buf.append(expr[i])
            i += 1
    if i >= n:
        raise ArdHttpError(
            400,
            f"Unterminated string literal in filter expression: {expr!r}",
            error_code="INVALID_ARGUMENT",
        )
    return "".join(buf), i + 1


def _scan_word(expr: str, start: int) -> tuple[str, int]:
    i = start
    n = len(expr)
    while i < n and not expr[i].isspace() and expr[i] not in _FILTER_SPECIAL_CHARS:
        i += 1
    return expr[start:i], i


def _tokenize_filter(expr: str) -> list[tuple[str, str]]:
    """Tokenize an Appendix A filter expression into (kind, value) pairs."""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch.isspace():
            i += 1
        elif ch in {"'", '"'}:
            literal, i = _scan_quoted_literal(expr, i)
            tokens.append(("STRING", literal))
        elif ch == ">" and expr[i : i + 2] == ">=":
            tokens.append(("OP", ">="))
            i += 2
        elif ch in {"=", ":", ">"}:
            tokens.append(("OP", ch))
            i += 1
        elif ch in {"(", ")", "<", "!"}:
            raise ArdHttpError(
                400,
                f"Unsupported operator or syntax {ch!r} in filter expression: {expr!r}",
                error_code="INVALID_ARGUMENT",
            )
        else:
            word, i = _scan_word(expr, i)
            tokens.append(("WORD", word))
    return tokens


def _split_csv_values(raw: str, *, field_name: str) -> tuple[str, ...]:
    values = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not values:
        raise ArdHttpError(
            400,
            f"Empty value for filter field {field_name!r}",
            error_code="INVALID_ARGUMENT",
        )
    return values


def parse_list_filter(  # noqa: C901, PLR0912, PLR0915 - Appendix A filter parser.
    expr: str | None,
) -> ListFilter:
    """Parse an ARD Appendix A / OpenAPI List filter expression."""
    if expr is None or not expr.strip():
        return ListFilter()

    tokens = _tokenize_filter(expr)
    if not tokens:
        return ListFilter()

    display_name_terms: list[str] = []
    type_groups: list[tuple[str, ...]] = []
    publisher_groups: list[tuple[str, ...]] = []
    created_after: list[tuple[str, datetime]] = []
    updated_after: list[tuple[str, datetime]] = []

    idx = 0
    total = len(tokens)
    while idx < total:
        if idx + 2 >= total:
            raise ArdHttpError(
                400,
                f"Incomplete filter clause in expression: {expr!r}",
                error_code="INVALID_ARGUMENT",
            )
        field_kind, field_name = tokens[idx]
        op_kind, op = tokens[idx + 1]
        val_kind, raw_val = tokens[idx + 2]
        if field_kind != "WORD" or op_kind != "OP" or val_kind not in {"WORD", "STRING"}:
            raise ArdHttpError(
                400,
                f"Invalid filter clause near {field_name!r} in expression: {expr!r}",
                error_code="INVALID_ARGUMENT",
            )

        if field_name == "displayName":
            if op not in {"=", ":"}:
                raise ArdHttpError(
                    400,
                    f"Operator {op!r} is not supported for displayName",
                    error_code="INVALID_ARGUMENT",
                )
            if not raw_val.strip():
                raise ArdHttpError(
                    400,
                    "Empty value for displayName filter",
                    error_code="INVALID_ARGUMENT",
                )
            display_name_terms.append(raw_val.strip())
        elif field_name == "type":
            if op not in {"=", ":"}:
                raise ArdHttpError(
                    400,
                    f"Operator {op!r} is not supported for type",
                    error_code="INVALID_ARGUMENT",
                )
            values = _split_csv_values(raw_val, field_name="type")
            type_groups.append(tuple(canonical_media_type(v) for v in values))
        elif field_name == "publisherId":
            if op not in {"=", ":"}:
                raise ArdHttpError(
                    400,
                    f"Operator {op!r} is not supported for publisherId",
                    error_code="INVALID_ARGUMENT",
                )
            values = _split_csv_values(raw_val, field_name="publisherId")
            publisher_groups.append(tuple(v.casefold() for v in values))
        elif field_name == "createdAfter":
            ts = _parse_iso_timestamp(raw_val, field_name="createdAfter")
            created_after.append((op, ts))
        elif field_name == "updatedAfter":
            ts = _parse_iso_timestamp(raw_val, field_name="updatedAfter")
            updated_after.append((op, ts))
        else:
            raise ArdHttpError(
                400,
                (
                    f"Unsupported filter field {field_name!r}; expected one of "
                    "displayName, type, publisherId, createdAfter, updatedAfter"
                ),
                error_code="INVALID_ARGUMENT",
            )

        idx += 3
        if idx < total:
            comb_kind, comb_word = tokens[idx]
            if comb_kind != "WORD" or comb_word.upper() != "AND":
                raise ArdHttpError(
                    400,
                    f"Expected 'AND' combinator near {comb_word!r} in filter expression: {expr!r}",
                    error_code="INVALID_ARGUMENT",
                )
            idx += 1
            if idx >= total:
                raise ArdHttpError(
                    400,
                    f"Trailing 'AND' in filter expression: {expr!r}",
                    error_code="INVALID_ARGUMENT",
                )

    return ListFilter(
        display_name_terms=tuple(display_name_terms),
        type_groups=tuple(type_groups),
        publisher_groups=tuple(publisher_groups),
        created_after=tuple(created_after),
        updated_after=tuple(updated_after),
    )


def parse_order_by(order_by: str | None) -> OrderBySpec | None:
    """Parse an ARD §5.3.4 orderBy parameter (e.g. 'displayName', 'updatedAt DESC')."""
    if order_by is None or not order_by.strip():
        return None
    parts = order_by.strip().split()
    max_parts = 2
    if len(parts) > max_parts:
        raise ArdHttpError(
            400,
            f"Invalid orderBy expression {order_by!r}; expected '<field> [ASC|DESC]'",
            error_code="INVALID_ARGUMENT",
        )
    field = _ORDER_FIELD_ALIASES.get(parts[0].lower())
    if field is None:
        raise ArdHttpError(
            400,
            (
                f"Unsupported orderBy field {parts[0]!r}; expected one of "
                "displayName, updatedAt, createdAt, identifier"
            ),
            error_code="INVALID_ARGUMENT",
        )
    direction: OrderDirection = "ASC"
    if len(parts) == max_parts:
        raw_dir = parts[1].upper()
        if raw_dir not in {"ASC", "DESC"}:
            raise ArdHttpError(
                400,
                f"Invalid orderBy direction {parts[1]!r}; expected ASC or DESC",
                error_code="INVALID_ARGUMENT",
            )
        direction = "DESC" if raw_dir == "DESC" else "ASC"
    return OrderBySpec(field=field, direction=direction)


def validate_list_page_size(page_size: int | None) -> int:
    if page_size is None:
        return DEFAULT_LIST_PAGE_SIZE
    if page_size < 1 or page_size > MAX_LIST_PAGE_SIZE:
        raise ArdHttpError(
            400,
            f"pageSize must be between 1 and {MAX_LIST_PAGE_SIZE}",
            error_code="INVALID_ARGUMENT",
        )
    return page_size


def _entry_created_at(entry: CatalogEntry) -> str | None:
    raw = entry.metadata.get("createdAt")
    if isinstance(raw, str) and raw.strip():
        return raw
    if isinstance(entry.data, dict):
        data_created = entry.data.get("createdAt")
        if isinstance(data_created, str) and data_created.strip():
            return data_created
    return None


def _entry_updated_at(entry: CatalogEntry) -> str | None:
    if entry.updatedAt is not None and entry.updatedAt:
        return entry.updatedAt
    raw = entry.metadata.get("updated_at")
    if isinstance(raw, str) and raw.strip():
        return raw
    return None


def _entry_publishers(entry: CatalogEntry) -> set[str]:
    publishers: set[str] = set()
    urn_pub = extract_urn_air_publisher(entry.identifier)
    if urn_pub is not None and urn_pub:
        publishers.add(urn_pub.casefold())
    for key in ("author", "publisher"):
        val = entry.metadata.get(key)
        if isinstance(val, str) and val.strip():
            publishers.add(val.strip().casefold())
        if isinstance(entry.data, dict):
            data_val = entry.data.get(key)
            if isinstance(data_val, str) and data_val.strip():
                publishers.add(data_val.strip().casefold())
    return publishers


def _matches_timestamp(entry_ts: datetime | None, op: str, threshold: datetime) -> bool:
    if entry_ts is None:
        return False
    if op == ">":
        return entry_ts > threshold
    return entry_ts >= threshold


def _matches_time_constraints(
    raw_ts: str | None,
    constraints: tuple[tuple[str, datetime], ...],
) -> bool:
    if not constraints:
        return True
    parsed_ts = _try_parse_timestamp(raw_ts)
    return all(_matches_timestamp(parsed_ts, op, threshold) for op, threshold in constraints)


def matches_list_filter(entry: CatalogEntry, parsed_filter: ListFilter) -> bool:
    """Return True if a CatalogEntry satisfies all Appendix A filter constraints."""
    if parsed_filter.is_empty:
        return True
    name_cf = entry.displayName.casefold()
    entry_type = canonical_media_type(entry.type)
    publishers = _entry_publishers(entry) if parsed_filter.publisher_groups else set()
    return (
        all(term.casefold() in name_cf for term in parsed_filter.display_name_terms)
        and all(entry_type in group for group in parsed_filter.type_groups)
        and all(any(pub in publishers for pub in group) for group in parsed_filter.publisher_groups)
        and _matches_time_constraints(_entry_created_at(entry), parsed_filter.created_after)
        and _matches_time_constraints(_entry_updated_at(entry), parsed_filter.updated_after)
    )


def _entry_sort_key(entry: CatalogEntry, field: OrderField) -> str:
    if field == "identifier":
        return entry.identifier
    if field == "displayName":
        return entry.displayName.casefold()
    if field == "updatedAt":
        return _entry_updated_at(entry) or ""
    return _entry_created_at(entry) or ""


def sort_catalog_entries(
    entries: Sequence[CatalogEntry],
    order_by: OrderBySpec | None,
) -> list[CatalogEntry]:
    """Deterministically sort CatalogEntry items according to orderBy."""
    if order_by is None:
        return sorted(entries, key=lambda item: item.identifier)

    reverse = order_by.direction == "DESC"
    ordered = sorted(entries, key=lambda item: item.identifier)
    return sorted(
        ordered,
        key=lambda item: _entry_sort_key(item, order_by.field),
        reverse=reverse,
    )


def list_static_agents(
    entries: Sequence[CatalogEntry],
    *,
    filter_expr: str | None = None,
    order_by: str | None = None,
    page_size: int | None = None,
    page_token: str | None = None,
    endpoint: str = "/agents",
    secret: bytes | None = None,
) -> ListResponse:
    """Deterministic offset-paginated ListResponse over a static collection of entries."""
    parsed_filter = parse_list_filter(filter_expr)
    parsed_order = parse_order_by(order_by)
    effective_page_size = validate_list_page_size(page_size)
    fingerprint = list_query_fingerprint(
        endpoint=endpoint,
        filter_expr=filter_expr,
        order_by=order_by,
        include_non_running=False,
    )

    offset = 0
    if page_token is not None:
        payload = decode_page_token(page_token, expected_fingerprint=fingerprint, secret=secret)
        raw_offset = payload.get("offset")
        if isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset < 0:
            raise ArdHttpError(400, "Invalid list pageToken offset", error_code="INVALID_ARGUMENT")
        offset = raw_offset

    matched = [entry for entry in entries if matches_list_filter(entry, parsed_filter)]
    ordered = sort_catalog_entries(matched, parsed_order)
    total = len(ordered)
    if offset > 0 and offset >= total:
        raise ArdHttpError(
            400,
            f"pageToken offset {offset} exceeds total items ({total})",
            error_code="INVALID_ARGUMENT",
        )
    page = ordered[offset : offset + effective_page_size]
    next_offset = offset + effective_page_size
    next_token = (
        encode_page_token({"offset": next_offset, "fp": fingerprint}, secret=secret)
        if next_offset < total
        else None
    )
    return ListResponse(items=page, total=total, pageToken=next_token)


def _allowed_types(parsed_filter: ListFilter) -> set[str] | None:
    if not parsed_filter.type_groups:
        return None
    allowed = set(parsed_filter.type_groups[0])
    for group in parsed_filter.type_groups[1:]:
        allowed &= set(group)
    return allowed


def _space_kinds_for_list(allowed_types: set[str] | None) -> list[SpaceResultKind]:
    if allowed_types is None:
        return ["all"]
    kinds: list[SpaceResultKind] = []
    if AGENT_SKILLS_MD_MEDIA_TYPE in allowed_types:
        kinds.append("skill")
    if MCP_SERVER_MEDIA_TYPE in allowed_types:
        kinds.append("mcp")
    if HF_SPACE_MEDIA_TYPE in allowed_types:
        kinds.append("space")
    return kinds


def _should_use_skills_index(
    allowed_types: set[str] | None,
    *,
    allow_skills_index: bool,
    skills_configured: bool,
) -> bool:
    if not allow_skills_index or not skills_configured or allowed_types is None:
        return False
    return bool(allowed_types) and allowed_types.issubset(_CANONICAL_SKILL_MEDIA_TYPES)


def _hub_sort_params(order_by: OrderBySpec | None) -> tuple[str, int]:
    if order_by is None:
        return "lastModified", -1
    if order_by.field == "updatedAt":
        return "lastModified", -1 if order_by.direction == "DESC" else 1
    if order_by.field == "createdAt":
        return "createdAt", -1 if order_by.direction == "DESC" else 1
    raise ArdHttpError(
        400,
        (
            f"Unsupported orderBy field {order_by.field!r} for Hub Spaces listing; "
            "supported fields are: updatedAt, createdAt (with optional ASC or DESC)"
        ),
        error_code="INVALID_ARGUMENT",
    )


def _decode_spaces_list_token(
    page_token: str | None,
    *,
    fingerprint: str,
    secret: bytes | None,
) -> tuple[str | None, int]:
    if page_token is None:
        return None, 0
    payload = decode_page_token(page_token, expected_fingerprint=fingerprint, secret=secret)
    if payload.get("kind") != "spaces":
        raise ArdHttpError(
            400,
            "pageToken does not match the current listing backend",
            error_code="INVALID_ARGUMENT",
        )
    cursor = payload.get("cursor")
    skip = payload.get("skip", 0)
    if cursor is not None and not isinstance(cursor, str):
        raise ArdHttpError(400, "Invalid list pageToken cursor", error_code="INVALID_ARGUMENT")
    if isinstance(skip, bool) or not isinstance(skip, int) or skip < 0:
        raise ArdHttpError(400, "Invalid list pageToken skip", error_code="INVALID_ARGUMENT")
    return cursor, skip


def _list_from_skills_index(
    *,
    parsed_filter: ListFilter,
    parsed_order: OrderBySpec | None,
    page_size: int,
    page_token: str | None,
    fingerprint: str,
    list_skills: ListSkillsFn,
    secret: bytes | None,
) -> ListResponse:
    offset = 0
    if page_token is not None:
        payload = decode_page_token(page_token, expected_fingerprint=fingerprint, secret=secret)
        if payload.get("kind") != "skills":
            raise ArdHttpError(
                400,
                "pageToken does not match the current listing backend",
                error_code="INVALID_ARGUMENT",
            )
        raw_offset = payload.get("offset")
        if isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset < 0:
            raise ArdHttpError(400, "Invalid list pageToken offset", error_code="INVALID_ARGUMENT")
        offset = raw_offset

    if parsed_order is not None and not (
        parsed_order.field == "identifier" and parsed_order.direction == "ASC"
    ):
        raise ArdHttpError(
            400,
            (
                f"Unsupported orderBy {parsed_order.field} {parsed_order.direction} for "
                "Skills index listing; supported orderBy is: identifier ASC"
            ),
            error_code="INVALID_ARGUMENT",
        )
    raw_items, has_more = list_skills(offset=offset, limit=page_size)
    ordered = [item for item in raw_items if matches_list_filter(item, parsed_filter)]
    next_token = (
        encode_page_token(
            {"kind": "skills", "offset": offset + page_size, "fp": fingerprint},
            secret=secret,
        )
        if has_more
        else None
    )
    return ListResponse(items=ordered, pageToken=next_token)


def list_hf_agents(  # noqa: C901, PLR0912, PLR0913, PLR0915 - orchestrates Hub cursor pagination.
    *,
    filter_expr: str | None = None,
    order_by: str | None = None,
    page_size: int | None = None,
    page_token: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    endpoint: str = "/agents",
    include_non_running: bool = False,
    token: bool | str | None = None,
    lister: SpaceLister | None = None,
    list_skills: ListSkillsFn = list_hf_skills,
    allow_skills_index: bool = True,
    skills_configured: bool = False,
    secret: bytes | None = None,
) -> ListResponse:
    """List Hugging Face agents deterministically for GET /agents and CLI `list --local`."""
    parsed_filter = parse_list_filter(filter_expr)
    parsed_order = parse_order_by(order_by)
    effective_page_size = validate_list_page_size(page_size)
    fingerprint = list_query_fingerprint(
        endpoint=endpoint,
        filter_expr=filter_expr,
        order_by=order_by,
        include_non_running=include_non_running,
    )

    allowed_types = _allowed_types(parsed_filter)
    if _should_use_skills_index(
        allowed_types,
        allow_skills_index=allow_skills_index,
        skills_configured=skills_configured,
    ):
        return _list_from_skills_index(
            parsed_filter=parsed_filter,
            parsed_order=parsed_order,
            page_size=effective_page_size,
            page_token=page_token,
            fingerprint=fingerprint,
            list_skills=list_skills,
            secret=secret,
        )

    sort_field, sort_direction = _hub_sort_params(parsed_order)
    space_kinds = _space_kinds_for_list(allowed_types)
    if not space_kinds:
        if page_token is not None:
            decode_page_token(page_token, expected_fingerprint=fingerprint, secret=secret)
        return ListResponse(items=[])

    current_cursor, current_skip = _decode_spaces_list_token(
        page_token,
        fingerprint=fingerprint,
        secret=secret,
    )
    api = lister or HfSpaceLister()
    hub_filter = [MCP_SERVER_TAG] if space_kinds == ["mcp"] else None
    hub_search = parsed_filter.display_name_terms[0] if parsed_filter.display_name_terms else None
    hub_author: str | None = None
    if (
        len(parsed_filter.publisher_groups) == 1
        and len(parsed_filter.publisher_groups[0]) == 1
        and parsed_filter.publisher_groups[0][0] != "huggingface.co"
    ):
        hub_author = parsed_filter.publisher_groups[0][0]

    collected: list[CatalogEntry] = []
    next_token_payload: dict[str, Any] | None = None

    for _ in range(MAX_UPSTREAM_LIST_PAGES):
        upstream_page = api.list_spaces(
            limit=effective_page_size,
            cursor=current_cursor,
            search=hub_search,
            author=hub_author,
            filter=hub_filter,
            sort=sort_field,
            direction=sort_direction,
            token=token,
        )
        page_entries: list[CatalogEntry] = []
        for space in upstream_page.spaces:
            if not include_non_running and not is_running_space(space):
                continue
            for kind in space_kinds:
                for entry in catalog_entries_for_space(space, kind=kind, base_url=base_url):
                    if matches_list_filter(entry, parsed_filter):
                        page_entries.append(entry)

        remaining_in_page = page_entries[current_skip:]
        needed = effective_page_size - len(collected)
        take = remaining_in_page[:needed]
        collected.extend(take)

        consumed_in_page = current_skip + len(take)
        if consumed_in_page < len(page_entries):
            next_token_payload = {
                "kind": "spaces",
                "cursor": current_cursor,
                "skip": consumed_in_page,
                "fp": fingerprint,
            }
            break

        if upstream_page.next_cursor is None:
            next_token_payload = None
            break

        if len(collected) >= effective_page_size:
            next_token_payload = {
                "kind": "spaces",
                "cursor": upstream_page.next_cursor,
                "skip": 0,
                "fp": fingerprint,
            }
            break

        current_cursor = upstream_page.next_cursor
        current_skip = 0
        next_token_payload = {
            "kind": "spaces",
            "cursor": current_cursor,
            "skip": 0,
            "fp": fingerprint,
        }

    next_token = (
        encode_page_token(next_token_payload, secret=secret)
        if next_token_payload is not None
        else None
    )
    return ListResponse(items=collected, pageToken=next_token)
