from time import perf_counter

import sentry_sdk
from fastapi import Request, Response
from starlette.middleware.base import RequestResponseEndpoint

from src.config import get_sentry_config


async def record_http_request_metrics(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    started_at = perf_counter()
    status_code = 500

    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        route_path = getattr(route, "path", None)

        if route_path != "/health":
            attributes = {
                "http.request.method": request.method,
                "http.response.status_code": status_code,
            }
            if route_path is not None:
                attributes["http.route"] = route_path

            sentry_sdk.metrics.distribution(
                "http.server.request.duration",
                (perf_counter() - started_at) * 1000,
                unit="millisecond",
                attributes=attributes,
            )


def configure_sentry() -> None:
    config = get_sentry_config()

    sentry_sdk.init(
        dsn=config.sentry_dsn,
        enable_logs=True,
        enable_metrics=True,
        environment=config.env.value,
        release=config.sentry_release,
        traces_sample_rate=config.traces_sample_rate,
    )
