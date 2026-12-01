from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from discover.models import extract_urn_air_publisher

if TYPE_CHECKING:
    from discover.models import (
        CatalogSearchResult,
        JsonLdContext,
        RemoteSearchResult,
        SearchQuery,
        SearchResult,
    )

    ResultT = TypeVar("ResultT", SearchResult, RemoteSearchResult, CatalogSearchResult)

ARD_CONTEXT_URL = "https://agenticresourcediscovery.org/context/v1"
AGENT_SKILLS_MD_CANONICAL = "application/agent-skills+md"
_AGENT_SKILLS_PROFILE = "urn:air:agent-skills"
ARD_NS = "https://agenticresourcediscovery.org/ns#"
ARD_MEDIA_TYPE_IRI = f"{ARD_NS}mediaType"
OPAQUE_MEMBER_IRIS = frozenset(
    {
        f"{ARD_NS}metadata",
        f"{ARD_NS}trustManifest",
        f"{ARD_NS}data",
    }
)
_GEN_DELIMS = frozenset(":/?#[]@")
_MAX_TERM_RESOLUTION_DEPTH = 16

BASE_CONTEXT_TERMS: dict[str, str] = {
    "ard": ARD_NS,
    "id": "@id",
    "identifier": f"{ARD_NS}identifier",
    "displayName": f"{ARD_NS}displayName",
    "type": ARD_MEDIA_TYPE_IRI,
    "url": f"{ARD_NS}url",
    "data": f"{ARD_NS}data",
    "representativeQueries": f"{ARD_NS}representativeQueries",
    "capabilities": f"{ARD_NS}capabilities",
    "tags": f"{ARD_NS}tags",
    "description": f"{ARD_NS}description",
    "version": f"{ARD_NS}version",
    "updatedAt": f"{ARD_NS}updatedAt",
    "metadata": f"{ARD_NS}metadata",
    "trustManifest": f"{ARD_NS}trustManifest",
}


class UnsupportedJsonLdContextError(ValueError):
    """Raised when a query or entry uses an unsupported JSON-LD context construct."""


@dataclass(frozen=True)
class JsonLdTermContext:
    terms: dict[str, str | None]
    prefixes: frozenset[str]
    vocab: str


@dataclass(frozen=True)
class CompiledFilterClause:
    is_publisher: bool
    target_iri: str
    rest_path: tuple[str, ...]
    expected_values: tuple[Any, ...]


def _is_absolute_iri(value: str) -> bool:
    return value.startswith(("http://", "https://", "urn:"))


def _is_prefix_value(value: str) -> bool:
    return bool(value) and not value.startswith("@") and value[-1] in _GEN_DELIMS


def _parse_term_object(key: str, value: dict[str, Any]) -> tuple[str | None, bool | None]:
    unsupported = [k for k in value if k.startswith("@") and k not in {"@id", "@prefix"}]
    if unsupported:
        raise UnsupportedJsonLdContextError(
            f"Unsupported JSON-LD term keyword(s) for {key!r}: {', '.join(unsupported)}"
        )
    term_id = value.get("@id")
    if term_id is None and "@id" in value:
        return None, False
    if not isinstance(term_id, str):
        raise UnsupportedJsonLdContextError(f"Unsupported JSON-LD term object for {key!r}")
    prefix_flag = value.get("@prefix", False)
    if not isinstance(prefix_flag, bool):
        raise UnsupportedJsonLdContextError(f"@prefix for {key!r} must be a boolean")
    return term_id, prefix_flag


def _parse_layer_term(key: str, value: Any) -> tuple[str | None, bool | None]:
    if value is None:
        return None, False
    if isinstance(value, str):
        return value, None
    if isinstance(value, dict):
        return _parse_term_object(key, value)
    raise UnsupportedJsonLdContextError(f"Unsupported JSON-LD context definition for {key!r}")


def _resolve_layer_target(
    raw_target: str,
    *,
    layer_raw: dict[str, tuple[str | None, bool | None]],
    active_terms: dict[str, str | None],
    active_prefixes: set[str],
    vocab: str,
    resolving: set[str],
) -> str | None:
    if len(resolving) > _MAX_TERM_RESOLUTION_DEPTH:
        raise UnsupportedJsonLdContextError(f"Cyclic JSON-LD term definition for {raw_target!r}")
    if raw_target.startswith("@") or _is_absolute_iri(raw_target):
        return raw_target
    if raw_target in layer_raw:
        return _materialize_layer_term(
            raw_target,
            layer_raw=layer_raw,
            active_terms=active_terms,
            active_prefixes=active_prefixes,
            vocab=vocab,
            resolving=resolving,
        )
    if raw_target in active_terms:
        return active_terms[raw_target]
    prefix, sep, suffix = raw_target.partition(":")
    if sep:
        base = _resolve_prefix_base(
            prefix,
            layer_raw=layer_raw,
            active_terms=active_terms,
            active_prefixes=active_prefixes,
            vocab=vocab,
            resolving=resolving,
        )
        resolved = f"{base}{suffix}" if base is not None else raw_target
    else:
        resolved = f"{vocab}{raw_target}" if vocab else raw_target
    return resolved


def _resolve_prefix_base(
    prefix: str,
    *,
    layer_raw: dict[str, tuple[str | None, bool | None]],
    active_terms: dict[str, str | None],
    active_prefixes: set[str],
    vocab: str,
    resolving: set[str],
) -> str | None:
    if prefix in layer_raw:
        expanded = _materialize_layer_term(
            prefix,
            layer_raw=layer_raw,
            active_terms=active_terms,
            active_prefixes=active_prefixes,
            vocab=vocab,
            resolving=resolving,
        )
        if prefix in active_prefixes and expanded is not None and not expanded.startswith("@"):
            return expanded
        return None
    if prefix in active_prefixes:
        base = active_terms.get(prefix)
        if base is not None and not base.startswith("@"):
            return base
    return None


def _materialize_layer_term(
    key: str,
    *,
    layer_raw: dict[str, tuple[str | None, bool | None]],
    active_terms: dict[str, str | None],
    active_prefixes: set[str],
    vocab: str,
    resolving: set[str],
) -> str | None:
    if key in resolving:
        raise UnsupportedJsonLdContextError(f"Cyclic JSON-LD term definition for {key!r}")
    raw_target, explicit_prefix = layer_raw[key]
    if raw_target is None:
        active_terms[key] = None
        active_prefixes.discard(key)
        return None
    resolving.add(key)
    try:
        expanded = _resolve_layer_target(
            raw_target,
            layer_raw=layer_raw,
            active_terms=active_terms,
            active_prefixes=active_prefixes,
            vocab=vocab,
            resolving=resolving,
        )
    finally:
        resolving.discard(key)
    active_terms[key] = expanded
    is_prefix = explicit_prefix is True or (
        explicit_prefix is None and expanded is not None and _is_prefix_value(expanded)
    )
    if is_prefix:
        active_prefixes.add(key)
    else:
        active_prefixes.discard(key)
    return expanded


def _expand_vocab(
    raw_vocab: str,
    terms: dict[str, str | None],
    prefixes: set[str],
) -> str:
    if not raw_vocab or _is_absolute_iri(raw_vocab):
        return raw_vocab
    if raw_vocab in terms:
        mapped = terms[raw_vocab]
        return mapped if mapped is not None and not mapped.startswith("@") else raw_vocab
    prefix, sep, suffix = raw_vocab.partition(":")
    if sep and prefix in prefixes:
        base = terms.get(prefix)
        if base is not None and not base.startswith("@"):
            return f"{base}{suffix}"
    return raw_vocab


def _apply_context_object(
    context: dict[str, Any],
    terms: dict[str, str | None],
    prefixes: set[str],
    vocab: str,
) -> str:
    for key in context:
        if key.startswith("@") and key != "@vocab":
            raise UnsupportedJsonLdContextError(f"Unsupported JSON-LD context keyword: {key!r}")
    if "@vocab" in context:
        raw_vocab = context["@vocab"]
        if raw_vocab is None:
            vocab = ""
        elif isinstance(raw_vocab, str):
            vocab = _expand_vocab(raw_vocab, terms, prefixes)
        else:
            raise UnsupportedJsonLdContextError("@vocab must be a string or null")

    layer_raw = {
        key: _parse_layer_term(key, value)
        for key, value in context.items()
        if not key.startswith("@")
    }
    for key in layer_raw:
        _materialize_layer_term(
            key,
            layer_raw=layer_raw,
            active_terms=terms,
            active_prefixes=prefixes,
            vocab=vocab,
            resolving=set(),
        )
    return vocab


def _unquote_media_param(value: str) -> str:
    stripped = value.strip()
    min_quoted_len = 2
    if len(stripped) >= min_quoted_len and stripped[0] == '"' and stripped[-1] == '"':
        return stripped[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return stripped


def canonical_media_type(raw: str) -> str:
    """Normalize an IANA media type and map equivalent Agent Skills forms."""
    segments = [segment.strip() for segment in raw.split(";") if segment.strip()]
    if not segments:
        return ""
    main_type = segments[0].lower()
    params: dict[str, str] = {}
    for segment in segments[1:]:
        name, sep, value = segment.partition("=")
        if sep:
            params[name.strip().lower()] = _unquote_media_param(value)
    if main_type == "text/markdown" and params == {"profile": _AGENT_SKILLS_PROFILE}:
        return AGENT_SKILLS_MD_CANONICAL
    if not params:
        return main_type
    formatted_params = "; ".join(f'{k}="{v}"' for k, v in sorted(params.items()))
    return f"{main_type}; {formatted_params}"


def _apply_context_item(
    item: str | dict[str, Any],
    terms: dict[str, str | None],
    prefixes: set[str],
    vocab: str,
    *,
    allow_unknown_remote: bool = False,
) -> str:
    if isinstance(item, str):
        if item != ARD_CONTEXT_URL:
            if allow_unknown_remote:
                return vocab
            raise UnsupportedJsonLdContextError(f"Unsupported remote JSON-LD context URI: {item!r}")
        terms.update(BASE_CONTEXT_TERMS)
        prefixes.add("ard")
        return ARD_NS
    return _apply_context_object(item, terms, prefixes, vocab)


def effective_context(
    raw_context: JsonLdContext | None,
    *,
    allow_unknown_remote: bool = False,
) -> JsonLdTermContext:
    terms: dict[str, str | None] = dict(BASE_CONTEXT_TERMS)
    prefixes: set[str] = {"ard"}
    vocab = ARD_NS
    if isinstance(raw_context, list):
        for item in raw_context:
            vocab = _apply_context_item(
                item,
                terms,
                prefixes,
                vocab,
                allow_unknown_remote=allow_unknown_remote,
            )
    elif raw_context is not None:
        vocab = _apply_context_item(
            raw_context,
            terms,
            prefixes,
            vocab,
            allow_unknown_remote=allow_unknown_remote,
        )
    return JsonLdTermContext(terms=terms, prefixes=frozenset(prefixes), vocab=vocab)


def expand_term(term: str, ctx: JsonLdTermContext) -> str | None:
    if term.startswith("@") or _is_absolute_iri(term):
        return term
    if term in ctx.terms:
        return ctx.terms[term]
    prefix, sep, suffix = term.partition(":")
    if sep:
        base = ctx.terms.get(prefix) if prefix in ctx.prefixes else None
        return f"{base}{suffix}" if base is not None and not base.startswith("@") else term
    return f"{ctx.vocab}{term}" if ctx.vocab else term


def resolve_filter_key(field: str, ctx: JsonLdTermContext) -> tuple[str | None, tuple[str, ...]]:
    if not _is_absolute_iri(field) and "." in field:
        head, _, tail = field.partition(".")
        head_iri = expand_term(head, ctx)
        if head_iri in OPAQUE_MEMBER_IRIS:
            return head_iri, tuple(tail.split("."))
    return expand_term(field, ctx), ()


def compile_query_filters(query: SearchQuery) -> tuple[CompiledFilterClause, ...]:
    ctx = effective_context(query.jsonld_context)
    clauses: list[CompiledFilterClause] = []
    for field, expected in query.filter.items():
        expected_values = tuple(expected) if isinstance(expected, list) else (expected,)
        if field == "publisher":
            clauses.append(
                CompiledFilterClause(
                    is_publisher=True,
                    target_iri="",
                    rest_path=(),
                    expected_values=expected_values,
                )
            )
            continue
        target_iri, rest_path = resolve_filter_key(field, ctx)
        clauses.append(
            CompiledFilterClause(
                is_publisher=False,
                target_iri=target_iri or "",
                rest_path=rest_path,
                expected_values=expected_values,
            )
        )
    return tuple(clauses)


def compiled_media_type_filters(clauses: tuple[CompiledFilterClause, ...]) -> list[str]:
    values: list[str] = []
    for clause in clauses:
        if clause.target_iri == ARD_MEDIA_TYPE_IRI and not clause.rest_path:
            values.extend(value for value in clause.expected_values if isinstance(value, str))
    return values


def entry_values_at_path(value: Any, path: tuple[str, ...]) -> list[Any]:
    if not path:
        return value if isinstance(value, list) else [value]
    if isinstance(value, list):
        return [item for child in value for item in entry_values_at_path(child, path)]
    if not isinstance(value, dict):
        return []
    current = value.get(path[0])
    return [] if current is None else entry_values_at_path(current, path[1:])


def _json_equals(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _json_equals(a, b) for a, b in zip(actual, expected, strict=True)
        )
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _json_equals(actual[k], expected[k]) for k in actual
        )
    return (
        type(actual) is type(expected) and bool(actual == expected)
        if isinstance(actual, (dict, list))
        else bool(actual == expected)
    )


def _entry_iri_values(entry: SearchResult | CatalogSearchResult) -> dict[str, list[Any]]:
    payload = entry.model_dump(by_alias=True, exclude_none=True)
    entry_ctx = effective_context(payload.get("@context"), allow_unknown_remote=True)
    by_iri: dict[str, list[Any]] = {}
    for key, value in payload.items():
        if key == "@context":
            continue
        iri = expand_term(key, entry_ctx)
        if iri is not None:
            by_iri.setdefault(iri, []).append(value)
    return by_iri


def _clause_value_matches(
    actual: Any,
    expected: Any,
    *,
    is_media_type: bool,
) -> bool:
    if is_media_type and isinstance(actual, str) and isinstance(expected, str):
        return canonical_media_type(actual) == canonical_media_type(expected)
    return _json_equals(actual, expected)


def matches_compiled_filters(
    entry: SearchResult | CatalogSearchResult,
    clauses: tuple[CompiledFilterClause, ...],
) -> bool:
    by_iri = _entry_iri_values(entry)
    for clause in clauses:
        if clause.is_publisher:
            publisher = extract_urn_air_publisher(entry.identifier)
            actual_values: list[Any] = [publisher] if publisher is not None else []
        else:
            raw_values = by_iri.get(clause.target_iri, [])
            actual_values = [
                item
                for value in raw_values
                for item in entry_values_at_path(value, clause.rest_path)
            ]
        is_media_type = clause.target_iri == ARD_MEDIA_TYPE_IRI and not clause.rest_path
        if not any(
            _clause_value_matches(actual, expected, is_media_type=is_media_type)
            for actual in actual_values
            for expected in clause.expected_values
        ):
            return False
    return True


def apply_compiled_filters(
    results: list[ResultT],
    clauses: tuple[CompiledFilterClause, ...],
) -> list[ResultT]:
    if not clauses:
        return results
    return [result for result in results if matches_compiled_filters(result, clauses)]


def apply_query_filters(
    results: list[ResultT],
    query: SearchQuery,
) -> list[ResultT]:
    if not query.filter:
        return results
    return apply_compiled_filters(results, compile_query_filters(query))
