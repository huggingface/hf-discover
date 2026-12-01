from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from pydantic import ValidationError

from discover.models import (
    AiCatalogEntry,
    CatalogEntry,
    check_publisher_authority_binding,
)
from discover.navigation import (
    AI_CATALOG_MEDIA_TYPES,
    SUPPORTED_AI_CATALOG_MAJORS,
    _parse_ai_catalog_major,
    fetch_json,
    well_known_url,
)

IssueSeverity = Literal["error", "warning"]
ManifestKind = Literal["ard", "ai-catalog"]
MIN_REPRESENTATIVE_QUERIES = 2
MAX_REPRESENTATIVE_QUERIES = 5


@dataclass(frozen=True)
class ValidationIssue:
    severity: IssueSeverity
    code: str
    message: str
    entry_index: int | None = None
    identifier: str | None = None

    def model_dump(self) -> dict[str, object]:
        data: dict[str, object] = {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
        }
        if self.entry_index is not None:
            data["entryIndex"] = self.entry_index
        if self.identifier is not None:
            data["identifier"] = self.identifier
        return data


@dataclass(frozen=True)
class ValidationReport:
    source: str
    manifest_kind: ManifestKind
    entry_count: int
    valid_entry_count: int
    errors: tuple[ValidationIssue, ...] = ()
    warnings: tuple[ValidationIssue, ...] = ()

    @property
    def valid(self) -> bool:
        return len(self.errors) == 0

    def model_dump(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "source": self.source,
            "manifestKind": self.manifest_kind,
            "entryCount": self.entry_count,
            "validEntryCount": self.valid_entry_count,
            "errors": [issue.model_dump() for issue in self.errors],
            "warnings": [issue.model_dump() for issue in self.warnings],
        }

    def model_dump_json(self) -> str:
        return json.dumps(self.model_dump(), ensure_ascii=False)


def _validation_error_summary(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "invalid value"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) if parts else "entry validation failed"


def _raw_identifier(raw_entry: object) -> str | None:
    if isinstance(raw_entry, dict):
        ident = raw_entry.get("identifier")
        if isinstance(ident, str) and ident.strip():
            return ident
    return None


def _check_entry_constraints(
    entry: CatalogEntry | AiCatalogEntry,
    *,
    index: int,
    errors: list[ValidationIssue],
    warnings: list[ValidationIssue],
) -> None:
    query_count = len(entry.representativeQueries)
    if query_count == 0:
        warnings.append(
            ValidationIssue(
                severity="warning",
                code="REPRESENTATIVE_QUERIES",
                message="representativeQueries is missing or empty (recommended 2-5 examples)",
                entry_index=index,
                identifier=entry.identifier,
            )
        )
    elif not (MIN_REPRESENTATIVE_QUERIES <= query_count <= MAX_REPRESENTATIVE_QUERIES):
        warnings.append(
            ValidationIssue(
                severity="warning",
                code="REPRESENTATIVE_QUERIES",
                message=(
                    f"representativeQueries has {query_count} item(s) "
                    f"(recommended {MIN_REPRESENTATIVE_QUERIES}-{MAX_REPRESENTATIVE_QUERIES})"
                ),
                entry_index=index,
                identifier=entry.identifier,
            )
        )

    binding = check_publisher_authority_binding(entry.identifier, entry.trustManifest)
    if binding is not None and not binding.aligned:
        errors.append(
            ValidationIssue(
                severity="error",
                code="PUBLISHER_AUTHORITY_BINDING",
                message=binding.reason,
                entry_index=index,
                identifier=entry.identifier,
            )
        )


def validate_manifest_payload(
    payload: object,
    *,
    source: str,
    is_ai_catalog: bool = False,
    initial_warnings: tuple[ValidationIssue, ...] = (),
) -> ValidationReport:
    """Validate an ARD manifest or AI Catalog payload against core models and D.2 checks."""
    manifest_kind: ManifestKind = "ai-catalog" if is_ai_catalog else "ard"
    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = list(initial_warnings)

    if not isinstance(payload, dict):
        errors.append(
            ValidationIssue(
                severity="error",
                code="INVALID_MANIFEST",
                message="manifest must be a JSON object with an `entries` list",
            )
        )
        return ValidationReport(
            source=source,
            manifest_kind=manifest_kind,
            entry_count=0,
            valid_entry_count=0,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        errors.append(
            ValidationIssue(
                severity="error",
                code="INVALID_MANIFEST",
                message="manifest must contain an `entries` list",
            )
        )
        return ValidationReport(
            source=source,
            manifest_kind=manifest_kind,
            entry_count=0,
            valid_entry_count=0,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    if is_ai_catalog:
        spec_version = payload.get("specVersion")
        if _parse_ai_catalog_major(spec_version) not in SUPPORTED_AI_CATALOG_MAJORS:
            errors.append(
                ValidationIssue(
                    severity="error",
                    code="UNSUPPORTED_SPEC_VERSION",
                    message=f"unsupported AI Catalog specVersion: {spec_version!r}",
                )
            )

    valid_entry_count = 0
    for index, raw_entry in enumerate(raw_entries):
        try:
            entry: CatalogEntry | AiCatalogEntry = (
                AiCatalogEntry.model_validate(raw_entry)
                if is_ai_catalog
                else CatalogEntry.model_validate(raw_entry)
            )
        except ValidationError as exc:
            errors.append(
                ValidationIssue(
                    severity="error",
                    code="INVALID_ENTRY",
                    message=_validation_error_summary(exc),
                    entry_index=index,
                    identifier=_raw_identifier(raw_entry),
                )
            )
            continue

        valid_entry_count += 1
        _check_entry_constraints(entry, index=index, errors=errors, warnings=warnings)

    return ValidationReport(
        source=source,
        manifest_kind=manifest_kind,
        entry_count=len(raw_entries),
        valid_entry_count=valid_entry_count,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def _fetch_error_message(exc: Exception) -> str:
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, URLError):
        return str(exc.reason)
    return str(exc)


def _validate_domain_origin(
    origin_url: str,
    *,
    timeout: float,
    token: str | None = None,
) -> ValidationReport:
    ard_url = well_known_url(origin_url, "ard.json")
    try:
        payload, final_url, content_type = fetch_json(ard_url, timeout=timeout, token=token)
        return validate_manifest_payload(
            payload,
            source=final_url,
            is_ai_catalog=content_type in AI_CATALOG_MEDIA_TYPES,
        )
    except (OSError, ValueError) as ard_exc:
        ai_url = well_known_url(origin_url, "ai-catalog.json")
        try:
            payload, final_url, _ = fetch_json(ai_url, timeout=timeout, token=token)
        except (OSError, ValueError) as ai_exc:
            return ValidationReport(
                source=ard_url,
                manifest_kind="ard",
                entry_count=0,
                valid_entry_count=0,
                errors=(
                    ValidationIssue(
                        severity="error",
                        code="FETCH_FAILED",
                        message=(
                            f"failed to resolve {ard_url} ({_fetch_error_message(ard_exc)}) "
                            f"and fallback {ai_url} ({_fetch_error_message(ai_exc)})"
                        ),
                    ),
                ),
            )
        fallback_warning = ValidationIssue(
            severity="warning",
            code="AI_CATALOG_FALLBACK",
            message=(
                f"resolved predecessor {final_url} because {ard_url} failed "
                f"({_fetch_error_message(ard_exc)}); publishers should serve /.well-known/ard.json"
            ),
        )
        return validate_manifest_payload(
            payload,
            source=final_url,
            is_ai_catalog=True,
            initial_warnings=(fallback_warning,),
        )


def _validate_url(url: str, *, timeout: float, token: str | None = None) -> ValidationReport:
    parsed = urlparse(url)
    if parsed.path in {"", "/"}:
        return _validate_domain_origin(url, timeout=timeout, token=token)
    try:
        payload, final_url, content_type = fetch_json(url, timeout=timeout, token=token)
    except (OSError, ValueError) as exc:
        return ValidationReport(
            source=url,
            manifest_kind="ard",
            entry_count=0,
            valid_entry_count=0,
            errors=(
                ValidationIssue(
                    severity="error",
                    code="FETCH_FAILED",
                    message=f"failed to fetch {url}: {_fetch_error_message(exc)}",
                ),
            ),
        )
    is_ai = content_type in AI_CATALOG_MEDIA_TYPES or final_url.endswith("ai-catalog.json")
    return validate_manifest_payload(payload, source=final_url, is_ai_catalog=is_ai)


def _validate_file(path: Path) -> ValidationReport:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return ValidationReport(
            source=str(path),
            manifest_kind="ard",
            entry_count=0,
            valid_entry_count=0,
            errors=(
                ValidationIssue(
                    severity="error",
                    code="READ_FAILED",
                    message=f"failed to read {path}: {exc}",
                ),
            ),
        )
    try:
        payload: Any = json.loads(raw_text)
    except ValueError as exc:
        return ValidationReport(
            source=str(path),
            manifest_kind="ard",
            entry_count=0,
            valid_entry_count=0,
            errors=(
                ValidationIssue(
                    severity="error",
                    code="INVALID_JSON",
                    message=f"invalid JSON: {exc}",
                ),
            ),
        )
    is_ai = path.name == "ai-catalog.json" or (
        isinstance(payload, dict) and "specVersion" in payload
    )
    return validate_manifest_payload(payload, source=str(path), is_ai_catalog=is_ai)


def validate_target(
    target: str,
    *,
    timeout: float = 10.0,
    token: str | None = None,
) -> ValidationReport:
    """Validate an ARD manifest from a local file path, URL, or domain per §5.1."""
    stripped = target.strip()
    if stripped.startswith(("http://", "https://")):
        return _validate_url(stripped, timeout=timeout, token=token)
    path = Path(stripped)
    if path.exists() or "/" in stripped or stripped.endswith(".json"):
        return _validate_file(path)
    return _validate_domain_origin(f"https://{stripped}", timeout=timeout, token=token)
