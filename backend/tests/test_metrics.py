from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.core.config import Settings, get_settings
from app.core.metrics import (
    HTTP_REQUESTS_IN_FLIGHT,
    METRICS_REGISTRY,
    MongoMetricsListener,
    _SafeThrottledOTLPExporter,
    dec_http_in_flight,
    inc_http_in_flight,
    normalize_ai_operation,
    normalize_mongodb_collection,
    normalize_route,
    record_ai_rate_limit,
    record_ai_request,
    record_mongodb_command,
    render_prometheus_metrics,
    set_mongodb_connected,
    start_otlp_exporter,
    stop_otlp_exporter,
)
from app.main import create_app
from app.services.ai_service import (
    AIRateLimitError,
    AIService,
    AITimeoutError,
    AIUpstreamError,
)


def _get_metric_text() -> str:
    payload, _ = render_prometheus_metrics()
    return payload.decode("utf-8")


def _make_settings(**overrides) -> Settings:
    base = {
        "environment": "test",
        "debug": False,
        "mongodb_uri": "",
        "metrics_enabled": True,
        "metrics_auth_token": "test-metrics-token-that-is-over-32-chars-long-001",
        "otlp_metrics_enabled": False,
        "otlp_metrics_endpoint": "",
        "grafana_cloud_otlp_auth": "",
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def client_with_token():
    settings = _make_settings()
    with patch("app.main.get_settings", return_value=settings):
        with patch("app.main.mongodb.connect", return_value=False):
            app = create_app()
            with TestClient(app) as client:
                yield client, settings.metrics_auth_token


def test_metrics_missing_token_returns_401(client_with_token):
    client, _ = client_with_token
    resp = client.get("/metrics")
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == "Bearer"


def test_metrics_wrong_token_returns_401(client_with_token):
    client, _ = client_with_token
    resp = client.get(
        "/metrics",
        headers={"Authorization": "Bearer wrong-token-value"},
    )
    assert resp.status_code == 401


def test_metrics_valid_token_returns_prometheus_output(client_with_token):
    client, token = client_with_token
    resp = client.get(
        "/metrics",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert "text/plain" in resp.headers.get("content-type", "")
    body = resp.text
    assert "http_requests_total" in body
    assert "http_request_duration_seconds" in body
    assert "mongodb_connected" in body
    assert "python_info" in body or "python_gc_objects_collected_total" in body
    # Token itself must never appear in metrics payload
    assert token not in body


def test_metrics_excluded_from_openapi(client_with_token):
    client, _ = client_with_token
    schema = client.get("/openapi.json").json()
    assert "/metrics" not in schema.get("paths", {})


def test_metrics_disabled_returns_404():
    settings = _make_settings(metrics_enabled=False, metrics_auth_token="")
    with patch("app.main.get_settings", return_value=settings):
        with patch("app.main.mongodb.connect", return_value=False):
            app = create_app()
            with TestClient(app) as client:
                resp = client.get("/metrics")
                assert resp.status_code == 404


def test_production_requires_strong_metrics_token():
    # Rejects short or placeholder token when provided in production
    with pytest.raises(ValueError, match="METRICS_AUTH_TOKEN"):
        Settings(
            _env_file=None,
            environment="production",
            debug=False,
            jwt_secret_key="a" * 40,
            allowed_origins="https://start-up-genai.vercel.app",
            metrics_enabled=True,
            metrics_auth_token="short-token",
        )
    with pytest.raises(ValueError, match="METRICS_AUTH_TOKEN"):
        Settings(
            _env_file=None,
            environment="production",
            debug=False,
            jwt_secret_key="a" * 40,
            allowed_origins="https://start-up-genai.vercel.app",
            metrics_enabled=True,
            metrics_auth_token="replace-with-a-very-long-placeholder-token-123456",
        )

    # Empty token is allowed at settings layer; /metrics fails closed with 401
    cfg = Settings(
        _env_file=None,
        environment="production",
        debug=False,
        jwt_secret_key="a" * 40,
        allowed_origins="https://start-up-genai.vercel.app",
        metrics_enabled=True,
        metrics_auth_token="",
    )
    assert cfg.metrics_auth_token == ""


def test_production_fails_closed_if_token_missing_at_runtime():
    settings = _make_settings(
        environment="production",
        jwt_secret_key="a" * 40,
        allowed_origins="https://start-up-genai.vercel.app",
        metrics_enabled=True,
        metrics_auth_token="",
    )
    with patch("app.main.get_settings", return_value=settings):
        with patch("app.main.mongodb.connect", return_value=False):
            app = create_app()
            with TestClient(app) as client:
                resp = client.get("/metrics")
                assert resp.status_code == 401


def test_health_and_ready_unchanged(client_with_token):
    client, _ = client_with_token
    health = client.get("/health")
    assert health.status_code == 200
    h_data = health.json()
    assert h_data["status"] == "ok"
    assert "service" in h_data and "version" in h_data

    with patch("app.main.mongodb.ping", return_value=True):
        ready_ok = client.get("/ready")
        assert ready_ok.status_code == 200
        assert ready_ok.json() == {"status": "ready", "database": "connected"}

    with patch("app.main.mongodb.ping", return_value=False):
        ready_fail = client.get("/ready")
        assert ready_fail.status_code == 503
        assert ready_fail.json() == {"status": "not_ready", "database": "unavailable"}


def test_dynamic_route_ids_not_exposed_in_labels(client_with_token):
    client, token = client_with_token
    secret_project_id = "65f123456789abcdef012345"
    client.get(f"/api/v1/projects/{secret_project_id}")
    client.get(f"/nonexistent-path/{secret_project_id}")

    resp = client.get("/metrics", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert secret_project_id not in resp.text
    assert 'route="unmatched"' in resp.text


def test_component_and_page_metrics_are_bounded(client_with_token):
    client, _ = client_with_token
    for page in ("reports", "untrusted-page-1234"):
        client.get("/api/v1/projects/private-id", headers={"X-StartupGen-Page": page})
    client.options("/api/v1/projects", headers={
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "x-startupgen-page",
        "X-StartupGen-Page": "reports",
    })
    text = _get_metric_text()
    assert 'http_requests_total{component="Projects",method="GET",route="/api/v1/projects/{project_id}"' in text
    assert 'startupgen_page_requests_total{component="Projects",page="reports"}' in text
    assert 'startupgen_page_requests_total{component="Projects",page="other"}' in text
    assert 'http_requests_total{component="Preflight"' in text
    assert 'startupgen_page_requests_total{component="Preflight"' not in text
    assert "untrusted-page-1234" not in text and "private-id" not in text


def test_provider_transport_error_preserves_exception_and_omits_inputs():
    from app.core.metrics import post_with_metrics

    client = MagicMock()
    client.post.side_effect = httpx.ConnectError("sensitive failure")
    with pytest.raises(httpx.ConnectError):
        post_with_metrics(
            client, "https://private-host.invalid", destination="tavily",
            operation="search", headers={"Authorization": "sensitive token"},
            payload={"query": "sensitive query"},
        )
    text = _get_metric_text()
    assert 'startupgen_outbound_requests_total{component="Research",destination="tavily",operation="search",status="transport_error"}' in text
    assert "sensitive" not in text and "private-host" not in text


def test_in_flight_gauge_inc_and_dec():
    before = HTTP_REQUESTS_IN_FLIGHT.labels(method="PATCH")._value.get()
    inc_http_in_flight("PATCH")
    mid = HTTP_REQUESTS_IN_FLIGHT.labels(method="PATCH")._value.get()
    assert mid == before + 1
    dec_http_in_flight("PATCH")
    after = HTTP_REQUESTS_IN_FLIGHT.labels(method="PATCH")._value.get()
    assert after == before


def test_mongodb_listener_records_success_and_failure_without_payload():
    listener = MongoMetricsListener()
    sensitive_email = "founder-secret-email@example.com"

    started = MagicMock()
    started.request_id = 42
    started.command_name = "find"
    started.command = {"find": "users", "filter": {"email": sensitive_email}}

    succeeded = MagicMock()
    succeeded.request_id = 42
    succeeded.command_name = "find"
    succeeded.duration_micros = 12_500

    listener.started(started)
    listener.succeeded(succeeded)

    started_fail = MagicMock()
    started_fail.request_id = 43
    started_fail.command_name = "insert"
    started_fail.command = {"insert": "unlisted_collection", "documents": [{"secret": "xyz"}]}

    failed = MagicMock()
    failed.request_id = 43
    failed.command_name = "insert"
    failed.duration_micros = 5_000

    listener.started(started_fail)
    listener.failed(failed)

    set_mongodb_connected(True)
    text = _get_metric_text()
    assert 'mongodb_commands_total{collection="users",command="find",status="ok"}' in text
    assert 'mongodb_commands_total{collection="other",command="insert",status="error"}' in text
    assert "mongodb_connected 1.0" in text
    assert sensitive_email not in text
    assert "unlisted_collection" not in text


def test_ai_metrics_success_timeout_rate_limit_and_upstream():
    svc = AIService()
    from app.core.metrics import OUTBOUND_REQUESTS
    attempts = OUTBOUND_REQUESTS.labels("AI", "groq", "pitch_deck", "429")
    before = attempts._value.get()

    # Success
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"choices": [{"message": {"content": "hello"}}]}
    with patch("httpx.Client.post", return_value=ok_resp):
        svc._request_completion(
            url="https://api.groq.com/openai/v1/chat/completions",
            api_key="gsk_super_secret_do_not_leak",
            payload={"model": "openai/gpt-oss-20b", "messages": [{"role": "user", "content": "private prompt"}]},
            timeout_seconds=10,
            max_retries=0,
            provider="groq",
            model_id="openai/gpt-oss-20b",
            operation="idea_analysis",
        )

    # Timeout
    with patch("httpx.Client.post", side_effect=httpx.TimeoutException("timed out")):
        with pytest.raises(AITimeoutError):
            svc._request_completion(
                url="https://api.groq.com/openai/v1/chat/completions",
                api_key="gsk_super_secret_do_not_leak",
                payload={"model": "openai/gpt-oss-20b", "messages": []},
                timeout_seconds=1,
                max_retries=0,
                provider="groq",
                model_id="openai/gpt-oss-20b",
                operation="swot_analysis",
            )

    # Rate limit (429) with retry then 429
    rl_resp = MagicMock()
    rl_resp.status_code = 429
    rl_resp.headers = {"Retry-After": "0"}
    with patch("httpx.Client.post", return_value=rl_resp), patch("time.sleep"):
        with pytest.raises(AIRateLimitError):
            svc._request_completion(
                url="https://api.groq.com/openai/v1/chat/completions",
                api_key="gsk_super_secret_do_not_leak",
                payload={"model": "openai/gpt-oss-20b", "messages": []},
                timeout_seconds=1,
                max_retries=1,
                provider="groq",
                model_id="openai/gpt-oss-20b",
                operation="pitch_deck",
            )

    # Upstream 500
    err_resp = MagicMock()
    err_resp.status_code = 500
    with patch("httpx.Client.post", return_value=err_resp):
        with pytest.raises(AIUpstreamError):
            svc._request_completion(
                url="https://api.groq.com/openai/v1/chat/completions",
                api_key="gsk_super_secret_do_not_leak",
                payload={"model": "openai/gpt-oss-20b", "messages": []},
                timeout_seconds=1,
                max_retries=0,
                provider="groq",
                model_id="openai/gpt-oss-20b",
                operation="business_plan",
            )

    text = _get_metric_text()
    assert 'ai_requests_total{model="openai/gpt-oss-20b",operation="idea_analysis",outcome="success",provider="groq"}' in text
    assert 'ai_requests_total{model="openai/gpt-oss-20b",operation="swot_analysis",outcome="timeout",provider="groq"}' in text
    assert 'ai_requests_total{model="openai/gpt-oss-20b",operation="pitch_deck",outcome="rate_limit",provider="groq"}' in text
    assert 'ai_requests_total{model="openai/gpt-oss-20b",operation="business_plan",outcome="upstream_error",provider="groq"}' in text
    assert 'ai_rate_limit_errors_total{model="openai/gpt-oss-20b",operation="pitch_deck",provider="groq"}' in text
    assert 'ai_retries_total{model="openai/gpt-oss-20b",provider="groq",status_code="429"}' in text
    assert attempts._value.get() == before + 2
    assert 'startupgen_outbound_requests_total{component="AI",destination="groq",operation="swot_analysis",status="timeout"}' in text
    # Zero secret/prompt leakage
    assert "gsk_super_secret_do_not_leak" not in text
    assert "private prompt" not in text


def test_otlp_exporter_failure_isolated_and_clean_shutdown():
    from opentelemetry.sdk.metrics.export import MetricExportResult

    failing_inner = MagicMock()
    failing_inner.export.side_effect = RuntimeError("network unreachable")
    wrapper = _SafeThrottledOTLPExporter(failing_inner, throttle_seconds=60.0)
    assert wrapper.export(MagicMock()) == MetricExportResult.FAILURE
    # Second call should be throttled without raising
    assert wrapper.export(MagicMock()) == MetricExportResult.FAILURE
    wrapper.shutdown()
    failing_inner.shutdown.assert_called_once()


def test_otlp_exporter_refuses_http_and_missing_creds():
    assert start_otlp_exporter(
        enabled=True,
        endpoint="http://insecure.example.com/otlp/v1/metrics",
        auth_header_value="abc",
    ) is False
    assert start_otlp_exporter(
        enabled=True,
        endpoint="https://otlp-gateway.grafana.net/otlp/v1/metrics",
        auth_header_value="",
    ) is False
    assert start_otlp_exporter(
        enabled=False,
        endpoint="https://otlp-gateway.grafana.net/otlp/v1/metrics",
        auth_header_value="abc",
    ) is False


def test_otlp_exporter_starts_and_shuts_down_cleanly():
    started = start_otlp_exporter(
        enabled=True,
        endpoint="https://127.0.0.1:1/otlp/v1/metrics",
        auth_header_value="dGVzdDp0ZXN0",
        export_interval_seconds=3600,
    )
    assert started is True
    try:
        # Recording while OTLP is active must succeed cleanly
        record_mongodb_command(
            command="ping", collection="other", status="ok", duration_seconds=0.002
        )
        record_ai_request(
            provider="groq",
            model="openai/gpt-oss-20b",
            operation="chat_reply",
            outcome="success",
            duration_seconds=0.5,
        )
        record_ai_rate_limit(
            provider="groq", model="openai/gpt-oss-20b", operation="chat_reply"
        )
    finally:
        stop_otlp_exporter(timeout_millis=1000)


def test_grafana_dashboard_json_is_valid():
    dashboard_path = (
        Path(__file__).resolve().parents[2] / "monitoring" / "grafana-dashboard.json"
    )
    raw = dashboard_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["title"]
    assert isinstance(data.get("__inputs"), list) and data["__inputs"][0]["pluginId"] == "prometheus"
    assert isinstance(data["panels"], list) and len(data["panels"]) >= 14
    for panel in data["panels"]:
        for target in panel.get("targets", []):
            assert 'job="startupgen-ai-backend"' in target["expr"]
            assert 'deployment_environment="$environment"' in target["expr"]
    for metric_name in (
        "startupgen_outbound_requests_total",
        "startupgen_outbound_duration_seconds_bucket",
        "startupgen_page_requests_total",
        "mongodb_connected",
        "http_requests_in_flight",
        "http_requests_total",
        "http_request_duration_seconds_bucket",
        "http_exceptions_total",
        "mongodb_commands_total",
        "mongodb_command_duration_seconds_bucket",
        "ai_requests_total",
        "ai_request_duration_seconds_bucket",
        "ai_rate_limit_errors_total",
        "ai_retries_total",
        "process_cpu_seconds_total",
        "process_resident_memory_bytes",
    ):
        assert metric_name in raw
    assert '"legendFormat": "CPU usage"' in raw
    assert '"legendFormat": "CPU cores"' not in raw


def test_metrics_endpoint_not_recorded_in_http_metrics(client_with_token):
    client, token = client_with_token
    resp = client.get("/metrics", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert 'route="/metrics"' not in resp.text


def test_ai_workflow_uses_specific_operation_label():
    from datetime import UTC, datetime
    from app.schemas.project import ProjectResponse
    from app.services.ai_service import generate_idea_analysis, generate_mentor_reply

    project = ProjectResponse(
        id="507f1f77bcf86cd799439011",
        user_id="507f1f77bcf86cd799439012",
        title="Test Startup",
        description="A test startup description.",
        industry="SaaS",
        target_location="Global",
        target_customers="Small businesses",
        initial_budget=10000,
        currency="USD",
        status="draft",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    with patch("app.services.ai_service.ai_service.generate_structured_json") as mock_struct:
        mock_struct.return_value = (MagicMock(), "openai/gpt-oss-20b")
        generate_idea_analysis(project)
        assert mock_struct.call_args.kwargs["operation"] == "idea_analysis"

    with patch("app.services.ai_service.ai_service.generate_chat_reply") as mock_chat:
        mock_chat.return_value = ("Reply", "openai/gpt-oss-20b")
        generate_mentor_reply(history=[], user_message="How do I get first users?")
        assert mock_chat.call_args.kwargs["operation"] == "mentor_reply"


def test_normalizers():
    assert normalize_route(None) == "unmatched"
    assert normalize_route("relative/path") == "unmatched"
    assert normalize_route("/api/v1/projects/{project_id}") == "/api/v1/projects/{project_id}"
    assert normalize_mongodb_collection("users") == "users"
    assert normalize_mongodb_collection("secret_collection") == "other"
    assert normalize_ai_operation("pitch_deck") == "pitch_deck"
    assert normalize_ai_operation("unknown_op") == "structured_json"


def test_user_metrics_refresh_cache_and_failure_safety():
    from app.core.metrics import (
        STARTUPGEN_ACTIVE_USERS_24H,
        STARTUPGEN_TOTAL_USERS,
        refresh_user_metrics,
    )

    fake_col = MagicMock()
    fake_col.count_documents.side_effect = [12, 5]

    with patch("app.database.mongodb.get_collection", return_value=fake_col):
        assert refresh_user_metrics(force=True) is True
        assert STARTUPGEN_TOTAL_USERS._value.get() == 12.0
        assert STARTUPGEN_ACTIVE_USERS_24H._value.get() == 5.0
        assert fake_col.count_documents.call_count == 2

        # Cached call within min_interval_seconds should NOT query MongoDB again
        assert refresh_user_metrics(force=False, min_interval_seconds=60.0) is False
        assert fake_col.count_documents.call_count == 2

    # Database failure must not raise and must preserve previous gauge values
    with patch("app.database.mongodb.get_collection", side_effect=RuntimeError("db down")):
        assert refresh_user_metrics(force=True) is False
        assert STARTUPGEN_TOTAL_USERS._value.get() == 12.0
        assert STARTUPGEN_ACTIVE_USERS_24H._value.get() == 5.0

    # Verify aggregate-only output (no PII labels)
    text = _get_metric_text()
    assert "startupgen_total_users 12.0" in text
    assert "startupgen_active_users_24h 5.0" in text
    assert "startupgen_user_registrations_total" in text


def test_user_registration_metric_only_on_success(client_with_token):
    from bson import ObjectId
    from pymongo.errors import DuplicateKeyError
    from app.core.metrics import STARTUPGEN_USER_REGISTRATIONS_TOTAL

    client, _ = client_with_token
    before = STARTUPGEN_USER_REGISTRATIONS_TOTAL._value.get()

    fake_col = MagicMock()
    fake_insert = MagicMock()
    fake_insert.inserted_id = ObjectId()
    fake_col.insert_one.return_value = fake_insert

    with (
        patch("app.api.routes.auth.get_collection", return_value=fake_col),
        patch("app.api.deps.rate_limit_auth", return_value=None),
    ):
        ok_resp = client.post(
            "/api/v1/auth/register",
            json={
                "email": "new-metric-user@example.com",
                "password": "StrongPassword123!",
                "full_name": "Metric Test User",
            },
        )
        assert ok_resp.status_code == 201
        assert STARTUPGEN_USER_REGISTRATIONS_TOTAL._value.get() == before + 1

        # Duplicate key (409) must NOT increment registration counter
        fake_col.insert_one.side_effect = DuplicateKeyError("dup")
        dup_resp = client.post(
            "/api/v1/auth/register",
            json={
                "email": "new-metric-user@example.com",
                "password": "StrongPassword123!",
                "full_name": "Metric Test User",
            },
        )
        assert dup_resp.status_code == 409
        assert STARTUPGEN_USER_REGISTRATIONS_TOTAL._value.get() == before + 1

    # Ensure email never leaks into metrics output
    assert "new-metric-user@example.com" not in _get_metric_text()


def test_login_updates_last_login_at_best_effort(client_with_token):
    from bson import ObjectId
    from app.core.security import hash_password

    client, _ = client_with_token
    oid = ObjectId()
    user_doc = {
        "_id": oid,
        "email": "active-user@example.com",
        "full_name": "Active User",
        "hashed_password": hash_password("StrongPassword123!"),
        "role": "user",
        "is_active": True,
    }
    fake_col = MagicMock()
    fake_col.find_one.return_value = user_doc
    fake_col.update_one.side_effect = RuntimeError("transient write error")

    with (
        patch("app.api.routes.auth.get_collection", return_value=fake_col),
        patch("app.api.routes.auth.create_access_token", return_value=("fake.jwt.token", 3600)),
        patch("app.api.deps.rate_limit_auth", return_value=None),
    ):
        resp = client.post(
            "/api/v1/auth/login",
            json={"email": "active-user@example.com", "password": "StrongPassword123!"},
        )
        assert resp.status_code == 200
        assert fake_col.update_one.call_count == 1
        update_args = fake_col.update_one.call_args[0]
        assert update_args[0] == {"_id": oid}
        assert "last_login_at" in update_args[1]["$set"]


def test_grafana_dashboard_includes_user_monitoring_section():
    dashboard_path = (
        Path(__file__).resolve().parents[2] / "monitoring" / "grafana-dashboard.json"
    )
    raw = dashboard_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["uid"] == "startupgen-ai-backend"
    row_titles = [p["title"] for p in data["panels"] if p["type"] == "row"]
    assert "User Monitoring" in row_titles
    ids = [p["id"] for p in data["panels"]]
    assert len(ids) == len(set(ids))
    for metric_name in (
        "startupgen_total_users",
        "startupgen_user_registrations_total",
        "startupgen_active_users_24h",
    ):
        assert metric_name in raw
