import json
import logging
import traceback
from collections.abc import Callable, Coroutine, Iterable, Mapping
from enum import StrEnum
from http import HTTPStatus
from typing import Final, Literal, Self

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError, ResponseValidationError, ValidationException
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from pydantic_core import ErrorDetails
from starlette.exceptions import HTTPException

from fastapi_custom_responses.models.errors import (
    ConstraintRule,
    DefaultErrorCode,
    ErrorCode,
    ErrorResponseModel,
    ValidationErrorSummary,
)

logger: logging.Logger = logging.getLogger(__name__)

CAUSE_SEPARATOR: Final[str] = "\nThe above exception was the direct cause of the following exception:\n\n"
CONTEXT_SEPARATOR: Final[str] = "\nDuring handling of the above exception, another exception occurred:\n\n"

SIMPLE_TYPE_MESSAGES: Final[dict[str, str]] = {
    "missing": "is required",
    "string_type": "must be a string",
    "int_type": "must be a valid integer",
    "int_parsing": "must be a valid integer",
    "float_type": "must be a valid number",
    "float_parsing": "must be a valid number",
    "bool_type": "must be a boolean",
    "bool_parsing": "must be a boolean",
    "uuid_type": "must be a valid UUID",
    "uuid_parsing": "must be a valid UUID",
}


CONSTRAINT_RULES: Final[dict[str, ConstraintRule]] = {
    "string_too_short": ConstraintRule(
        ctx_key="min_length", template="must be at least {value} characters", fallback="is too short"
    ),
    "string_too_long": ConstraintRule(
        ctx_key="max_length", template="must be at most {value} characters", fallback="is too long"
    ),
    "too_short": ConstraintRule(
        ctx_key="min_length",
        template="must have at least {value} {unit}",
        fallback="has too few items",
    ),
    "too_long": ConstraintRule(
        ctx_key="max_length",
        template="must have at most {value} {unit}",
        fallback="has too many items",
    ),
    "greater_than": ConstraintRule(
        ctx_key="gt", template="must be greater than {value}", fallback="has an invalid value"
    ),
    "greater_than_equal": ConstraintRule(
        ctx_key="ge", template="must be at least {value}", fallback="has an invalid value"
    ),
    "less_than": ConstraintRule(
        ctx_key="lt", template="must be less than {value}", fallback="has an invalid value"
    ),
    "less_than_equal": ConstraintRule(
        ctx_key="le", template="must be at most {value}", fallback="has an invalid value"
    ),
    "enum": ConstraintRule(
        ctx_key="expected", template="must be one of: {value}", fallback="has an invalid value"
    ),
}


EXCEPTION_RESPONSES: Final[dict[int | str, dict[str, object]]] = {
    "4XX": {"model": ErrorResponseModel},
    "5XX": {"model": ErrorResponseModel},
    HTTPStatus.BAD_REQUEST: {
        "model": ErrorResponseModel[
            Literal[DefaultErrorCode.VALIDATION_ERROR, DefaultErrorCode.INVALID_VALUE]
        ]
    },
    HTTPStatus.INTERNAL_SERVER_ERROR: {"model": ErrorResponseModel[Literal[DefaultErrorCode.INTERNAL_ERROR]]},
}


def error_responses(*codes: ErrorCode | Iterable[ErrorCode]) -> dict[int | str, dict[str, object]]:
    """Document each code under its HTTP status, beside the handlers' own responses.

    Pass an enum to document every member, or single members to document only those.
    """

    codes_by_status: dict[HTTPStatus, dict[str, None]] = {}

    for selection in codes:
        members = (selection,) if isinstance(selection, ErrorCode) else selection

        for member in members:
            codes_by_status.setdefault(member.status_code, {})[member.value] = None

    for member in DefaultErrorCode:
        if member.status_code in codes_by_status:
            codes_by_status[member.status_code][member.value] = None

    envelope = ErrorResponseModel.model_json_schema()

    responses = dict(EXCEPTION_RESPONSES)

    for status, values in codes_by_status.items():
        code_schema = {"anyOf": [{"type": "string", "enum": list(values)}, {"type": "null"}]}
        schema = {**envelope, "properties": {**envelope["properties"], "code": code_schema}}

        responses[status] = {"content": {"application/json": {"schema": schema}}}

    return responses


class ErrorResponse(Exception):
    """Normalized application error."""

    def __init__(
        self,
        error: str,
        status_code: HTTPStatus = HTTPStatus.BAD_REQUEST,
        *,
        code: StrEnum | None = None,
    ) -> None:
        """Application error fields."""

        self.error = error
        self.status_code = status_code
        self.code = code

        super().__init__(error)

    @classmethod
    def from_status_code(cls, status_code: HTTPStatus, *, code: StrEnum | None = None) -> Self:
        """Application error with a standard status phrase."""

        return cls(error=status_code.phrase, status_code=status_code, code=code)


def format_field_location(loc: tuple[int | str, ...]) -> str:
    """Validation field location."""

    field_loc = loc[1:] if loc and loc[0] in ("body", "query", "path", "header", "cookie") else loc
    field_parts = [str(part) for part in field_loc]

    if not field_parts:
        return str(loc[-1]) if loc else "field"

    return ".".join(field_parts)


def format_single_error(error: ErrorDetails) -> str:
    """Validation error message."""

    field = format_field_location(error["loc"])
    error_type = error["type"]
    msg = error["msg"]
    ctx = error.get("ctx", {})

    if error_type in SIMPLE_TYPE_MESSAGES:
        return f"Field '{field}' {SIMPLE_TYPE_MESSAGES[error_type]}"

    rule = CONSTRAINT_RULES.get(error_type)

    if rule is not None:
        return rule.format_error(field, ctx)

    match error_type:
        case "value_error":
            # Pydantic prefixes with "Value error, " -- strip it
            return msg.removeprefix("Value error, ")
        case "json_invalid":
            return "Invalid JSON in request body"
        case _:
            if msg:
                return f"Field '{field}': {msg}"

            return f"Field '{field}' is invalid"


def format_validation_errors(exc: RequestValidationError) -> str:
    """Combined validation errors."""

    errors = exc.errors()

    if not errors:
        return HTTPStatus.BAD_REQUEST.phrase

    return ". ".join(format_single_error(error) for error in errors)


def validation_error_summary(errors: Iterable[ErrorDetails]) -> list[ValidationErrorSummary]:
    """Validation errors without the input each one rejected."""

    return [
        ValidationErrorSummary(loc=error["loc"], type=error["type"], msg=error["msg"]) for error in errors
    ]


def format_endpoint_location(exc: ValidationException) -> str:
    """Endpoint a FastAPI validation error came from, laid out as FastAPI lays it out."""

    if not (exc.endpoint_file and exc.endpoint_line and exc.endpoint_function):
        return f"\n  Endpoint: {exc.endpoint_path}" if exc.endpoint_path else ""

    location = f'\n  File "{exc.endpoint_file}", line {exc.endpoint_line}, in {exc.endpoint_function}'

    return f"{location}\n    {exc.endpoint_path}" if exc.endpoint_path else location


def format_exception_without_input(exc: BaseException) -> str:
    """One exception's traceback without the input a validation error rejected."""

    match exc:
        case ValidationError():
            message = f"{exc.title}: {validation_error_summary(exc.errors())}"
        case ValidationException():
            message = f"{validation_error_summary(exc.errors())}{format_endpoint_location(exc)}"
        case _:
            return "".join(traceback.format_exception(exc, chain=False))

    header = "Traceback (most recent call last):\n" if exc.__traceback__ else ""
    frames = "".join(traceback.format_tb(exc.__traceback__))
    notes = "".join(f"{note}\n" for note in getattr(exc, "__notes__", ()))

    return f"{header}{frames}{type(exc).__qualname__}: {message}\n{notes}"


def format_exception_chain_without_input(exc: BaseException) -> str:
    """Exception chain traceback without the input any validation error in it rejected."""

    sections = [format_exception_without_input(exc)]
    seen = {id(exc)}
    link = exc

    while True:
        if link.__cause__ is not None:
            chained, separator = link.__cause__, CAUSE_SEPARATOR
        elif link.__context__ is not None and not link.__suppress_context__:
            chained, separator = link.__context__, CONTEXT_SEPARATOR
        else:
            break

        if id(chained) in seen:
            break

        seen.add(id(chained))
        sections += [separator, format_exception_without_input(chained)]
        link = chained

    return "".join(reversed(sections)).rstrip()


def error_json_response(
    status_code: int, error: str, code: str | None, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    """Normalized error JSON response."""

    response = ErrorResponseModel(success=False, error=error, code=code)

    content = response.model_dump(mode="json", exclude_none=True)

    return JSONResponse(status_code=status_code, content=content, headers=headers)


async def exception_handler(_: Request, exc: Exception) -> JSONResponse:
    """FastAPI exception callback."""

    status_code: int = HTTPStatus.INTERNAL_SERVER_ERROR
    error = HTTPStatus.INTERNAL_SERVER_ERROR.phrase
    code: str | None = DefaultErrorCode.INTERNAL_ERROR
    headers: Mapping[str, str] | None = None

    match exc:
        case RequestValidationError():
            # Each error's input can hold the whole request body, so it stays out of the log.
            logger.warning("Validation error: %s", validation_error_summary(exc.errors()))

            status_code = HTTPStatus.BAD_REQUEST
            error = format_validation_errors(exc)
            code = DefaultErrorCode.VALIDATION_ERROR
        case ErrorResponse():
            logger.info("ErrorResponse: %s - %s", exc.status_code, exc.error)

            status_code = exc.status_code
            error = exc.error
            code = exc.code
        case HTTPException():
            status_code = exc.status_code
            # Starlette types detail as text, but FastAPI's subclass accepts any JSON-able value.
            detail = jsonable_encoder(exc.detail)
            error = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)

            code = None
            headers = exc.headers
        case ValidationError() | ResponseValidationError():
            # Pydantic's and FastAPI's validation messages repeat each rejected input.
            logger.error("Model validation failed:\n%s", format_exception_chain_without_input(exc))
        case ValueError():
            logger.exception(exc)

            status_code = HTTPStatus.BAD_REQUEST
            error = str(exc)
            code = DefaultErrorCode.INVALID_VALUE
        case _:
            logger.exception(exc)

    return error_json_response(status_code, error, code, headers=headers)


EXCEPTION_HANDLERS: Final[
    dict[int | type[Exception], Callable[[Request, Exception], Coroutine[object, object, Response]]]
] = {
    exception_type: exception_handler
    for exception_type in (
        HTTPException,
        RequestValidationError,
        ResponseValidationError,
        ValidationError,
        ValueError,
        ErrorResponse,
        Exception,
    )
}
