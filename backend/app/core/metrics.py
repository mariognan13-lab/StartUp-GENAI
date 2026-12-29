"""Centralized Prometheus metrics and optional Grafana Cloud OTLP exporter.

Security & cardinality invariants:
- Never use user IDs, emails, project IDs, IP addresses, JWTs, prompts,
  request bodies, raw URLs, or raw exception messages as metric labels.
- Route labels use matched FastAPI route templates only; unmatched paths map
  to ``"unmatched"``.
- MongoDB collection names are allowlisted; anything else maps to ``"other"``.
- OTLP export runs in a background daemon thread and fails open so exporter
  outages never disrupt application requests, DB writes, or AI calls.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    GCCollector,
    Gauge,
    Histogram,
    PlatformCollector,
    ProcessCollector,
    generate_latest,
)
from pymongo import monitoring

logger = logging.getLogger("startupgen.metrics")

# ---------------------------------------------------------------------------
# Controlled label allowlists (strictly low-cardinality)
# ---------------------------------------------------------------------------

ALLOWED_HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)

ALLOWED_PAGES = frozenset({
    "landing", "login", "register", "dashboard", "projects", "mentor", "comparisons",
    "admin", "overview", "idea-analysis", "idea-validation", "market-research",
    "competitor-analysis", "swot-analysis", "canvas", "financial-planning",
    "business-plan", "pitch-deck", "milestones", "reports", "other",
})

ALLOWED_EXCEPTION_TYPES: frozenset[str] = frozenset(
    {
        "HTTPException",
        "RequestValidationError",
        "DatabaseUnavailableError",
        "PyMongoError",
        "AIServiceError",
        "ValueError",
        "RuntimeError",
        "TimeoutError",
        "Other",
    }
)

ALLOWED_MONGODB_COMMANDS: frozenset[str] = frozenset(
    {
        "find",
        "insert",
        "update",
        "delete",
        "aggregate",
        "count",
        "distinct",
        "findandmodify",
        "createindexes",
        "listindexes",
        "ping",
        "hello",
        "ismaster",
        "getmore",
        "killcursors",
        "other",
    }
)

ALLOWED_MONGODB_COLLECTIONS: frozenset[str] = frozenset(
    {
        "users",
        "projects",
        "reports",
        "conversations",
        "milestones",
        "rate_limits",
    }
)

ALLOWED_AI_PROVIDERS: frozenset[str] = frozenset(
    {"groq", "ollama", "huggingface", "unknown"}
)

ALLOWED_AI_OPERATIONS: frozenset[str] = frozenset(
    {
        "idea_analysis",
        "idea_validation",
        "swot_analysis",
        "market_research",
        "competitor_analysis",
        "business_model_canvas",
        "financial_insights",
        "business_plan",
        "mentor_reply",
        "pitch_deck",
        "enriched_competitors",
        "project_comparison_synthesis",
        "structured_json",
        "chat_reply",
    }
)

ALLOWED_AI_OUTCOMES: frozenset[str] = frozenset(
    {
        "success",
        "timeout",
        "rate_limit",
        "auth_error",
        "billing_error",
        "upstream_error",
        "malformed_response",
        "config_error",
        "error",
    }
)

_HTTP_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
)

_DB_DURATION_BUCKETS: tuple[float, ...] = (
    0.001,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
)

_AI_DURATION_BUCKETS: tuple[float, ...] = (
    0.25,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    20.0,
    30.0,
    60.0,
    120.0,
)

# ---------------------------------------------------------------------------
# Dedicated Prometheus registry & collectors
# ---------------------------------------------------------------------------

METRICS_REGISTRY = CollectorRegistry(auto_describe=True)

# Standard process/runtime collectors (CPU, RSS memory, FDs, Python GC)
ProcessCollector(registry=METRICS_REGISTRY)
PlatformCollector(registry=METRICS_REGISTRY)
GCCollector(registry=METRICS_REGISTRY)

# HTTP metrics
HTTP_REQUESTS_TOTAL = Counter(
    "http_requests",
    "Total number of HTTP requests handled.",
    labelnames=("method", "route", "component", "status"),
    registry=METRICS_REGISTRY,
)
HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds.",
    labelnames=("method", "route", "component"),
    buckets=_HTTP_DURATION_BUCKETS,
    registry=METRICS_REGISTRY,
)
HTTP_REQUESTS_IN_FLIGHT = Gauge(
    "http_requests_in_flight",
    "Number of HTTP requests currently in flight.",
    labelnames=("method",),
    registry=METRICS_REGISTRY,
)
HTTP_EXCEPTIONS_TOTAL = Counter(
    "http_exceptions",
    "Total number of unhandled exceptions during HTTP request processing.",
    labelnames=("method", "route", "component", "exception_type"),
    registry=METRICS_REGISTRY,
)

# Keep the user-supplied page dimension off the per-route histogram.
PAGE_REQUESTS = Counter(
    "startupgen_page_requests",
    "Requests by reported frontend page and destination API component.",
    labelnames=("page", "component"),
    registry=METRICS_REGISTRY,
)
OUTBOUND_REQUESTS = Counter(
    "startupgen_outbound_requests",
    "Outbound HTTP attempts, including retries and transport failures.",
    labelnames=("component", "destination", "operation", "status"),
    registry=METRICS_REGISTRY,
)
OUTBOUND_DURATION = Histogram(
    "startupgen_outbound_duration_seconds",
    "Duration of each outbound HTTP attempt.",
    labelnames=("component", "destination"),
    buckets=_AI_DURATION_BUCKETS,
    registry=METRICS_REGISTRY,
)

# MongoDB metrics
MONGODB_CONNECTED = Gauge(
    "mongodb_connected",
    "MongoDB connection availability (1=connected, 0=unavailable).",
    registry=METRICS_REGISTRY,
)
MONGODB_COMMANDS_TOTAL = Counter(
    "mongodb_commands",
    "Total number of MongoDB commands observed.",
    labelnames=("command", "collection", "status"),
    registry=METRICS_REGISTRY,
)
MONGODB_COMMAND_DURATION_SECONDS = Histogram(
    "mongodb_command_duration_seconds",
    "MongoDB command duration in seconds.",
    labelnames=("command", "collection", "status"),
    buckets=_DB_DURATION_BUCKETS,
    registry=METRICS_REGISTRY,
)

# AI service metrics
AI_REQUESTS_TOTAL = Counter(
    "ai_requests",
    "Total number of AI generation requests.",
    labelnames=("provider", "model", "operation", "outcome"),
    registry=METRICS_REGISTRY,
)
AI_REQUEST_DURATION_SECONDS = Histogram(
    "ai_request_duration_seconds",
    "AI generation request duration in seconds.",
    labelnames=("provider", "model", "operation"),
    buckets=_AI_DURATION_BUCKETS,
    registry=METRICS_REGISTRY,
)
AI_RETRIES_TOTAL = Counter(
    "ai_retries",
    "Total number of AI provider retry attempts.",
    labelnames=("provider", "model", "status_code"),
    registry=METRICS_REGISTRY,
)
AI_RATE_LIMIT_ERRORS_TOTAL = Counter(
    "ai_rate_limit_errors",
    "Total number of AI provider HTTP 429 rate-limit responses.",
    labelnames=("provider", "model", "operation"),
    registry=METRICS_REGISTRY,
)

# User analytics metrics (strictly aggregate — never expose PII labels)
STARTUPGEN_TOTAL_USERS = Gauge(
    "startupgen_total_users",
    "Total number of registered users.",
    registry=METRICS_REGISTRY,
)
STARTUPGEN_USER_REGISTRATIONS_TOTAL = Counter(
    "startupgen_user_registrations",
    "Total number of successful new user registrations.",
    registry=METRICS_REGISTRY,
)
STARTUPGEN_ACTIVE_USERS_24H = Gauge(
    "startupgen_active_users_24h",
    "Users who logged in or registered within the last 24 hours.",
    registry=METRICS_REGISTRY,
)


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------


def normalize_method(method: str | None) -> str:
    upper = (method or "").strip().upper()
    return upper if upper in ALLOWED_HTTP_METHODS else "OTHER"


def normalize_route(route_path: str | None) -> str:
    """Return a safe matched FastAPI route template, never a raw dynamic path."""
    if not route_path or not isinstance(route_path, str):
        return "unmatched"
    cleaned = route_path.strip()
    if not cleaned.startswith("/"):
        return "unmatched"
    return cleaned


def normalize_exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    if name in ALLOWED_EXCEPTION_TYPES:
        return name
    for cls in type(exc).__mro__:
        if cls.__name__ in ALLOWED_EXCEPTION_TYPES:
            return cls.__name__
    return "Other"


def normalize_mongodb_command(command_name: str | None) -> str:
    lowered = (command_name or "").strip().lower()
    return lowered if lowered in ALLOWED_MONGODB_COMMANDS else "other"


def normalize_mongodb_collection(collection_name: str | None) -> str:
    lowered = (collection_name or "").strip().lower()
    return lowered if lowered in ALLOWED_MONGODB_COLLECTIONS else "other"


def normalize_ai_provider(provider: str | None) -> str:
    lowered = (provider or "").strip().lower()
    return lowered if lowered in ALLOWED_AI_PROVIDERS else "unknown"


def normalize_ai_model(model: str | None) -> str:
    cleaned = (model or "").strip()
    if not cleaned:
        return "unknown"
    return cleaned[:64]


def normalize_ai_operation(operation: str | None) -> str:
    lowered = (operation or "").strip().lower()
    return lowered if lowered in ALLOWED_AI_OPERATIONS else "structured_json"


def normalize_ai_outcome(outcome: str | None) -> str:
    lowered = (outcome or "").strip().lower()
    return lowered if lowered in ALLOWED_AI_OUTCOMES else "error"


# ---------------------------------------------------------------------------
# In-memory state for OTLP observable gauges (thread-safe)
# ---------------------------------------------------------------------------

_state_lock = threading.Lock()
_mongodb_connected_value: int = 0
_in_flight_by_method: dict[str, int] = {}
_total_users_value: int = 0
_active_users_24h_value: int = 0
_user_metrics_last_refresh: float = 0.0
_user_metrics_last_error_log: float = 0.0
_USER_METRICS_REFRESH_INTERVAL_SECONDS = 60.0

# Optional OTel instrument handles (populated when OTLP exporter starts)
_otel_lock = threading.Lock()
_otel_provider: Any = None
_otel_instruments: dict[str, Any] = {}


def _safe_otel_record(name: str, method: str, *args: Any, **kwargs: Any) -> None:
    inst = _otel_instruments.get(name)
    if inst is None:
        return
    try:
        getattr(inst, method)(*args, **kwargs)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Recording API used by middleware, MongoDB listener, and AI service
# ---------------------------------------------------------------------------


def inc_http_in_flight(method: str) -> None:
    norm_method = normalize_method(method)
    try:
        HTTP_REQUESTS_IN_FLIGHT.labels(method=norm_method).inc()
        with _state_lock:
            _in_flight_by_method[norm_method] = (
                _in_flight_by_method.get(norm_method, 0) + 1
            )
    except Exception:
        pass


def dec_http_in_flight(method: str) -> None:
    norm_method = normalize_method(method)
    try:
        HTTP_REQUESTS_IN_FLIGHT.labels(method=norm_method).dec()
        with _state_lock:
            current = _in_flight_by_method.get(norm_method, 0)
            _in_flight_by_method[norm_method] = max(0, current - 1)
    except Exception:
        pass


def record_http_request(
    *,
    method: str,
    route: str,
    status_code: int,
    duration_seconds: float,
    component: str = "Other",
    page: str | None = None,
) -> None:
    norm_method = normalize_method(method)
    norm_route = normalize_route(route)
    status_label = str(int(status_code))
    dur = max(0.0, float(duration_seconds))
    try:
        labels = {"method": norm_method, "route": norm_route, "component": component}
        result = {**labels, "status": status_label}
        HTTP_REQUESTS_TOTAL.labels(**result).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(**labels).observe(dur)
        _safe_otel_record("http_requests_total", "add", 1, result)
        _safe_otel_record("http_request_duration_seconds", "record", dur, labels)
        if page and component != "Preflight":
            source = {"page": page if page in ALLOWED_PAGES else "other", "component": component}
            PAGE_REQUESTS.labels(**source).inc()
            _safe_otel_record("startupgen_page_requests_total", "add", 1, source)
    except Exception:
        pass


def post_with_metrics(
    client: httpx.Client, url: str, *, destination: str, operation: str,
    headers: dict[str, str], payload: dict[str, Any],
) -> httpx.Response:
    """Count each provider attempt without putting request data in telemetry."""
    research = destination == "tavily"
    labels = {
        "component": "Research" if research else "AI",
        "destination": "tavily" if research else normalize_ai_provider(destination),
    }
    start = time.perf_counter()
    status = "transport_error"
    try:
        response = client.post(url, headers=headers, json=payload)
        status = str(response.status_code)
        return response
    except httpx.TimeoutException:
        status = "timeout"
        raise
    finally:
        try:
            duration = time.perf_counter() - start
            result = {
                **labels, "status": status,
                "operation": "search" if research else normalize_ai_operation(operation),
            }
            OUTBOUND_REQUESTS.labels(**result).inc()
            OUTBOUND_DURATION.labels(**labels).observe(duration)
            _safe_otel_record("startupgen_outbound_requests_total", "add", 1, result)
            _safe_otel_record("startupgen_outbound_duration_seconds", "record", duration, labels)
        except Exception:
            pass


def record_http_exception(
    *,
    method: str,
    route: str,
    exc: BaseException,
    component: str = "Other",
) -> None:
    norm_method = normalize_method(method)
    norm_route = normalize_route(route)
    exc_type = normalize_exception_type(exc)
    try:
        HTTP_EXCEPTIONS_TOTAL.labels(
            method=norm_method,
            route=norm_route,
            component=component,
            exception_type=exc_type,
        ).inc()
        _safe_otel_record(
            "http_exceptions_total",
            "add",
            1,
            {
                "method": norm_method,
                "route": norm_route,
                "component": component,
                "exception_type": exc_type,
            },
        )
    except Exception:
        pass


def set_mongodb_connected(connected: bool) -> None:
    value = 1 if connected else 0
    try:
        MONGODB_CONNECTED.set(value)
        with _state_lock:
            global _mongodb_connected_value
            _mongodb_connected_value = value
    except Exception:
        pass


def record_mongodb_command(
    *,
    command: str,
    collection: str | None,
    status: str,
    duration_seconds: float,
) -> None:
    norm_cmd = normalize_mongodb_command(command)
    norm_col = normalize_mongodb_collection(collection)
    norm_status = "ok" if status == "ok" else "error"
    dur = max(0.0, float(duration_seconds))
    try:
        MONGODB_COMMANDS_TOTAL.labels(
            command=norm_cmd,
            collection=norm_col,
            status=norm_status,
        ).inc()
        MONGODB_COMMAND_DURATION_SECONDS.labels(
            command=norm_cmd,
            collection=norm_col,
            status=norm_status,
        ).observe(dur)
        _safe_otel_record(
            "mongodb_commands_total",
            "add",
            1,
            {
                "command": norm_cmd,
                "collection": norm_col,
                "status": norm_status,
            },
        )
        _safe_otel_record(
            "mongodb_command_duration_seconds",
            "record",
            dur,
            {
                "command": norm_cmd,
                "collection": norm_col,
                "status": norm_status,
            },
        )
    except Exception:
        pass


def record_ai_request(
    *,
    provider: str,
    model: str,
    operation: str,
    outcome: str,
    duration_seconds: float,
) -> None:
    norm_provider = normalize_ai_provider(provider)
    norm_model = normalize_ai_model(model)
    norm_op = normalize_ai_operation(operation)
    norm_outcome = normalize_ai_outcome(outcome)
    dur = max(0.0, float(duration_seconds))
    try:
        AI_REQUESTS_TOTAL.labels(
            provider=norm_provider,
            model=norm_model,
            operation=norm_op,
            outcome=norm_outcome,
        ).inc()
        AI_REQUEST_DURATION_SECONDS.labels(
            provider=norm_provider,
            model=norm_model,
            operation=norm_op,
        ).observe(dur)
        _safe_otel_record(
            "ai_requests_total",
            "add",
            1,
            {
                "provider": norm_provider,
                "model": norm_model,
                "operation": norm_op,
                "outcome": norm_outcome,
            },
        )
        _safe_otel_record(
            "ai_request_duration_seconds",
            "record",
            dur,
            {
                "provider": norm_provider,
                "model": norm_model,
                "operation": norm_op,
            },
        )
    except Exception:
        pass


def record_ai_retry(
    *,
    provider: str,
    model: str,
    status_code: int,
) -> None:
    norm_provider = normalize_ai_provider(provider)
    norm_model = normalize_ai_model(model)
    code_label = str(int(status_code))
    try:
        AI_RETRIES_TOTAL.labels(
            provider=norm_provider,
            model=norm_model,
            status_code=code_label,
        ).inc()
        _safe_otel_record(
            "ai_retries_total",
            "add",
            1,
            {
                "provider": norm_provider,
                "model": norm_model,
                "status_code": code_label,
            },
        )
    except Exception:
        pass


def record_ai_rate_limit(
    *,
    provider: str,
    model: str,
    operation: str,
) -> None:
    norm_provider = normalize_ai_provider(provider)
    norm_model = normalize_ai_model(model)
    norm_op = normalize_ai_operation(operation)
    try:
        AI_RATE_LIMIT_ERRORS_TOTAL.labels(
            provider=norm_provider,
            model=norm_model,
            operation=norm_op,
        ).inc()
        _safe_otel_record(
            "ai_rate_limit_errors_total",
            "add",
            1,
            {
                "provider": norm_provider,
                "model": norm_model,
                "operation": norm_op,
            },
        )
    except Exception:
        pass


def record_user_registration() -> None:
    """Increment successful user registration counter and cached total gauge."""
    try:
        STARTUPGEN_USER_REGISTRATIONS_TOTAL.inc()
        STARTUPGEN_TOTAL_USERS.inc()
        with _state_lock:
            global _total_users_value
            _total_users_value += 1
        _safe_otel_record("startupgen_user_registrations_total", "add", 1, {})
    except Exception:
        pass


def refresh_user_metrics(
    *,
    force: bool = False,
    min_interval_seconds: float = _USER_METRICS_REFRESH_INTERVAL_SECONDS,
) -> bool:
    """Refresh aggregate user gauges from MongoDB using a TTL cache.

    Never queries on every /metrics scrape and never raises on DB errors.
    """
    global _user_metrics_last_refresh, _user_metrics_last_error_log
    global _total_users_value, _active_users_24h_value

    now_mono = time.monotonic()
    with _state_lock:
        if (
            not force
            and _user_metrics_last_refresh > 0.0
            and (now_mono - _user_metrics_last_refresh) < min_interval_seconds
        ):
            return False

    try:
        from app.database.mongodb import get_collection

        users_collection = get_collection("users")
        total_users = int(users_collection.count_documents({}))
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        active_users_24h = int(
            users_collection.count_documents(
                {
                    "$or": [
                        {"last_login_at": {"$gte": cutoff}},
                        {"created_at": {"$gte": cutoff}},
                    ]
                }
            )
        )
    except Exception as exc:
        with _state_lock:
            if (
                _user_metrics_last_error_log == 0.0
                or (now_mono - _user_metrics_last_error_log) >= _LOG_THROTTLE_SECONDS
            ):
                _user_metrics_last_error_log = now_mono
                logger.warning(
                    "Unable to refresh user metrics from MongoDB (error_type=%s).",
                    type(exc).__name__,
                )
        return False

    total_users = max(0, total_users)
    active_users_24h = max(0, active_users_24h)
    try:
        STARTUPGEN_TOTAL_USERS.set(total_users)
        STARTUPGEN_ACTIVE_USERS_24H.set(active_users_24h)
        with _state_lock:
            _total_users_value = total_users
            _active_users_24h_value = active_users_24h
            _user_metrics_last_refresh = now_mono
    except Exception:
        return False
    return True


# ---------------------------------------------------------------------------
# PyMongo CommandListener (never inspects or logs document payloads)
# ---------------------------------------------------------------------------


def _extract_collection_from_command(
    command_name: str, command: Any
) -> str | None:
    """Safely extract only the collection name string from a command mapping."""
    if not isinstance(command, dict):
        return None
    val = command.get(command_name)
    if isinstance(val, str):
        return val
    return None


class MongoMetricsListener(monitoring.CommandListener):
    """Records MongoDB command counts, outcomes, and durations safely."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._collections: dict[int, str] = {}

    def started(self, event: monitoring.CommandStartedEvent) -> None:
        try:
            col = _extract_collection_from_command(
                event.command_name, event.command
            )
            norm_col = normalize_mongodb_collection(col)
            with self._lock:
                # Bound map size to prevent leaks if an event is never completed
                if len(self._collections) > 4096:
                    self._collections.clear()
                self._collections[event.request_id] = norm_col
        except Exception:
            pass

    def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
        try:
            with self._lock:
                col = self._collections.pop(event.request_id, "other")
            duration_s = max(0.0, float(event.duration_micros) / 1_000_000.0)
            record_mongodb_command(
                command=event.command_name,
                collection=col,
                status="ok",
                duration_seconds=duration_s,
            )
        except Exception:
            pass

    def failed(self, event: monitoring.CommandFailedEvent) -> None:
        try:
            with self._lock:
                col = self._collections.pop(event.request_id, "other")
            duration_s = max(0.0, float(event.duration_micros) / 1_000_000.0)
            record_mongodb_command(
                command=event.command_name,
                collection=col,
                status="error",
                duration_seconds=duration_s,
            )
        except Exception:
            pass


mongo_metrics_listener = MongoMetricsListener()
_mongo_listener_registered = False
_mongo_listener_lock = threading.Lock()


def register_mongo_metrics_listener() -> None:
    """Idempotently register the global PyMongo command metrics listener."""
    global _mongo_listener_registered
    with _mongo_listener_lock:
        if _mongo_listener_registered:
            return
        try:
            monitoring.register(mongo_metrics_listener)
            _mongo_listener_registered = True
        except Exception as exc:
            logger.warning(
                "Failed to register MongoDB metrics listener (error_type=%s).",
                type(exc).__name__,
            )


# ---------------------------------------------------------------------------
# Prometheus exposition helper
# ---------------------------------------------------------------------------


def render_prometheus_metrics() -> tuple[bytes, str]:
    """Serialize the dedicated Prometheus registry to text exposition format."""
    return generate_latest(METRICS_REGISTRY), CONTENT_TYPE_LATEST


# ---------------------------------------------------------------------------
# Optional background Grafana Cloud OTLP metrics exporter (fail-open)
# ---------------------------------------------------------------------------

_LOG_THROTTLE_SECONDS = 300.0
_OTLP_EXPORT_TIMEOUT_SECONDS = 10


def _read_process_cpu_seconds() -> float | None:
    try:
        times = os.times()
        return float(times.user + times.system)
    except Exception:
        return None


def _read_process_rss_bytes() -> int | None:
    try:
        if os.name == "nt":
            # The Prometheus process collector reads /proc on Linux.
            import psutil

            return psutil.Process().memory_info().rss
        for sample in METRICS_REGISTRY.collect():
            if sample.name == "process_resident_memory_bytes":
                for s in sample.samples:
                    return int(s.value)
    except Exception:
        pass
    return None


class _SafeThrottledOTLPExporter:
    """Wraps an OTLP MetricExporter with throttled, credential-free error logs."""

    def __init__(self, inner: Any, *, throttle_seconds: float = _LOG_THROTTLE_SECONDS) -> None:
        self._inner = inner
        self._throttle_seconds = throttle_seconds
        self._last_error_log = 0.0
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _log_failure(self, exc: BaseException | str) -> None:
        now = time.monotonic()
        with self._lock:
            if now - self._last_error_log < self._throttle_seconds:
                return
            self._last_error_log = now
        reason = type(exc).__name__ if isinstance(exc, BaseException) else str(exc)
        logger.warning(
            "OTLP metrics export failed (reason=%s); continuing normally.",
            reason,
        )

    def export(
        self,
        metrics_data: Any,
        timeout_millis: float = 10_000,
        **kwargs: Any,
    ) -> Any:
        from opentelemetry.sdk.metrics.export import MetricExportResult

        try:
            result = self._inner.export(
                metrics_data,
                timeout_millis=min(timeout_millis, _OTLP_EXPORT_TIMEOUT_SECONDS * 1000),
                **kwargs,
            )
            if result != MetricExportResult.SUCCESS:
                self._log_failure("non_success_export_result")
            return result
        except Exception as exc:
            self._log_failure(exc)
            return MetricExportResult.FAILURE

    def force_flush(self, timeout_millis: float = 5_000) -> bool:
        try:
            return bool(self._inner.force_flush(timeout_millis=timeout_millis))
        except Exception as exc:
            self._log_failure(exc)
            return False

    def shutdown(self, timeout_millis: float = 5_000, **kwargs: Any) -> None:
        try:
            self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)
        except Exception as exc:
            self._log_failure(exc)


def start_otlp_exporter(
    *,
    enabled: bool,
    endpoint: str,
    auth_header_value: str,
    export_interval_seconds: int = 60,
    service_name: str = "startupgen-ai-backend",
    service_version: str = "0.1.0",
    environment: str = "production",
) -> bool:
    """Start the background OTLP metrics exporter when enabled and configured.

    Returns True if started successfully, False otherwise. Never raises and
    never logs credentials.
    """
    if not enabled:
        return False

    cleaned_endpoint = (endpoint or "").strip()
    cleaned_auth = (auth_header_value or "").strip()

    if not cleaned_endpoint or not cleaned_auth:
        logger.warning(
            "OTLP metrics export is enabled but endpoint or auth credential is missing; skipping exporter startup."
        )
        return False

    if not cleaned_endpoint.startswith("https://"):
        logger.warning(
            "OTLP metrics endpoint must use https://; skipping exporter startup."
        )
        return False

    with _otel_lock:
        global _otel_provider
        if _otel_provider is not None:
            return True

        try:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                OTLPMetricExporter,
            )
            from opentelemetry.metrics import Observation
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import (
                PeriodicExportingMetricReader,
            )
            from opentelemetry.sdk.metrics.view import (
                ExplicitBucketHistogramAggregation,
                View,
            )
            from opentelemetry.sdk.resources import Resource

            auth_value = (
                cleaned_auth
                if cleaned_auth.lower().startswith("basic ")
                else f"Basic {cleaned_auth}"
            )
            raw_exporter = OTLPMetricExporter(
                endpoint=cleaned_endpoint,
                headers={"Authorization": auth_value},
                timeout=_OTLP_EXPORT_TIMEOUT_SECONDS,
            )
            safe_exporter = _SafeThrottledOTLPExporter(raw_exporter)
            reader = PeriodicExportingMetricReader(
                safe_exporter,
                export_interval_millis=max(10, int(export_interval_seconds)) * 1000,
                export_timeout_millis=_OTLP_EXPORT_TIMEOUT_SECONDS * 1000,
            )
            histogram_views = [
                View(
                    instrument_name="startupgen_outbound_duration_seconds",
                    aggregation=ExplicitBucketHistogramAggregation(
                        boundaries=list(_AI_DURATION_BUCKETS)
                    ),
                ),
                View(
                    instrument_name="http_request_duration_seconds",
                    aggregation=ExplicitBucketHistogramAggregation(
                        boundaries=list(_HTTP_DURATION_BUCKETS)
                    ),
                ),
                View(
                    instrument_name="mongodb_command_duration_seconds",
                    aggregation=ExplicitBucketHistogramAggregation(
                        boundaries=list(_DB_DURATION_BUCKETS)
                    ),
                ),
                View(
                    instrument_name="ai_request_duration_seconds",
                    aggregation=ExplicitBucketHistogramAggregation(
                        boundaries=list(_AI_DURATION_BUCKETS)
                    ),
                ),
            ]
            resource = Resource.create(
                {
                    "service.name": service_name,
                    "service.version": service_version,
                    "deployment.environment": environment,
                }
            )
            provider = MeterProvider(
                resource=resource,
                metric_readers=[reader],
                views=histogram_views,
            )
            meter = provider.get_meter("startupgen.backend", service_version)

            # Leave gauge units unset. Mimir translates unit="1" to a _ratio suffix.
            _otel_instruments.clear()
            for name in ("startupgen_page_requests_total", "startupgen_outbound_requests_total"):
                _otel_instruments[name] = meter.create_counter(name)
            _otel_instruments["startupgen_outbound_duration_seconds"] = meter.create_histogram(
                "startupgen_outbound_duration_seconds"
            )
            _otel_instruments["http_requests_total"] = meter.create_counter(
                name="http_requests_total",
                description="Total number of HTTP requests handled.",
            )
            _otel_instruments["http_request_duration_seconds"] = (
                meter.create_histogram(
                    name="http_request_duration_seconds",
                    description="HTTP request duration in seconds.",
                )
            )
            _otel_instruments["http_exceptions_total"] = meter.create_counter(
                name="http_exceptions_total",
                description="Total number of unhandled HTTP exceptions.",
            )
            _otel_instruments["mongodb_commands_total"] = meter.create_counter(
                name="mongodb_commands_total",
                description="Total number of MongoDB commands observed.",
            )
            _otel_instruments["mongodb_command_duration_seconds"] = (
                meter.create_histogram(
                    name="mongodb_command_duration_seconds",
                    description="MongoDB command duration in seconds.",
                )
            )
            _otel_instruments["ai_requests_total"] = meter.create_counter(
                name="ai_requests_total",
                description="Total number of AI generation requests.",
            )
            _otel_instruments["ai_request_duration_seconds"] = (
                meter.create_histogram(
                    name="ai_request_duration_seconds",
                    description="AI generation request duration in seconds.",
                )
            )
            _otel_instruments["ai_retries_total"] = meter.create_counter(
                name="ai_retries_total",
                description="Total number of AI provider retry attempts.",
            )
            _otel_instruments["ai_rate_limit_errors_total"] = (
                meter.create_counter(
                    name="ai_rate_limit_errors_total",
                    description="Total number of AI HTTP 429 rate-limit responses.",
                )
            )
            _otel_instruments["startupgen_user_registrations_total"] = (
                meter.create_counter(
                    name="startupgen_user_registrations_total",
                    description="Total number of successful new user registrations.",
                )
            )
            # Give increase() a baseline even before the first registration.
            _otel_instruments["startupgen_user_registrations_total"].add(0)

            def _observe_in_flight(_options: Any) -> Sequence[Any]:
                with _state_lock:
                    snapshot = dict(_in_flight_by_method)
                return [
                    Observation(val, {"method": method})
                    for method, val in snapshot.items()
                ]

            def _observe_mongo_connected(_options: Any) -> Sequence[Any]:
                with _state_lock:
                    val = _mongodb_connected_value
                return [Observation(val)]

            def _observe_total_users(_options: Any) -> Sequence[Any]:
                refresh_user_metrics()
                with _state_lock:
                    val = _total_users_value
                return [Observation(val)]

            def _observe_active_users_24h(_options: Any) -> Sequence[Any]:
                refresh_user_metrics()
                with _state_lock:
                    val = _active_users_24h_value
                return [Observation(val)]

            def _observe_cpu(_options: Any) -> Sequence[Any]:
                cpu = _read_process_cpu_seconds()
                return [Observation(cpu)] if cpu is not None else []

            def _observe_rss(_options: Any) -> Sequence[Any]:
                rss = _read_process_rss_bytes()
                return [Observation(rss)] if rss is not None else []

            meter.create_observable_gauge(
                name="http_requests_in_flight",
                callbacks=[_observe_in_flight],
                description="Number of HTTP requests currently in flight.",
            )
            meter.create_observable_gauge(
                name="mongodb_connected",
                callbacks=[_observe_mongo_connected],
                description="MongoDB connection availability (1=connected, 0=unavailable).",
            )
            meter.create_observable_gauge(
                name="startupgen_total_users",
                callbacks=[_observe_total_users],
                description="Total number of registered users.",
            )
            meter.create_observable_gauge(
                name="startupgen_active_users_24h",
                callbacks=[_observe_active_users_24h],
                description="Users who logged in or registered within the last 24 hours.",
            )
            meter.create_observable_counter(
                name="process_cpu_seconds_total",
                callbacks=[_observe_cpu],
                description="Total user and system CPU time spent in seconds.",
            )
            meter.create_observable_gauge(
                name="process_resident_memory_bytes",
                callbacks=[_observe_rss],
                description="Resident memory size in bytes.",
            )

            _otel_provider = provider
            logger.info(
                "OTLP metrics exporter started (interval=%ds).",
                max(10, int(export_interval_seconds)),
            )
            return True
        except Exception as exc:
            logger.warning(
                "Failed to start OTLP metrics exporter (error_type=%s); continuing without OTLP push.",
                type(exc).__name__,
            )
            _otel_instruments.clear()
            _otel_provider = None
            return False


def stop_otlp_exporter(*, timeout_millis: int = 3_000) -> None:
    """Gracefully shut down the OTLP metrics exporter if running."""
    with _otel_lock:
        global _otel_provider
        provider = _otel_provider
        _otel_provider = None
        _otel_instruments.clear()

    if provider is None:
        return

    try:
        provider.shutdown(timeout_millis=timeout_millis)
        logger.info("OTLP metrics exporter stopped.")
    except Exception as exc:
        logger.warning(
            "Error while stopping OTLP metrics exporter (error_type=%s).",
            type(exc).__name__,
        )
