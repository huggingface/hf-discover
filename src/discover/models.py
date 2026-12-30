from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import unquote, urlparse
from uuid import UUID

from pydantic import AfterValidator, AnyUrl, BaseModel, ConfigDict, Field, model_validator

FederationMode = Literal["auto", "referrals", "none"]
JsonLdContext = str | dict[str, Any] | list[str | dict[str, Any]]
RegistryMediaType = Literal["application/ai-registry", "application/ai-registry+json"]

URN_AIR_COMPONENT = r"(?:[A-Za-z0-9._~!$&'()*+,;=@/-]|%[0-9a-fA-F]{2})+"
_URN_AIR_TLD = r"(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9](?:[A-Za-z0-9-]{0,57}[A-Za-z0-9])?)"
_URN_AIR_PUBLISHER = (
    r"(?P<publisher>(?=.{1,253}:)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    + _URN_AIR_TLD
    + r")"
)
URN_AIR_IDENTIFIER_RE = re.compile(
    rf"urn:air:{_URN_AIR_PUBLISHER}:(?P<name>{URN_AIR_COMPONENT})"
    rf"(?::(?P<kind>{URN_AIR_COMPONENT}))?"
)
URN_AIR_SCHEMA_RE = re.compile(
    rf"urn:air:(?P<publisher>[a-zA-Z0-9.-]+):(?P<name>{URN_AIR_COMPONENT})"
    rf"(?::(?P<kind>{URN_AIR_COMPONENT}))?"
)
_BARE_DOMAIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)+")


def _validate_urn_air_identifier(value: str) -> str:
    if URN_AIR_IDENTIFIER_RE.fullmatch(value) is not None:
        return value
    raise ValueError(
        "identifier must use domain-anchored ARD URN format urn:air:<publisher>:<name>[:<kind>]"
    )


def _validate_urn_air_schema_identifier(value: str) -> str:
    if URN_AIR_SCHEMA_RE.fullmatch(value) is not None:
        return value
    raise ValueError(
        "identifier must match ARD schema URN format urn:air:<publisher>:<name>[:<kind>]"
    )


def _validate_remote_identifier(value: str) -> str:
    """ARD 1.0 §4.2 allows absolute URIs, not just publisher-anchored AIR URNs."""
    if value.lower().startswith("urn:air:"):
        return _validate_urn_air_schema_identifier(value)
    # URL parsers may silently escape invalid characters or strip whitespace.
    if re.search(r"[^A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]|%(?![0-9A-Fa-f]{2})", value):
        raise ValueError("identifier must be an absolute URI")

    # Validate without returning a normalized URL: identifiers are opaque deduplication keys.
    uri = AnyUrl(value)
    if uri.scheme == "urn":
        _validate_remote_urn(value)
    elif uri.scheme in {"http", "https"}:
        _validate_http_url_string(value)
    return value


def _validate_remote_urn(value: str) -> None:
    namespace, _, name = value[4:].partition(":")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,30}[A-Za-z0-9]", namespace) or not name:
        raise ValueError("expected urn:<namespace>:<name>")
    if namespace.lower() == "uuid" and str(UUID(name)) != name.lower():
        raise ValueError("expected urn:uuid:<hyphenated UUID>")


def _validate_non_empty_string(value: str) -> str:
    if not value.strip():
        raise ValueError("value must be a non-empty string")
    return value


def extract_urn_air_publisher(identifier: str) -> str | None:
    match = URN_AIR_SCHEMA_RE.fullmatch(identifier)
    if match is None:
        return None
    publisher = match.group("publisher")
    return publisher if isinstance(publisher, str) else None


_MIN_URN_AIR_PARTS = 4


def urn_air_publisher(identifier: str) -> str:
    publisher = extract_urn_air_publisher(identifier)
    if publisher is not None:
        return publisher
    parts = identifier.split(":", 3)
    if len(parts) >= _MIN_URN_AIR_PARTS and parts[0] == "urn" and parts[1] == "air":
        return parts[2]
    raise ValueError(f"not a urn:air identifier: {identifier!r}")


def urn_air_name(identifier: str) -> str:
    parts = identifier.split(":", 4)
    if len(parts) >= _MIN_URN_AIR_PARTS and parts[0] == "urn" and parts[1] == "air":
        return parts[3]
    return synthesize_display_name(identifier)


def synthesize_display_name(identifier: str) -> str:
    """Synthesize a display name from an identifier per AI Catalog v0.9 step 3."""
    if identifier.startswith("urn:air:"):
        parts = identifier.split(":", 4)
        if len(parts) >= _MIN_URN_AIR_PARTS and parts[3]:
            return parts[3]
    trimmed = identifier.rstrip(":/")
    if not trimmed:
        return identifier
    split_at = max(trimmed.rfind(":"), trimmed.rfind("/"))
    if split_at >= 0 and split_at + 1 < len(trimmed):
        return trimmed[split_at + 1 :]
    return trimmed


def _extract_did_web_domain(raw: str) -> str | None:
    rest = raw[len("did:web:") :]
    raw_domain = rest.split(":", 1)[0]
    if not raw_domain:
        return None
    host = unquote(raw_domain).split(":", 1)[0].strip().lower()
    return host or None


def extract_trust_domain(identity: str) -> str | None:
    """Extract the trust domain from a trustManifest.identity per ARD §4.5.1."""
    raw = identity.strip()
    lower = raw.lower()
    if lower.startswith(("spiffe://", "https://")):
        parsed = urlparse(raw)
        return parsed.hostname.lower() if parsed.hostname is not None and parsed.hostname else None
    if lower.startswith("did:web:"):
        return _extract_did_web_domain(raw)
    if (
        raw
        and "://" not in raw
        and ":" not in raw
        and "/" not in raw
        and _BARE_DOMAIN_RE.fullmatch(raw) is not None
    ):
        return raw.lower()
    return None


@dataclass(frozen=True)
class PublisherBindingResult:
    aligned: bool
    publisher: str | None
    trust_domain: str | None
    reason: str = ""


def _evaluate_binding(publisher: str, identity: object) -> PublisherBindingResult:
    if not isinstance(identity, str) or not identity.strip():
        return PublisherBindingResult(
            aligned=False,
            publisher=publisher,
            trust_domain=None,
            reason="trustManifest.identity is missing or empty",
        )
    trust_domain = extract_trust_domain(identity)
    if trust_domain is None:
        return PublisherBindingResult(
            aligned=False,
            publisher=publisher,
            trust_domain=None,
            reason=f"cannot extract trust domain from trustManifest.identity {identity!r}",
        )
    aligned = trust_domain.casefold() == publisher.casefold()
    reason = (
        ""
        if aligned
        else (
            f"publisher-authority mismatch: URN publisher {publisher!r} != "
            f"trustManifest domain {trust_domain!r} ({identity!r})"
        )
    )
    return PublisherBindingResult(
        aligned=aligned,
        publisher=publisher,
        trust_domain=trust_domain,
        reason=reason,
    )


def check_publisher_authority_binding(
    identifier: str,
    trust_manifest: dict[str, Any] | None,
) -> PublisherBindingResult | None:
    """Verify structural §4.5.1 publisher-authority binding (no crypto)."""
    if trust_manifest is None:
        return None
    publisher = extract_urn_air_publisher(identifier)
    if publisher is None:
        return None
    return _evaluate_binding(publisher, trust_manifest.get("identity"))


UrnAirIdentifier = Annotated[str, AfterValidator(_validate_urn_air_identifier)]
UrnAirSchemaIdentifier = Annotated[str, AfterValidator(_validate_urn_air_schema_identifier)]
NonEmptyString = Annotated[str, AfterValidator(_validate_non_empty_string)]


def _validate_trust_manifest_structure(trust_manifest: dict[str, Any] | None) -> None:
    if trust_manifest is None:
        return
    identity = trust_manifest.get("identity")
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError("trustManifest.identity must be a non-empty string")


def _validate_jsonld_id_matches_identifier(jsonld_id: str | None, identifier: str) -> None:
    if jsonld_id is None:
        return
    if jsonld_id.startswith("urn:air:") and jsonld_id != identifier:
        raise ValueError("@id urn:air identifier must equal identifier")


def _validate_http_url_string(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("url must be an absolute http(s) URL")
    return value


HttpUrlString = Annotated[str, AfterValidator(_validate_http_url_string)]


class _BaseEntry(BaseModel):
    """Shared ARD v0.91 entry fields."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    jsonld_context: JsonLdContext | None = Field(default=None, alias="@context")
    jsonld_id: str | None = Field(default=None, alias="@id")
    identifier: UrnAirIdentifier
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    representativeQueries: list[str] = Field(default_factory=list)
    version: str | None = None
    updatedAt: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    trustManifest: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_entry_invariants(self) -> _BaseEntry:
        _validate_trust_manifest_structure(self.trustManifest)
        _validate_jsonld_id_matches_identifier(self.jsonld_id, self.identifier)
        return self


class CatalogEntry(_BaseEntry):
    """ARD v0.91 entry."""

    displayName: str
    type: str
    url: str | None = None
    data: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_value_or_reference(self) -> CatalogEntry:
        if (self.url is None) == (self.data is None):
            raise ValueError("exactly one of url or data must be present")
        return self


class AiCatalogEntry(BaseModel):
    """AI Catalog v0.9 entry: loose identifier, optional displayName, any JSON value for data."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    jsonld_context: JsonLdContext | None = Field(default=None, alias="@context")
    jsonld_id: str | None = Field(default=None, alias="@id")
    identifier: NonEmptyString
    displayName: str | None = None
    type: NonEmptyString
    url: str | None = None
    data: Any = None
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    representativeQueries: list[str] = Field(default_factory=list)
    version: str | None = None
    updatedAt: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    trustManifest: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_ai_catalog_entry(self) -> AiCatalogEntry:
        _validate_trust_manifest_structure(self.trustManifest)
        _validate_jsonld_id_matches_identifier(self.jsonld_id, self.identifier)
        if self.url is not None and not self.url.strip():
            raise ValueError("url must be a non-empty string when present")
        if (self.url is None) == (self.data is None):
            raise ValueError("exactly one of url or data must be present")
        return self

    def resolved_display_name(self) -> str:
        if self.displayName is not None and self.displayName.strip():
            return self.displayName
        return synthesize_display_name(self.identifier)


class RegistryReferral(BaseModel):
    """ARD v0.91 RegistryReferral carrying a complete search endpoint URL."""

    model_config = ConfigDict(extra="allow")

    identifier: UrnAirSchemaIdentifier
    displayName: str
    type: RegistryMediaType
    url: HttpUrlString
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SearchQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    jsonld_context: JsonLdContext | None = Field(
        default=None,
        alias="@context",
        description=(
            "Optional JSON-LD context binding prefixes used in filter keys, layered on the "
            "ARD base context."
        ),
    )
    text: str = Field(
        description="Natural-language search query, for example 'remove image background'.",
        examples=["remove image background"],
    )
    filter: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Structured field-path constraints. Use `type` to constrain artifact media "
            "types, for example `{'type': ['application/mcp-server-card+json']}`."
        ),
        examples=[
            {"type": ["application/agent-skills+md"]},
            {"type": ["application/vnd.huggingface.space+json"]},
            {"type": ["application/mcp-server-card+json"]},
        ],
    )


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: SearchQuery
    federation: FederationMode = Field(
        default="auto",
        description="Federation mode requested by the client: auto, referrals, or none.",
    )
    pageSize: int = Field(default=10, ge=1, le=100, description="Maximum results to return.")
    pageToken: str | None = Field(
        default=None,
        description="Opaque pagination token from a previous response, when supported.",
    )


class SearchResult(CatalogEntry):
    score: int = Field(ge=0, le=100)
    source: str


class SearchResponse(BaseModel):
    results: list[SearchResult]
    referrals: list[RegistryReferral] = Field(default_factory=list)
    pageToken: str | None = None


class CatalogSearchResult(BaseModel):
    """Search result usable for both ARD remote search results and AI Catalog static entries."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    jsonld_context: JsonLdContext | None = Field(default=None, alias="@context")
    jsonld_id: str | None = Field(default=None, alias="@id")
    identifier: NonEmptyString
    displayName: str | None = None
    type: str | None = None
    url: str | None = None
    data: Any = None
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    representativeQueries: list[str] = Field(default_factory=list)
    version: str | None = None
    updatedAt: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    trustManifest: dict[str, Any] | None = None
    score: int | None = Field(default=None, ge=0, le=100)
    source: str | None = None

    @model_validator(mode="after")
    def validate_search_result_invariants(self) -> CatalogSearchResult:
        _validate_trust_manifest_structure(self.trustManifest)
        _validate_jsonld_id_matches_identifier(self.jsonld_id, self.identifier)
        if self.url is not None and self.data is not None:
            raise ValueError("url and data are mutually exclusive")
        return self


class RemoteSearchResult(CatalogSearchResult):
    """Remote results may use ARD 1.0 identifiers or partial v0.91 entries."""

    identifier: Annotated[str, AfterValidator(_validate_remote_identifier)]


class RemoteSearchResponse(BaseModel):
    results: list[RemoteSearchResult]
    referrals: list[RegistryReferral] = Field(default_factory=list)
    pageToken: str | None = None


class NavigationSearchResponse(BaseModel):
    results: list[CatalogSearchResult]
    referrals: list[RegistryReferral] = Field(default_factory=list)
    pageToken: str | None = None


class ListResponse(BaseModel):
    """ARD v0.91 §5.3.4 List (GET /agents) response."""

    items: list[CatalogEntry]
    total: int | None = None
    pageToken: str | None = None


class RemoteListResponse(BaseModel):
    """Lenient ARD v0.91 §5.3.4 List response parsed from remote registries."""

    items: list[CatalogSearchResult]
    total: int | None = None
    pageToken: str | None = None
