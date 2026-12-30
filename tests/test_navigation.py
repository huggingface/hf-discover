from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import ClassVar

from typer.testing import CliRunner
from typing_extensions import override

from discover import cli
from discover.cli import DEFAULT_NAVIGATE_URL, parse_navigate_args
from discover.hf_spaces import AGENT_SKILLS_MD_MEDIA_TYPE, AGENT_SKILLS_MEDIA_TYPES
from discover.models import RemoteSearchResult
from discover.navigation import (
    _extract_jsonld_entries,
    _parse_manifest_payload,
    merge_navigation_results,
    navigate,
    parse_link_headers,
    registry_search_url,
    well_known_url,
)


class NavigationRecorder:
    request_body: dict[str, object] | None = None
    post_paths: ClassVar[list[str]] = []
    auth_headers: ClassVar[list[tuple[str, str | None]]] = []


class NavigationHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/.well-known/ai-catalog.json":
            self._json(
                {
                    "specVersion": "0.9",
                    "host": {"displayName": "Example", "identifier": "example.com"},
                    "entries": [
                        {
                            "identifier": "https://example.com/non-ard-catalog-row",
                            "type": "application/octet-stream",
                            "url": "https://example.com/blob.bin",
                        },
                        {
                            "identifier": "urn:air:example.com:tools:registry",
                            "displayName": "Example Tools Registry",
                            "type": "application/ai-registry+json",
                            "url": self._url("/registry"),
                        },
                    ],
                },
                content_type="application/ai-catalog+json",
            )
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        if self.path != "/registry/search":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers["Content-Length"])
        NavigationRecorder.request_body = json.loads(self.rfile.read(length))
        NavigationRecorder.post_paths.append(self.path)
        self._json(
            {
                "results": [
                    {
                        "identifier": "urn:air:example.com:image:skill",
                        "displayName": "Image Skill",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": "https://example.com/skills/image",
                        "description": "Generate images.",
                        "score": 91,
                        "source": "https://origin.example/custom-source",
                    }
                ]
            }
        )

    def _url(self, path: str) -> str:
        return f"http://{self.headers['Host']}{path}"

    def _json(self, body: dict[str, object], *, content_type: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode("utf-8"))

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


class CrossOriginHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        _ = self.rfile.read(length)
        NavigationRecorder.post_paths.append(self.path)
        NavigationRecorder.auth_headers.append((self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        payload = {
            "results": [
                {
                    "identifier": "urn:air:example.com:referred-item:skill",
                    "displayName": "Referred Skill",
                    "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                    "url": "https://example.com/referred/SKILL.md",
                    "score": 88,
                    "source": f"http://{self.headers['Host']}{self.path}",
                }
            ]
        }
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


class ArdDiscoveryHandler(BaseHTTPRequestHandler):
    referred_origin: ClassVar[str] = ""

    def do_GET(self) -> None:
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header(
                "Link",
                '</custom/ard.json>; title="A, B; rel=fake"; rel="ard"',
            )
            self.end_headers()
            html = """<!doctype html><html><head>
            <script type="application/ld+json">
            {
              "@context": "https://agenticresourcediscovery.org/context/v1",
              "@graph": [
                {
                  "identifier": "urn:air:example.com:inline-helper:skill",
                  "displayName": "Inline Helper Skill",
                  "type": "application/agent-skills+md",
                  "url": "https://example.com/inline/SKILL.md",
                  "description": "Generate inline diagrams.",
                  "score": 99,
                  "source": "https://inline.example/src"
                }
              ]
            }
            </script>
            </head><body>ok</body></html>"""
            self.wfile.write(html.encode("utf-8"))
            return
        if self.path == "/custom/ard.json":
            self._json(
                {
                    "@context": "https://agenticresourcediscovery.org/context/v1",
                    "entries": [
                        {
                            "identifier": "urn:air:example.com:primary:registry",
                            "displayName": "Primary Registry",
                            "type": "application/ai-registry+json",
                            "url": self._url("/reg"),
                        },
                        {
                            "identifier": "urn:air:example.com:nested:catalog",
                            "displayName": "Inline Nested Catalog",
                            "type": "application/ai-catalog+json",
                            "data": {
                                "specVersion": "0.9",
                                "entries": [
                                    {
                                        "identifier": "urn:air:example.com:nested-leaf:skill",
                                        "displayName": "Nested Inline Skill",
                                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                                        "url": "https://example.com/nested/SKILL.md",
                                        "description": "Generate inline nested skills.",
                                    }
                                ],
                            },
                        },
                    ],
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        _ = self.rfile.read(length)
        NavigationRecorder.post_paths.append(self.path)
        NavigationRecorder.auth_headers.append((self.path, self.headers.get("Authorization")))
        if self.path == "/reg/search":
            referred_url = (
                f"{self.referred_origin}/referred/query-endpoint"
                if self.referred_origin
                else self._url("/referred/query-endpoint")
            )
            self._json(
                {
                    "results": [
                        {
                            "identifier": "urn:air:example.com:partial-only",
                        }
                    ],
                    "referrals": [
                        {
                            "identifier": "urn:air:example.com:referred:registry",
                            "displayName": "Referred Registry",
                            "type": "application/ai-registry+json",
                            "url": referred_url,
                        }
                    ],
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def _url(self, path: str) -> str:
        return f"http://{self.headers['Host']}{path}"

    def _json(self, body: dict[str, object]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode("utf-8"))

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


class HealthAndUnsupportedCatalogHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/":
            self._json({"status": "ok"})
            return
        if self.path == "/.well-known/ai-catalog.json":
            self._json(
                {"specVersion": "2.0", "entries": []},
                content_type="application/ai-catalog+json",
            )
            return
        self.send_response(404)
        self.end_headers()

    def _json(self, body: dict[str, object], *, content_type: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode("utf-8"))

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


def serve_fixture(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, str]:
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def test_well_known_url_and_manifest_registry_search_url() -> None:
    assert (
        well_known_url("https://example.com/docs/page", "ard.json")
        == "https://example.com/.well-known/ard.json"
    )
    assert (
        registry_search_url("https://example.com/registry") == "https://example.com/registry/search"
    )
    assert registry_search_url("https://example.com/search") == "https://example.com/search/search"


def test_parse_link_headers_handles_quoted_commas_and_semicolons() -> None:
    ard_urls, ai_urls = parse_link_headers(
        [
            '</ard.json>; title="A, B; rel=ai-catalog"; rel="ard", '
            '</cat.json>; title="C, D"; rel=ai-catalog'
        ],
        "https://example.com/docs/",
    )

    assert ard_urls == ["https://example.com/ard.json"]
    assert ai_urls == ["https://example.com/cat.json"]


def test_parse_navigate_args_defaults_to_huggingface() -> None:
    assert parse_navigate_args(["generate image"]) == (DEFAULT_NAVIGATE_URL, "generate image")


def test_parse_navigate_args_accepts_explicit_url_and_multi_word_query() -> None:
    assert parse_navigate_args(["https://example.com", "generate", "image"]) == (
        "https://example.com",
        "generate image",
    )


def result(identifier: str, source: str, score: int) -> RemoteSearchResult:
    return RemoteSearchResult(
        identifier=f"urn:air:example.com:{identifier}:skill",
        displayName=identifier,
        type=AGENT_SKILLS_MD_MEDIA_TYPE,
        url=f"https://example.com/{identifier}",
        score=score,
        source=source,
    )


def test_merge_navigation_results_round_robins_sources_with_cap() -> None:
    results = [
        result("a1", "a", 100),
        result("a2", "a", 99),
        result("a3", "a", 98),
        result("b1", "b", 70),
        result("b2", "b", 69),
        result("c1", "c", 10),
    ]

    merged = merge_navigation_results(results, limit=5, max_per_source=2)

    assert [(item.source, item.displayName) for item in merged] == [
        ("a", "a1"),
        ("b", "b1"),
        ("c", "c1"),
        ("a", "a2"),
        ("b", "b2"),
    ]


def test_navigate_falls_back_to_ai_catalog_skips_non_ard_rows_and_preserves_source() -> None:
    NavigationRecorder.post_paths = []
    server, base_url = serve_fixture(NavigationHandler)
    try:
        report = navigate(base_url, "generate image", kind="skill", limit=3)
    finally:
        server.shutdown()

    assert [resource.kind for resource in report.discovered] == ["catalog", "registry"]
    assert report.discovered[0].url == f"{base_url}/.well-known/ai-catalog.json"
    assert report.discovered[1].url == f"{base_url}/registry/search"
    assert [item.displayName for item in report.response.results] == ["Image Skill"]
    assert report.response.results[0].source == "https://origin.example/custom-source"
    assert NavigationRecorder.request_body == {
        "query": {"text": "generate image", "filter": {"type": list(AGENT_SKILLS_MEDIA_TYPES)}},
        "federation": "none",
        "pageSize": 3,
    }


def test_navigate_follows_link_jsonld_nested_catalog_partial_filtered_and_scopes_token() -> None:
    NavigationRecorder.post_paths = []
    NavigationRecorder.auth_headers = []
    cross_server, cross_origin = serve_fixture(CrossOriginHandler)
    ArdDiscoveryHandler.referred_origin = cross_origin
    server, base_url = serve_fixture(ArdDiscoveryHandler)
    try:
        report = navigate(
            base_url,
            "generate inline",
            kind="skill",
            follow_referrals=True,
            limit=10,
            token=f"tok_{12345}",
        )
    finally:
        ArdDiscoveryHandler.referred_origin = ""
        server.shutdown()
        cross_server.shutdown()

    assert NavigationRecorder.post_paths == ["/reg/search", "/referred/query-endpoint"]
    # Token sent to initial origin /reg/search, NEVER forwarded to cross-origin referral!
    assert NavigationRecorder.auth_headers == [
        ("/reg/search", "Bearer tok_12345"),
        ("/referred/query-endpoint", None),
    ]
    identifiers = {item.identifier for item in report.response.results}
    assert identifiers == {
        "urn:air:example.com:inline-helper:skill",
        "urn:air:example.com:nested-leaf:skill",
        "urn:air:example.com:partial-only",
        "urn:air:example.com:referred-item:skill",
    }


def test_navigate_does_not_treat_status_ok_or_v2_ai_catalog_as_valid_manifest() -> None:
    server, base_url = serve_fixture(HealthAndUnsupportedCatalogHandler)
    try:
        report = navigate(base_url, "anything", limit=5)
    finally:
        server.shutdown()

    assert report.response.results == []
    assert len(report.discovered) == 1
    assert report.discovered[0].status == "error"


def test_navigate_caps_per_registry_page_size_to_max_per_source() -> None:
    server, base_url = serve_fixture(NavigationHandler)
    try:
        navigate(base_url, "generate image", limit=7, max_per_source=2)
        assert NavigationRecorder.request_body is not None
        assert NavigationRecorder.request_body["pageSize"] == 2

        navigate(base_url, "generate image", limit=200, max_per_source=15)
        assert NavigationRecorder.request_body is not None
        assert NavigationRecorder.request_body["pageSize"] == 15
    finally:
        server.shutdown()


def test_cli_search_merges_banyan_markdown_and_legacy_air_results() -> None:
    uuid_id = "urn:uuid:b8b5ecd1-3e24-593e-80f2-f0cb4249657e"
    air_id = "urn:air:example.com:forecast:skill"
    markdown = "---\ntype: Statistical Table\n---\n# Rainfall by region\n"

    class PagedRegistryHandler(NavigationHandler):
        @override
        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/search" or request.get("pageSize") != 1:
                self.send_error(400)
            elif request.get("pageToken") is None:
                self._json(
                    {
                        "results": [
                            {
                                "@context": {"okf": "https://example.com/okf#"},
                                "identifier": uuid_id,
                                "displayName": "Rainfall",
                                "type": "text/markdown",
                                "data": markdown,
                                "okf:catalog": "open-data",
                                "score": 91,
                                "source": self._url("/"),
                            }
                        ],
                        "pageToken": "next",
                    }
                )
            elif request["pageToken"] == "next":
                self._json({"results": [{"identifier": air_id}]})
            else:
                self.send_error(400)

    # A single-page --json fetch echoes the raw body, bypassing the parsed result merge.
    server, base_url = serve_fixture(PagedRegistryHandler)
    args = ["search", "weather", "--registry-url", base_url, "--page-size", "1", "--limit", "2"]
    runner = CliRunner()
    try:
        merged = runner.invoke(cli.app, [*args, "--json"])
        table = runner.invoke(cli.app, args, terminal_width=200)
    finally:
        server.shutdown()
        server.server_close()

    assert merged.exit_code == 0, merged.output
    results = json.loads(merged.stdout)["results"]
    assert [result["identifier"] for result in results] == [uuid_id, air_id]
    assert results[0]["data"] == markdown
    assert results[0]["okf:catalog"] == "open-data"

    assert table.exit_code == 0, table.output
    assert "Rainfall" in table.stdout
    assert "forecast" in table.stdout
    assert "Diagnostics / Warnings" not in table.stdout


def test_cli_navigate_shows_discovered_registry_url() -> None:
    server, base_url = serve_fixture(NavigationHandler)
    try:
        cli_result = CliRunner().invoke(
            cli.app,
            ["navigate", base_url, "generate image"],
            terminal_width=200,
        )
    finally:
        server.shutdown()

    assert cli_result.exit_code == 0
    assert f"{base_url}/.well-known/ai-catalog.json" in cli_result.output
    assert f"{base_url}/registry/search" in cli_result.output
    assert "Image Skill" in cli_result.output


def test_registry_search_url_appends_search_to_path_preserving_query_and_fragment() -> None:
    assert (
        registry_search_url("https://r.test/v1?tenant=123#frag")
        == "https://r.test/v1/search?tenant=123#frag"
    )
    assert registry_search_url("https://r.test/") == "https://r.test/search"


def test_navigate_ard_ignores_extra_spec_version_and_checks_distinct_ard_sources() -> None:
    class DualArdHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Link", '</custom/ard.json>; rel="ard"')
                self.end_headers()
                self.wfile.write(b"<html><body>dual</body></html>")
                return
            if self.path == "/custom/ard.json":
                payload = {
                    "specVersion": "2.0",
                    "entries": [
                        {
                            "identifier": "urn:air:example.com:custom:skill",
                            "displayName": "Custom Skill",
                            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                            "url": "/skills/custom/SKILL.md",
                            "description": "alpha skill",
                        },
                        {
                            "identifier": "urn:air:example.com:bad-reg:registry",
                            "displayName": "Bad Registry",
                            "type": "application/ai-registry+json",
                            "url": "ftp://invalid.example/reg",
                        },
                    ],
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))
                return
            if self.path == "/.well-known/ard.json":
                payload = {
                    "entries": [
                        {
                            "identifier": "urn:air:example.com:wellknown:skill",
                            "displayName": "WellKnown Skill",
                            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                            "url": "wellknown/SKILL.md",
                            "description": "alpha skill",
                        },
                        {
                            "@context": "https://untrusted.example/ctx.jsonld",
                            "identifier": "urn:air:example.com:badctx:skill",
                            "displayName": "Bad Context Skill",
                            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                            "url": "/bad/SKILL.md",
                            "description": "alpha skill",
                        },
                    ]
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server, base_url = serve_fixture(DualArdHandler)
    try:
        report = navigate(base_url, "alpha", kind="skill")
    finally:
        server.shutdown()

    by_id = {r.identifier: r for r in report.response.results}
    assert "urn:air:example.com:custom:skill" in by_id
    assert "urn:air:example.com:wellknown:skill" in by_id
    assert "urn:air:example.com:badctx:skill" in by_id
    assert by_id["urn:air:example.com:custom:skill"].url == f"{base_url}/skills/custom/SKILL.md"
    assert by_id["urn:air:example.com:wellknown:skill"].url == (
        f"{base_url}/.well-known/wellknown/SKILL.md"
    )
    assert any(
        d.kind == "registry" and d.status == "error" and "ftp://invalid.example/reg" in d.url
        for d in report.discovered
    )


def test_navigate_composes_graph_contexts_and_rejects_html_ai_catalog() -> None:
    blocks = [
        json.dumps(
            {
                "@context": {"ex": "https://example.org/ns#"},
                "@graph": [
                    {
                        "@context": {"customTag": "ex:tag"},
                        "identifier": "urn:air:example.com:graph-item:skill",
                        "displayName": "Graph Item",
                        "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                        "url": "https://example.com/SKILL.md",
                    }
                ],
            }
        )
    ]
    entries = _extract_jsonld_entries(blocks)
    assert len(entries) == 1
    assert entries[0].jsonld_context == [
        {"ex": "https://example.org/ns#"},
        {"customTag": "ex:tag"},
    ]

    class HtmlCatalogHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/.well-known/ai-catalog.json":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b'{"specVersion":"0.9","entries":[]}')
                return
            self.send_response(404)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server, base_url = serve_fixture(HtmlCatalogHandler)
    try:
        report = navigate(base_url, "demo")
    finally:
        server.shutdown()

    assert any(
        d.status == "error" and "unexpected content-type" in d.detail for d in report.discovered
    )


def test_ai_catalog_spec_version_accepts_supported_majors_and_rejects_non_strings() -> None:
    assert _parse_manifest_payload({"specVersion": "0.10", "entries": []}, is_ai_catalog=True) == []
    assert _parse_manifest_payload({"specVersion": "1.2", "entries": []}, is_ai_catalog=True) == []
    for bad_version in ([], {}, "2.0", "invalid"):
        try:
            _parse_manifest_payload(
                {"specVersion": bad_version, "entries": []},
                is_ai_catalog=True,
            )
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for specVersion={bad_version!r}")


def test_navigate_orders_inline_before_well_known_and_isolates_malformed_ipv6_url() -> None:
    class OrderAndIsolationHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/":
                inline_doc = {
                    "@context": "https://agenticresourcediscovery.org/context/v1",
                    "identifier": "urn:air:example.com:inline-reg:registry",
                    "displayName": "Inline Registry",
                    "type": "application/ai-registry+json",
                    "url": "/inline-reg",
                }
                html = (
                    '<html><head><script type="application/ld+json">'
                    f"{json.dumps(inline_doc)}"
                    "</script></head><body>ok</body></html>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return
            if self.path == "/.well-known/ard.json":
                payload = {
                    "entries": [
                        {
                            "identifier": "urn:air:example.com:bad-ipv6:registry",
                            "displayName": "Bad IPv6",
                            "type": "application/ai-registry+json",
                            "url": "https://[oops",
                        },
                        {
                            "identifier": "urn:air:example.com:wk-skill:skill",
                            "displayName": "WK Skill",
                            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                            "url": "/wk/SKILL.md",
                            "description": "alpha",
                        },
                    ]
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/inline-reg/search":
                payload = {
                    "results": [
                        {
                            "identifier": "urn:air:example.com:inline-hit:skill",
                            "displayName": "Inline Hit",
                            "type": AGENT_SKILLS_MD_MEDIA_TYPE,
                            "url": "https://example.com/inline/SKILL.md",
                            "score": 95,
                        }
                    ]
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server, base_url = serve_fixture(OrderAndIsolationHandler)
    try:
        report = navigate(base_url, "alpha", max_registries=1)
    finally:
        server.shutdown()

    ids = {r.identifier for r in report.response.results}
    assert "urn:air:example.com:inline-hit:skill" in ids
    assert "urn:air:example.com:wk-skill:skill" in ids
    assert any(
        d.kind == "registry" and d.status == "error" and "[oops" in d.url for d in report.discovered
    )
