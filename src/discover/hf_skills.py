from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from discover.hf_spaces import (
    AGENT_SKILLS_GZIP_MEDIA_TYPE,
    AGENT_SKILLS_JSON_MEDIA_TYPE,
    AGENT_SKILLS_MD_MEDIA_TYPE,
    AGENT_SKILLS_MEDIA_TYPES,
    AGENT_SKILLS_ZIP_MEDIA_TYPE,
    SPACES_URL_PREFIX,
)
from discover.models import CatalogEntry, SearchResult

HF_SKILLS_SOURCE = f"{SPACES_URL_PREFIX}/search"
HF_SKILLS_RAW_BASE_URL = "https://raw.githubusercontent.com/huggingface/skills/main"
HF_SKILLS_PUBLISHER = "huggingface/skills"
HF_SKILLS_BUCKET_URL = "https://huggingface.co/buckets/huggingface/skills"
HF_BUCKET_URI_PREFIX = "hf://buckets/"
DEFAULT_DISTRIBUTION_BASE_URL = f"{HF_SKILLS_BUCKET_URL}/resolve/distribution%2Flatest"
DEFAULT_MEILI_INDEX = "hf_skills"
SKILL_MARKDOWN_FILENAME = "SKILL.md"
_URN_SEGMENT_SAFE = "-._~!$&'()*+,;=@"


def _configured_meili_url(meili_url: str | None) -> str | None:
    value = meili_url or os.environ.get("DISCOVER_MEILI_URL")
    if value is None:
        return None
    stripped = value.strip().rstrip("/")
    return stripped or None


def _meili_api_key(api_key: str | None) -> str | None:
    value = api_key if api_key is not None else os.environ.get("MEILI_MASTER_KEY")
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _string(hit: dict[str, Any], key: str) -> str | None:
    value = hit.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _distribution_index_path() -> str | None:
    configured = os.environ.get("DISCOVER_SKILLS_DISTRIBUTION_INDEX")
    if configured is not None and configured:
        return configured

    directory = os.environ.get("DISCOVER_SKILLS_DISTRIBUTION_DIR")
    if directory is not None and directory:
        return str(Path(directory) / "index.json")

    return None


def _distribution_base_url() -> str:
    configured = os.environ.get("DISCOVER_SKILLS_DISTRIBUTION_BASE_URL")
    if configured is None or not configured:
        return DEFAULT_DISTRIBUTION_BASE_URL
    return _bucket_uri_to_resolve_url(configured)


def _bucket_uri_to_resolve_url(uri: str) -> str:
    if not uri.startswith(HF_BUCKET_URI_PREFIX):
        return uri
    bucket_and_path = uri.removeprefix(HF_BUCKET_URI_PREFIX).strip("/")
    namespace, separator, rest = bucket_and_path.partition("/")
    bucket_name, _, path = rest.partition("/")
    if not separator or not namespace or not bucket_name:
        return uri
    base = f"https://huggingface.co/buckets/{namespace}/{bucket_name}"
    if not path:
        return base
    return f"{base}/resolve/{quote(path, safe='')}"


@lru_cache(maxsize=8)
def _load_distribution_index(path: str | None) -> dict[str, dict[str, Any]]:
    if path is None:
        return {}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    skills = payload.get("skills") if isinstance(payload, dict) else None
    if not isinstance(skills, list):
        return {}
    return {
        name: skill
        for skill in skills
        if isinstance(skill, dict) and isinstance(name := skill.get("name"), str) and name
    }


def _skill_uri_to_url(uri: str, *, base_url: str) -> str:
    if uri.startswith("skill://"):
        path = quote(uri.removeprefix("skill://").lstrip("/"), safe="")
        separator = "%2F" if "/resolve/" in base_url else "/"
        return f"{base_url.rstrip('/')}{separator}{path}"
    return uri


def _distribution_entry_url(entry: dict[str, Any] | None) -> str | None:
    if entry is None:
        return None
    uri = entry.get("url")
    if not isinstance(uri, str) or not uri.strip():
        return None
    return _skill_uri_to_url(uri.strip(), base_url=_distribution_base_url())


def _ranking_score(hit: dict[str, Any]) -> float:
    value = hit.get("_rankingScore")
    if isinstance(value, int | float):
        return float(value)
    return 0.0


def _score_percentage(ranking_score: float) -> int:
    return round(min(100.0, max(0.0, ranking_score * 100)))


def _skill_directory_path(value: str) -> str:
    stripped = value.strip().rstrip("/")
    suffix = f"/{SKILL_MARKDOWN_FILENAME}"
    if stripped.endswith(suffix):
        return stripped[: -len(suffix)]
    if stripped == SKILL_MARKDOWN_FILENAME:
        return ""
    return stripped


def _skill_key(hit: dict[str, Any]) -> str | None:
    path = _string(hit, "path")
    path_key = _skill_directory_path(path) if path is not None else ""
    key = _string(hit, "skill") or path_key or _string(hit, "skill_name")
    if key is None or not key:
        return None
    segments = [segment for segment in key.strip("/").split("/") if segment]
    return "/".join(segments) if segments else None


def _skill_identifier(skill: str) -> str:
    encoded = "/".join(quote(segment, safe=_URN_SEGMENT_SAFE) for segment in skill.split("/"))
    return f"urn:air:huggingface.co:skills/{encoded}:skill"


def _github_tree_url_for_skill_artifact(url: str) -> str:
    directory_url = _skill_directory_path(url)
    return directory_url.replace("/blob/", "/tree/", 1)


def _source_url(hit: dict[str, Any]) -> str:
    url = _string(hit, "url")
    if url is not None:
        return _github_tree_url_for_skill_artifact(url)

    path = _string(hit, "path")
    if path is not None:
        directory_path = _skill_directory_path(path)
        if directory_path:
            return f"{HF_SKILLS_SOURCE}/tree/main/{directory_path}"

    raw_url = _string(hit, "raw_url")
    if raw_url is not None:
        return _github_tree_url_for_skill_artifact(raw_url)

    return f"{HF_SKILLS_SOURCE}/tree/main"


def _github_blob_to_raw_url(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.netloc.lower() != "github.com":
        return None
    min_blob_parts = 5
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= min_blob_parts and parts[2] == "blob":
        owner, repo, _, ref = parts[:4]
        rel_path = "/".join(parts[4:])
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{rel_path}"
    return None


def _raw_skill_markdown_url(hit: dict[str, Any]) -> str | None:
    raw_url = _string(hit, "raw_url")
    if raw_url is not None:
        return raw_url

    url = _string(hit, "url")
    if url is not None:
        converted = _github_blob_to_raw_url(url)
        if converted is not None:
            return converted

    path = _string(hit, "path")
    if path is not None:
        cleaned = path.strip().lstrip("/")
        if cleaned:
            if not cleaned.endswith(SKILL_MARKDOWN_FILENAME):
                cleaned = f"{cleaned.rstrip('/')}/{SKILL_MARKDOWN_FILENAME}"
            return f"{HF_SKILLS_RAW_BASE_URL}/{cleaned}"

    return None


def _archive_media_type(artifact_url: str) -> str | None:
    path = urlsplit(artifact_url).path.lower()
    if path.endswith((".tar.gz", ".tgz", ".gz")):
        return AGENT_SKILLS_GZIP_MEDIA_TYPE
    if path.endswith(".zip"):
        return AGENT_SKILLS_ZIP_MEDIA_TYPE
    return None


def _distribution_media_type(
    raw_type: object,
    artifact_url: str,
) -> str | None:
    if raw_type is None:
        return AGENT_SKILLS_MD_MEDIA_TYPE
    if not isinstance(raw_type, str):
        return None
    if raw_type == "archive":
        return _archive_media_type(artifact_url)
    aliases = {
        "skill-md": AGENT_SKILLS_MD_MEDIA_TYPE,
        "json": AGENT_SKILLS_JSON_MEDIA_TYPE,
        **{media_type: media_type for media_type in AGENT_SKILLS_MEDIA_TYPES},
    }
    return aliases.get(raw_type)


def _resolve_artifact(
    hit: dict[str, Any],
    distribution_entry: dict[str, Any] | None,
) -> tuple[str, str, dict[str, Any] | None, str] | None:
    source_url = _source_url(hit)
    distribution_url = _distribution_entry_url(distribution_entry)
    if distribution_entry is not None and distribution_url is not None:
        media_type = _distribution_media_type(distribution_entry.get("type"), distribution_url)
        if media_type is not None:
            return media_type, distribution_url, distribution_entry, source_url
    raw_markdown_url = _raw_skill_markdown_url(hit)
    if raw_markdown_url is None:
        return None
    return AGENT_SKILLS_MD_MEDIA_TYPE, raw_markdown_url, None, source_url


def _scalar_metadata_value(value: Any) -> str | int | float | bool | None:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return " > ".join(str(item) for item in value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _metadata_value(hit: dict[str, Any], key: str) -> str | int | float | bool | None:
    value = hit[key]
    if key == "path" and isinstance(value, str):
        return _skill_directory_path(value)
    return _scalar_metadata_value(value)


def _selected_distribution_metadata(
    selected_entry: dict[str, Any] | None,
    resolved_url: str,
) -> dict[str, Any]:
    if selected_entry is None:
        return {}
    extra: dict[str, Any] = {"artifactUrl": resolved_url}
    agent_skills_type = selected_entry.get("type")
    digest = selected_entry.get("digest")
    if isinstance(agent_skills_type, str):
        extra["agentSkillsType"] = agent_skills_type
    if isinstance(digest, str):
        extra["digest"] = digest
    return extra


def _search_result_from_hit(
    hit: dict[str, Any],
    distribution: dict[str, dict[str, Any]] | None = None,
) -> SearchResult | None:
    skill = _skill_key(hit)
    if skill is None:
        return None
    distribution_entry = (distribution or {}).get(skill)
    resolved = _resolve_artifact(hit, distribution_entry)
    if resolved is None:
        return None
    media_type, resolved_url, selected_distribution, source_url = resolved
    ranking_score = _ranking_score(hit)
    description = (
        _string(hit, "marketplace_description")
        or _string(hit, "skill_description")
        or _string(hit, "title")
    )
    metadata: dict[str, Any] = {
        "sourceType": "huggingface-skills",
        "publisher": HF_SKILLS_PUBLISHER,
        "rankingScore": ranking_score,
        "sourceUrl": source_url,
        **_selected_distribution_metadata(selected_distribution, resolved_url),
    }
    for key in [
        "id",
        "repo",
        "skill",
        "skill_name",
        "path",
        "raw_url",
        "kind",
        "title",
        "heading_path",
        "version",
        "updated_at",
        "ordinal",
        "part",
    ]:
        if key in hit:
            metadata[key] = _metadata_value(hit, key)

    return SearchResult(
        identifier=_skill_identifier(skill),
        displayName=_string(hit, "skill_name") or skill,
        type=media_type,
        url=resolved_url,
        description=description,
        tags=["huggingface", "skills"],
        metadata=metadata,
        score=_score_percentage(ranking_score),
        source=HF_SKILLS_SOURCE,
    )


MAX_MEILI_HITS = 1000


def _best_skill_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    best_by_skill: dict[str, dict[str, Any]] = {}
    for hit in hits:
        skill = _skill_key(hit)
        if skill is None:
            continue
        current = best_by_skill.get(skill)
        if current is None or _ranking_score(hit) > _ranking_score(current):
            best_by_skill[skill] = hit
    return sorted(
        best_by_skill.values(),
        key=lambda hit: (-_ranking_score(hit), _skill_key(hit) or ""),
    )


def _collect_skill_results(
    hits: list[dict[str, Any]],
    distribution: dict[str, dict[str, Any]],
    limit: int,
    *,
    offset: int = 0,
) -> list[SearchResult]:
    results: list[SearchResult] = []
    target = offset + limit
    for hit in _best_skill_hits(hits):
        result = _search_result_from_hit(hit, distribution)
        if result is not None:
            results.append(result)
            if len(results) >= target:
                break
    return results[offset:target]


def _query_meili_hits(
    query: str,
    *,
    hit_limit: int,
    meili_url: str | None = None,
    index: str | None = None,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    configured_url = _configured_meili_url(meili_url)
    if configured_url is None:
        return []

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "discover/0.1",
    }
    key = _meili_api_key(api_key)
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"

    body = {
        "q": query,
        "limit": min(MAX_MEILI_HITS, max(1, hit_limit)),
        "showRankingScore": True,
        "showRankingScoreDetails": False,
    }
    index_name = index or os.environ.get("DISCOVER_MEILI_INDEX", DEFAULT_MEILI_INDEX)
    request = UrlRequest(  # noqa: S310 - configured local/admin Meilisearch URL.
        f"{configured_url}/indexes/{index_name}/search",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:  # noqa: S310
            payload = json.loads(response.read())
    except (OSError, json.JSONDecodeError):
        return []

    hits = payload.get("hits", [])
    if not isinstance(hits, list):
        return []
    return [hit for hit in hits if isinstance(hit, dict)]


def search_hf_skills(
    query: str,
    *,
    limit: int = 10,
    offset: int = 0,
    meili_url: str | None = None,
    index: str | None = None,
    api_key: str | None = None,
) -> list[SearchResult]:
    dict_hits = _query_meili_hits(
        query,
        hit_limit=(offset + limit) * 3,
        meili_url=meili_url,
        index=index,
        api_key=api_key,
    )
    if not dict_hits:
        return []
    distribution = _load_distribution_index(_distribution_index_path())
    return _collect_skill_results(dict_hits, distribution, limit, offset=offset)


def list_hf_skills(
    *,
    offset: int = 0,
    limit: int = 20,
    meili_url: str | None = None,
    index: str | None = None,
    api_key: str | None = None,
) -> tuple[list[CatalogEntry], bool]:
    """Deterministically list indexed Hugging Face Skills from Meilisearch."""
    dict_hits = _query_meili_hits(
        "",
        hit_limit=(offset + limit + 1) * 3,
        meili_url=meili_url,
        index=index,
        api_key=api_key,
    )
    if not dict_hits:
        return [], False
    distribution = _load_distribution_index(_distribution_index_path())
    all_results: list[CatalogEntry] = []
    for hit in _best_skill_hits(dict_hits):
        result = _search_result_from_hit(hit, distribution)
        if result is not None:
            data = result.model_dump(by_alias=True, exclude={"score", "source"})
            all_results.append(CatalogEntry.model_validate(data))
    all_results.sort(key=lambda item: item.identifier)
    page = all_results[offset : offset + limit]
    has_more = offset + limit < len(all_results)
    return page, has_more
