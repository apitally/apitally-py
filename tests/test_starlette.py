import gzip
import json
import logging
import zlib
from typing import Any, Iterator

import httpx
import pytest
from opentelemetry import context as otel_context
from opentelemetry.instrumentation.starlette import StarletteInstrumentor
from opentelemetry.trace import SpanKind, StatusCode
from starlette.applications import Starlette
from starlette.endpoints import HTTPEndpoint
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Mount, Route, request_response
from starlette.testclient import TestClient

import apitally
from apitally.shared import activation
from apitally.shared.asgi import ApitallyASGIMiddleware
from apitally.shared.redaction import REDACTED
from tests.conftest import (
    WRITE_TOKEN,
    InMemoryExporters,
    TrustedProxyASGIMiddleware,
    attach_stale_server_span,
    duration_data_points,
    exported_error_records,
    exported_log_records,
    exported_spans,
    point_attributes,
    startup_payload,
    unwrap,
)


def create_app() -> Starlette:
    async def get_item(request: Request) -> JSONResponse:
        logging.getLogger("myapp").warning("handling item")
        return JSONResponse({"item_id": request.path_params["item_id"]})

    async def list_users(request: Request) -> JSONResponse:
        return JSONResponse([])

    async def create_item(request: Request) -> JSONResponse:
        return JSONResponse(await request.json())

    async def error(request: Request) -> JSONResponse:
        raise ValueError("boom")

    async def get_file(request: Request) -> JSONResponse:
        return JSONResponse({"name": request.path_params["name"]})

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    class User(HTTPEndpoint):
        async def get(self, request: Request) -> JSONResponse:
            return JSONResponse({})

        async def delete(self, request: Request) -> JSONResponse:
            return JSONResponse({})

    return Starlette(
        routes=[
            Route("/items/{item_id}", get_item),
            Route("/items", create_item, methods=["POST"]),
            Route("/error", error),
            Route("/healthz", healthz, include_in_schema=False),
            Route("/users/{user_id}", User),
            Route("/rpc", CORSMiddleware(request_response(create_item)), methods=["POST", "OPTIONS"]),
            # A parameterised route in an earlier sibling mount must not capture /admin/users
            Mount("/files", routes=[Route("/{name}", get_file)]),
            Mount("/admin", routes=[Route("/users", list_users)]),
        ]
    )


@pytest.fixture()
def app() -> Iterator[Starlette]:
    app = create_app()
    yield app
    StarletteInstrumentor.uninstrument_app(app)


def init(app: Starlette, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    apitally.init(app, write_token=WRITE_TOKEN, **kwargs)


def test_request_exports_span_with_route_and_records_metrics(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    init(app, monkeypatch)
    assert not activation.is_activated()
    with TestClient(app) as client:
        assert activation.is_activated()
        client.get("/items/42")
        (point,) = duration_data_points()

    (span,) = exported_spans(exporters)
    assert span.kind == SpanKind.SERVER
    assert unwrap(span.attributes)["http.request.method"] == "GET"
    assert unwrap(span.attributes)["http.route"] == "/items/{item_id}"
    assert unwrap(span.attributes)["http.response.status_code"] == 200

    assert point_attributes(point)["http.route"] == "/items/{item_id}"
    assert point_attributes(point)["http.request.method"] == "GET"

    (record,) = [r for r in exported_log_records(exporters) if r.body == "handling item"]
    assert unwrap(record.attributes)["apitally.request.server_span_id"] == format(span.context.span_id, "016x")


def test_mounted_route_includes_mount_prefix(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    init(app, monkeypatch)
    with TestClient(app) as client:
        client.get("/admin/users")
        (point,) = duration_data_points()

    (span,) = exported_spans(exporters)
    assert span.name == "GET /admin/users"
    assert unwrap(span.attributes)["http.route"] == "/admin/users"
    assert point_attributes(point)["http.route"] == "/admin/users"


def test_startup_event_paths_match_routes(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    init(app, monkeypatch, app_version="1.2.3")
    with TestClient(app):
        pass

    payload = startup_payload(exporters)
    assert payload["framework"] == "starlette"
    assert "starlette" in payload["versions"]
    assert payload["versions"]["app"] == "1.2.3"
    # Exact list: pins the exclusion of HEAD/OPTIONS methods and of routes hidden from the schema
    assert sorted(payload["paths"], key=lambda p: (p["path"], p["method"])) == [
        {"method": "GET", "path": "/admin/users"},
        {"method": "GET", "path": "/error"},
        {"method": "GET", "path": "/files/{name}"},
        {"method": "POST", "path": "/items"},
        {"method": "GET", "path": "/items/{item_id}"},
        {"method": "POST", "path": "/rpc"},
        {"method": "DELETE", "path": "/users/{user_id}"},
        {"method": "GET", "path": "/users/{user_id}"},
    ]


def test_request_body_captured_and_redacted(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    init(app, monkeypatch, capture_request_body=True)
    with TestClient(app) as client:
        client.post("/items", json={"name": "widget", "password": "hunter2"})
    (span,) = exported_spans(exporters)
    body = unwrap(span.attributes)["apitally.request.body"]
    assert isinstance(body, str)
    assert json.loads(body) == {"name": "widget", "password": REDACTED}
    body_size = unwrap(span.attributes)["http.request.body.size"]
    assert isinstance(body_size, int) and body_size > 0


def test_compressed_bodies_are_redacted_when_header_capture_is_disabled(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    body = b'{"name": "widget", "password": "secret"}'
    request_body = gzip.compress(body)
    response_body = zlib.compress(body)

    async def compressed(request: Request) -> StreamingResponse:
        assert await request.body() == request_body
        return StreamingResponse(
            iter([response_body[:10], response_body[10:]]),
            media_type="application/json",
            headers={"Content-Encoding": "deflate"},
        )

    app.router.routes.append(Route("/compressed", compressed, methods=["POST"]))
    init(
        app,
        monkeypatch,
        capture_request_body=True,
        capture_response_body=True,
        capture_request_headers=False,
        capture_response_headers=False,
    )
    with TestClient(app) as client:
        response = client.post(
            "/compressed",
            content=request_body,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
    assert response.status_code == 200
    assert response.content == body

    (span,) = exported_spans(exporters)
    attributes = unwrap(span.attributes)
    masked = {"name": "widget", "password": REDACTED}
    assert json.loads(str(attributes["apitally.request.body"])) == masked
    assert json.loads(str(attributes["apitally.response.body"])) == masked
    assert attributes["http.request.body.size"] == len(request_body)
    assert attributes["http.response.body.size"] == len(response_body)
    assert not any(key.startswith(("http.request.header.", "http.response.header.")) for key in attributes)


def test_client_address_uses_framework_resolved_client_ip(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    app.add_middleware(TrustedProxyASGIMiddleware, trusted_peer="testclient")
    init(app, monkeypatch)
    with TestClient(app) as client:
        response = client.get("/items/42", headers={"X-Forwarded-For": "203.0.113.10"})
    assert response.status_code == 200

    (span,) = exported_spans(exporters, kind=SpanKind.SERVER)
    assert unwrap(span.attributes)["client.address"] == "203.0.113.10"


def test_init_twice_does_not_stack_middleware(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    init(app, monkeypatch)
    init(app, monkeypatch)
    layer = app.build_middleware_stack()
    count = 0
    while layer is not None:
        count += isinstance(layer, ApitallyASGIMiddleware)
        layer = getattr(layer, "app", None)
    assert count == 1

    with TestClient(app) as client:
        assert client.get("/items/42").status_code == 200
    (span,) = exported_spans(exporters)
    assert span.kind == SpanKind.SERVER


def test_unhandled_exception_recorded_on_server_span(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    init(app, monkeypatch)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/error")
        (point,) = duration_data_points()
    assert response.status_code == 500

    (span,) = exported_spans(exporters)
    assert span.name == "GET /error"
    assert unwrap(span.attributes)["http.response.status_code"] == 500
    assert span.status.status_code == StatusCode.ERROR
    (event,) = [e for e in span.events if e.name == "exception"]
    assert unwrap(event.attributes)["exception.type"] == "ValueError"
    assert unwrap(event.attributes)["exception.message"] == "boom"
    assert point_attributes(point)["http.response.status_code"] == 500
    (record,) = exported_error_records(exporters)
    assert record.event_name == "apitally.request.server_error"


def test_unhandled_exception_with_http_middleware_recorded_unwrapped(
    exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    # On old Starlette versions, exceptions raised behind BaseHTTPMiddleware propagate
    # wrapped in a single-leaf ExceptionGroup
    async def passthrough(request: Request, call_next: Any) -> Any:
        return await call_next(request)

    async def error(request: Request) -> JSONResponse:
        raise ValueError("boom")

    app = Starlette(
        routes=[Route("/error", error)],
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=passthrough)],
    )
    try:
        init(app, monkeypatch)
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/error")
        assert response.status_code == 500
        (span,) = exported_spans(exporters)
        assert span.status.status_code == StatusCode.ERROR
        (event,) = [e for e in span.events if e.name == "exception"]
        assert unwrap(event.attributes)["exception.type"] == "ValueError"
        assert unwrap(event.attributes)["exception.message"] == "boom"
        (record,) = exported_error_records(exporters)
        assert record.event_name == "apitally.request.server_error"
    finally:
        StarletteInstrumentor.uninstrument_app(app)


def test_unhandled_exception_response_captured(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    init(app, monkeypatch, capture_response_headers=True, capture_response_body=True)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/error")
    assert response.status_code == 500
    (span,) = exported_spans(exporters)
    attributes = unwrap(span.attributes)
    assert attributes["http.response.header.content-type"] == ["text/plain; charset=utf-8"]
    assert attributes["apitally.response.body"] == "Internal Server Error"
    assert attributes["http.response.body.size"] == len("Internal Server Error")


def test_pre_instrumented_started_app_rebuilds_middleware_stack(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    StarletteInstrumentor.instrument_app(app)
    with TestClient(app):
        pass  # first startup builds the middleware stack
    init(app, monkeypatch)

    with TestClient(app) as client:
        client.get("/items/42")
    (span,) = exported_spans(exporters)
    assert span.kind == SpanKind.SERVER
    response_body_size = unwrap(span.attributes)["http.response.body.size"]
    assert isinstance(response_body_size, int) and response_body_size > 0


def test_pre_instrumented_app_adapts_without_duplicate_spans(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    StarletteInstrumentor.instrument_app(app)
    init(app, monkeypatch)

    with TestClient(app) as client:
        client.get("/items/42")
        (point,) = duration_data_points()
    (span,) = exported_spans(exporters)
    assert span.kind == SpanKind.SERVER
    response_body_size = unwrap(span.attributes)["http.response.body.size"]
    assert isinstance(response_body_size, int) and response_body_size > 0
    assert point_attributes(point)["http.route"] == "/items/{item_id}"


def test_pre_instrumented_app_reports_escaping_exception(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch
):
    StarletteInstrumentor.instrument_app(app)
    init(app, monkeypatch)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/error")
    assert response.status_code == 500
    (record,) = exported_error_records(exporters)
    assert record.event_name == "apitally.request.server_error"


@pytest.mark.parametrize("pre_instrumented", [False, True])
async def test_request_with_leaked_context_still_exports_server_span(
    app: Starlette, exporters: InMemoryExporters, monkeypatch: pytest.MonkeyPatch, pre_instrumented: bool
):
    if pre_instrumented:
        StarletteInstrumentor.instrument_app(app)
    init(app, monkeypatch)
    _, token = attach_stale_server_span()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            assert (await client.get("/items/42")).status_code == 200
    finally:
        otel_context.detach(token)

    (span,) = exported_spans(exporters)
    assert span.kind == SpanKind.SERVER
    assert span.parent is None
