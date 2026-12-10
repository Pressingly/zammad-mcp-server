"""Keep tool arguments out of FastMCP's own log lines (FOSS-560).

Tool arguments carry ticket notes, customer email addresses and other text
written by Zammad users, which must never reach the logs. Besides its DEBUG
per-call line (pinned in ``configure_logging``), FastMCP prints arguments at
any level when a call fails validation: ``fastmcp.server.server`` warns with
pydantic's error list, whose ``input`` is the argument dict, and the structured
logging middleware logs ``str(error)``, which repeats it as ``input_value``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from fastmcp.server.middleware.logging import StructuredLoggingMiddleware
from fastmcp.server.middleware.middleware import MiddlewareContext

INVALID_ARGUMENTS_LOGGER = "fastmcp.server.server"
INVALID_ARGUMENTS_MESSAGE = "Invalid arguments for tool %r: %s"
WITHHELD = "details withheld"


def describe_validation_errors(detail: object) -> str:
    """Each error's type and location, never its ``input``."""
    if not isinstance(detail, Sequence) or isinstance(detail, str):
        return WITHHELD
    described = [_describe(error) for error in detail if isinstance(error, Mapping)]
    return "; ".join(described) or WITHHELD


def _describe(error: Mapping[str, Any]) -> str:
    location = ".".join(str(part) for part in error.get("loc", ()))
    return f"{error.get('type', 'error')} at {location or '<arguments>'}"


def _is_invalid_arguments(record: logging.LogRecord) -> bool:
    return (
        record.name == INVALID_ARGUMENTS_LOGGER
        and record.msg == INVALID_ARGUMENTS_MESSAGE
        and isinstance(record.args, tuple)
        and len(record.args) == 2
    )


class ToolArgumentFilter(logging.Filter):
    """Replaces the argument dump in FastMCP's invalid-arguments warning with error types and locations."""

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        if not _is_invalid_arguments(record):
            return record
        tool, detail = record.args
        return logging.makeLogRecord({**record.__dict__, "args": (tool, describe_validation_errors(detail))})


class ErrorTypeLoggingMiddleware(StructuredLoggingMiddleware):
    """Structured operation logging that names a failed request's error type instead of printing its text."""

    def __init__(self) -> None:
        super().__init__(include_payloads=False)

    def _create_error_message(
        self, context: MiddlewareContext[Any], start_time: float, error: Exception
    ) -> dict[str, str | int | float]:
        return {**super()._create_error_message(context, start_time, error), "error": type(error).__name__}
