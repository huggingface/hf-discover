from __future__ import annotations

from fastapi.testclient import TestClient

from discover.challenge import (
    A2A_AGENT_MEDIA_TYPE,
    AI_CATALOG_MEDIA_TYPE,
    AI_REGISTRY_MEDIA_TYPE,
    create_challenge_app,
)
from discover.filters import ARD_CONTEXT_URL
from discover.hf_spaces import (
    AGENT_SKILLS_MD_MEDIA_TYPE,
    MCP_SERVER_MEDIA_TYPE,
    MCP_SERVER_SCHEMA_URL,
)


def test_challenge_root_search_returns_mixed_result_types_and_referrals() -> None:
    client = TestClient(create_challenge_app())

    response = client.post(
        "/search",
        json={
            "query": {"text": "find tools registries and skills"},
            "federation": "referrals",
            "pageSize": 20,
        },
    )

    assert response.status_code == 200
    body = response.json()
    media_types = {result["type"] for result in body["results"]}
    assert {
        AGENT_SKILLS_MD_MEDIA_TYPE,
        MCP_SERVER_MEDIA_TYPE,
        A2A_AGENT_MEDIA_TYPE,
        AI_CATALOG_MEDIA_TYPE,
        AI_REGISTRY_MEDIA_TYPE,
    } <= media_types
    assert {referral["type"] for referral in body["referrals"]} == {AI_REGISTRY_MEDIA_TYPE}
    assert all("representativeQueries" not in result for result in body["results"])


def test_challenge_search_filters_by_media_type() -> None:
    client = TestClient(create_challenge_app())

    response = client.post(
        "/search",
        json={
            "query": {"text": "tool server", "filter": {"type": [MCP_SERVER_MEDIA_TYPE]}},
            "federation": "none",
            "pageSize": 10,
        },
    )

    assert response.status_code == 200
    results = response.json()["results"]
    assert results
    assert {result["type"] for result in results} == {MCP_SERVER_MEDIA_TYPE}
    card = results[0]["data"]
    assert card["$schema"] == MCP_SERVER_SCHEMA_URL
    assert card["name"] == "discover.dev/echo-tools"
    assert card["version"] == "1.0.0"
    assert len(card["title"]) <= 100
    assert len(card["description"]) <= 100
    assert card["remotes"][0]["type"] == "streamable-http"
    assert card["remotes"][0]["url"].endswith("/mcp")


def test_challenge_search_accepts_query_jsonld_context() -> None:
    client = TestClient(create_challenge_app())

    response = client.post(
        "/search",
        json={
            "query": {
                "@context": {"ard": "https://agenticresourcediscovery.org/ns#"},
                "text": "tool server",
                "filter": {"ard:mediaType": [MCP_SERVER_MEDIA_TYPE]},
            },
            "pageSize": 10,
        },
    )

    assert response.status_code == 200
    results = response.json()["results"]
    assert results
    assert {result["type"] for result in results} == {MCP_SERVER_MEDIA_TYPE}


def test_challenge_search_filters_by_publisher_and_metadata_field_path() -> None:
    client = TestClient(create_challenge_app())

    response = client.post(
        "/search",
        json={
            "query": {
                "text": "tool server",
                "filter": {
                    "publisher": "discover.dev",
                    "metadata.sourceType": "challenge-mcp",
                },
            },
            "pageSize": 10,
        },
    )

    assert response.status_code == 200
    results = response.json()["results"]
    assert results
    assert {result["type"] for result in results} == {MCP_SERVER_MEDIA_TYPE}


def test_challenge_nested_registry_refers_to_deep_registry() -> None:
    client = TestClient(create_challenge_app())

    response = client.post(
        "/registries/nested/search",
        json={
            "query": {"text": "walk deeper registries"},
            "federation": "referrals",
            "pageSize": 5,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["referrals"][0]["url"].endswith("/registries/deep/search")

    deep_response = client.post(
        "/registries/deep/search",
        json={"query": {"text": "leaf artifacts"}, "pageSize": 5},
    )
    assert deep_response.status_code == 200
    assert {result["type"] for result in deep_response.json()["results"]} == {
        AGENT_SKILLS_MD_MEDIA_TYPE,
        MCP_SERVER_MEDIA_TYPE,
    }


def test_challenge_artifact_and_discovery_routes_are_fetchable() -> None:
    client = TestClient(create_challenge_app())

    skill_response = client.get("/artifacts/skills/triage-skill/SKILL.md")
    mcp_response = client.get("/artifacts/mcp/echo-tools")
    ard_response = client.get("/.well-known/ard.json")
    catalog_response = client.get("/.well-known/ai-catalog.json")

    assert skill_response.status_code == 200
    assert 'name: "triage-skill"' in skill_response.text
    assert mcp_response.status_code == 200
    assert mcp_response.json()["$schema"] == MCP_SERVER_SCHEMA_URL
    assert mcp_response.json()["name"] == "discover.dev/echo-tools"

    assert ard_response.status_code == 200
    assert 'rel="ard"' in ard_response.headers["link"]
    assert 'rel="ai-catalog"' in ard_response.headers["link"]
    ard_body = ard_response.json()
    assert "@context" not in ard_body
    assert all(entry["@context"] == ARD_CONTEXT_URL for entry in ard_body["entries"])
    assert all(2 <= len(entry["representativeQueries"]) <= 5 for entry in ard_body["entries"])

    assert catalog_response.status_code == 200
    assert catalog_response.headers["content-type"].startswith(AI_CATALOG_MEDIA_TYPE)
    assert catalog_response.json()["specVersion"] == "0.9"
    assert catalog_response.json()["host"]["displayName"] == "ARD Challenge Registry"


def test_challenge_federation_modes_and_validation_boundaries() -> None:
    client = TestClient(create_challenge_app())

    none_resp = client.post(
        "/registries/nested/search",
        json={"query": {"text": "walk"}, "federation": "none", "pageSize": 10},
    )
    assert none_resp.status_code == 200
    assert "referrals" not in none_resp.json()

    auto_resp = client.post(
        "/registries/nested/search",
        json={"query": {"text": "deep leaf"}, "federation": "auto", "pageSize": 10},
    )
    assert auto_resp.status_code == 200
    assert "referrals" not in auto_resp.json()
    assert any(
        item["identifier"] == "urn:air:discover.dev:challenge/deep-mcp:mcp"
        for item in auto_resp.json()["results"]
    )

    assert client.get("/artifacts/mcp/foo@bar").status_code == 404
    assert client.get(f"/artifacts/mcp/{'x' * 200}").status_code == 404

    skill_q0 = client.get(
        "/artifacts/skills/triage-skill/SKILL.md",
        headers={"Accept": "application/agent-skills+md;q=0, text/markdown;q=0.9"},
    )
    assert skill_q0.status_code == 200
    assert skill_q0.headers["content-type"].startswith("text/markdown")
    assert skill_q0.headers["vary"] == "Accept"

    bad_ctx = client.post(
        "/search",
        json={
            "query": {
                "@context": "https://untrusted.example/ctx.jsonld",
                "text": "tools",
                "filter": {"type": [MCP_SERVER_MEDIA_TYPE]},
            }
        },
    )
    assert bad_ctx.status_code == 400


def test_challenge_explore_returns_not_implemented() -> None:
    client = TestClient(create_challenge_app())

    response = client.post("/explore", json={"query": {}, "resultType": {"facets": []}})

    assert response.status_code == 501


def test_challenge_mcp_endpoint_matches_advertised_server_card_remote() -> None:
    client = TestClient(create_challenge_app())
    card = client.get("/artifacts/mcp/weather").json()
    remote_url = card["remotes"][0]["url"]
    assert remote_url.endswith("/mcp")

    init = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert init.status_code == 200
    assert init.json()["result"]["serverInfo"]["name"] == "ard-challenge-mcp"

    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert tools.status_code == 200
    assert tools.json()["result"]["tools"] == []


def test_challenge_skill_artifact_returns_406_when_accept_excludes_supported_types() -> None:
    client = TestClient(create_challenge_app())

    rejected = client.get(
        "/artifacts/skills/weather/SKILL.md",
        headers={"Accept": "application/agent-skills+md;q=0"},
    )
    assert rejected.status_code == 406
    assert rejected.headers.get("vary") == "Accept"

    fallback = client.get(
        "/artifacts/skills/weather/SKILL.md",
        headers={"Accept": "application/agent-skills+md;q=0, */*;q=0.5"},
    )
    assert fallback.status_code == 200
    assert fallback.headers["content-type"].startswith("text/markdown")
