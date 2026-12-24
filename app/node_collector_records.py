"""What each log line and each span looks like when it goes to the shard's node collector (plan step
1534): the name of its request on it (:mod:`app.request_operation`), and no more text than one call
can carry. :mod:`app.node_collector` sends them.

The collector takes at most 4 MB in one call and refuses a larger one whole, with everything in it
(measured on 25 Dec 2026). So a call carries at most 50 records, and each long value is cut. One
rare call can still pass 4 MB: 50 lines that each hold a full text, a full stack and five more
values at their limit. That is accepted (decided 25 Dec 2026).

Only the copy that goes to the collector is changed. What Application Insights, the console and the
log files get stays as it was.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from opentelemetry.sdk._logs import LogRecordProcessor, ReadWriteLogRecord
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.semconv.attributes.exception_attributes import EXCEPTION_STACKTRACE
from opentelemetry.trace import Link, SpanKind
from opentelemetry.trace.status import Status

from app.request_operation import REQUEST_OPERATION_ATTRIBUTE, get_request_operation

MAX_RECORDS_IN_ONE_CALL = 50

# The most bytes one value takes as sent (UTF-8), its mark included: a line's text and an
# exception's stack, then any other value.
MAX_TEXT_BYTES = 32_768
MAX_VALUE_BYTES = 4_096

# What a cut value ends in.
CUT_MARK = "[cut]"

# The part of the code a line comes from, under the name Application Insights shows it by: the
# Azure Monitor library writes it there from the logger's name.
LOGGER_NAME_ATTRIBUTE = "logger_name"


def cut_text(text: str, max_bytes: int) -> str:
    """The text as it is when it takes at most max_bytes, or else its beginning and the mark,
    never cut inside a character.

    Half of a character pair, which UTF-8 cannot carry, becomes the replacement character U+FFFD,
    so the record, and every other in the same call, can be sent.
    """
    try:
        sent = text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        sent = text.encode("utf-8")
    if len(sent) <= max_bytes:
        return text
    return sent[: max_bytes - len(CUT_MARK)].decode("utf-8", "ignore") + CUT_MARK


def cut_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    """The attributes of a record, each value within its limit."""
    return {
        name: _cut_value(value, MAX_TEXT_BYTES if name == EXCEPTION_STACKTRACE else MAX_VALUE_BYTES)
        for name, value in (attributes or {}).items()
    }


def _cut_value(value: Any, max_bytes: int) -> Any:
    """A number, a yes or no, and nothing at all go as they are. Anything else goes as text, the
    text Application Insights shows for it: a list or a dictionary has no length of its own to
    cut, and a whole number of more than 64 bits cannot be sent as a number."""
    if value is None or isinstance(value, (bool, float)):
        return value
    if isinstance(value, int) and value.bit_length() < 64:
        return value
    return cut_text(str(value), max_bytes)


class NodeCollectorLineProcessor(LogRecordProcessor):
    """Gives each log line its request's name and the name of its logger, and cuts its long values.
    It runs as the line is written, before the line waits to be sent, so the name is the one of the
    request being served and a waiting line holds no more than is sent."""

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        line = log_record.log_record
        attributes = {
            LOGGER_NAME_ATTRIBUTE: log_record.instrumentation_scope.name,
            **line.attributes,
        }
        if operation := get_request_operation():
            attributes[REQUEST_OPERATION_ATTRIBUTE] = operation
        line.body = cut_text(line.body, MAX_TEXT_BYTES)
        line.attributes = cut_attributes(attributes)

    def shutdown(self) -> None:
        """Holds nothing to send."""

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Holds nothing to send."""
        return True


class NodeCollectorSpanProcessor(BatchSpanProcessor):
    """Sends each ended span in batches, as the library's own processor does, but as a copy with
    its request's name on it and its long values cut. Beside Application Insights, both get the
    spans of one tracer, so the span itself is left as it is."""

    def on_end(self, span: ReadableSpan) -> None:
        super().on_end(_build_span_to_send(span))


def _build_span_to_send(span: ReadableSpan) -> ReadableSpan:
    """The request's own span and each outgoing call's carry the name of the request being served.
    A span ends while its request is still being served, so the name is its request's."""
    attributes = dict(span.attributes)
    operation = get_request_operation()
    if operation and span.kind in (SpanKind.SERVER, SpanKind.CLIENT):
        attributes[REQUEST_OPERATION_ATTRIBUTE] = operation
    description = span.status.description
    return ReadableSpan(
        name=cut_text(span.name, MAX_VALUE_BYTES),
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=cut_attributes(attributes),
        events=[
            Event(
                cut_text(event.name, MAX_VALUE_BYTES),
                cut_attributes(event.attributes),
                event.timestamp,
            )
            for event in span.events
        ],
        links=[Link(link.context, cut_attributes(link.attributes)) for link in span.links],
        kind=span.kind,
        status=Status(
            span.status.status_code,
            None if description is None else cut_text(description, MAX_VALUE_BYTES),
        ),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )
