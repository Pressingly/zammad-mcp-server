from __future__ import annotations

import logging
import time

import pytest
from fastmcp.exceptions import ValidationError
from fastmcp.server.middleware.middleware import MiddlewareContext

from zammad_mcp.platform.log_redaction import (
    INVALID_ARGUMENTS_LOGGER,
    INVALID_ARGUMENTS_MESSAGE,
    WITHHELD,
    ErrorTypeLoggingMiddleware,
    ToolArgumentFilter,
    describe_validation_errors,
)

SECRET = "note-body-that-must-not-be-logged"


def record(name: str, msg: str, args: tuple) -> logging.LogRecord:
    return logging.LogRecord(name, logging.WARNING, __file__, 1, msg, args, None)


@pytest.mark.parametrize(
    ("detail", "described"),
    [
        (
            [
                {"type": "missing_argument", "loc": ("ticket_id",), "input": {"body": SECRET}},
                {"type": "string_type", "loc": ("article", 0, "body"), "input": 7},
            ],
            "missing_argument at ticket_id; string_type at article.0.body",
        ),
        ([{"type": "missing", "loc": (), "input": SECRET}], "missing at <arguments>"),
        ([{"input": SECRET}], "error at <arguments>"),
        (f"1 validation error input_value={SECRET}", WITHHELD),
        ([], WITHHELD),
        (["not a mapping"], WITHHELD),
        (None, WITHHELD),
    ],
)
def test_validation_errors_are_described_without_their_input(detail, described):
    assert describe_validation_errors(detail) == described


def test_the_invalid_arguments_warning_keeps_the_tool_and_drops_the_arguments():
    original = record(
        INVALID_ARGUMENTS_LOGGER,
        INVALID_ARGUMENTS_MESSAGE,
        ("add_ticket_note", [{"type": "missing_argument", "loc": ("ticket_id",), "input": {"body": SECRET}}]),
    )

    redacted = ToolArgumentFilter().filter(original)

    assert redacted.getMessage() == "Invalid arguments for tool 'add_ticket_note': missing_argument at ticket_id"
    assert SECRET in original.getMessage()


@pytest.mark.parametrize(
    "unrelated",
    [
        record("fastmcp.server.server", "Error calling tool %r", ("add_ticket_note",)),
        record("fastmcp.other", INVALID_ARGUMENTS_MESSAGE, ("add_ticket_note", SECRET)),
        record(INVALID_ARGUMENTS_LOGGER, INVALID_ARGUMENTS_MESSAGE, ("add_ticket_note",)),
    ],
)
def test_other_records_pass_through_untouched(unrelated):
    assert ToolArgumentFilter().filter(unrelated) is unrelated


def test_a_failed_request_logs_its_error_type_not_its_text():
    middleware = ErrorTypeLoggingMiddleware()
    context = MiddlewareContext(message={}, method="tools/call", source="client", type="request")

    message = middleware._create_error_message(context, time.perf_counter(), ValidationError(f"input_value={SECRET}"))

    assert message["error"] == "ValidationError"
    assert message["method"] == "tools/call"
    assert middleware.include_payloads is False
