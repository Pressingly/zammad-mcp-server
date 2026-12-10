"""Keep tool arguments out of FastMCP's own log lines (FOSS-560).

Tool arguments carry ticket notes, customer email addresses and other text
written by Zammad users, which must never reach the logs. Besides its DEBUG
per-call line (pinned in ``configure_logging``), FastMCP prints arguments at
any level when a call fails validation: ``fastmcp.server.server`` warns with
pydantic's error list, whose ``input`` is the argument dict, and the structured
logging middleware logs ``str(error)``, which repeats it as ``input_value``.
The mcp library also warns on the root logger with the pydantic text of a
request that is not valid JSON-RPC, such as arguments sent as a string.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from fastmcp.server.middleware.logging import StructuredLoggingMiddleware
from fastmcp.server.middleware.middleware import MiddlewareContext

INVALID_ARGUMENTS_LOGGER = "fastmcp.server.server"
INVALID_ARGUMENTS_MESSAGE = "Invalid arguments for tool %r: %s"
INVALID_REQUEST_PREFIX = "Failed to validate request:"
WITHHELD = "details withheld"
UNEXPECTED_ARGUMENT = "<unexpected argument>"
CLIENT_NAMED_ERRORS = frozenset({"unexpected_keyword_argument", "extra_forbidden"})


def describe_validation_errors(detail: object) -> str:
    """Each error's type and location, never its ``input``."""
    if not isinstance(detail, Sequence) or isinstance(detail, str):
        return WITHHELD
    described = [_describe(error) for error in detail if isinstance(error, Mapping)]
    return "; ".join(described) or WITHHELD


def _describe(error: Mapping[str, Any]) -> str:
    """Only the top-level parameter: deeper keys, and unexpected argument names, are chosen by the client."""
    kind = error.get("type", "error")
    if kind in CLIENT_NAMED_ERRORS:
        return f"{kind} at {UNEXPECTED_ARGUMENT}"
    location = error.get("loc") or ("<arguments>",)
    return f"{kind} at {location[0]}"


def _is_invalid_arguments(record: logging.LogRecord) -> bool:
    return (
        record.name == INVALID_ARGUMENTS_LOGGER
        and record.msg == INVALID_ARGUMENTS_MESSAGE
        and isinstance(record.args, tuple)
        and len(record.args) == 2
    )


def _is_invalid_request(record: logging.LogRecord) -> bool:
    return isinstance(record.msg, str) and record.msg.startswith(INVALID_REQUEST_PREFIX)


def _replaced(record: logging.LogRecord, **changes: Any) -> logging.LogRecord:
    return logging.makeLogRecord({**record.__dict__, **changes})


class ToolArgumentFilter(logging.Filter):
    """Cuts tool arguments out of the validation-failure lines of FastMCP and the mcp library."""

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        if _is_invalid_arguments(record):
            tool, detail = record.args
            return _replaced(record, args=(tool, describe_validation_errors(detail)))
        if _is_invalid_request(record):
            return _replaced(record, msg=record.getMessage().splitlines()[0], args=None)
        return record


class ErrorTypeLoggingMiddleware(StructuredLoggingMiddleware):
    """Structured operation logging that names a failed request's error type instead of printing its text."""

    def __init__(self) -> None:
        super().__init__(include_payloads=False)

    def _create_error_message(
        self, context: MiddlewareContext[Any], start_time: float, error: Exception
    ) -> dict[str, str | int | float]:
        return {**super()._create_error_message(context, start_time, error), "error": type(error).__name__}
