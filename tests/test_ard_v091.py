from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING, Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import ValidationError
from typer.testing import CliRunner
from typing_extensions import override

from discover import cli
from discover.challenge import create_challenge_app
from discover.filters import apply_query_filters, canonical_media_type
from discover.hf_skills import _search_result_from_hit
from discover.hf_spaces import (
    AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE,
    AGENT_SKILLS_MD_MEDIA_TYPE,
)
from discover.models import (
    AiCatalogEntry,
    CatalogEntry,
    RemoteSearchResult,
    SearchQuery,
    SearchResult,
    check_publisher_authority_binding,
    extract_trust_domain,
    synthesize_display_name,
)
from discover.navigation import (
    navigate,
    parse_manifest_payload,
    parse_remote_search_response,
)
from discover.server import create_app
from discover.validate import validate_manifest_payload, validate_target

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


# ---------------------------------------------------------------------------
# 1. AI Catalog displayName synthesis, loose identifiers, non-object data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("identifier", "expected"),
    [
        ("urn:air:acme.com:engineering/code-review:skill", "engineering/code-review"),
        ("urn:air:acme.com:engineering.code-review:skill", "engineering.code-review"),
        ("urn:air:acme.com:plain-name", "plain-name"),
        ("did:web:partner.example:agents:helper", "helper"),
        ("https://partner.example/artifacts/my-guide", "my-guide"),
        ("https://partner.example/artifacts/trailing/", "trailing"),
    ],
)
def test_synthesize_display_name_follows_ai_catalog_step_3(
    identifier: str,
    expected: str,
) -> None:
    assert synthesize_display_name(identifier) == expected


def test_ai_catalog_entry_preserves_extra_members_and_non_object_data() -> None:
    entry = AiCatalogEntry.model_validate(
        {
            "identifier": "did:web:partner.example:agents:helper",
            "type": "application/agent-skills+json",
            "data": ["step-1", "step-2"],
            "publisher": {"name": "Partner"},
            "digest": "sha256:abc",
            "trustManifests": [{"identity": "did:web:partner.example:agents:helper"}],
            "extensions": {"partner:tier": "gold"},
        }
    )
    assert entry.resolved_display_name() == "helper"
    assert entry.data == ["step-1", "step-2"]
    dumped = entry.model_dump(by_alias=True, exclude_none=True)
    assert dumped["publisher"] == {"name": "Partner"}
    assert dumped["digest"] == "sha256:abc"
    assert dumped["trustManifests"] == [{"identity": "did:web:partner.example:agents:helper"}]
    assert dumped["extensions"] == {"partner:tier": "gold"}


def test_at_id_urn_air_must_equal_identifier() -> None:
    valid = CatalogEntry.model_validate(
        {
            "@id": "urn:air:example.com:tool:skill",
            "identifier": "urn:air:example.com:tool:skill",
            "displayName": "Tool",
            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
            "url": "https://example.com/SKILL.md",
        }
    )
    assert valid.jsonld_id == valid.identifier

    with pytest.raises(ValidationError, match="@id"):
        CatalogEntry.model_validate(
            {
                "@id": "urn:air:example.com:other:skill",
                "identifier": "urn:air:example.com:tool:skill",
                "displayName": "Tool",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": "https://example.com/SKILL.md",
            }
        )


def test_remote_search_result_accepts_schema_publisher_and_rejects_both_url_and_data() -> None:
    accepted = RemoteSearchResult.model_validate(
        {
            "identifier": "urn:air:localhost:local-tool:skill",
            "displayName": "Local Tool",
        }
    )
    assert accepted.identifier == "urn:air:localhost:local-tool:skill"

    with pytest.raises(ValidationError):
        RemoteSearchResult.model_validate({"identifier": "not-a-urn"})

    with pytest.raises(ValidationError, match="mutually exclusive"):
        RemoteSearchResult.model_validate(
            {
                "identifier": "urn:air:example.com:both:skill",
                "url": "https://example.com/SKILL.md",
                "data": {"inline": True},
            }
        )


# ---------------------------------------------------------------------------
# 2. Partial acceptance of bad items (never drop whole response/manifest)
# ---------------------------------------------------------------------------


def test_parse_remote_search_response_keeps_valid_items_and_records_warnings() -> None:
    payload = {
        "results": [
            {
                "identifier": "urn:air:example.com:good:skill",
                "displayName": "Good Skill",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": "https://example.com/SKILL.md",
                "score": 88,
            },
            {"identifier": "not-a-urn", "displayName": "Bad ID"},
            {
                "identifier": "urn:air:example.com:bad-score:skill",
                "score": 150,
            },
        ],
        "referrals": [
            {
                "identifier": "urn:air:example.com:sub:registry",
                "displayName": "Valid Sub",
                "type": "application/ai-registry+json",
                "url": "https://example.com/sub/search",
            },
            {
                "identifier": "bad-ref",
                "displayName": "Bad Ref",
                "type": "text/plain",
                "url": "ftp://example.com/bad",
            },
        ],
    }
    parsed = parse_remote_search_response(json.dumps(payload))
    assert [r.identifier for r in parsed.response.results] == ["urn:air:example.com:good:skill"]
    assert [r.identifier for r in parsed.response.referrals] == ["urn:air:example.com:sub:registry"]
    assert len(parsed.warnings) == 3

    with pytest.raises(ValueError, match="results"):
        parse_remote_search_response(json.dumps({"notResults": []}))


def test_parse_manifest_payload_keeps_valid_entries_and_records_skipped() -> None:
    manifest = {
        "entries": [
            {
                "identifier": "urn:air:example.com:ok:skill",
                "displayName": "OK",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                "url": "https://example.com/ok/SKILL.md",
            },
            {
                "identifier": "urn:air:example.com:broken:skill",
                "displayName": "Missing URL and Data",
                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
            },
        ]
    }
    parsed = parse_manifest_payload(manifest, is_ai_catalog=False)
    assert [e.identifier for e in parsed.entries] == ["urn:air:example.com:ok:skill"]
    assert len(parsed.warnings) == 1
    assert "skipped invalid entry [1]" in parsed.warnings[0]


# ---------------------------------------------------------------------------
# 3. Agent Skills media-type equivalence & unknown remote entry @context
# ---------------------------------------------------------------------------


def test_media_type_equivalence_in_filters_and_server_routing() -> None:
    assert canonical_media_type(AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE) == (
        AGENT_SKILLS_MD_MEDIA_TYPE
    )
    assert (
        canonical_media_type("TEXT/MARKDOWN ; PROFILE = urn:air:agent-skills")
        == AGENT_SKILLS_MD_MEDIA_TYPE
    )

    skill = SearchResult(
        identifier="urn:air:example.com:img:skill",
        displayName="Image Skill",
        type=AGENT_SKILLS_MD_MEDIA_TYPE,
        url="https://example.com/SKILL.md",
        score=90,
        source="https://registry.example/search",
    )
    query = SearchQuery(
        text="image",
        filter={"type": [AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE]},
    )
    assert apply_query_filters([skill], query) == [skill]

    def fake_skills(query: str, *, limit: int = 10) -> list[SearchResult]:
        _ = query
        return [skill][:limit]

    def fake_spaces(
        query: str,
        *,
        limit: int = 10,
        include_non_running: bool = False,
        token: bool | str | None = None,
        kind: str = "skill",
        base_url: str = "",
    ) -> list[SearchResult]:
        _ = query, limit, include_non_running, token, kind, base_url
        return []

    client = TestClient(create_app(search_skills=fake_skills, search_spaces=fake_spaces))
    response = client.post(
        "/search",
        json={
            "query": {
                "text": "image",
                "filter": {"type": [AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE]},
            },
            "pageSize": 5,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["results"]) == 1
    assert body["results"][0]["source"] == "http://testserver/search"


def test_entry_with_unknown_remote_context_uri_does_not_break_filtering() -> None:
    entry = SearchResult.model_validate(
        {
            "@context": ["https://schema.org", {"acme": "https://acme.example/ns#"}],
            "identifier": "urn:air:example.com:remote-ctx:skill",
            "displayName": "Remote Context Skill",
            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
            "url": "https://example.com/SKILL.md",
            "acme:tier": "silver",
            "score": 85,
            "source": "https://registry.example/search",
        }
    )
    query = SearchQuery.model_validate(
        {
            "@context": {"a": "https://acme.example/ns#"},
            "text": "remote",
            "filter": {"a:tier": "silver"},
        }
    )
    assert apply_query_filters([entry], query) == [entry]


# ---------------------------------------------------------------------------
# 4. Appendix B error envelope & pageToken rejection on both apps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("app_factory", [create_app, create_challenge_app])
def test_appendix_b_error_envelopes_on_both_servers(app_factory: Any) -> None:
    client = TestClient(app_factory())

    # Validation error -> 400 INVALID_ARGUMENT (not 422)
    bad_req = client.post("/search", json={"query": {"text": "x"}, "pageSize": 999})
    assert bad_req.status_code == 400
    assert bad_req.json()["errorCode"] == "INVALID_ARGUMENT"
    assert "message" in bad_req.json()

    # Unsupported query @context -> 400 INVALID_ARGUMENT
    bad_ctx = client.post(
        "/search",
        json={
            "query": {
                "@context": "https://untrusted.example/ctx.jsonld",
                "text": "x",
                "filter": {"tags": "a"},
            }
        },
    )
    assert bad_ctx.status_code == 400
    assert bad_ctx.json()["errorCode"] == "INVALID_ARGUMENT"

    # Unsupported pageToken -> 400 INVALID_ARGUMENT
    bad_token = client.post(
        "/search",
        json={"query": {"text": "x"}, "pageToken": "opaque-123"},
    )
    assert bad_token.status_code == 400
    assert bad_token.json()["errorCode"] == "INVALID_ARGUMENT"

    # 404 -> NOT_FOUND
    not_found = client.get("/does-not-exist")
    assert not_found.status_code == 404
    assert not_found.json()["errorCode"] == "NOT_FOUND"

    # /explore -> 501 NOT_IMPLEMENTED
    explore = client.post("/explore")
    assert explore.status_code == 501
    assert explore.json()["errorCode"] == "NOT_IMPLEMENTED"


# ---------------------------------------------------------------------------
# 5. §4.5.1 publisher-authority binding & scalar metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("identity", "expected_domain"),
    [
        ("spiffe://Acme.Com/ns/default/sa/worker", "acme.com"),
        ("did:web:acme.com%3A8443:agents:one", "acme.com"),
        ("https://acme.com/workloads/agent", "acme.com"),
        ("acme.com", "acme.com"),
        ("not a valid identity", None),
    ],
)
def test_extract_trust_domain(identity: str, expected_domain: str | None) -> None:
    assert extract_trust_domain(identity) == expected_domain


def test_publisher_authority_binding_checks_alignment() -> None:
    aligned = check_publisher_authority_binding(
        "urn:air:acme.com:agent:skill",
        {"identity": "spiffe://ACME.COM/ns/prod/sa/bot"},
    )
    assert aligned is not None
    assert aligned.aligned is True

    squatted = check_publisher_authority_binding(
        "urn:air:acme.com:agent:skill",
        {"identity": "did:web:evil.example:agents:impostor"},
    )
    assert squatted is not None
    assert squatted.aligned is False
    assert "mismatch" in squatted.reason


def test_hf_skills_metadata_coerces_heading_path_list_to_scalar() -> None:
    result = _search_result_from_hit(
        {
            "skill": "hf-cli",
            "skill_name": "HF CLI",
            "path": "skills/hf-cli/SKILL.md",
            "heading_path": ["Overview", "Authentication", "Tokens"],
            "_rankingScore": 0.9,
        }
    )
    assert result is not None
    assert result.metadata["heading_path"] == "Overview > Authentication > Tokens"
    assert all(
        v is None or isinstance(v, (str, int, float, bool)) for v in result.metadata.values()
    )


# ---------------------------------------------------------------------------
# 6. CLI options (--filter, --type, --context, --space-tag, referrals, int score)
# ---------------------------------------------------------------------------


def test_cli_build_search_query_filters_types_and_contexts() -> None:
    query = cli.build_search_query(
        "find tools",
        kind="mcp",
        types=[AGENT_SKILLS_MD_MEDIA_TYPE],
        filters=["tags=security", "tags=audit", "k:taxonomy=security"],
        contexts=["k=https://openknowledge.example/ns#"],
    )
    dumped = query.model_dump(by_alias=True, exclude_none=True)
    assert dumped["@context"] == {"k": "https://openknowledge.example/ns#"}
    assert dumped["filter"]["tags"] == ["security", "audit"]
    assert dumped["filter"]["k:taxonomy"] == "security"
    assert dumped["filter"]["type"] == [
        "application/mcp-server-card+json",
        AGENT_SKILLS_MD_MEDIA_TYPE,
    ]


def test_cli_validate_command_and_module(tmp_path: Path) -> None:
    manifest_path = tmp_path / "ard.json"
    manifest_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "identifier": "urn:air:example.com:good:skill",
                        "displayName": "Good",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": "https://example.com/SKILL.md",
                        "representativeQueries": ["one query", "two query"],
                    },
                    {
                        "identifier": "urn:air:example.com:no-queries:skill",
                        "displayName": "No Queries",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": "https://example.com/SKILL.md",
                    },
                    {
                        "identifier": "urn:air:example.com:squatted:agent",
                        "displayName": "Squatted",
                        "type": "application/a2a-agent-card+json",
                        "url": "https://example.com/agent.json",
                        "trustManifest": {"identity": "spiffe://evil.example/sa/bad"},
                        "representativeQueries": ["q1", "q2"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    report = validate_target(str(manifest_path))
    assert not report.valid
    assert report.entry_count == 3
    assert report.valid_entry_count == 3
    assert any(err.code == "PUBLISHER_AUTHORITY_BINDING" for err in report.errors)
    assert any(warn.code == "REPRESENTATIVE_QUERIES" for warn in report.warnings)

    runner = CliRunner()
    res = runner.invoke(cli.app, ["validate", str(manifest_path), "--json"])
    assert res.exit_code == 1
    parsed = json.loads(res.stdout)
    assert parsed["valid"] is False
    assert len(parsed["errors"]) == 1
    assert len(parsed["warnings"]) == 1


def test_validate_falls_back_to_ai_catalog_with_warning() -> None:
    class FallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/.well-known/ai-catalog.json":
                body = json.dumps(
                    {
                        "specVersion": "0.9",
                        "entries": [
                            {
                                "identifier": "urn:air:example.com:fallback:skill",
                                "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                                "url": "https://example.com/SKILL.md",
                                "representativeQueries": ["q1", "q2"],
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/ai-catalog+json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = HTTPServer(("127.0.0.1", 0), FallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        report = validate_target(base_url)
    finally:
        server.shutdown()

    assert report.valid is True
    assert report.manifest_kind == "ai-catalog"
    assert any(w.code == "AI_CATALOG_FALLBACK" for w in report.warnings)


def test_validate_manifest_payload_reports_bad_entries() -> None:
    report = validate_manifest_payload(
        {"entries": [{"identifier": "bad", "displayName": "x", "type": "t"}]},
        source="inline",
    )
    assert not report.valid
    assert report.errors[0].code == "INVALID_ENTRY"


# ---------------------------------------------------------------------------
# 7. E2E navigate & CLI against live in-process challenge torture server
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def challenge_server_url() -> Iterator[str]:
    port = _free_port()
    config = uvicorn.Config(
        create_challenge_app(),
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
    uv_server = uvicorn.Server(config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        if uv_server.started:
            break
        time.sleep(0.05)
    yield base_url
    uv_server.should_exit = True
    thread.join(timeout=5)


def test_challenge_torture_context_aliasing_and_media_type_equivalence(
    challenge_server_url: str,
) -> None:
    client = TestClient(create_challenge_app())
    # Query using a third prefix `k:` bound to openknowledge.example/ns# matches both okf: & tax:
    resp = client.post(
        "/registries/torture/search",
        json={
            "query": {
                "@context": {"k": "https://openknowledge.example/ns#"},
                "text": "security",
                "filter": {"k:taxonomy": "security"},
            },
            "pageSize": 20,
        },
    )
    assert resp.status_code == 200
    ids = {r["identifier"] for r in resp.json()["results"]}
    assert ids == {
        "urn:air:discover.dev:torture/ctx-okf:skill",
        "urn:air:discover.dev:torture/ctx-tax:skill",
    }

    # Filtering by profile media type returns both profile-form and +md skills
    skill_resp = client.post(
        "/registries/torture/search",
        json={
            "query": {
                "text": "skill",
                "filter": {"type": [AGENT_SKILLS_MARKDOWN_PROFILE_MEDIA_TYPE]},
            },
            "pageSize": 30,
        },
    )
    assert skill_resp.status_code == 200
    skill_ids = {r["identifier"] for r in skill_resp.json()["results"]}
    assert "urn:air:discover.dev:torture/skill-profile-md:skill" in skill_ids
    assert "urn:air:discover.dev:torture/ctx-okf:skill" in skill_ids
    assert "urn:air:discover.dev:torture/CaseItem:skill" in skill_ids
    assert "urn:air:discover.dev:torture/caseitem:skill" in skill_ids
    assert "urn:air:discover.dev:torture/hello%20world:skill" in skill_ids
    _ = challenge_server_url


def test_e2e_navigate_survives_challenge_torture_fixtures(challenge_server_url: str) -> None:
    report = navigate(
        f"{challenge_server_url}/torture/ard.json",
        "torture",
        follow_referrals=True,
        max_depth=2,
        max_registries=20,
        max_per_source=25,
        limit=50,
    )
    discovered_by_url = {d.url: d for d in report.discovered}

    # Custom endpoint NOT ending in /search was called directly without double-appending /search
    assert f"{challenge_server_url}/registries/custom-endpoint/query" in discovered_by_url
    assert (
        f"{challenge_server_url}/registries/custom-endpoint/query/search" not in discovered_by_url
    )

    # Broken-items registry survived with a warning diagnostic
    broken = discovered_by_url[f"{challenge_server_url}/registries/broken-items/search"]
    assert broken.status == "warning"
    assert "skipped invalid result" in broken.detail
    assert "skipped invalid referral" in broken.detail

    # Cycles terminated cleanly (both cycle-a and cycle-b visited once)
    assert f"{challenge_server_url}/registries/cycle-a/search" in discovered_by_url
    assert f"{challenge_server_url}/registries/cycle-b/search" in discovered_by_url

    # Deep chain bounded by max_depth=2 (torture=0, chain-1=1, chain-2=2; chain-3 not visited)
    assert f"{challenge_server_url}/registries/chain-1/search" in discovered_by_url
    assert f"{challenge_server_url}/registries/chain-2/search" in discovered_by_url
    assert f"{challenge_server_url}/registries/chain-3/search" not in discovered_by_url

    # Error fixture registries recorded as error without aborting traversal
    assert (
        discovered_by_url[f"{challenge_server_url}/registries/rate-limited/search"].status
        == "error"
    )
    assert (
        discovered_by_url[f"{challenge_server_url}/registries/server-error/search"].status
        == "error"
    )

    # Referrals are deduplicated by (identifier, url)
    referral_keys = [(r.identifier, r.url) for r in report.response.referrals]
    assert len(referral_keys) == len(set(referral_keys))

    # Misaligned trustManifest surfaced as warning
    assert any(
        d.status == "warning" and "publisher-authority mismatch" in d.detail
        for d in report.discovered
    )

    # Synthesized displayNames from nameless / non-urn / nested inline AI Catalog entries survived
    by_id = {r.identifier: r for r in report.response.results}
    assert by_id["urn:air:discover.dev:challenge/nameless/widget:skill"].displayName == (
        "challenge/nameless/widget"
    )
    assert by_id["did:web:partner.example:agents:helper"].displayName == "helper"
    assert by_id["https://partner.example/artifacts/list-steps"].displayName == "list-steps"
    assert by_id["urn:air:discover.dev:challenge/inner/deep-leaf:skill"].displayName == (
        "challenge/inner/deep-leaf"
    )
    assert "urn:air:discover.dev:broken/good-skill:skill" in by_id


def test_e2e_navigate_discovers_html_page_link_jsonld_graph_and_torture(
    challenge_server_url: str,
) -> None:
    report = navigate(
        f"{challenge_server_url}/page",
        "inline",
        max_registries=20,
        limit=30,
    )
    ids = {r.identifier for r in report.response.results}
    assert "urn:air:discover.dev:page/inline-graph-skill:skill" in ids
    discovered_urls = {d.url for d in report.discovered}
    assert f"{challenge_server_url}/torture/ard.json" in discovered_urls
    assert f"{challenge_server_url}/registries/torture/search" in discovered_urls


def test_challenge_plugin_fixtures_use_spec_media_types() -> None:
    client = TestClient(create_challenge_app())
    resp = client.post(
        "/registries/torture/search",
        json={
            "query": {
                "text": "plugin",
                "filter": {
                    "type": [
                        "application/agent-plugins+zip",
                        "application/agent-plugins+gzip",
                    ]
                },
            },
            "pageSize": 10,
        },
    )
    assert resp.status_code == 200
    types = {r["type"] for r in resp.json()["results"]}
    assert types == {
        "application/agent-plugins+zip",
        "application/agent-plugins+gzip",
    }


def test_e2e_cli_search_human_output_prints_referrals_warnings_and_int_scores(
    challenge_server_url: str,
) -> None:
    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "search",
            "good",
            "--registry-url",
            f"{challenge_server_url}/registries/broken-items/search",
            "--federation",
            "referrals",
        ],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0
    assert "Referrals" in res.stdout
    assert "Custom Endpoint Challenge Registry" in res.stdout
    assert "/registries/custom-endpoint/query" in res.stdout
    assert "Diagnostics / Warnings" in res.stdout
    assert "- [warning] skipped invalid result" in res.stdout
    assert "88.0" not in res.stdout
    assert "88" in res.stdout


def test_cli_human_output_preserves_bracket_status_labels_and_escapes_remote_markup(
    challenge_server_url: str,
    tmp_path: Path,
) -> None:
    runner = CliRunner()

    # 1. navigate human output preserves [ok], [warning], [error]
    nav_res = runner.invoke(
        cli.app,
        [
            "navigate",
            f"{challenge_server_url}/torture/ard.json",
            "torture",
            "--follow-referrals",
            "--max-registries",
            "20",
        ],
        env={"COLUMNS": "200"},
    )
    assert nav_res.exit_code == 0
    assert "[warning]" in nav_res.stdout
    assert "[error]" in nav_res.stdout
    assert "[ok]" in nav_res.stdout

    # 2. validate human output preserves [INVALID], [error], [warning]
    manifest = tmp_path / "bad.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "identifier": "urn:air:example.com:noq:skill",
                        "displayName": "No Queries",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": "https://example.com/SKILL.md",
                    },
                    {
                        "identifier": "urn:air:example.com:badtrust:agent",
                        "displayName": "[red]Injected[/red]",
                        "type": "application/a2a-agent-card+json",
                        "url": "https://example.com/a.json",
                        "trustManifest": {"identity": "spiffe://evil.example/sa/x"},
                        "representativeQueries": ["q1", "q2"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    val_res = runner.invoke(cli.app, ["validate", str(manifest)], env={"COLUMNS": "200"})
    assert val_res.exit_code == 1
    assert "[INVALID]" in val_res.stdout
    assert "- [error]" in val_res.stdout
    assert "- [warning]" in val_res.stdout

    # 3. _print_results escapes Rich markup in remote displayName/description
    with cli.console.capture() as capture:
        cli._print_results(
            cli.RemoteSearchResponse.model_validate(
                {
                    "results": [
                        {
                            "identifier": "urn:air:example.com:markup:skill",
                            "displayName": "[red]X[/red]",
                            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                            "url": "https://example.com/SKILL.md",
                            "description": "[b]Y[/b]",
                            "score": 50,
                        }
                    ]
                }
            ),
            title="Test",
        )
    rendered = capture.get()
    assert "[red]X[/red]" in rendered
    assert "[b]Y[/b]" in rendered
