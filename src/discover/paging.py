from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from discover.errors import ArdHttpError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from discover.models import SearchResult

PAGE_TOKEN_SECRET_ENV = "DISCOVER_PAGE_TOKEN_SECRET"  # noqa: S105 - env var name.
PAGE_TOKEN_VERSION = 1
MAX_SEARCH_DEPTH = 250
DEFAULT_SEARCH_CACHE_TTL_SECONDS = 90.0
DEFAULT_SEARCH_CACHE_MAX_ENTRIES = 64

_PROCESS_SECRET: bytes = secrets.token_bytes(32)


def page_token_secret(secret: bytes | None = None) -> bytes:
    """Return HMAC signing key: explicit override, DISCOVER_PAGE_TOKEN_SECRET, or per-process key.

    When DISCOVER_PAGE_TOKEN_SECRET is unset, a random per-process key is used;
    tokens then do not survive server restarts or multi-replica deployments.
    """
    if secret is not None:
        return secret
    configured = os.environ.get(PAGE_TOKEN_SECRET_ENV)
    if configured is not None:
        stripped = configured.strip()
        if stripped:
            return stripped.encode("utf-8")
    return _PROCESS_SECRET


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not encoded or any(ch.isspace() for ch in encoded):
        raise ValueError("invalid base64url segment")
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(f"{encoded}{padding}".encode("ascii"))


def canonical_fingerprint(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint over canonical JSON query parameters."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def search_query_fingerprint(
    *,
    endpoint: str,
    text: str,
    query_filter: Mapping[str, Any],
    query_context: Any,
    federation: str,
    include_non_running: bool,
) -> str:
    """Fingerprint a search query without including any credentials or secrets."""
    return canonical_fingerprint(
        {
            "endpoint": endpoint,
            "text": text,
            "filter": query_filter,
            "@context": query_context,
            "federation": federation,
            "includeNonRunning": include_non_running,
        }
    )


def list_query_fingerprint(
    *,
    endpoint: str,
    filter_expr: str | None,
    order_by: str | None,
    include_non_running: bool,
) -> str:
    """Fingerprint a GET /agents listing query without including any credentials or secrets."""
    return canonical_fingerprint(
        {
            "endpoint": endpoint,
            "filter": filter_expr or "",
            "orderBy": order_by or "",
            "includeNonRunning": include_non_running,
        }
    )


def encode_page_token(
    payload: Mapping[str, Any],
    *,
    secret: bytes | None = None,
) -> str:
    """Encode a signed, opaque, URL-safe pageToken."""
    body = {"v": PAGE_TOKEN_VERSION, **payload}
    encoded_body = _b64url_encode(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    key = page_token_secret(secret)
    sig = hmac.new(key, encoded_body.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded_body}.{_b64url_encode(sig)}"


def _split_and_verify_token(token: str, *, secret: bytes | None) -> bytes:
    if not isinstance(token, str):
        raise ArdHttpError(400, "Invalid or malformed pageToken", error_code="INVALID_ARGUMENT")
    parts = token.split(".")
    if len(parts) != 2:  # noqa: PLR2004
        raise ArdHttpError(400, "Invalid or malformed pageToken", error_code="INVALID_ARGUMENT")
    encoded_body, encoded_sig = parts
    try:
        raw_body = _b64url_decode(encoded_body)
        provided_sig = _b64url_decode(encoded_sig)
    except (ValueError, UnicodeEncodeError) as exc:
        raise ArdHttpError(
            400,
            "Invalid or malformed pageToken",
            error_code="INVALID_ARGUMENT",
        ) from exc
    key = page_token_secret(secret)
    expected_sig = hmac.new(key, encoded_body.encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise ArdHttpError(
            400,
            "Invalid or tampered pageToken signature",
            error_code="INVALID_ARGUMENT",
        )
    return raw_body


def decode_page_token(
    token: str,
    *,
    expected_fingerprint: str,
    secret: bytes | None = None,
) -> dict[str, Any]:
    """Verify signature and query fingerprint of a pageToken and return its payload."""
    raw_body = _split_and_verify_token(token, secret=secret)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArdHttpError(
            400,
            "Invalid or malformed pageToken payload",
            error_code="INVALID_ARGUMENT",
        ) from exc

    if not isinstance(payload, dict) or payload.get("v") != PAGE_TOKEN_VERSION:
        raise ArdHttpError(
            400,
            "Unsupported or malformed pageToken version",
            error_code="INVALID_ARGUMENT",
        )

    fingerprint = payload.get("fp")
    if not isinstance(fingerprint, str) or not hmac.compare_digest(
        fingerprint, expected_fingerprint
    ):
        raise ArdHttpError(
            400,
            "pageToken does not match the current query parameters",
            error_code="INVALID_ARGUMENT",
        )

    return payload


def encode_search_page_token(
    *,
    offset: int,
    fingerprint: str,
    secret: bytes | None = None,
) -> str:
    return encode_page_token({"offset": offset, "fp": fingerprint}, secret=secret)


def decode_search_page_token(
    token: str,
    *,
    expected_fingerprint: str,
    max_depth: int = MAX_SEARCH_DEPTH,
    secret: bytes | None = None,
) -> int:
    payload = decode_page_token(
        token,
        expected_fingerprint=expected_fingerprint,
        secret=secret,
    )
    offset = payload.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise ArdHttpError(
            400,
            "Invalid pageToken offset",
            error_code="INVALID_ARGUMENT",
        )
    if offset < 0 or offset >= max_depth:
        raise ArdHttpError(
            400,
            f"pageToken offset {offset} is out of range (max depth {max_depth})",
            error_code="INVALID_ARGUMENT",
        )
    return offset


def sort_search_results(results: Sequence[SearchResult]) -> list[SearchResult]:
    """Deterministically sort search results by score descending, then identifier ascending."""
    return sorted(results, key=lambda item: (-item.score, item.identifier))


def slice_search_page(
    ranked_results: Sequence[SearchResult],
    *,
    offset: int,
    page_size: int,
    fingerprint: str,
    max_depth: int = MAX_SEARCH_DEPTH,
    secret: bytes | None = None,
) -> tuple[list[SearchResult], str | None]:
    """Slice a deterministically ranked result list and emit a next pageToken when more remain."""
    capped = ranked_results[:max_depth]
    page = list(capped[offset : offset + page_size])
    next_offset = offset + page_size
    if next_offset < len(capped):
        next_token = encode_search_page_token(
            offset=next_offset,
            fingerprint=fingerprint,
            secret=secret,
        )
    else:
        next_token = None
    return page, next_token


class SearchResultCache:
    """Bounded in-process TTL cache for unauthenticated ranked search lists."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_SEARCH_CACHE_TTL_SECONDS,
        max_entries: int = DEFAULT_SEARCH_CACHE_MAX_ENTRIES,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max(1, max_entries)
        self._entries: OrderedDict[str, tuple[float, list[SearchResult]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> list[SearchResult] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, results = entry
            if now >= expires_at:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return list(results)

    def put(self, key: str, results: Sequence[SearchResult]) -> None:
        expires_at = time.monotonic() + self._ttl_seconds
        with self._lock:
            self._entries[key] = (expires_at, list(results))
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
