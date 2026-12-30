from __future__ import annotations

import pytest
from pydantic import ValidationError

from discover.filters import (
    ARD_CONTEXT_URL,
    UnsupportedJsonLdContextError,
    apply_query_filters,
    effective_context,
    expand_term,
)
from discover.hf_spaces import AGENT_SKILLS_MD_MEDIA_TYPE
from discover.models import (
    CatalogEntry,
    RegistryReferral,
    RemoteSearchResult,
    SearchQuery,
    SearchResult,
    check_publisher_authority_binding,
    urn_air_name,
)


@pytest.mark.parametrize(
    ("identifier", "expected_name"),
    [
        ("urn:air:example.com:weather-server", "weather-server"),
        ("urn:air:example.com:image-editor:skill", "image-editor"),
        ("urn:air:huggingface.co:spaces/alice/demo:space", "spaces/alice/demo"),
        ("urn:air:huggingface.co:skills/vision/train:skill", "skills/vision/train"),
        ("urn:air:example.xn--p1ai:weather", "weather"),
        ("urn:air:example.com:engineering.code-review%20v1:mcp", "engineering.code-review%20v1"),
    ],
)
def test_catalog_entry_accepts_unified_urn_air_grammar(
    identifier: str,
    expected_name: str,
) -> None:
    entry = CatalogEntry(
        identifier=identifier,
        displayName="Example Resource",
        type=AGENT_SKILLS_MD_MEDIA_TYPE,
        url="https://example.com/SKILL.md",
    )

    assert entry.identifier == identifier
    assert urn_air_name(entry.identifier) == expected_name


@pytest.mark.parametrize(
    "identifier",
    [
        "urn:uuid:01d6cb88-4ef2-5a74-b787-378630f99b97",
        "urn:ai:example.com:image-editor:skill",
        "urn:test:example.com:image-editor",
        "urn:air:example:image-editor",
        "urn:air:huggingface.co:space:alice:demo",
        "urn:air:example.com:image-editor::skill",
        "https://example.com/skill/image-editor",
    ],
)
def test_catalog_entry_rejects_invalid_and_legacy_identifiers(identifier: str) -> None:
    with pytest.raises(ValidationError):
        CatalogEntry(
            identifier=identifier,
            displayName="Image Editor",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url="https://example.com/SKILL.md",
        )


@pytest.mark.parametrize(
    "identity",
    [
        "spiffe://example.com/ns/default/sa/weather",
        "did:web:example.com:agents:weather",
        "did:key:z6MkhaXgBZDvotDkL5257faiztiGiC2QtKLGpbnnEGta2doK",
        "https://example.com/workloads/weather",
    ],
)
def test_trust_manifest_accepts_framework_agnostic_identity(identity: str) -> None:
    entry = CatalogEntry(
        identifier="urn:air:example.com:weather:mcp",
        displayName="Weather",
        type="application/mcp-server-card+json",
        url="https://example.com/server-card.json",
        trustManifest={"identity": identity},
    )
    remote = RemoteSearchResult(
        identifier="urn:air:example.com:weather:mcp",
        trustManifest={"identity": identity},
    )

    assert entry.trustManifest == {"identity": identity}
    assert remote.trustManifest == {"identity": identity}


@pytest.mark.parametrize("bad_manifest", [{}, {"identity": ""}, {"identity": "   "}])
def test_trust_manifest_requires_non_empty_identity_on_catalog_and_remote(
    bad_manifest: dict[str, str],
) -> None:
    with pytest.raises(ValidationError, match="identity"):
        CatalogEntry(
            identifier="urn:air:example.com:weather:mcp",
            displayName="Weather",
            type="application/mcp-server-card+json",
            url="https://example.com/server-card.json",
            trustManifest=bad_manifest,
        )
    with pytest.raises(ValidationError, match="identity"):
        RemoteSearchResult(
            identifier="urn:air:example.com:weather:mcp",
            trustManifest=bad_manifest,
        )


def test_registry_referral_requires_http_url_and_registry_media_type() -> None:
    referral = RegistryReferral(
        identifier="urn:air:example.com:tools:registry",
        displayName="Tools",
        type="application/ai-registry+json",
        url="https://example.com/tools/search",
    )
    assert referral.url == "https://example.com/tools/search"

    with pytest.raises(ValidationError):
        RegistryReferral.model_validate(
            {
                "identifier": "urn:air:example.com:tools:registry",
                "displayName": "Tools",
                "type": "application/agent-skills+md",
                "url": "https://example.com/tools/search",
            }
        )


def test_search_result_score_must_be_relevance_percentage() -> None:
    with pytest.raises(ValidationError):
        SearchResult(
            identifier="urn:air:example.com:image-editor:skill",
            displayName="Image Editor",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url="https://example.com/SKILL.md",
            score=101,
            source="https://example.com",
        )


def test_jsonld_filters_support_vocab_dependent_terms_dots_id_and_bool_types() -> None:
    entry = SearchResult.model_validate(
        {
            "@context": {"ex": "https://example.com/ns#"},
            "@id": "urn:air:example.com:demo:skill",
            "identifier": "urn:air:example.com:demo:skill",
            "displayName": "Demo",
            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
            "url": "https://example.com/SKILL.md",
            "ex:field": "ok",
            "ex:a.b": 3,
            "metadata": {"rating": 1, "verified": True},
            "publisher": "spoofed.invalid",
            "score": 90,
            "source": "https://example.com",
        }
    )

    # @vocab + dependent term definition + @id/id equivalence + non-opaque dotted term
    matched = apply_query_filters(
        [entry],
        SearchQuery.model_validate(
            {
                "@context": {
                    "@vocab": "https://example.com/ns#",
                    "label": "field",
                    "other": "https://example.com/ns#",
                },
                "text": "demo",
                "filter": {
                    "label": "ok",
                    "other:a.b": 3,
                    "id": "urn:air:example.com:demo:skill",
                    "publisher": "example.com",
                    "metadata.rating": 1,
                    "metadata.verified": True,
                },
            }
        ),
    )
    assert [item.identifier for item in matched] == [entry.identifier]

    # bool True must not match int 1
    assert (
        apply_query_filters(
            [entry],
            SearchQuery(text="demo", filter={"metadata.rating": True}),
        )
        == []
    )
    assert (
        apply_query_filters(
            [entry],
            SearchQuery(text="demo", filter={"metadata.verified": 1}),
        )
        == []
    )

    # literal publisher filter cannot be spoofed by rebinding publisher in query @context
    assert (
        apply_query_filters(
            [entry],
            SearchQuery.model_validate(
                {
                    "@context": {"publisher": "https://example.com/ns#publisher"},
                    "text": "demo",
                    "filter": {"publisher": "spoofed.invalid"},
                }
            ),
        )
        == []
    )


def test_jsonld_filters_reject_unsupported_remote_context_uri() -> None:
    entry = SearchResult(
        identifier="urn:air:example.com:demo:skill",
        displayName="Demo",
        type=AGENT_SKILLS_MD_MEDIA_TYPE,
        url="https://example.com/SKILL.md",
        score=90,
        source="https://example.com",
    )

    with pytest.raises(UnsupportedJsonLdContextError):
        apply_query_filters(
            [entry],
            SearchQuery.model_validate(
                {
                    "@context": "https://untrusted.example/context.jsonld",
                    "text": "demo",
                    "filter": {"type": [AGENT_SKILLS_MD_MEDIA_TYPE]},
                }
            ),
        )


@pytest.mark.parametrize(
    "identifier",
    [
        "urn:uuid:01D6CB88-4EF2-5A74-B787-378630F99B97",
        "https://Registry.Example:443/data/%2Fsample#table",
        "did:web:registry.example:tables:rainfall",
    ],
)
def test_remote_uri_retains_identity_without_inferring_publisher(identifier: str) -> None:
    hit = RemoteSearchResult(
        identifier=identifier,
        trustManifest={"identity": "did:web:registry.example"},
    )
    assert hit.identifier == identifier
    assert check_publisher_authority_binding(hit.identifier, hit.trustManifest) is None
    query = SearchQuery(text="rain", filter={"publisher": ["registry.example"]})
    assert apply_query_filters([hit], query) == []


@pytest.mark.parametrize(
    "identifier",
    [
        "relative/path",
        "//example.com/path",
        "https:///missing-host",
        "https://example.com/with space",
        "https://example.com/invalid%2",
        "urn:uuid:bad",
        "urn:uuid:01d6cb884ef25a74b787378630f99b97",
        "urn:air:example.com:too:many:parts",
        "urn:air:example.com:",
    ],
)
def test_remote_identifiers_reject_malformed_uris(identifier: str) -> None:
    with pytest.raises(ValidationError):
        RemoteSearchResult(identifier=identifier)


def test_remote_search_result_accepts_partial_entry_with_only_identifier() -> None:
    partial = RemoteSearchResult.model_validate(
        {"identifier": "urn:air:example.com:weather-server:mcp"}
    )

    assert partial.identifier == "urn:air:example.com:weather-server:mcp"
    assert partial.displayName is None
    assert partial.type is None
    assert partial.score is None


def test_jsonld_context_layers_evaluate_sequentially_and_reapply_ard_base() -> None:
    layered = effective_context([{"p": "https://old/#", "a": "p:tag"}, {"p": "https://new/#"}])
    assert expand_term("a", layered) == "https://old/#tag"
    assert expand_term("p:tag", layered) == "https://new/#tag"

    reapplied = effective_context([{"type": "https://example.org/custom"}, ARD_CONTEXT_URL])
    assert expand_term("type", reapplied) == "https://agenticresourcediscovery.org/ns#mediaType"

    assert expand_term("did:example:test", layered) == "did:example:test"

    obj_non_prefix = effective_context({"p": {"@id": "https://e.test/v#"}})
    assert expand_term("p:tag", obj_non_prefix) == "p:tag"

    obj_prefix = effective_context({"p": {"@id": "https://e.test/v#", "@prefix": True}})
    assert expand_term("p:tag", obj_prefix) == "https://e.test/v#tag"

    compact_vocab = effective_context({"@vocab": "ard:"})
    assert expand_term("customTerm", compact_vocab) == (
        "https://agenticresourcediscovery.org/ns#customTerm"
    )


@pytest.mark.parametrize(
    "bad_context",
    [
        {"@import": "https://example.org/extra.jsonld"},
        {"@version": 1.1},
        {"@propagate": False},
    ],
)
def test_jsonld_context_rejects_unsupported_keywords(bad_context: dict[str, object]) -> None:
    with pytest.raises(UnsupportedJsonLdContextError):
        effective_context(bad_context)


def test_jsonld_filter_distinguishes_nested_booleans_from_numbers() -> None:
    entry = SearchResult(
        identifier="urn:air:example.com:flags:skill",
        displayName="Flags",
        type=AGENT_SKILLS_MD_MEDIA_TYPE,
        url="https://example.com/SKILL.md",
        metadata={"nested": {"flag": True, "items": [1, False]}},
        score=80,
        source="https://example.com",
    )

    exact = {"flag": True, "items": [1, False]}
    wrong_bool = {"flag": 1, "items": [1, False]}
    wrong_list_bool = {"flag": True, "items": [True, False]}
    assert apply_query_filters(
        [entry], SearchQuery(text="f", filter={"metadata.nested": exact})
    ) == [entry]
    assert (
        apply_query_filters([entry], SearchQuery(text="f", filter={"metadata.nested": wrong_bool}))
        == []
    )
    assert (
        apply_query_filters(
            [entry], SearchQuery(text="f", filter={"metadata.nested": wrong_list_bool})
        )
        == []
    )
