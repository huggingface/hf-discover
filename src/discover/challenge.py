from __future__ import annotations

import json
import re
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from discover.errors import ArdHttpError, install_ard_error_handlers
from discover.filters import (
    ARD_CONTEXT_URL,
    apply_query_filters,
)
from discover.hf_spaces import (
    AGENT_SKILLS_JSON_MEDIA_TYPE,
    AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE,
    AGENT_SKILLS_MD_MEDIA_TYPE,
    AGENT_SKILLS_ZIP_MEDIA_TYPE,
    MCP_SERVER_MEDIA_TYPE,
    MCP_SERVER_SCHEMA_URL,
    negotiate_skill_media_type,
    search_result_to_catalog_entry,
    truncate_server_card_text,
)
from discover.list_agents import (
    DEFAULT_LIST_PAGE_SIZE,
    MAX_LIST_PAGE_SIZE,
    list_static_agents,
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
    decode_search_page_token,
    search_query_fingerprint,
    slice_search_page,
    sort_search_results,
)

A2A_AGENT_MEDIA_TYPE = "application/a2a-agent-card+json"
AI_CATALOG_MEDIA_TYPE = "application/ai-catalog+json"
AI_CATALOG_SPEC_VERSION = "0.9"
AI_REGISTRY_MEDIA_TYPE = "application/ai-registry+json"
AGENT_PLUGIN_ZIP_MEDIA_TYPE = "application/agent-plugins+zip"
AGENT_PLUGIN_GZIP_MEDIA_TYPE = "application/agent-plugins+gzip"
UNKNOWN_VENDOR_MEDIA_TYPE = "application/vnd.example.custom+cbor"
DISCOVERY_LINK_HEADER = (
    '</.well-known/ard.json>; rel="ard", '
    '</.well-known/ai-catalog.json>; rel="ai-catalog"; type="application/ai-catalog+json"'
)
PAGE_DISCOVERY_LINK_HEADER = (
    '</.well-known/ard.json>; rel="ard", '
    '</torture/ard.json>; rel="ard", '
    '</.well-known/ai-catalog.json>; rel="ai-catalog"; type="application/ai-catalog+json"'
)
CHALLENGE_PUBLISHER = "discover.dev"
_SERVER_CARD_NAME_SEGMENT_RE = re.compile(r"[a-zA-Z0-9._-]+")
_SERVER_CARD_NAME_MAX_LENGTH = 200
_LONG_DESCRIPTION = (
    "Stress-test fixture with a very long natural-language description for truncation and "
    "rendering checks. "
) * 25

_REPRESENTATIVE_QUERIES: dict[str, list[str]] = {
    "triage-skill": [
        "triage incoming bug reports and gather missing context",
        "classify support issues and suggest next steps",
    ],
    "echo-tools MCP Server": [
        "connect to an HTTP MCP server for echo tool testing",
        "discover a simple MCP tool server for integration checks",
    ],
    "planner A2A Agent": [
        "delegate multi-step project planning to an A2A agent",
        "find a task planning agent supporting streaming",
    ],
    "Challenge Bundle Catalog": [
        "browse a nested AI catalog bundle with mixed artifacts",
        "expand a bundled catalog of skills and MCP servers",
    ],
    "Tools Challenge Registry": [
        "search for filesystem and ticket MCP tool servers",
        "find an MCP-focused sub-registry",
    ],
    "Skills Challenge Registry": [
        "search for research and release checklist skills",
        "find a skills-focused sub-registry",
    ],
    "Nested Challenge Registry": [
        "follow multi-hop registry referrals to deeper artifacts",
        "test recursive ARD registry federation",
    ],
    "Empty Challenge Registry": [
        "test handling of a registry that returns zero results",
        "verify empty ARD search responses",
    ],
}


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _endpoint_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}{path}"


def _score(entry: SearchResult, query: str, index: int) -> int:
    haystack = " ".join(
        [
            entry.displayName,
            entry.description or "",
            " ".join(entry.tags),
            " ".join(entry.capabilities),
        ]
    ).lower()
    matches = sum(1 for term in query.lower().split() if term in haystack)
    return round(min(100, max(1, entry.score + matches * 5 - index)))


def _mcp_server_card(name: str, description: str, base_url: str) -> dict[str, Any]:
    return {
        "$schema": MCP_SERVER_SCHEMA_URL,
        "name": f"{CHALLENGE_PUBLISHER}/{name}",
        "title": truncate_server_card_text(f"{name} MCP Server"),
        "description": truncate_server_card_text(description),
        "version": "1.0.0",
        "remotes": [
            {
                "type": "streamable-http",
                "url": f"{base_url}/mcp",
            }
        ],
        "_meta": {
            f"{CHALLENGE_PUBLISHER}/challenge": {
                "fixture": name,
            }
        },
    }


def _skill_result(
    base_url: str,
    name: str,
    description: str,
    score: int,
    *,
    source_path: str = "/search",
    media_type: str = AGENT_SKILLS_MD_MEDIA_TYPE,
) -> SearchResult:
    return SearchResult(
        identifier=f"urn:air:{CHALLENGE_PUBLISHER}:challenge/{name}:skill",
        displayName=name,
        type=media_type,
        url=f"{base_url}/artifacts/skills/{name}/SKILL.md",
        description=description,
        tags=["challenge", "skill", "markdown"],
        capabilities=["instructions", "workflow"],
        metadata={"sourceType": "challenge-skill", "registryPath": source_path},
        score=score,
        source=_endpoint_url(base_url, source_path),
    )


def _mcp_result(
    base_url: str,
    name: str,
    description: str,
    score: int,
    *,
    source_path: str = "/search",
) -> SearchResult:
    return SearchResult(
        identifier=f"urn:air:{CHALLENGE_PUBLISHER}:challenge/{name}:mcp",
        displayName=f"{name} MCP Server",
        type=MCP_SERVER_MEDIA_TYPE,
        data=_mcp_server_card(name, description, base_url),
        description=description,
        tags=["challenge", "mcp", "tool-server"],
        capabilities=["challenge_echo"],
        metadata={"sourceType": "challenge-mcp", "registryPath": source_path},
        score=score,
        source=_endpoint_url(base_url, source_path),
    )


def _a2a_result(
    base_url: str,
    name: str,
    description: str,
    score: int,
    *,
    source_path: str = "/search",
) -> SearchResult:
    return SearchResult(
        identifier=f"urn:air:{CHALLENGE_PUBLISHER}:challenge/{name}:agent",
        displayName=f"{name} A2A Agent",
        type=A2A_AGENT_MEDIA_TYPE,
        data={
            "name": name,
            "description": description,
            "url": f"https://challenge.invalid/a2a/{name}",
            "capabilities": {"streaming": True, "pushNotifications": False},
        },
        description=description,
        tags=["challenge", "a2a", "agent"],
        capabilities=["delegate_task"],
        metadata={"sourceType": "challenge-a2a", "registryPath": source_path},
        score=score,
        source=_endpoint_url(base_url, source_path),
    )


def _catalog_result(base_url: str, score: int, *, source_path: str = "/search") -> SearchResult:
    return SearchResult(
        identifier=f"urn:air:{CHALLENGE_PUBLISHER}:challenge/bundle:catalog",
        displayName="Challenge Bundle Catalog",
        type=AI_CATALOG_MEDIA_TYPE,
        data={
            "specVersion": AI_CATALOG_SPEC_VERSION,
            "host": {"displayName": "Challenge Bundle"},
            "entries": [
                {
                    "identifier": (
                        f"urn:air:{CHALLENGE_PUBLISHER}:challenge/bundle/bundled-skill:skill"
                    ),
                    "displayName": "Bundled Skill",
                    "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                    "url": f"{base_url}/artifacts/skills/bundled-skill/SKILL.md",
                },
                {
                    "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:challenge/bundle/bundled-mcp:mcp",
                    "displayName": "Bundled MCP",
                    "type": MCP_SERVER_MEDIA_TYPE,
                    "data": _mcp_server_card(
                        "bundled-mcp",
                        "Bundled MCP server card fixture.",
                        base_url,
                    ),
                },
            ],
        },
        description="Nested ai-catalog bundle with mixed artifact entries.",
        tags=["challenge", "catalog", "bundle"],
        capabilities=["catalog_expansion"],
        metadata={"sourceType": "challenge-catalog", "registryPath": source_path},
        score=score,
        source=_endpoint_url(base_url, source_path),
    )


def _torture_ai_catalog_data(base_url: str) -> dict[str, Any]:
    return {
        "specVersion": AI_CATALOG_SPEC_VERSION,
        "host": {
            "displayName": "Torture Inline AI Catalog",
            "identifier": CHALLENGE_PUBLISHER,
        },
        "entries": [
            {
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:challenge/nameless/widget:skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/nameless-widget/SKILL.md",
                "description": "AI Catalog entry with no displayName (synthesized from URN name).",
                "tags": ["torture", "nameless"],
            },
            {
                "identifier": "did:web:partner.example:agents:helper",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/did-helper/SKILL.md",
                "description": "AI Catalog entry with did:web identifier and extra catalog fields.",
                "tags": ["torture", "non-urn", "did"],
                "publisher": {"name": "Partner Example", "domain": "partner.example"},
                "digest": "sha256:0123456789abcdef",
                "trustManifests": [{"identity": "did:web:partner.example:agents:helper"}],
                "extensions": {"partner:tier": "gold"},
            },
            {
                "identifier": "https://partner.example/artifacts/list-steps",
                "type": AGENT_SKILLS_JSON_MEDIA_TYPE,
                "data": ["step-1-prepare", "step-2-execute", "step-3-verify"],
                "description": "AI Catalog entry with non-object JSON array data and HTTPS ID.",
                "tags": ["torture", "non-object-data"],
            },
            {
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:challenge/nested-inner:catalog",
                "type": AI_CATALOG_MEDIA_TYPE,
                "data": {
                    "specVersion": AI_CATALOG_SPEC_VERSION,
                    "host": {"displayName": "Inner Nested Catalog"},
                    "entries": [
                        {
                            "identifier": (
                                f"urn:air:{CHALLENGE_PUBLISHER}:challenge/inner/deep-leaf:skill"
                            ),
                            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                            "url": f"{base_url}/artifacts/skills/inner-deep-leaf/SKILL.md",
                            "description": (
                                "Leaf entry inside a catalog-in-catalog without displayName."
                            ),
                            "tags": ["torture", "nested-catalog"],
                        }
                    ],
                },
            },
        ],
    }


def _registry_result(
    base_url: str,
    name: str,
    path: str,
    description: str,
    score: int,
    *,
    source_path: str = "/search",
) -> SearchResult:
    return SearchResult(
        identifier=f"urn:air:{CHALLENGE_PUBLISHER}:challenge/{name}:registry",
        displayName=f"{name.title()} Challenge Registry",
        type=AI_REGISTRY_MEDIA_TYPE,
        url=f"{base_url}{path}",
        description=description,
        tags=["challenge", "registry", "sub-registry"],
        capabilities=["search"],
        metadata={"sourceType": "challenge-registry", "registryPath": path},
        score=score,
        source=_endpoint_url(base_url, source_path),
    )


def _referral(base_url: str, name: str, path: str, description: str) -> RegistryReferral:
    return RegistryReferral(
        identifier=f"urn:air:{CHALLENGE_PUBLISHER}:challenge/{name}:registry",
        displayName=f"{name.title()} Challenge Registry",
        type=AI_REGISTRY_MEDIA_TYPE,
        url=f"{base_url}{path}",
        description=description,
        tags=["challenge", "registry", "referral"],
        metadata={"registryPath": path},
    )


def _root_results(base_url: str) -> list[SearchResult]:
    return [
        _skill_result(
            base_url,
            "triage-skill",
            "Classify issues, collect missing context, and propose next actions.",
            92,
        ),
        _mcp_result(
            base_url,
            "echo-tools",
            "Simple HTTP MCP server descriptor for testing tool discovery.",
            88,
        ),
        _a2a_result(
            base_url,
            "planner",
            "Delegates multi-step planning work to an A2A agent.",
            84,
        ),
        _catalog_result(base_url, 80),
        _registry_result(
            base_url,
            "tools",
            "/registries/tools",
            "Sub-registry containing MCP-heavy tool results.",
            76,
        ),
        _registry_result(
            base_url,
            "skills",
            "/registries/skills",
            "Sub-registry containing skill-heavy results.",
            74,
        ),
        _registry_result(
            base_url,
            "nested",
            "/registries/nested",
            "Sub-registry that refers to another deeper registry.",
            72,
        ),
        _registry_result(
            base_url,
            "empty",
            "/registries/empty",
            "Sub-registry that intentionally returns no results.",
            20,
        ),
    ]


def _tools_results(base_url: str) -> list[SearchResult]:
    src = "/registries/tools/search"
    return [
        _mcp_result(
            base_url, "filesystem-tools", "MCP server for file browsing tasks.", 95, source_path=src
        ),
        _mcp_result(
            base_url,
            "ticket-tools",
            "MCP server for issue and ticket workflows.",
            90,
            source_path=src,
        ),
        _skill_result(
            base_url, "tool-router", "Choose between available MCP servers.", 70, source_path=src
        ),
    ]


def _skills_results(base_url: str) -> list[SearchResult]:
    src = "/registries/skills/search"
    return [
        _skill_result(
            base_url, "research-skill", "Research a topic and cite findings.", 96, source_path=src
        ),
        _skill_result(
            base_url, "release-skill", "Prepare release notes and checklists.", 91, source_path=src
        ),
        _a2a_result(
            base_url, "reviewer", "Review plans and implementation diffs.", 67, source_path=src
        ),
    ]


def _nested_results(base_url: str) -> list[SearchResult]:
    src = "/registries/nested/search"
    return [
        _registry_result(
            base_url,
            "deep",
            "/registries/deep",
            "Second-level registry with leaf artifacts.",
            91,
            source_path=src,
        ),
        _skill_result(
            base_url,
            "tree-walker",
            "Follow registry referrals until leaf artifacts.",
            83,
            source_path=src,
        ),
    ]


def _deep_results(base_url: str) -> list[SearchResult]:
    src = "/registries/deep/search"
    return [
        _mcp_result(
            base_url, "deep-mcp", "Leaf MCP server in a second-level registry.", 93, source_path=src
        ),
        _skill_result(
            base_url, "deep-skill", "Leaf skill in a second-level registry.", 89, source_path=src
        ),
    ]


def _torture_results(base_url: str) -> list[SearchResult]:
    src = _endpoint_url(base_url, "/registries/torture/search")
    return [
        # 1. Two entries with different prefixes bound to the same IRI
        SearchResult.model_validate(
            {
                "@context": {"okf": "https://openknowledge.example/ns#"},
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/ctx-okf:skill",
                "displayName": "Context Alias OKF Skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/ctx-okf/SKILL.md",
                "description": "Uses okf prefix bound to openknowledge.example/ns#.",
                "tags": ["torture", "context", "security"],
                "okf:taxonomy": "security",
                "score": 94,
                "source": src,
            }
        ),
        SearchResult.model_validate(
            {
                "@context": {"tax": "https://openknowledge.example/ns#"},
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/ctx-tax:skill",
                "displayName": "Context Alias TAX Skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/ctx-tax/SKILL.md",
                "description": "Uses tax prefix bound to openknowledge.example/ns#.",
                "tags": ["torture", "context", "security"],
                "tax:taxonomy": "security",
                "score": 93,
                "source": src,
            }
        ),
        # 2. Array @context
        SearchResult.model_validate(
            {
                "@context": [ARD_CONTEXT_URL, {"acme": "https://acme.example/ns#"}],
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/ctx-array:skill",
                "displayName": "Array Context Skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/ctx-array/SKILL.md",
                "description": "Uses array @context with ARD base and acme namespace.",
                "tags": ["torture", "context", "array"],
                "acme:tier": "gold",
                "score": 92,
                "source": src,
            }
        ),
        # 3. Unknown remote @context URI
        SearchResult.model_validate(
            {
                "@context": ["https://schema.org", {"acme": "https://acme.example/ns#"}],
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/ctx-unknown-remote:skill",
                "displayName": "Unknown Remote Context Skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/ctx-unknown-remote/SKILL.md",
                "description": "Entry with unknown remote @context URI https://schema.org.",
                "tags": ["torture", "context", "remote"],
                "acme:tier": "silver",
                "score": 91,
                "source": src,
            }
        ),
        # 4. Aligned trustManifest forms: spiffe, did:web (with percent-encoded port), https
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/trust-spiffe:agent",
            displayName="Aligned SPIFFE Trust Agent",
            type=A2A_AGENT_MEDIA_TYPE,
            url=f"{base_url}/artifacts/mcp/trust-spiffe",
            description="Aligned SPIFFE trustManifest identity.",
            tags=["torture", "trust", "aligned"],
            trustManifest={
                "identity": f"spiffe://{CHALLENGE_PUBLISHER}/ns/challenge/sa/worker",
                "identityType": "spiffe",
            },
            score=90,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/trust-didweb:agent",
            displayName="Aligned DID:Web Trust Agent",
            type=A2A_AGENT_MEDIA_TYPE,
            url=f"{base_url}/artifacts/mcp/trust-didweb",
            description="Aligned did:web trustManifest identity with percent-encoded port.",
            tags=["torture", "trust", "aligned"],
            trustManifest={
                "identity": f"did:web:{CHALLENGE_PUBLISHER}%3A8443:agents:signer",
                "identityType": "did",
            },
            score=89,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/trust-https:agent",
            displayName="Aligned HTTPS Trust Agent",
            type=A2A_AGENT_MEDIA_TYPE,
            url=f"{base_url}/artifacts/mcp/trust-https",
            description="Aligned HTTPS trustManifest identity.",
            tags=["torture", "trust", "aligned"],
            trustManifest={
                "identity": f"https://{CHALLENGE_PUBLISHER}/workloads/verifier",
                "identityType": "https",
            },
            score=88,
            source=src,
        ),
        # 5. Misaligned trustManifest (namespace squatting)
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/squatted-agent:agent",
            displayName="Misaligned Trust (Namespace Squatting) Agent",
            type=A2A_AGENT_MEDIA_TYPE,
            url=f"{base_url}/artifacts/mcp/squatted-agent",
            description="Deliberately misaligned trustManifest.identity for §4.5.1 testing.",
            tags=["torture", "trust", "misaligned", "squatting"],
            trustManifest={
                "identity": "spiffe://evil.example/ns/default/sa/impostor",
                "identityType": "spiffe",
            },
            score=87,
            source=src,
        ),
        # 6. Equivalent skill media types + zip + json + plugin + unknown vendor type
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/skill-profile-md:skill",
            displayName="Profile Markdown Skill",
            type=AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/skill-profile-md/SKILL.md",
            description="Skill advertised with text/markdown; profile=urn:air:agent-skills.",
            tags=["torture", "media-type", "skill"],
            score=86,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/skill-archive:skill",
            displayName="Zip Archive Skill",
            type=AGENT_SKILLS_ZIP_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/skill-archive/SKILL.md",
            description="Skill advertised with application/agent-skills+zip.",
            tags=["torture", "media-type", "zip"],
            score=85,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/skill-json:skill",
            displayName="JSON Skill",
            type=AGENT_SKILLS_JSON_MEDIA_TYPE,
            data={"name": "skill-json", "steps": ["inspect", "run"]},
            description="Skill advertised with application/agent-skills+json.",
            tags=["torture", "media-type", "json"],
            score=84,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/sample-plugin:plugin",
            displayName="Sample Agent Plugin (zip)",
            type=AGENT_PLUGIN_ZIP_MEDIA_TYPE,
            url=f"{base_url}/artifacts/mcp/sample-plugin",
            description="Plugin fixture with application/agent-plugins+zip.",
            tags=["torture", "media-type", "plugin"],
            score=83,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/sample-plugin-gzip:plugin",
            displayName="Sample Agent Plugin (gzip)",
            type=AGENT_PLUGIN_GZIP_MEDIA_TYPE,
            url=f"{base_url}/artifacts/mcp/sample-plugin-gzip",
            description="Plugin fixture with application/agent-plugins+gzip.",
            tags=["torture", "media-type", "plugin"],
            score=82,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/vendor-cbor:custom",
            displayName="Unknown Vendor Media Type Artifact",
            type=UNKNOWN_VENDOR_MEDIA_TYPE,
            url=f"{base_url}/artifacts/mcp/vendor-cbor",
            description=(
                "Fixture with unknown vendor media type application/vnd.example.custom+cbor."
            ),
            tags=["torture", "media-type", "vendor"],
            score=82,
            source=src,
        ),
        # 7. URN edge cases: kindless, distinct kind, distinct case, percent-encoded
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/kindless-item",
            displayName="Kindless URN Item",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/kindless-item/SKILL.md",
            description="URN without optional :kind component.",
            tags=["torture", "urn"],
            score=81,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/dual-entry:skill",
            displayName="Dual Entry Skill",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/dual-entry/SKILL.md",
            description="Shares publisher and name with dual-entry:mcp; distinct by kind.",
            tags=["torture", "urn", "dual"],
            score=80,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/dual-entry:mcp",
            displayName="Dual Entry MCP",
            type=MCP_SERVER_MEDIA_TYPE,
            data=_mcp_server_card(
                "dual-entry", "Distinct by kind from dual-entry:skill.", base_url
            ),
            description="Shares publisher and name with dual-entry:skill; distinct by kind.",
            tags=["torture", "urn", "dual"],
            score=79,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/CaseItem:skill",
            displayName="CaseItem Uppercase Skill",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/CaseItem/SKILL.md",
            description="Case-sensitive URN distinct from caseitem:skill.",
            tags=["torture", "urn", "case"],
            score=78,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/caseitem:skill",
            displayName="caseitem Lowercase Skill",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/caseitem/SKILL.md",
            description="Case-sensitive URN distinct from CaseItem:skill.",
            tags=["torture", "urn", "case"],
            score=77,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/hello%20world:skill",
            displayName="Percent Encoded Skill",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/hello-world/SKILL.md",
            description="URN containing percent-encoded name segment hello%20world.",
            tags=["torture", "urn", "percent-encoded"],
            score=76,
            source=src,
        ),
        # 8. Long description + unicode displayName + inline torture AI Catalog
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/unicode-long:skill",
            displayName="日本語テスト 🚀 Café Agent",
            type=AGENT_SKILLS_MD_MEDIA_TYPE,
            url=f"{base_url}/artifacts/skills/unicode-long/SKILL.md",
            description=_LONG_DESCRIPTION,
            tags=["torture", "unicode", "long-description"],
            score=75,
            source=src,
        ),
        SearchResult(
            identifier=f"urn:air:{CHALLENGE_PUBLISHER}:torture/inline-bundle:catalog",
            displayName="Torture Inline AI Catalog Bundle",
            type=AI_CATALOG_MEDIA_TYPE,
            data=_torture_ai_catalog_data(base_url),
            description=(
                "Inline AI Catalog with missing displayName, non-urn IDs, array data, "
                "and nested catalog."
            ),
            tags=["torture", "catalog", "bundle"],
            score=74,
            source=src,
        ),
    ]


def _torture_referrals(base_url: str) -> list[RegistryReferral]:
    return [
        _referral(
            base_url,
            "broken-items",
            "/registries/broken-items/search",
            "Sub-registry mixing valid items with deliberately invalid results and referrals.",
        ),
        _referral(
            base_url,
            "custom-endpoint",
            "/registries/custom-endpoint/query",
            "Complete search endpoint URL not ending in /search (clients must not append /search).",
        ),
        _referral(
            base_url,
            "cycle-a",
            "/registries/cycle-a/search",
            "Referral cycle entry point (cycle-a -> cycle-b -> cycle-a).",
        ),
        _referral(
            base_url,
            "chain-1",
            "/registries/chain-1/search",
            "Deep referral chain beyond default max depth "
            "(chain-1 -> chain-2 -> chain-3 -> chain-4).",
        ),
        _referral(
            base_url,
            "rate-limited",
            "/registries/rate-limited/search",
            "Error fixture registry returning HTTP 429 RATE_LIMIT_EXCEEDED.",
        ),
        _referral(
            base_url,
            "server-error",
            "/registries/server-error/search",
            "Error fixture registry returning HTTP 500 INTERNAL_ERROR.",
        ),
        _referral(
            base_url,
            "paged",
            "/registries/paged/search",
            "Paginated registry with 240 deterministic entries supporting pageToken.",
        ),
        _referral(
            base_url,
            "paged-bad-token",
            "/registries/paged-bad-token/search",
            "Pagination fixture returning a pageToken rejected with 400 INVALID_ARGUMENT on use.",
        ),
        _referral(
            base_url,
            "paged-loop",
            "/registries/paged-loop/search",
            "Pagination fixture returning the same pageToken forever (loop detection test).",
        ),
        _referral(
            base_url,
            "paged-oversize",
            "/registries/paged-oversize/search",
            "Pagination fixture returning more results than requested pageSize.",
        ),
        _referral(
            base_url,
            "paged-empty-token",
            "/registries/paged-empty-token/search",
            "Pagination fixture returning an empty first page with a next pageToken.",
        ),
    ]


def _root_referrals(base_url: str) -> list[RegistryReferral]:
    return [
        _referral(
            base_url,
            "tools",
            "/registries/tools/search",
            "Sub-registry containing MCP-heavy tool results.",
        ),
        _referral(
            base_url,
            "skills",
            "/registries/skills/search",
            "Sub-registry containing skill-heavy results.",
        ),
        _referral(
            base_url,
            "nested",
            "/registries/nested/search",
            "Sub-registry that refers to another deeper registry.",
        ),
    ]


PAGED_FIXTURE_COUNT = 240
PAGED_OVERSIZE_COUNT = 60


def _paged_results(base_url: str, *, count: int = PAGED_FIXTURE_COUNT) -> list[SearchResult]:
    source_url = _endpoint_url(base_url, "/registries/paged/search")
    items: list[SearchResult] = []
    for idx in range(1, count + 1):
        is_mcp = idx % 3 == 0
        kind = "mcp" if is_mcp else "skill"
        media_type = MCP_SERVER_MEDIA_TYPE if is_mcp else AGENT_SKILLS_MD_MEDIA_TYPE
        day = (idx % 28) + 1
        month = ((idx - 1) % 12) + 1
        items.append(
            SearchResult(
                identifier=f"urn:air:{CHALLENGE_PUBLISHER}:paged/item-{idx:03d}:{kind}",
                displayName=f"Paged Challenge Item {idx:03d}",
                type=media_type,
                url=(
                    f"{base_url}/artifacts/mcp/paged-{idx:03d}"
                    if is_mcp
                    else f"{base_url}/artifacts/skills/paged-{idx:03d}/SKILL.md"
                ),
                description=(
                    f"Deterministic paginated fixture entry #{idx:03d} for torture testing."
                ),
                tags=["torture", "paged", kind],
                updatedAt=f"2026-{month:02d}-{day:02d}T12:00:00Z",
                metadata={
                    "sourceType": "challenge-paged",
                    "itemIndex": idx,
                    "createdAt": f"2026-{month:02d}-01T00:00:00Z",
                },
                score=max(1, 100 - (idx % 95)),
                source=source_url,
            )
        )
    return items


def _paged_catalog_entries(base_url: str) -> list[CatalogEntry]:
    return [search_result_to_catalog_entry(item) for item in _paged_results(base_url)]


def _validate_page_token(page_token: str | None) -> None:
    if page_token is not None:
        raise ArdHttpError(
            400,
            "Pagination via pageToken is not supported by this registry",
            error_code="INVALID_ARGUMENT",
        )


def _search_response(
    request: SearchRequest,
    *,
    results: list[SearchResult],
    endpoint: str = "/search",
    upstream_results: list[SearchResult] | None = None,
    referrals: list[RegistryReferral] | None = None,
) -> SearchResponse:
    fingerprint = search_query_fingerprint(
        endpoint=endpoint,
        text=request.query.text,
        query_filter=request.query.filter,
        query_context=request.query.jsonld_context,
        federation=request.federation,
        include_non_running=False,
    )
    offset = (
        0
        if request.pageToken is None
        else decode_search_page_token(
            request.pageToken,
            expected_fingerprint=fingerprint,
            max_depth=MAX_SEARCH_DEPTH,
        )
    )
    combined = [*results, *(upstream_results or [])] if request.federation == "auto" else results
    filtered = apply_query_filters(combined, request.query)
    scored = [
        result.model_copy(update={"score": _score(result, request.query.text, index)})
        for index, result in enumerate(filtered)
    ]
    ranked = sort_search_results(scored)
    page_results, next_token = slice_search_page(
        ranked,
        offset=offset,
        page_size=request.pageSize,
        fingerprint=fingerprint,
        max_depth=MAX_SEARCH_DEPTH,
    )
    response_referrals = (
        list(referrals or []) if request.federation == "referrals" and offset == 0 else []
    )
    return SearchResponse(
        results=page_results,
        referrals=response_referrals,
        pageToken=next_token,
    )


def _ard_manifest(base_url: str) -> dict[str, Any]:
    entries = []
    for result in _root_results(base_url):
        entry = {
            "@context": ARD_CONTEXT_URL,
            **result.model_dump(
                by_alias=True,
                exclude={"score", "source"},
                exclude_none=True,
                exclude_defaults=True,
            ),
            "representativeQueries": _REPRESENTATIVE_QUERIES[result.displayName],
        }
        entries.append(entry)
    return {"entries": entries}


def _torture_ard_manifest(base_url: str) -> dict[str, Any]:
    return {
        "entries": [
            {
                "@context": ARD_CONTEXT_URL,
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/registry:registry",
                "displayName": "Torture Challenge Registry",
                "type": AI_REGISTRY_MEDIA_TYPE,
                "url": f"{base_url}/registries/torture",
                "description": (
                    "Torture-test registry with context aliases, trust, media types, and referrals."
                ),
                "tags": ["torture", "registry"],
                "representativeQueries": [
                    "test context prefix aliasing and trust manifests",
                    "stress test ARD client navigation and filtering",
                ],
            },
            {
                "@context": ARD_CONTEXT_URL,
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/inline-bundle:catalog",
                "displayName": "Torture Inline AI Catalog Bundle",
                "type": AI_CATALOG_MEDIA_TYPE,
                "data": _torture_ai_catalog_data(base_url),
                "description": "Inline AI Catalog bundle with nameless and non-urn entries.",
                "tags": ["torture", "catalog"],
                "representativeQueries": [
                    "expand an inline AI catalog bundle",
                    "synthesize missing display names from catalog entries",
                ],
            },
            {
                "@context": ARD_CONTEXT_URL,
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/paged-registry:registry",
                "displayName": "Torture Paginated Registry",
                "type": AI_REGISTRY_MEDIA_TYPE,
                "url": f"{base_url}/registries/paged",
                "description": (
                    "Paginated torture-test registry with 240 deterministic entries "
                    "supporting /search pageToken and GET /agents."
                ),
                "tags": ["torture", "paged", "registry"],
                "representativeQueries": [
                    "paginate through deterministic challenge entries",
                    "browse agents with Appendix A filters and orderBy",
                ],
            },
            {
                "@context": ARD_CONTEXT_URL,
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/no-rep-queries:skill",
                "displayName": "Missing Representative Queries Skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/no-rep-queries/SKILL.md",
                "description": "Valid entry omitting representativeQueries (triggers D.2 warning).",
                "tags": ["torture", "warning"],
            },
            {
                "@context": ARD_CONTEXT_URL,
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:torture/squatted-manifest:agent",
                "displayName": "Misaligned Trust Manifest Entry",
                "type": A2A_AGENT_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/mcp/squatted-manifest",
                "description": "Manifest entry with misaligned trustManifest.identity.",
                "tags": ["torture", "trust", "misaligned"],
                "trustManifest": {
                    "identity": "spiffe://evil.example/ns/default/sa/impostor",
                    "identityType": "spiffe",
                },
                "representativeQueries": [
                    "detect misaligned publisher authority binding",
                    "verify trust manifest identity checks",
                ],
            },
        ]
    }


def _catalog(base_url: str) -> dict[str, Any]:
    return {
        "specVersion": AI_CATALOG_SPEC_VERSION,
        "host": {
            "displayName": "ARD Challenge Registry",
            "identifier": CHALLENGE_PUBLISHER,
            "documentationUrl": f"{base_url}/docs",
        },
        "entries": [
            result.model_dump(
                by_alias=True,
                exclude={"score", "source"},
                exclude_none=True,
                exclude_defaults=True,
            )
            for result in _root_results(base_url)
        ],
    }


def _landing_page_html(base_url: str) -> str:
    graph_doc = {
        "@context": [ARD_CONTEXT_URL, {"okf": "https://openknowledge.example/ns#"}],
        "@graph": [
            {
                "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:page/inline-graph-skill:skill",
                "displayName": "Inline Graph Skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": f"{base_url}/artifacts/skills/inline-graph-skill/SKILL.md",
                "description": "In-page JSON-LD @graph skill entry.",
                "tags": ["challenge", "inline", "graph"],
                "okf:taxonomy": "security",
            }
        ],
    }
    graph_json = json.dumps(graph_doc, indent=2)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>ARD Challenge Discovery Page</title>
  <link rel="ard" href="/.well-known/ard.json" />
  <link rel="ard" href="/torture/ard.json" />
  <link rel="ai-catalog" href="/.well-known/ai-catalog.json" type="{AI_CATALOG_MEDIA_TYPE}" />
  <script type="application/ld+json">
{graph_json}
  </script>
</head>
<body>
  <h1>ARD Challenge Discovery Page</h1>
  <p>Provides HTTP Link headers, HTML &lt;link rel="ard"&gt;, and inline JSON-LD @graph.</p>
</body>
</html>
"""


def _health_payload() -> dict[str, object]:
    return {
        "status": "ok",
        "mode": "challenge",
        "registries": {
            "root": {"path": "/search"},
            "tools": {"path": "/registries/tools/search"},
            "skills": {"path": "/registries/skills/search"},
            "nested": {"path": "/registries/nested/search"},
            "deep": {"path": "/registries/deep/search"},
            "empty": {"path": "/registries/empty/search"},
            "torture": {"path": "/registries/torture/search"},
            "broken-items": {"path": "/registries/broken-items/search"},
            "custom-endpoint": {"path": "/registries/custom-endpoint/query"},
            "cycle-a": {"path": "/registries/cycle-a/search"},
            "cycle-b": {"path": "/registries/cycle-b/search"},
            "chain-1": {"path": "/registries/chain-1/search"},
            "rate-limited": {"path": "/registries/rate-limited/search"},
            "server-error": {"path": "/registries/server-error/search"},
        },
    }


def _add_health_routes(app: FastAPI) -> None:
    @app.get("/", response_class=JSONResponse)
    @app.get("/health", response_class=JSONResponse)
    async def health() -> JSONResponse:
        return JSONResponse(_health_payload(), headers={"Link": DISCOVERY_LINK_HEADER})

    @app.get("/page", response_class=HTMLResponse)
    async def discovery_page(request: Request) -> HTMLResponse:
        return HTMLResponse(
            _landing_page_html(_base_url(request)),
            headers={"Link": PAGE_DISCOVERY_LINK_HEADER},
        )


def _add_catalog_routes(app: FastAPI) -> None:
    @app.get("/.well-known/ard.json", response_class=JSONResponse)
    async def well_known_ard(request: Request) -> JSONResponse:
        return JSONResponse(
            _ard_manifest(_base_url(request)),
            media_type="application/json",
            headers={"Link": DISCOVERY_LINK_HEADER},
        )

    @app.get("/.well-known/ai-catalog.json", response_class=JSONResponse)
    async def well_known_catalog(request: Request) -> JSONResponse:
        return JSONResponse(
            _catalog(_base_url(request)),
            media_type=AI_CATALOG_MEDIA_TYPE,
            headers={"Link": DISCOVERY_LINK_HEADER},
        )

    @app.get("/torture/ard.json", response_class=JSONResponse)
    async def torture_ard(request: Request) -> JSONResponse:
        return JSONResponse(
            _torture_ard_manifest(_base_url(request)),
            media_type="application/json",
        )


def _add_search_routes(app: FastAPI) -> None:
    @app.post(
        "/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search(
        request_body: SearchRequest,
        request: Request,
    ) -> SearchResponse:
        base_url = _base_url(request)
        upstream = (
            [*_tools_results(base_url), *_skills_results(base_url), *_nested_results(base_url)]
            if request_body.federation == "auto"
            else None
        )
        referrals = _root_referrals(base_url) if request_body.federation == "referrals" else None
        return _search_response(
            request_body,
            results=_root_results(base_url),
            upstream_results=upstream,
            referrals=referrals,
        )

    @app.post(
        "/registries/tools/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_tools(request_body: SearchRequest, request: Request) -> SearchResponse:
        return _search_response(request_body, results=_tools_results(_base_url(request)))

    @app.post(
        "/registries/skills/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_skills(request_body: SearchRequest, request: Request) -> SearchResponse:
        return _search_response(request_body, results=_skills_results(_base_url(request)))

    @app.post(
        "/registries/nested/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_nested(request_body: SearchRequest, request: Request) -> SearchResponse:
        base_url = _base_url(request)
        upstream = _deep_results(base_url) if request_body.federation == "auto" else None
        referrals = (
            [
                _referral(
                    base_url,
                    "deep",
                    "/registries/deep/search",
                    "Second-level registry with leaf artifacts.",
                )
            ]
            if request_body.federation == "referrals"
            else None
        )
        return _search_response(
            request_body,
            results=_nested_results(base_url),
            upstream_results=upstream,
            referrals=referrals,
        )

    @app.post(
        "/registries/deep/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_deep(request_body: SearchRequest, request: Request) -> SearchResponse:
        return _search_response(request_body, results=_deep_results(_base_url(request)))

    @app.post(
        "/registries/empty/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_empty(request_body: SearchRequest) -> SearchResponse:
        return _search_response(request_body, results=[])


def _add_torture_routes(app: FastAPI) -> None:
    @app.post(
        "/registries/torture/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_torture(request_body: SearchRequest, request: Request) -> SearchResponse:
        base_url = _base_url(request)
        referrals = _torture_referrals(base_url) if request_body.federation == "referrals" else None
        return _search_response(
            request_body,
            results=_torture_results(base_url),
            referrals=referrals,
        )

    @app.post("/registries/broken-items/search", response_class=JSONResponse)
    async def search_broken_items(request_body: SearchRequest, request: Request) -> JSONResponse:
        _validate_page_token(request_body.pageToken)
        base_url = _base_url(request)
        source_url = _endpoint_url(base_url, "/registries/broken-items/search")
        return JSONResponse(
            {
                "results": [
                    {
                        "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:broken/good-skill:skill",
                        "displayName": "Good Skill Alongside Broken Items",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": f"{base_url}/artifacts/skills/good-skill/SKILL.md",
                        "description": "Valid result returned next to invalid results.",
                        "tags": ["torture", "valid"],
                        "score": 88,
                        "source": source_url,
                    },
                    {
                        "identifier": "not-a-valid-urn",
                        "displayName": "Broken Bad Identifier",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": f"{base_url}/artifacts/skills/bad-id/SKILL.md",
                        "score": 50,
                        "source": source_url,
                    },
                    {
                        "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:broken/both-url-data:skill",
                        "displayName": "Broken Both URL and Data",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": f"{base_url}/artifacts/skills/both/SKILL.md",
                        "data": {"invalid": True},
                        "score": 50,
                        "source": source_url,
                    },
                    {
                        "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:broken/bad-score:skill",
                        "displayName": "Broken Out-of-Range Score",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": f"{base_url}/artifacts/skills/bad-score/SKILL.md",
                        "score": 150,
                        "source": source_url,
                    },
                ],
                "referrals": [
                    {
                        "identifier": (
                            f"urn:air:{CHALLENGE_PUBLISHER}:challenge/custom-endpoint:registry"
                        ),
                        "displayName": "Custom Endpoint Challenge Registry",
                        "type": AI_REGISTRY_MEDIA_TYPE,
                        "url": f"{base_url}/registries/custom-endpoint/query",
                        "description": "Valid referral alongside an invalid referral.",
                    },
                    {
                        "identifier": "invalid-referral-id",
                        "displayName": "Broken Referral",
                        "type": "text/plain",
                        "url": "ftp://invalid.example/not-http",
                    },
                ],
            }
        )

    @app.post(
        "/registries/custom-endpoint/query",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_custom_endpoint(
        request_body: SearchRequest,
        request: Request,
    ) -> SearchResponse:
        base_url = _base_url(request)
        return _search_response(
            request_body,
            results=[
                _skill_result(
                    base_url,
                    "custom-endpoint-skill",
                    "Served from /registries/custom-endpoint/query without /search suffix.",
                    91,
                    source_path="/registries/custom-endpoint/query",
                )
            ],
        )


def _add_cycle_and_chain_routes(app: FastAPI) -> None:
    @app.post(
        "/registries/cycle-a/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_cycle_a(request_body: SearchRequest, request: Request) -> SearchResponse:
        base_url = _base_url(request)
        referrals = (
            [
                _referral(
                    base_url,
                    "cycle-b",
                    "/registries/cycle-b/search",
                    "Second node in referral cycle.",
                )
            ]
            if request_body.federation == "referrals"
            else None
        )
        return _search_response(
            request_body,
            results=[
                _skill_result(
                    base_url,
                    "cycle-a-skill",
                    "Skill from cycle-a registry.",
                    72,
                    source_path="/registries/cycle-a/search",
                )
            ],
            referrals=referrals,
        )

    @app.post(
        "/registries/cycle-b/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_cycle_b(request_body: SearchRequest, request: Request) -> SearchResponse:
        base_url = _base_url(request)
        referrals = (
            [
                _referral(
                    base_url,
                    "cycle-a",
                    "/registries/cycle-a/search",
                    "Loops back to cycle-a.",
                )
            ]
            if request_body.federation == "referrals"
            else None
        )
        return _search_response(
            request_body,
            results=[
                _skill_result(
                    base_url,
                    "cycle-b-skill",
                    "Skill from cycle-b registry.",
                    71,
                    source_path="/registries/cycle-b/search",
                )
            ],
            referrals=referrals,
        )

    def _add_chain_route(step: int, *, next_step: int | None) -> None:
        path = f"/registries/chain-{step}/search"

        @app.post(
            path,
            response_model=SearchResponse,
            response_model_exclude_none=True,
            response_model_exclude_defaults=True,
            name=f"search_chain_{step}",
        )
        async def _search_chain(
            request_body: SearchRequest,
            request: Request,
            current_step: int = step,
            following_step: int | None = next_step,
        ) -> SearchResponse:
            base_url = _base_url(request)
            referrals = (
                [
                    _referral(
                        base_url,
                        f"chain-{following_step}",
                        f"/registries/chain-{following_step}/search",
                        f"Hop {following_step} in deep referral chain.",
                    )
                ]
                if following_step is not None and request_body.federation == "referrals"
                else None
            )
            return _search_response(
                request_body,
                results=[
                    _skill_result(
                        base_url,
                        f"chain-{current_step}-skill",
                        f"Skill at chain depth {current_step}.",
                        70 - current_step,
                        source_path=f"/registries/chain-{current_step}/search",
                    )
                ],
                referrals=referrals,
            )

    _add_chain_route(1, next_step=2)
    _add_chain_route(2, next_step=3)
    _add_chain_route(3, next_step=4)
    _add_chain_route(4, next_step=None)

    @app.post("/registries/rate-limited/search")
    async def search_rate_limited(_request_body: SearchRequest) -> None:
        raise ArdHttpError(
            429,
            "Rate limit exceeded for challenge fixture registry",
            error_code="RATE_LIMIT_EXCEEDED",
        )

    @app.post("/registries/server-error/search")
    async def search_server_error(_request_body: SearchRequest) -> None:
        raise ArdHttpError(
            500,
            "Simulated internal server error from challenge fixture registry",
            error_code="INTERNAL_ERROR",
        )


def _add_list_and_paged_routes(app: FastAPI) -> None:  # noqa: C901 - registers 7 small fixture routes.
    @app.get(
        "/agents",
        response_model=ListResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def list_root_agents(
        request: Request,
        filter_expr: Annotated[str | None, Query(alias="filter")] = None,
        order_by: Annotated[str | None, Query(alias="orderBy")] = None,
        page_size: Annotated[
            int, Query(alias="pageSize", ge=1, le=MAX_LIST_PAGE_SIZE)
        ] = DEFAULT_LIST_PAGE_SIZE,
        page_token: Annotated[str | None, Query(alias="pageToken")] = None,
    ) -> ListResponse:
        entries = [search_result_to_catalog_entry(r) for r in _root_results(_base_url(request))]
        return list_static_agents(
            entries,
            filter_expr=filter_expr,
            order_by=order_by,
            page_size=page_size,
            page_token=page_token,
            endpoint="/agents",
        )

    @app.post(
        "/registries/paged/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_paged(request_body: SearchRequest, request: Request) -> SearchResponse:
        return _search_response(
            request_body,
            results=_paged_results(_base_url(request)),
            endpoint="/registries/paged/search",
        )

    @app.get(
        "/registries/paged/agents",
        response_model=ListResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def list_paged_agents(
        request: Request,
        filter_expr: Annotated[str | None, Query(alias="filter")] = None,
        order_by: Annotated[str | None, Query(alias="orderBy")] = None,
        page_size: Annotated[
            int, Query(alias="pageSize", ge=1, le=MAX_LIST_PAGE_SIZE)
        ] = DEFAULT_LIST_PAGE_SIZE,
        page_token: Annotated[str | None, Query(alias="pageToken")] = None,
    ) -> ListResponse:
        return list_static_agents(
            _paged_catalog_entries(_base_url(request)),
            filter_expr=filter_expr,
            order_by=order_by,
            page_size=page_size,
            page_token=page_token,
            endpoint="/registries/paged/agents",
        )

    @app.post(
        "/registries/paged-bad-token/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_paged_bad_token(
        request_body: SearchRequest,
        request: Request,
    ) -> SearchResponse:
        if request_body.pageToken is not None:
            raise ArdHttpError(
                400,
                "pageToken has expired or is invalid",
                error_code="INVALID_ARGUMENT",
            )
        base_url = _base_url(request)
        items = [
            _skill_result(
                base_url,
                "bad-token-page1",
                "Valid page 1 item before expired pageToken.",
                85,
                source_path="/registries/paged-bad-token/search",
            )
        ]
        return SearchResponse(results=items[: request_body.pageSize], pageToken="expired-token-400")

    @app.post(
        "/registries/paged-loop/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_paged_loop(
        request_body: SearchRequest,
        request: Request,
    ) -> SearchResponse:
        base_url = _base_url(request)
        items = [
            _skill_result(
                base_url,
                "loop-item-1",
                "Pagination loop fixture item.",
                82,
                source_path="/registries/paged-loop/search",
            )
        ]
        return SearchResponse(
            results=items[: request_body.pageSize],
            pageToken="loop-forever-token",
        )

    @app.post(
        "/registries/paged-oversize/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_paged_oversize(
        request_body: SearchRequest,
        request: Request,
    ) -> SearchResponse:
        base_url = _base_url(request)
        source_url = _endpoint_url(base_url, "/registries/paged-oversize/search")
        oversize_count = max(request_body.pageSize + 15, 25)
        total_items = max(PAGED_OVERSIZE_COUNT, oversize_count + 5)
        items = [
            item.model_copy(
                update={
                    "identifier": f"urn:air:{CHALLENGE_PUBLISHER}:oversize/item-{i:03d}:skill",
                    "source": source_url,
                }
            )
            for i, item in enumerate(
                _paged_results(base_url, count=total_items),
                start=1,
            )
        ]
        offset = 0
        if request_body.pageToken is not None:
            if not request_body.pageToken.startswith("oversize:"):
                raise ArdHttpError(400, "Invalid oversize pageToken", error_code="INVALID_ARGUMENT")
            try:
                offset = int(request_body.pageToken.split(":", 1)[1])
            except ValueError as exc:
                raise ArdHttpError(
                    400,
                    "Invalid oversize pageToken",
                    error_code="INVALID_ARGUMENT",
                ) from exc
        page = items[offset : offset + oversize_count]
        next_offset = offset + oversize_count
        next_token = f"oversize:{next_offset}" if next_offset < len(items) else None
        return SearchResponse(results=page, pageToken=next_token)

    @app.post(
        "/registries/paged-empty-token/search",
        response_model=SearchResponse,
        response_model_exclude_none=True,
        response_model_exclude_defaults=True,
    )
    async def search_paged_empty_token(
        request_body: SearchRequest,
        request: Request,
    ) -> SearchResponse:
        base_url = _base_url(request)
        if request_body.pageToken is None:
            return SearchResponse(results=[], pageToken="empty-page-next")
        if request_body.pageToken == "empty-page-next":
            items = [
                _skill_result(
                    base_url,
                    "after-empty-page-1",
                    "Result returned on page 2 after an empty first page.",
                    84,
                    source_path="/registries/paged-empty-token/search",
                ),
                _skill_result(
                    base_url,
                    "after-empty-page-2",
                    "Second result returned after an empty first page.",
                    80,
                    source_path="/registries/paged-empty-token/search",
                ),
            ]
            return SearchResponse(results=items[: request_body.pageSize])
        raise ArdHttpError(400, "Invalid pageToken", error_code="INVALID_ARGUMENT")


def _add_explore_route(app: FastAPI) -> None:
    @app.post("/explore")
    async def explore() -> None:
        raise HTTPException(status_code=501, detail="Explore is not implemented")


_CHALLENGE_MCP_RESULTS: dict[str, dict[str, Any]] = {
    "initialize": {
        "protocolVersion": "2025-03-26",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "ard-challenge-mcp", "version": "0.1.0"},
    },
    "ping": {},
    "tools/list": {"tools": []},
}


def _challenge_mcp_response(payload: dict[str, Any]) -> dict[str, Any] | None:
    method = payload.get("method")
    request_id = payload.get("id")
    if method == "notifications/initialized" or request_id is None:
        return None
    if isinstance(method, str) and method in _CHALLENGE_MCP_RESULTS:
        return {"jsonrpc": "2.0", "id": request_id, "result": _CHALLENGE_MCP_RESULTS[method]}
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _add_mcp_route(app: FastAPI) -> None:
    @app.post("/mcp", response_class=JSONResponse, response_model=None)
    async def challenge_mcp(request: Request) -> Response:
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                status_code=400,
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                },
                status_code=400,
            )
        result = _challenge_mcp_response(payload)
        if result is None:
            return Response(status_code=202)
        return JSONResponse(result)


def _add_artifact_routes(app: FastAPI) -> None:
    @app.get(
        "/artifacts/skills/{name}/SKILL.md",
        response_class=PlainTextResponse,
        response_model=None,
    )
    async def skill_artifact(name: str, request: Request) -> Response:
        media_type = negotiate_skill_media_type(request.headers.get("accept"))
        if media_type is None:
            return Response(status_code=406, headers={"Vary": "Accept"})
        body = f"""---
name: "{name}"
description: "Challenge fixture skill for ARD client testing."
---

# {name}

Use this fixture to test fetching skill artifacts from search results.
"""
        return PlainTextResponse(body, media_type=media_type, headers={"Vary": "Accept"})

    @app.get("/artifacts/mcp/{name}", response_class=JSONResponse)
    async def mcp_artifact(name: str, request: Request) -> JSONResponse:
        full_name = f"{CHALLENGE_PUBLISHER}/{name}"
        if (
            _SERVER_CARD_NAME_SEGMENT_RE.fullmatch(name) is None
            or len(full_name) > _SERVER_CARD_NAME_MAX_LENGTH
        ):
            raise HTTPException(status_code=404, detail="Unknown challenge MCP fixture")
        return JSONResponse(
            _mcp_server_card(
                name,
                f"Challenge MCP server fixture {name}.",
                _base_url(request),
            ),
            media_type=MCP_SERVER_MEDIA_TYPE,
        )


def create_challenge_app() -> FastAPI:
    app = FastAPI(title="ARD Challenge Registry")
    install_ard_error_handlers(app)
    _add_health_routes(app)
    _add_catalog_routes(app)
    _add_search_routes(app)
    _add_list_and_paged_routes(app)
    _add_torture_routes(app)
    _add_cycle_and_chain_routes(app)
    _add_explore_route(app)
    _add_mcp_route(app)
    _add_artifact_routes(app)
    return app
