from __future__ import annotations

import time

import httpx
import pymysql
import pytest

import scripts.health_load_check as health_load_check
from scripts.health_load_check import (
    _env_config,
    _health_is_ready,
    _validate_config,
    check_database,
    check_site_health,
    run_agent_load,
)


def test_smoke_limits_reject_unsafe_values() -> None:
    values = _env_config()
    values["vus"] = 6

    with pytest.raises(ValueError, match="LOAD_VUS"):
        _validate_config(values)


def test_healthcheck_marks_unconfigured_agent_inactive() -> None:
    response = httpx.Response(200, json={"status": "ok", "llm": {"configured": False}})

    ready, reason = _health_is_ready(response)

    assert not ready
    assert "não configurado" in reason


def test_unhealthy_agent_skips_chat_requests() -> None:
    values = _env_config()
    values.update(base_url="https://agent.example", expected_tables=("critical_table",))
    config = _validate_config(values)
    requested_urls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(503, json={"status": "unavailable"})

    transport = httpx.MockTransport(respond)

    def client_factory(**kwargs: object) -> httpx.Client:
        return httpx.Client(transport=transport, **kwargs)

    result = run_agent_load(config, client_factory=client_factory)

    assert result["status"] == "skipped"
    assert len(requested_urls) == 1
    assert requested_urls[0].endswith("/health")


def test_disabled_agent_is_skipped_without_http_probe() -> None:
    values = _env_config()
    values.update(base_url="https://agent.example", agent_enabled=False)
    config = _validate_config(values)

    def forbidden_client(**_kwargs: object) -> httpx.Client:
        pytest.fail("agente desabilitado não deve abrir conexão HTTP")

    result = run_agent_load(config, client_factory=forbidden_client)

    assert result["status"] == "skipped"
    assert result["reason"] == "AGENT_ENABLED=0"


def test_site_health_checks_configured_public_routes() -> None:
    values = _env_config()
    values.update(
        site_base_url="https://site.example",
        site_endpoints=("/", "/status"),
        site_iterations=2,
        delay_seconds=0,
    )
    config = _validate_config(values)
    requested_urls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200)

    transport = httpx.MockTransport(respond)

    def client_factory(**kwargs: object) -> httpx.Client:
        return httpx.Client(transport=transport, **kwargs)

    result = check_site_health(config, client_factory=client_factory)

    assert result["status"] == "ok"
    assert result["iterations"] == 2
    assert result["http_statuses"] == {"200": 2}
    assert requested_urls == ["https://site.example/", "https://site.example/status"]


def test_ttft_waits_for_content_after_initial_role_event() -> None:
    values = _env_config()
    values.update(base_url="https://agent.example", vus=1, iterations=1, delay_seconds=0)
    config = _validate_config(values)

    class DelayedSSE(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            time.sleep(0.02)
            yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        def close(self) -> None:
            pass

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(200, stream=DelayedSSE(), headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(respond)

    def client_factory(**kwargs: object) -> httpx.Client:
        return httpx.Client(transport=transport, **kwargs)

    result = run_agent_load(config, client_factory=client_factory)

    assert result["status"] == "ok"
    assert result["average_ttft_seconds"] >= 0.015


def test_database_counts_expected_tables_and_warns_when_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    values = _env_config()
    values.update(
        mysql_host="db.example",
        mysql_database="test_db",
        mysql_user="test_user",
        mysql_password="fake-test-password",
        expected_tables=("admin_users", "audit_logs"),
    )
    config = _validate_config(values)
    executed_queries: list[str] = []

    class FakeCursor:
        result: tuple[int] | None = None
        rows: list[tuple[str]] = []

        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def execute(self, query: str, _params: tuple[str, ...] | None = None) -> None:
            executed_queries.append(query)
            if query == "SELECT 1":
                self.result = (1,)
            elif "information_schema.TABLES" in query:
                self.rows = [("admin_users",), ("audit_logs",)]
            elif "`admin_users`" in query:
                self.result = (2,)
            elif "`audit_logs`" in query:
                self.result = (0,)

        def fetchone(self) -> tuple[int] | None:
            return self.result

        def fetchall(self) -> list[tuple[str]]:
            return self.rows

    class FakeConnection:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

        def close(self) -> None:
            pass

    monkeypatch.setattr(pymysql, "connect", lambda **_kwargs: FakeConnection())

    result = check_database(config)

    assert result["status"] == "warning"
    assert result["tables"] == ["admin_users", "audit_logs"]
    assert result["counts"] == {"admin_users": 2, "audit_logs": 0}
    assert "Tabela crítica vazia: audit_logs" in result["warnings"]
    assert all(query.startswith("SELECT") for query in executed_queries)


def test_main_runs_all_blocks_in_order_when_database_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    values = _env_config()
    values["report_json"] = ""
    config = _validate_config(values)
    calls: list[str] = []
    database = {"status": "failed", "database": "test_db", "tables": [], "counts": {}, "warnings": []}
    site = {
        "status": "skipped",
        "reason": "SITE_BASE_URL não definida",
        "iterations": 0,
        "http_statuses": {},
        "average_latency_seconds": None,
        "p95_latency_seconds": None,
        "error_rate": 0.0,
    }
    agent = {
        "status": "skipped",
        "reason": "AGENT_ENABLED=0",
        "iterations": 0,
        "http_statuses": {},
        "error_rate": 0.0,
    }

    monkeypatch.setattr(health_load_check, "_config_from_args", lambda: (config, False))
    monkeypatch.setattr(health_load_check, "check_database", lambda _config: calls.append("database") or database)
    monkeypatch.setattr(health_load_check, "check_site_health", lambda _config: calls.append("site") or site)
    monkeypatch.setattr(health_load_check, "run_agent_load", lambda _config: calls.append("agent") or agent)

    exit_code = health_load_check.main()
    output = capsys.readouterr().out

    assert exit_code == 1
    assert calls == ["database", "site", "agent"]
    assert "[1] Banco MySQL" in output
    assert "[2] Saúde do Site" in output
    assert "[3] Agente de IA" in output
    assert "AGENTE: INATIVO / PULADO" in output