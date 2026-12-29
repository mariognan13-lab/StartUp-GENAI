import logging
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.routes.admin import router as admin_router
from app.api.routes.analysis import router as analysis_router
from app.api.routes.auth import router as auth_router
from app.api.routes.business_plan import router as business_plan_router
from app.api.routes.canvas import router as canvas_router
from app.api.routes.comparison import router as comparison_router
from app.api.routes.dashboard import router as dashboard_router
from app.api.routes.exports import router as exports_router
from app.api.routes.finance import router as finance_router
from app.api.routes.mentor import router as mentor_router
from app.api.routes.milestones import router as milestones_router
from app.api.routes.pitch_deck import router as pitch_deck_router
from app.api.routes.projects import router as projects_router
from app.api.routes.reports import router as reports_router
from app.core.config import get_settings
from app.core.metrics import (
    dec_http_in_flight,
    inc_http_in_flight,
    record_http_exception,
    record_http_request,
    refresh_user_metrics,
    render_prometheus_metrics,
    set_mongodb_connected,
    start_otlp_exporter,
    stop_otlp_exporter,
)
from app.database.mongodb import mongodb

logger = logging.getLogger("startupgen.app")


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    environment: str
    api_prefix: str


class ReadinessResponse(BaseModel):
    status: str
    database: str


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Manage application startup and shutdown lifecycle."""
    settings = get_settings()
    connected = mongodb.connect(
        uri=settings.mongodb_uri,
        database_name=settings.mongodb_database,
        server_selection_timeout_ms=settings.mongodb_server_selection_timeout_ms,
        connect_timeout_ms=settings.mongodb_connect_timeout_ms,
        socket_timeout_ms=settings.mongodb_socket_timeout_ms,
    )
    set_mongodb_connected(connected)
    if connected:
        refresh_user_metrics(force=True)
        logger.info("Application started with MongoDB connected.")
    else:
        logger.warning(
            "Application started in degraded mode (MongoDB unavailable)."
        )

    if (
        settings.environment == "production"
        and settings.metrics_enabled
        and not settings.metrics_auth_token.strip()
    ):
        logger.warning(
            "METRICS_AUTH_TOKEN is not set in production; /metrics will fail closed (401)."
        )

    if settings.metrics_enabled and settings.otlp_metrics_enabled:
        start_otlp_exporter(
            enabled=settings.otlp_metrics_enabled,
            endpoint=settings.otlp_metrics_endpoint,
            auth_header_value=settings.grafana_cloud_otlp_auth,
            export_interval_seconds=settings.otlp_export_interval_seconds,
            service_name="startupgen-ai-backend",
            service_version=settings.app_version,
            environment=settings.environment,
        )

    try:
        yield
    finally:
        stop_otlp_exporter()
        mongodb.close()
        logger.info("Application shutdown complete.")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()

    log_level = logging.DEBUG if settings.debug else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=settings.app_description,
        debug=settings.debug,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def prometheus_http_middleware(request: Request, call_next):
        current_settings = get_settings()
        if not current_settings.metrics_enabled or request.url.path == "/metrics":
            return await call_next(request)

        method = request.method
        start = time.perf_counter()
        inc_http_in_flight(method)
        status_code = 500
        failure = None
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        except Exception as exc:
            failure = exc
            raise
        finally:
            route_obj = request.scope.get("route")
            route_path = getattr(route_obj, "path", None)
            tags = getattr(route_obj, "tags", None)
            component = tags[0] if tags else "Other"
            if method == "OPTIONS" and "access-control-request-method" in request.headers:
                component = "Preflight"
            if failure is not None:
                record_http_exception(
                    method=method,
                    route=route_path or "unmatched",
                    component=component,
                    exc=failure,
                )
            record_http_request(
                method=method,
                route=route_path or "unmatched",
                component=component,
                page=request.headers.get("x-startupgen-page"),
                status_code=status_code,
                duration_seconds=time.perf_counter() - start,
            )
            dec_http_in_flight(method)

    @application.get("/metrics", include_in_schema=False)
    def prometheus_metrics(request: Request) -> Response:
        current_settings = get_settings()
        if not current_settings.metrics_enabled:
            return Response(status_code=status.HTTP_404_NOT_FOUND)

        configured_token = current_settings.metrics_auth_token.strip()
        if current_settings.environment == "production" and not configured_token:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Metrics authentication is required."},
                headers={"WWW-Authenticate": "Bearer"},
            )

        if configured_token:
            auth_header = request.headers.get("authorization", "")
            scheme, _, provided_token = auth_header.partition(" ")
            if scheme.lower() != "bearer" or not provided_token:
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Unauthorized."},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if not secrets.compare_digest(provided_token.strip(), configured_token):
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Unauthorized."},
                    headers={"WWW-Authenticate": "Bearer"},
                )

        refresh_user_metrics()
        payload, content_type = render_prometheus_metrics()
        return Response(content=payload, media_type=content_type)

    @application.get(
        "/health",
        response_model=HealthResponse,
        tags=["Health"],
        summary="Service liveness check",
    )
    def health_check() -> HealthResponse:
        return HealthResponse(
            status="ok",
            service=settings.app_name,
            version=settings.app_version,
            environment=settings.environment,
            api_prefix=settings.api_v1_prefix,
        )

    @application.get(
        "/ready",
        response_model=ReadinessResponse,
        responses={
            status.HTTP_503_SERVICE_UNAVAILABLE: {
                "model": ReadinessResponse,
                "description": "MongoDB is not configured or unavailable",
            }
        },
        tags=["Health"],
        summary="Service readiness check",
    )
    def readiness_check() -> ReadinessResponse | JSONResponse:
        if mongodb.ping():
            return ReadinessResponse(status="ready", database="connected")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=ReadinessResponse(
                status="not_ready",
                database="unavailable",
            ).model_dump(),
        )

    application.include_router(auth_router, prefix=settings.api_v1_prefix)
    application.include_router(dashboard_router, prefix=settings.api_v1_prefix)
    application.include_router(admin_router, prefix=settings.api_v1_prefix)
    application.include_router(projects_router, prefix=settings.api_v1_prefix)
    application.include_router(analysis_router, prefix=settings.api_v1_prefix)
    application.include_router(business_plan_router, prefix=settings.api_v1_prefix)
    application.include_router(canvas_router, prefix=settings.api_v1_prefix)
    application.include_router(finance_router, prefix=settings.api_v1_prefix)
    application.include_router(mentor_router, prefix=settings.api_v1_prefix)
    application.include_router(pitch_deck_router, prefix=settings.api_v1_prefix)
    application.include_router(reports_router, prefix=settings.api_v1_prefix)
    application.include_router(milestones_router, prefix=settings.api_v1_prefix)
    application.include_router(comparison_router, prefix=settings.api_v1_prefix)
    application.include_router(exports_router, prefix=settings.api_v1_prefix)

    return application


app = create_app()
