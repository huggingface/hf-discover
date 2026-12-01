from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import entry_points, version
from inspect import signature
from threading import Thread
from typing import Any, cast

import typer
from pydantic import ValidationError
from typer.main import get_command
from typer.testing import CliRunner
from typing_extensions import override

from discover import cli, server
from discover.models import RemoteSearchResponse

app = cli.app


class RecordingFetchSpaceInfo:
    def __init__(self, tags: list[str] | None = None) -> None:
        self.calls: list[tuple[str, bool | str | None]] = []
        self.space = server.HfSpaceInfo(
            id="alice/mcp",
            author="alice",
            title="Alice MCP",
            host="https://alice-mcp.hf.space",
            subdomain="alice-mcp",
            emoji=None,
            sdk="gradio",
            likes=1,
            private=False,
            tags=tags or ["gradio", "mcp-server"],
            runtime=server.HfSpaceRuntimeInfo(stage="RUNNING", raw={"stage": "RUNNING"}),
            ai_short_description="Alice MCP tools.",
            ai_category=None,
            semantic_relevancy_score=None,
            trending_score=None,
            card_data={"title": "Alice MCP", "license": "mit"},
        )

    def __call__(self, space_id: str, *, token: bool | str | None = None) -> server.HfSpaceInfo:
        self.calls.append((space_id, token))
        return self.space


def test_version_option_prints_installed_project_version() -> None:
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output == f"hf-discover {version('hf-discover')}\n"


def test_version_command_prints_installed_project_version() -> None:
    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0
    assert result.output == f"hf-discover {version('hf-discover')}\n"


def test_package_exposes_hf_extension_console_script() -> None:
    scripts = entry_points(group="console_scripts")

    assert scripts["hf-discover"].value == "discover.cli:app"
    assert [script.name for script in scripts if script.value == "discover.cli:app"] == [
        "hf-discover",
    ]


def test_search_commands_default_to_hosted_registry_urls() -> None:
    search_parameters = signature(cli.search_alias).parameters

    assert search_parameters["registry_url"].default == cli.DEFAULT_REGISTRY_URL
    assert search_parameters["base_url"].default == cli.DEFAULT_REGISTRY_URL
    assert search_parameters["local"].default is False


def test_search_command_hides_local_base_url_escape_hatch() -> None:
    command = cast("Any", get_command(app)).commands["search"]
    options_by_name = {parameter.name: parameter for parameter in command.params}

    assert options_by_name["registry_url"].hidden is False
    assert options_by_name["local"].hidden is False
    assert options_by_name["base_url"].hidden is True


def test_mcp_server_json_command_is_registered() -> None:
    command = cast("Any", get_command(app))

    assert "mcp-server-json" in command.commands


def test_mcp_server_json_helper_fetches_space_and_builds_descriptor() -> None:
    fetch_space = RecordingFetchSpaceInfo()
    token = f"hf_{'test-token'}"

    payload = cli._mcp_server_json_for_space(
        "alice/mcp",
        token=token,
        fetch_space=fetch_space,
    )

    assert fetch_space.calls == [("alice/mcp", token)]
    assert payload["name"] == "huggingface.co/hf-space-alice-mcp"
    assert payload["description"] == "Alice MCP tools."
    assert payload["remotes"] == [
        {"type": "streamable-http", "url": "https://alice-mcp.hf.space/gradio_api/mcp/"}
    ]


def test_mcp_server_json_helper_rejects_non_mcp_spaces() -> None:
    fetch_space = RecordingFetchSpaceInfo(tags=["gradio"])

    try:
        cli._mcp_server_json_for_space("alice/not-mcp", fetch_space=fetch_space)
    except typer.BadParameter as exc:
        message = str(exc)
    else:
        raise AssertionError("expected non-MCP Space to fail")

    assert "not tagged as an MCP server" in message


class _PartialRegistryHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        _ = self.rfile.read(length)
        payload = {
            "results": [
                {
                    "identifier": "urn:air:example.com:weather/forecast:mcp",
                    "score": 92,
                    "source": f"http://{self.headers['Host']}/search",
                }
            ]
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


def test_cli_search_registry_url_accepts_partial_ard_results_in_table_and_json() -> None:
    httpd = HTTPServer(("127.0.0.1", 0), _PartialRegistryHandler)
    Thread(target=httpd.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{httpd.server_port}"
    try:
        table_run = CliRunner().invoke(
            app,
            ["search", "--registry-url", base_url, "weather"],
            terminal_width=200,
        )
        json_run = CliRunner().invoke(
            app,
            ["search", "--registry-url", base_url, "weather", "--json"],
            terminal_width=200,
        )
    finally:
        httpd.shutdown()

    assert table_run.exit_code == 0
    assert "weather/forecast" in table_run.output
    assert "urn:air:example.com:weather/forecast:mcp" not in table_run.output
    assert json_run.exit_code == 0
    parsed = json.loads(json_run.output)
    assert parsed["results"][0]["identifier"] == "urn:air:example.com:weather/forecast:mcp"


def test_registry_response_error_message_summarizes_many_missing_fields() -> None:
    try:
        RemoteSearchResponse.model_validate(
            {
                "results": [
                    {
                        "displayName": f"Example Skill {index}",
                        "score": 91,
                    }
                    for index in range(6)
                ]
            }
        )
    except ValidationError as exc:
        message = cli._registry_response_error_message(exc)
    else:
        raise AssertionError("expected malformed SearchResponse to fail validation")

    assert "not an ARD v0.91 SearchResponse" in message
    assert "results.0.identifier" in message
    assert "results.4.identifier" in message
    assert "results.5.identifier" not in message
    assert "(6 total)" in message


def test_cli_registry_search_strips_authorization_on_cross_origin_redirect() -> None:
    seen_auth: list[str | None] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_auth.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"results":[]}')

        @override
        def log_message(self, format: str, *args: object) -> None:
            del format, args

    target = HTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target.server_address[1]
    Thread(target=target.serve_forever, daemon=True).start()

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/search")
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            del format, args

    redirector = HTTPServer(("127.0.0.1", 0), RedirectHandler)
    redirect_port = redirector.server_address[1]
    Thread(target=redirector.serve_forever, daemon=True).start()

    try:
        result = cli._registry_search(
            f"http://127.0.0.1:{redirect_port}",
            "demo",
            limit=5,
            token="secret-token",  # noqa: S106
        )
    finally:
        redirector.shutdown()
        target.shutdown()

    assert result.response.results == []
    assert seen_auth == [None]
