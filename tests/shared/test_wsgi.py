from __future__ import annotations

import io
import json
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import pytest
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import SpanKind, Tracer

from apitally.shared import metrics, server_errors
from apitally.shared.config import BODY_TOO_LARGE, set_config
from apitally.shared.consumers import set_consumer
from apitally.shared.redaction import REDACTED, Redaction
from apitally.shared.span_processor import ApitallySpanProcessor
from apitally.shared.wsgi import ApitallyWSGIMiddleware
from tests.conftest import WRITE_TOKEN, consumer_update_bodies, create_tracer, duration_data_points, point_attributes


if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


class SpyInput:
    def __init__(self, data: bytes, max_chunk: int | None = None) -> None:
        self.stream = io.BytesIO(data)
        self.read_count = 0
        self.max_chunk = max_chunk

    def read(self, size: int = -1) -> bytes:
        self.read_count += 1
        if self.max_chunk is not None and (size < 0 or size > self.max_chunk):
            size = self.max_chunk
        return self.stream.read(size)


class ClosingIterable:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        return iter(self.chunks)

    def close(self) -> None:
        self.closed = True


@pytest.fixture()
def tracer(span_exporter: InMemorySpanExporter) -> Tracer:
    return create_tracer(span_exporter, scope="test")


def make_environ(
    method: str = "GET",
    path: str = "/items",
    body: bytes = b"",
    content_type: str | None = None,
    content_length: str | None = None,
    **extra: str,
) -> dict[str, Any]:
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "SERVER_PROTOCOL": "HTTP/1.1",
        "wsgi.url_scheme": "http",
        "wsgi.input": SpyInput(body),
    }
    if content_type is not None:
        environ["CONTENT_TYPE"] = content_type
    if content_length is not None:
        environ["CONTENT_LENGTH"] = content_length
    environ.update(extra)
    return environ


def run_request(
    middleware: ApitallyWSGIMiddleware,
    environ: dict[str, Any],
    tracer: Tracer,
    span_exporter: InMemorySpanExporter,
    consume_chunks: int | None = None,
) -> dict[str, Any]:
    """Drive the middleware inside a SERVER span, mirroring the instrumentor-outside ordering."""

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
        pass

    with tracer.start_as_current_span("request", kind=SpanKind.SERVER):
        response: Any = middleware(environ, start_response)
        if consume_chunks is None:
            list(response)
        else:
            iterator = iter(response)
            for _ in range(consume_chunks):
                next(iterator)
        response.close()
    span: ReadableSpan
    (span,) = span_exporter.get_finished_spans()
    return dict(span.attributes or {})


def test_over_cap_body_sentinel_without_reading(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_request_body=True)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    environ = make_environ(method="POST", content_type="application/json", content_length="70000")
    spy = environ["wsgi.input"]
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert attributes["apitally.request.body"] == BODY_TOO_LARGE
    assert attributes["http.request.body.size"] == 70000
    assert spy.read_count == 0
    assert environ["wsgi.input"] is spy


@pytest.mark.parametrize("content_length", [None, "abc"])
def test_absent_or_unparseable_content_length_means_no_capture(
    tracer: Tracer, span_exporter: InMemorySpanExporter, content_length: str | None
):
    set_config(write_token=WRITE_TOKEN, capture_request_body=True)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    environ = make_environ(
        method="POST", body=b'{"a": 1}', content_type="application/json", content_length=content_length
    )
    spy = environ["wsgi.input"]
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert "apitally.request.body" not in attributes
    assert spy.read_count == 0
    assert environ["wsgi.input"] is spy


def test_captured_body_reemitted_and_redacted(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_request_body=True)
    body = b'{"password": "secret123", "item": "x"}'
    received: dict[str, bytes] = {}

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        received["body"] = environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"]))
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    environ = make_environ(method="POST", body=body, content_type="application/json", content_length=str(len(body)))
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert received["body"] == body
    assert json.loads(str(attributes["apitally.request.body"])) == {"password": REDACTED, "item": "x"}


def test_app_receives_full_body_when_input_stream_returns_short_reads(
    tracer: Tracer, span_exporter: InMemorySpanExporter
):
    set_config(write_token=WRITE_TOKEN, capture_request_body=True)
    body = b'{"item": "x", "note": "hello world"}'
    received: dict[str, bytes] = {}

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        received["body"] = environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"]))
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    environ = make_environ(method="POST", body=body, content_type="application/json", content_length=str(len(body)))
    environ["wsgi.input"] = SpyInput(body, max_chunk=5)
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert received["body"] == body
    assert json.loads(str(attributes["apitally.request.body"])) == {"item": "x", "note": "hello world"}


def test_redaction_failure_after_parse_fails_closed(
    tracer: Tracer, span_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
):
    set_config(write_token=WRITE_TOKEN, capture_request_body=True)
    body = b'{"a": 1}'

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    def boom(self: Redaction, data: Any) -> Any:
        raise ValueError("boom")

    monkeypatch.setattr("apitally.shared.redaction.Redaction.redact_body", boom)
    environ = make_environ(method="POST", body=body, content_type="application/json", content_length=str(len(body)))
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert attributes["apitally.request.body"] == REDACTED


def test_request_body_not_read_for_disallowed_content_type(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_request_body=True)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    environ = make_environ(method="POST", body=b"0123456789", content_type="image/png", content_length="10")
    spy = environ["wsgi.input"]
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert "apitally.request.body" not in attributes
    assert spy.read_count == 0
    assert environ["wsgi.input"] is spy


def test_unsupported_content_encoding_skips_body_capture(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_request_body=True, capture_response_body=True)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Encoding", "x-unknown")])
        return [b"response"]

    environ = make_environ(
        method="POST",
        body=b"request",
        content_type="text/plain",
        content_length="7",
        HTTP_CONTENT_ENCODING="x-unknown",
    )
    spy = environ["wsgi.input"]
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert "apitally.request.body" not in attributes
    assert "apitally.response.body" not in attributes
    assert spy.read_count == 0
    assert environ["wsgi.input"] is spy


def test_request_and_response_bodies_captured_together(tracer: Tracer, span_exporter: InMemorySpanExporter):
    # The bodies are stashed in separate calls (response start vs finalize), covering the merge in update_stash
    set_config(write_token=WRITE_TOKEN, capture_request_body=True, capture_response_body=True)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "application/json")])
        return [b'{"token": "abc"}']

    body = b'{"password": "x", "user": "u"}'
    environ = make_environ(method="POST", body=body, content_type="application/json", content_length=str(len(body)))
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert json.loads(str(attributes["apitally.request.body"])) == {"password": REDACTED, "user": "u"}
    assert json.loads(str(attributes["apitally.response.body"])) == {"token": REDACTED}


def test_response_body_captured_from_chunks(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_response_body=True)
    iterable = ClosingIterable([b'{"token": "abc", ', b'"id": 1}'])

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> ClosingIterable:
        start_response("200 OK", [("Content-Type", "application/json")])
        return iterable

    attributes = run_request(ApitallyWSGIMiddleware(app), make_environ(), tracer, span_exporter)

    assert json.loads(str(attributes["apitally.response.body"])) == {"token": REDACTED, "id": 1}
    assert attributes["http.response.body.size"] == sum(len(c) for c in iterable.chunks)
    assert iterable.closed


def test_response_body_over_cap_sentinel(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_response_body=True)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "application/json")])
        return [b"a" * 30_000, b"b" * 30_000]

    attributes = run_request(ApitallyWSGIMiddleware(app), make_environ(), tracer, span_exporter)

    assert attributes["apitally.response.body"] == BODY_TOO_LARGE
    assert attributes["http.response.body.size"] == 60_000


def test_request_headers_redacted(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_request_headers=True)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    environ = make_environ(
        content_type="text/plain",
        content_length="0",
        HTTP_AUTHORIZATION="Bearer secret123",
        HTTP_ACCEPT="application/json",
    )
    attributes = run_request(ApitallyWSGIMiddleware(app), environ, tracer, span_exporter)

    assert attributes["http.request.header.authorization"] == [REDACTED]
    assert attributes["http.request.header.accept"] == ["application/json"]
    # CONTENT_TYPE and CONTENT_LENGTH live outside the HTTP_ environ namespace
    assert attributes["http.request.header.content-type"] == ["text/plain"]
    assert attributes["http.request.header.content-length"] == ["0"]


def test_sampled_out_request_produces_no_span(span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, sample_rate=0.0, capture_request_body=True, capture_response_body=True)
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(ApitallySpanProcessor(SimpleSpanProcessor(span_exporter)))
    tracer = provider.get_tracer("test")
    body = b'{"a": 1}'
    received: dict[str, bytes] = {}

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        received["body"] = environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"]))
        start_response("200 OK", [("Content-Type", "application/json")])
        return [b"ok"]

    environ = make_environ(method="POST", body=body, content_type="application/json", content_length=str(len(body)))

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
        pass

    with tracer.start_as_current_span("request", kind=SpanKind.SERVER):
        response: Any = ApitallyWSGIMiddleware(app)(environ, start_response)
        list(response)
        response.close()

    assert received["body"] == body
    assert span_exporter.get_finished_spans() == ()


def test_span_export_waits_for_streaming_response_to_complete(tracer: Tracer, span_exporter: InMemorySpanExporter):
    # Flask lifecycle: the span ends before the iterable is consumed; the size arrives via deferred export
    set_config(write_token=WRITE_TOKEN)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterator[bytes]:
        start_response("200 OK", [("Content-Type", "application/x-ndjson")])
        return iter([b"one", b"two"])

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
        pass

    environ = make_environ()
    with tracer.start_as_current_span("request", kind=SpanKind.SERVER):
        response: Any = ApitallyWSGIMiddleware(app)(environ, start_response)
    assert span_exporter.get_finished_spans() == ()
    body = b"".join(response)
    response.close()
    (span,) = span_exporter.get_finished_spans()
    assert dict(span.attributes or {})["http.response.body.size"] == len(body) == 6


def test_no_response_size_when_client_stops_reading_mid_stream(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterator[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return iter([b"one", b"two", b"three"])

    attributes = run_request(ApitallyWSGIMiddleware(app), make_environ(), tracer, span_exporter, consume_chunks=1)

    assert "http.response.body.size" not in attributes


def test_exception_after_response_start_recorded_as_server_error(tracer: Tracer, span_exporter: InMemorySpanExporter):
    set_config(write_token=WRITE_TOKEN, capture_request_headers=True)
    metrics.setup(Resource.create({}))

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        raise RuntimeError("failed after response start")

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
        pass

    environ = make_environ(HTTP_ACCEPT="application/json")
    middleware = ApitallyWSGIMiddleware(app, get_route=lambda environ: "/items")
    with tracer.start_as_current_span("request", kind=SpanKind.SERVER):
        with pytest.raises(RuntimeError):
            middleware(environ, start_response)

    (span,) = span_exporter.get_finished_spans()
    assert dict(span.attributes or {})["http.request.header.accept"] == ["application/json"]
    (point,) = duration_data_points()
    assert point.count == 1
    assert point_attributes(point)["http.response.status_code"] == 500
    (error,) = server_errors.drain_server_errors()
    assert error["message"] == "failed after response start"


def test_consumer_update_reported_for_sampled_out_request(
    span_exporter: InMemorySpanExporter, consumer_update_exporter: InMemoryLogRecordExporter
):
    set_config(write_token=WRITE_TOKEN, sample_rate=0.0)
    tracer = create_tracer(span_exporter, scope="test")

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        set_consumer("tenant-1", name="Tenant")
        start_response("200 OK", [])
        return [b"ok"]

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
        pass

    with tracer.start_as_current_span("request", kind=SpanKind.SERVER):
        response: Any = ApitallyWSGIMiddleware(app)(make_environ(), start_response)
        list(response)
        response.close()

    assert span_exporter.get_finished_spans() == ()
    assert consumer_update_bodies(consumer_update_exporter) == [{"identifier": "tenant-1", "name": "Tenant"}]
