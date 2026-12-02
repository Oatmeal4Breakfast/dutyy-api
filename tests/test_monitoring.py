import sentry_sdk
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.monitoring import record_http_request_metrics


def create_test_app() -> FastAPI:
    app = FastAPI()
    app.middleware("http")(record_http_request_metrics)

    @app.get("/items/{item_id}")
    async def get_item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


async def test_http_request_metric_uses_route_template(monkeypatch):
    recorded_metrics = []
    monkeypatch.setattr(
        sentry_sdk.metrics,
        "distribution",
        lambda *args, **kwargs: recorded_metrics.append((args, kwargs)),
    )

    async with AsyncClient(
        transport=ASGITransport(app=create_test_app()), base_url="http://test"
    ) as client:
        response = await client.get("/items/42")

    assert response.status_code == 200
    assert len(recorded_metrics) == 1
    args, kwargs = recorded_metrics[0]
    assert args[0] == "http.server.request.duration"
    assert args[1] >= 0
    assert kwargs == {
        "unit": "millisecond",
        "attributes": {
            "http.request.method": "GET",
            "http.response.status_code": 200,
            "http.route": "/items/{item_id}",
        },
    }


async def test_health_check_does_not_emit_metric(monkeypatch):
    recorded_metrics = []
    monkeypatch.setattr(
        sentry_sdk.metrics,
        "distribution",
        lambda *args, **kwargs: recorded_metrics.append((args, kwargs)),
    )

    async with AsyncClient(
        transport=ASGITransport(app=create_test_app()), base_url="http://test"
    ) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert recorded_metrics == []
