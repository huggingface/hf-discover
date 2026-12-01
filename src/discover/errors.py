from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from discover.filters import UnsupportedJsonLdContextError

if TYPE_CHECKING:
    from fastapi import FastAPI, Request

_STATUS_TO_ERROR_CODE: dict[int, str] = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    405: "INVALID_ARGUMENT",
    422: "INVALID_ARGUMENT",
    429: "RATE_LIMIT_EXCEEDED",
    500: "INTERNAL_ERROR",
    501: "NOT_IMPLEMENTED",
    502: "INTERNAL_ERROR",
    503: "INTERNAL_ERROR",
}


class ArdHttpError(ValueError):
    """Structured ARD Appendix B HTTP error."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code or default_error_code(status_code)
        self.message = message


def default_error_code(status_code: int) -> str:
    if status_code in _STATUS_TO_ERROR_CODE:
        return _STATUS_TO_ERROR_CODE[status_code]
    http_client_error_min = 400
    http_server_error_min = 500
    if http_client_error_min <= status_code < http_server_error_min:
        return "INVALID_ARGUMENT"
    return "INTERNAL_ERROR"


def error_response(
    status_code: int,
    message: str,
    *,
    error_code: str | None = None,
) -> JSONResponse:
    code = error_code or default_error_code(status_code)
    return JSONResponse(
        status_code=status_code,
        content={"errorCode": code, "message": message},
    )


def _format_validation_error(exc: RequestValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "invalid value"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) if parts else "Invalid request payload"


def install_ard_error_handlers(app: FastAPI) -> None:
    """Install ARD Appendix B / OpenAPI Error envelope handlers on a FastAPI app."""

    @app.exception_handler(ArdHttpError)
    async def handle_ard_http_error(_request: Request, exc: ArdHttpError) -> JSONResponse:
        return error_response(exc.status_code, exc.message, error_code=exc.error_code)

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return error_response(
            400,
            _format_validation_error(exc),
            error_code="INVALID_ARGUMENT",
        )

    @app.exception_handler(UnsupportedJsonLdContextError)
    async def handle_unsupported_context_error(
        _request: Request,
        exc: UnsupportedJsonLdContextError,
    ) -> JSONResponse:
        return error_response(400, str(exc), error_code="INVALID_ARGUMENT")

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return error_response(exc.status_code, message)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, _exc: Exception) -> JSONResponse:
        return error_response(500, "Internal server error", error_code="INTERNAL_ERROR")
