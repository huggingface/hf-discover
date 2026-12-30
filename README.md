# hf-discover

An Agent Resource Discovery (ARDs) compliant Client and Server.

The CLI can be used by you - or your agent - to search, discover and navigate any ARDs compliant registry.

Use the CLI with:

```bash
# Install HF CLI
uv tool install -U huggingface_hub

# Find skills 
hf discover "help me train a model" --json
```

The Server provides semantic search to thousands of Skills and MCP Servers to connect to your agent.

Search our Resource catalog via: 

- The Rest API: https://huggingface-hf-discover.hf.space/search
- An MCP Tool: https://huggingface-hf-discover.hf.space/mcp

## Features

- **ARD v0.91 & AI Catalog v0.9 Server & Client** (`src/discover/server.py`, `src/discover/navigation.py`, `src/discover/models.py`): `POST /search`, `GET /agents` (List, §5.3.4), `/.well-known/ard.json`, `/.well-known/ai-catalog.json`, HTTP `Link` headers, HTML `<link rel="ard">`, in-page JSON-LD (`@graph`), and Appendix B `{"errorCode", "message"}` error envelopes (`src/discover/errors.py`).
- **Signed Stateless Pagination & Deterministic Listing** (`src/discover/paging.py`, `src/discover/list_agents.py`): HMAC-signed `pageToken` pagination on `/search`, `/registries/huggingface/spaces/search`, MCP `search`, `/agents`, and `/registries/huggingface/spaces/agents`, with deterministic sorting (`score` desc, `identifier` asc), 250-entry search depth cap, bounded in-process TTL cache (bypassed for authenticated requests), Hub `Link rel="next"` cursor wrapping, and Appendix A `filter` + `orderBy` parsing.
- **JSON-LD Term Resolution & Media-Type Equivalence** (`src/discover/filters.py`): IRI-expanded `query.@context` filtering, tolerant handling of unknown remote entry contexts, and equivalence between `application/agent-skills+md` and `text/markdown; profile="urn:air:agent-skills"`.
- **Lenient Item-by-Item Validation & Structural Trust Checks** (`src/discover/navigation.py`, `src/discover/validate.py`): partial acceptance of manifests/search responses with skipped-item diagnostics, AI Catalog `displayName` synthesis, §4.5.1 structural publisher-authority binding warnings, and `hf-discover validate <file|url|domain>`.
- **ARD 1.0 remote identifiers** (`src/discover/models.py`): `search` and `navigate` accept absolute URI identifiers, including `urn:uuid:`. Only `urn:air:` identifiers supply a publisher for filtering and trust checks.
- **CLI Surface** (`src/discover/cli.py`): `search` (remote & `--local`, with `--limit`, `--page-size`, `--page-token`), `list` (`GET /agents` & `--local`), `navigate` (per-registry pagination with loop detection and `--max-pages-per-registry`), `validate`, `mcp-server-json`, `serve`, and `challenge` commands with repeatable `--filter`, `--type`, `--context`, and `--space-tag`.
- **Challenge Torture-Test Server** (`src/discover/challenge.py`): deterministic ARD v0.91 conformance-passing root manifest, `/search`, and `/agents`, plus torture fixtures for context aliasing, trust binding, inline AI Catalogs, broken items, non-`/search` referrals, cycles, deep chains, paginated registries (`/registries/paged`, bad-token, infinite-loop, oversized-page, empty-page-with-token), HTML discovery, and Appendix B error responses.

## Client Features

The Client can **search** a catalog, **navigate** a website/catalog, or **validate** an ARD manifest or domain — *navigate* resolves discovery links, follows federated registries, and combines results.

By default the Client uses the Hugging Face AI catalog.

### Search

Search a catalog. Use `--registry-url` to specify the catalog to search.


```bash
hf discover search "generate image" --limit 5
hf discover search "image" --local --limit 150 --page-size 50 --json
hf discover search "train a biomedical model" --kind skill --json
hf discover search "transcribe some audio" --kind mcp --json
hf discover search --registry-url https://registry.example "generate image" --kind skill --json
hf discover search "Singapore marriages" --registry-url https://huggingface-banyan-search.hf.space --limit 3 --json
```

`--page-size` controls the per-request page size (default 10, max 100) while `--limit/-n` controls the total results collected across `pageToken`s. Passing `--page-token` fetches a single page and prints the next token when present. With `--json`, single-page fetches print the raw server response verbatim; multi-page fetches print a merged `SearchResponse` JSON object.

### List (`GET /agents`)

Browse catalog entries deterministically via ARD §5.3.4 `GET /agents` (remote or `--local`) with Appendix A `filter` expressions and `orderBy`:

```bash
hf discover list --local --limit 40 --page-size 20
hf discover list --registry-url https://registry.example --filter "type = 'application/mcp-server-card+json'" --order-by "updatedAt DESC" --json
```

### Navigate

Use navigate if you want automatic ARD (`/.well-known/ard.json`, `Link` / `<link rel="ard">`,
in-page JSON-LD) and AI Catalog (`/.well-known/ai-catalog.json`, `rel="ai-catalog"`) discovery from
a website, and to follow federated registries (control following and depth with
`--follow-referrals` and `--max-depth`).

```bash
hf discover navigate <website> "segment hockey players in an image"
hf discover navigate https://huggingface.co "help me set up an RL environment"
```

## In Depth

### Space Search and Skill Generation

`hf-discover` exposes Hugging Face Spaces semantic search in the primary `/search` endpoint
and as a targeted nested registry backend at `/registries/huggingface/spaces/search`.
Search requests use the Hub's agent-oriented semantic search (`agents=true`) and return
matching Spaces as ARD v0.91 entries. By default, results can include generated
`application/agent-skills+md` artifacts, plus `application/mcp-server-card+json` entries for
matching Spaces tagged `mcp-server`.

Search responses strictly include only Spaces whose runtime stage is `RUNNING`, so returned
entries are limited to Spaces that are currently ready to serve traffic. The runtime stage
is also surfaced in result metadata as `runtimeStage`.

The generated skill wraps the Space's `agents.md` instructions with the required skill
frontmatter (`name` and `description`) plus source metadata such as the Space ID, Hub URL,
app URL, and original `agents.md` URL. This lets clients discover a relevant Space, fetch
the generated skill, and install or load it using their normal skill flow.

For clients that want raw Space descriptors instead of skills, request
`application/vnd.huggingface.space+json` from either the primary search endpoint or the
nested Spaces search endpoint.

Requests for `application/mcp-server-card+json` add `filter=mcp-server` to the downstream
Hub search and return MCP Server Card v1 entries that point at this adapter's
generated `server.json` descriptor route. Fetching that descriptor performs a direct Hugging Face
Space info lookup, verifies the Space is tagged `mcp-server`, and synthesizes an MCP Server Card
v1 document (`$schema: https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json`)
whose `remotes[]` contains the Space's Gradio `streamable-http` MCP endpoint. When Hub runtime metadata includes a Space domain, that domain is used for
app and MCP URLs; otherwise the adapter falls back to the standard `.hf.space` slug
convention.

The CLI queries the hosted hf-discover deployment by default and can query any
ARD-compatible registry by passing `--registry-url`. The value may be either a registry
base URL or the `/search` endpoint. In this mode the CLI POSTs an ARD
`SearchRequest` and renders the returned `SearchResponse` using the same JSON/table output
paths as the Hugging Face Spaces adapter. Pass `--local` to search directly from the
current process instead.

### Client-side Catalog Navigation

`hf-discover navigate [URL] QUERY` starts from a website and discovers ARD resources from
the client. It inspects HTTP `Link` (`rel="ard"`, then `rel="ai-catalog"`), HTML `<link>` tags,
and embedded `<script type="application/ld+json">` ARD entries, falling back to
`/.well-known/ard.json` and `/.well-known/ai-catalog.json`. It follows linked AI catalogs within
a small depth limit, searches referenced AI registries (appending `/search` for manifest base URLs
while using referral endpoint URLs verbatim per ARD v0.91 §5.3), and returns a source-balanced set
of results for inspection. You can also pass a manifest/catalog `.json` URL directly; when URL is
omitted, navigation starts from `https://huggingface.co/`.

By default, navigation searches up to 3 registries and keeps up to 3 results from each
discovered source before filling the final result list. This avoids assuming that scores
from different registries are directly comparable. It can optionally follow registry
referrals with `--follow-referrals`.

Navigation is intentionally not exposed by the hosted server, because arbitrary URL
fetching belongs first in a user-controlled client and would need additional SSRF controls
before becoming a public HTTP feature.

### Pagination and `GET /agents`

- **Search `pageToken`** (`src/discover/paging.py`): opaque, URL-safe base64 JSON signed with HMAC-SHA256 (`DISCOVER_PAGE_TOKEN_SECRET`, or a random per-process key when unset — tokens then do not survive restarts or multi-replica deployments). Tokens bind a fingerprint of the canonical query (`endpoint`, `text`, `filter`, `@context`, `federation`, `includeNonRunning`) and never embed `HF_TOKEN` or secrets. Tampered, malformed, mismatched, or over-cap (`> 250`) tokens return `400 INVALID_ARGUMENT`. `referrals` are emitted on the first page (`offset == 0`) only. Unauthenticated searches use a small bounded TTL cache (90 s) for cheap, stable follow-up pages; authenticated requests bypass the cache.
- **Deterministic Listing (`GET /agents` & `/registries/huggingface/spaces/agents`)** (`src/discover/list_agents.py`): backs onto Hub `/api/spaces` cursor pagination (wrapping only the opaque Hub `Link rel="next"` cursor and intra-page offset inside our signed `pageToken`, never exposing upstream URLs) and Meilisearch offset pagination when `type` filters exclusively to skill media types and Meilisearch is configured. Only globally sortable `orderBy` fields are accepted (`updatedAt` and `createdAt` with optional `ASC`/`DESC` for Hub Spaces; `identifier ASC` for Meilisearch skills; `displayName`, `updatedAt`, `createdAt`, `identifier` for in-memory challenge registries). Running-only filtering is applied page-locally (continuing up to 5 upstream pages per request if a page is sparse).

### Combined Skills and Spaces Registry

The primary HTTP `POST /search` endpoint combines the Meilisearch-backed
`huggingface/skills` index with Hugging Face Spaces search. For omitted media type or standard
Agent Skills media types (`application/agent-skills+md`, `+zip`, `+gzip`, `+json`,
`text/markdown; profile="urn:air:agent-skills"`), it can return both indexed skill artifacts and
generated Space skills in one ranked response. Section-level Skills index hits are grouped into
skill-level search results.

Indexed Hugging Face Skills are directory-style skills, so their search result `url` points
at the skill directory, not the contained `SKILL.md` file. Generated Space skills are
single-file artifacts materialized by this adapter and continue to point at the generated
`/skills/huggingface/{owner}/{space}/SKILL.md` URL.

For `application/vnd.huggingface.space+json` and `application/mcp-server-card+json`,
primary search routes directly to the Spaces backend because those media types are
Space-specific.

The registry uses the ARD v0.91 search envelope: artifact type constraints are
expressed as `query.filter.type`, response entries use the standard `type` media type field, and
identifiers follow the unified `urn:air:<publisher>:<name>[:<kind>]` grammar (ARD v0.91 Appendix C
/ AI Catalog v0.9 ADR-0030). Entry models enforce the strict value-or-reference rule (`url` XOR
`data`), domain-anchored `urn:air:` identifiers, and integer 0–100 relevance scores.

Structured filters follow ARD v0.91 §5.3.1 JSON-LD term resolution: `query.@context` is layered on
the ARD base context (`https://agenticresourcediscovery.org/context/v1`) to expand filter keys to
IRIs and match them against entry terms expanded through `entry.@context`. Dot-paths into
non-expanded members (`trustManifest.*`, `metadata.*`, `data.*`) traverse literal JSON paths after
resolving the leading term, and `publisher` is derived from the `<publisher>` segment of the entry
URN.

The primary server exposes both `GET /.well-known/ard.json` (an ARD v0.91 `ArdManifest` with
`@context`, `capabilities`, and `representativeQueries`) and `GET /.well-known/ai-catalog.json`
(an AI Catalog v0.9 RC document served as `application/ai-catalog+json`), advertised via HTTP
`Link` headers (`rel="ard"` and `rel="ai-catalog"`). Both advertise the primary Hugging Face
Discover registry (`urn:air:huggingface.co:discover:registry`) and the nested Spaces registry
(`urn:air:huggingface.co:spaces:registry`) as `application/ai-registry+json` entries with service
base URLs. This release adopts current ARD v0.91 / ADR-0011 `<name>:<kind>` primary registry
identifiers cleanly without legacy draft shims.

By default, advertised registry base URLs, generated Space skill URLs, and generated MCP
`server.json` URLs are derived from the incoming request base URL, because those URLs
point at services and materialized artifacts served by this adapter. Set
`DISCOVER_PUBLIC_BASE_URL` only when a reverse proxy, staging deployment, or self-hosted
runtime reports an internal base URL but clients need a different public prefix.
Space-owned URLs such as `agents.md`, app URLs, and MCP endpoints continue to point at
Hugging Face Space URLs derived from Hub/runtime metadata.

When clients request referrals with top-level `federation` set to `referrals` or `auto`, the
primary registry can still include a referral to the nested Hugging Face Spaces registry.
Simple clients can ignore referrals and use the combined results; traversal-capable clients
can use the referral for a follow-up Spaces-only search.



### Challenge Registry Server

`hf-discover challenge serve` runs a deterministic local fixture & torture-test registry
(`src/discover/challenge.py`) for client development and agent learning. Its root
`/.well-known/ard.json` and `POST /search` pass the official ARD v0.91 conformance tool, while
additional routes stress-test edge cases:

- **Discovery variants**: `/.well-known/ard.json`, `/.well-known/ai-catalog.json`, and `/page` (HTML `<link rel="ard">`, HTTP `Link` headers, and in-page JSON-LD `@graph`).
- **Torture manifest & registry** (`/torture/ard.json`, `/registries/torture/search`): `@context` prefix aliasing across entries/queries, array contexts, unknown remote context URIs, aligned (`spiffe://`, `did:web:`, `https://`) and deliberately misaligned `trustManifest` identities, equivalent skill media types (`application/agent-skills+md` and `text/markdown; profile="urn:air:agent-skills"`), `+zip`/`+json`/plugin/vendor media types, URN kind/case/percent-encoding variants, unicode names, long descriptions, and inline AI Catalog bundles (missing `displayName`, non-`urn:air` IDs, non-object JSON `data`, nested catalog-in-catalog).
- **Resilience & federation fixtures**: `/registries/broken-items/search` (invalid results and referrals mixed with valid ones), `/registries/custom-endpoint/query` (complete referral URL not ending in `/search`), referral cycles (`cycle-a` <-> `cycle-b`), deep referral chains (`chain-1`..`chain-4`), and Appendix B error endpoints (`/registries/rate-limited/search` 429, `/registries/server-error/search` 500).

`hf-discover challenge search` queries a running challenge registry and defaults to
requesting referrals. Both servers share Appendix B error handlers (`src/discover/errors.py`),
JSON-LD filtering (`src/discover/filters.py`), and return `501 NOT_IMPLEMENTED` on `POST /explore`.

### Specification References

`hf-discover` targets **ARD v0.91**, **AI Catalog v0.9 (v1.0 Release Candidate)**, and
**MCP Server Card v1** (`https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json`).
Structural §4.5.1 publisher-authority binding (`trustManifest.identity` domain vs URN `<publisher>`)
is checked in `validate` (error) and `navigate` (warning); cryptographic signature and attestation
verification (§4.5.2) is out of scope.

`spec/ard.md` is the vendored ARD v0.91 text (from `ards-project/ard-spec` @ `03063a3`) and
`spec/ai-catalog/` the AI Catalog v0.9 specification (commit recorded in
`spec/ai-catalog/SOURCE.md`, refreshed with `./scripts/update-ai-catalog-spec.sh`). Verify
conformance with the upstream ARD conformance CLI (`conformance/bin/conformance-test`, manifest and
registry modes), `hf-discover validate`, and the MCP Server Card v1 schema.

### Roadmap

Planned work: a real `POST /explore` facets implementation (type, publisher, SDK, tags) in place
of the current 501, and pushing common filters (tags, Space SDK) down to the Hub search instead of
filtering after retrieval.

### Release Automation

Releases are built through the same quality gates as CI: locked dependency sync, Ruff
format/lint checks, `ty` type checking, and pytest. The package requires Python `>=3.11`
(the floor of FastAPI, Starlette, Typer and Uvicorn; Python 3.10 is end-of-life). CI tests the
minimum (3.11) and latest (3.15) Python; the hosted Hugging Face Space runs Python 3.15.

Run the release check with:

```bash
./scripts/check-release.sh
```

Optionally assert the expected project version:

```bash
./scripts/check-release.sh 0.1.0
```

Release from `main` after the intended code changes are merged. Run the **Release** GitHub
Action from `main`, choose `patch`, `minor`, or `major` for the version bump, and enter
confirmation value `release`. The workflow commits the `pyproject.toml` and `uv.lock`
version bump directly to `main`, builds artifacts from that bumped commit, publishes them
to PyPI using trusted publishing, attaches the artifacts to the GitHub Release, and
restarts the Hugging Face Space when the `HF_TOKEN` secret is configured. Use bump value
`none` only when retrying a failed release for the version already on `main`.

For local preflight or manual version changes, use
`python scripts/bump-version.py --bump patch|minor|major`, then `uv lock`, then
`./scripts/check-release.sh`.

PyPI trusted publishing must be configured for project `hf-discover` with owner
`huggingface`, repository `hf-discover`, workflow `release.yml`, and environment `pypi`.
The GitHub `pypi` environment does not need secrets for trusted publishing, but it must
exist if the repository requires explicit environment configuration.

### Hugging Face Space Deployment

The default hosted deployment is
`https://huggingface-hf-discover.hf.space/`, backed by the
`huggingface/hf-discover` Space. The project includes a reproducible Docker Space
definition in `deploy/huggingface-space/`.
It uses the official uv Python image and runs the latest published `hf-discover` package
with `uvx --refresh`, so restarting or rebuilding the Space resolves the newest PyPI
release without committing generated application code to the Space repository. This keeps
the hosted Space lightweight while letting PyPI releases drive runtime updates.

The Space startup wrapper can optionally run a pinned Meilisearch binary from an attached
Hugging Face bucket and ingest the generated Hugging Face Skills search index from the
public `hf://buckets/huggingface/skills` bucket. The same bucket also exposes
`distribution/latest/` artifacts; indexed repo-based directory skills are returned with
bucket-hosted `.tar.gz` URLs when the mounted distribution index is available, while their
source GitHub URLs remain in result metadata. When Meilisearch starts successfully, the
wrapper exports the configured Meilisearch URL and index for the API process so
`POST /search` includes loaded Skills results alongside Spaces results. Helper scripts in
`scripts/` vendor the pinned Meilisearch binary to the configured
`huggingface/meilisearch-binary` bucket, create configured writable buckets, attach bucket
volumes, and configure runtime variables without running unsupervised installer scripts in
the Space. `scripts/configure-space-runtime.py` also sets `DISCOVER_PUBLIC_BASE_URL` from
`hf-discover.toml` so discovery documents, referrals, generated skill URLs, and generated
MCP `server.json` URLs use the canonical `huggingface-hf-discover.hf.space` base.

The documentation here is intentionally an orientation record: it states the deployment
idea and points to the artifacts that contain the operational evidence. For details, read
`hf-discover.toml`, `scripts/vendor-meilisearch.py`,
`scripts/configure-space-runtime.py`, and
`deploy/huggingface-space/start-discover.sh`.

## Usage

The examples below use the standalone `hf-discover` command form.

`--kind skill` requests AI-skill results. In the combined registry this includes indexed,
directory-style Hugging Face Skills from Meilisearch and generated single-file Space skill
wrappers. `--kind space` requests raw Hugging Face Space descriptors. `--kind mcp` requests
MCP server entries for Spaces tagged `mcp-server`. `--kind all` asks for the default mixed
view.

```bash
> hf-discover --version
> hf-discover search "generate image" --limit 5
> hf-discover search "generate image" --kind skill --json
> hf-discover search "generate image" --kind space --json
> hf-discover search "generate image" --kind mcp --json
> hf-discover search "security" --registry-url http://127.0.0.1:8090/registries/torture/search --context k=https://openknowledge.example/ns# --filter k:taxonomy=security
> hf-discover validate https://huggingface-hf-discover.hf.space --json
> hf-discover mcp-server-json mcp-tools/FLUX.1-Kontext-Dev
> hf-discover search --registry-url https://registry.example "generate image" --type 'text/markdown; profile="urn:air:agent-skills"' --json
> hf-discover navigate "generate image" --kind skill
> hf-discover navigate https://example.com "generate image" --follow-referrals --json
> hf-discover search "generate image" --kind space --space-tag mcp-server --local
> hf-discover serve --port 8080
> hf-discover challenge serve --port 8090
> hf-discover challenge search "find tools and registries" --federation referrals --json
```

### Recommended `hf` extension usage

For Hugging Face CLI users, the recommended install path is as an `hf` extension:

```bash
> hf extensions install huggingface/hf-discover
> hf discover --version
> hf discover search "generate image" --kind space --limit 5
```

The project still documents examples as `hf-discover ...` because the same CLI is also
available as a standalone Python console script. When installed as an extension, replace
`hf-discover` with `hf discover`.

```bash
> curl -X POST http://localhost:8080/search \
  -H 'content-type: application/json' \
  -d '{"query":{"text":"upload files to a dataset repo","filter":{"type":["application/agent-skills+md"]}},"pageSize":5}'
```

Search the targeted nested Spaces registry:

```bash
> curl -X POST http://localhost:8080/registries/huggingface/spaces/search \
  -H 'content-type: application/json' \
  -d '{"query":{"text":"remove background from image","filter":{"type":["application/agent-skills+md"]}},"pageSize":5}'
```

Search the local challenge registry:

```bash
> curl -X POST http://localhost:8090/search \
  -H 'content-type: application/json' \
  -d '{"query":{"text":"find tools and registries"},"federation":"referrals","pageSize":10}'
```

Fetch a generated skill:

```bash
> curl http://localhost:8080/skills/huggingface/mcp-tools/FLUX.1-Kontext-Dev/SKILL.md
```

To get generic Hugging Face Space descriptors instead of skill wrappers, request:

```json
{"query":{"text":"remove background from image","filter":{"type":["application/vnd.huggingface.space+json"]}},"pageSize":5}
```

### HF_TOKEN handling

Primary and nested Spaces registry search requests can forward a request-scoped Hugging
Face token for the downstream Spaces search call. The server checks
`X-HF-Authorization: Bearer ...`, then `Authorization: Bearer ...`, then `HF_TOKEN: ...`;
a header token overrides any token configured when the server starts and is not stored
beyond the request.
