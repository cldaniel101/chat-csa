#!/usr/bin/env python3
"""Verifica MySQL e executa uma carga HTTP pequena, somente após readiness."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from dotenv import load_dotenv

MAX_VUS = 5
MAX_ITERATIONS = 50
MAX_SITE_ITERATIONS = 20
MAX_SITE_ENDPOINTS = 10
TABLE_NAME = re.compile(r"^[A-Za-z0-9_]+$")


@dataclass(frozen=True)
class Config:
    mysql_host: str
    mysql_port: int
    mysql_database: str
    mysql_user: str
    mysql_password: str
    mysql_connect_timeout: int
    mysql_query_timeout: int
    expected_tables: tuple[str, ...]
    site_base_url: str
    site_endpoints: tuple[str, ...]
    site_iterations: int
    base_url: str
    health_endpoint: str
    agent_endpoint: str
    agent_enabled: bool
    timeout: float
    mode: str
    vus: int
    iterations: int
    delay_seconds: float
    ramp_up_seconds: float
    model: str
    message: str
    max_tokens: int
    report_json: str


def _csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _env_bool(name: str, default: bool = True) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} deve ser 0/1, true/false, yes/no ou on/off.")


def _env_config() -> dict[str, Any]:
    mode = os.getenv("LOAD_MODE", "smoke").strip().lower()
    default_vus, default_iterations = (1, 2) if mode == "smoke" else (2, 8)
    return {
        "mysql_host": os.getenv("MYSQL_HOST", "").strip(),
        "mysql_port": int(os.getenv("MYSQL_PORT", "3306")),
        "mysql_database": os.getenv("MYSQL_DATABASE", "").strip(),
        "mysql_user": os.getenv("MYSQL_USER", "").strip(),
        "mysql_password": os.getenv("MYSQL_PASSWORD", ""),
        "mysql_connect_timeout": int(os.getenv("MYSQL_CONNECT_TIMEOUT", "3")),
        "mysql_query_timeout": int(os.getenv("MYSQL_QUERY_TIMEOUT", "10")),
        "expected_tables": _csv(os.getenv("MYSQL_EXPECTED_TABLES", "")),
        "site_base_url": os.getenv("SITE_BASE_URL", "").strip().rstrip("/"),
        "site_endpoints": _csv(os.getenv("SITE_HEALTH_ENDPOINTS", "/")) or ("/",),
        "site_iterations": int(os.getenv("SITE_ITERATIONS", "3")),
        "base_url": os.getenv("AGENT_BASE_URL", os.getenv("LOAD_BASE_URL", "")).strip().rstrip("/"),
        "health_endpoint": os.getenv("AGENT_HEALTH_ENDPOINT", os.getenv("LOAD_HEALTH_ENDPOINT", "/health")).strip(),
        "agent_endpoint": os.getenv("AGENT_ENDPOINT", os.getenv("LOAD_AGENT_ENDPOINT", "/v1/chat/completions")).strip(),
        "agent_enabled": _env_bool("AGENT_ENABLED"),
        "timeout": float(os.getenv("LOAD_TIMEOUT_SECONDS", "15")),
        "mode": mode,
        "vus": int(os.getenv("LOAD_VUS", str(default_vus))),
        "iterations": int(os.getenv("LOAD_ITERATIONS", str(default_iterations))),
        "delay_seconds": float(os.getenv("LOAD_DELAY_SECONDS", "1.5")),
        "ramp_up_seconds": float(os.getenv("LOAD_RAMP_UP_SECONDS", "1")),
        "model": os.getenv("LOAD_MODEL", "chat-csa"),
        "message": os.getenv("LOAD_MESSAGE", "Resuma em uma frase como posso consultar documentos."),
        "max_tokens": int(os.getenv("LOAD_MAX_TOKENS", "32")),
        "report_json": os.getenv("LOAD_REPORT_JSON", "").strip(),
    }


def _validate_config(values: dict[str, Any]) -> Config:
    if values["mode"] not in {"smoke", "light"}:
        raise ValueError("LOAD_MODE deve ser 'smoke' ou 'light'.")
    if not 1 <= values["vus"] <= MAX_VUS:
        raise ValueError(f"LOAD_VUS deve ficar entre 1 e {MAX_VUS}.")
    if not 1 <= values["iterations"] <= MAX_ITERATIONS:
        raise ValueError(f"LOAD_ITERATIONS deve ficar entre 1 e {MAX_ITERATIONS}.")
    if not 1 <= values["max_tokens"] <= 128:
        raise ValueError("LOAD_MAX_TOKENS deve ficar entre 1 e 128.")
    if not 1 <= values["timeout"] <= 60:
        raise ValueError("LOAD_TIMEOUT_SECONDS deve ficar entre 1 e 60.")
    if not 1 <= values["site_iterations"] <= MAX_SITE_ITERATIONS:
        raise ValueError(f"SITE_ITERATIONS deve ficar entre 1 e {MAX_SITE_ITERATIONS}.")
    if not 1 <= len(values["site_endpoints"]) <= MAX_SITE_ENDPOINTS:
        raise ValueError(f"Configure entre 1 e {MAX_SITE_ENDPOINTS} rotas em SITE_HEALTH_ENDPOINTS.")
    if values["delay_seconds"] < 0 or values["ramp_up_seconds"] < 0:
        raise ValueError("Delays e ramp-up não podem ser negativos.")
    if values["mysql_port"] < 1 or values["mysql_port"] > 65535:
        raise ValueError("MYSQL_PORT inválida.")
    for table in values["expected_tables"]:
        if not TABLE_NAME.fullmatch(table):
            raise ValueError(f"Nome de tabela inválido em MYSQL_EXPECTED_TABLES: {table!r}.")
    return Config(**values)


def _parser(config: Config) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verifica MySQL, saúde do site e agente com carga limitada.")
    parser.add_argument("--mode", choices=("smoke", "light"), default=config.mode)
    parser.add_argument("--site-url", default=config.site_base_url)
    parser.add_argument("--site-endpoints", default=",".join(config.site_endpoints))
    parser.add_argument("--site-iterations", type=int, default=config.site_iterations)
    parser.add_argument("--agent-base-url", "--base-url", dest="base_url", default=config.base_url)
    parser.add_argument("--agent-health-endpoint", "--health-endpoint", dest="health_endpoint", default=config.health_endpoint)
    parser.add_argument("--agent-endpoint", default=config.agent_endpoint)
    parser.add_argument("--timeout", type=float, default=config.timeout)
    parser.add_argument("--vus", type=int, default=config.vus)
    parser.add_argument("--iterations", type=int, default=config.iterations)
    parser.add_argument("--delay", type=float, default=config.delay_seconds)
    parser.add_argument("--ramp-up", type=float, default=config.ramp_up_seconds)
    parser.add_argument("--skip-db", action="store_true", help="Pula a verificação MySQL.")
    parser.add_argument("--report-json", default=config.report_json)
    return parser


def _config_from_args() -> tuple[Config, bool]:
    load_dotenv()
    values = _env_config()
    initial = _validate_config(values)
    args = _parser(initial).parse_args()
    values.update(
        mode=args.mode,
        site_base_url=args.site_url.strip().rstrip("/"),
        site_endpoints=_csv(args.site_endpoints),
        site_iterations=args.site_iterations,
        base_url=args.base_url.strip().rstrip("/"),
        health_endpoint=args.health_endpoint.strip(),
        agent_endpoint=args.agent_endpoint.strip(),
        timeout=args.timeout,
        vus=args.vus,
        iterations=args.iterations,
        delay_seconds=args.delay,
        ramp_up_seconds=args.ramp_up,
        report_json=args.report_json.strip(),
    )
    if "LOAD_VUS" not in os.environ and "--vus" not in sys.argv:
        values["vus"] = 1 if args.mode == "smoke" else 2
    if "LOAD_ITERATIONS" not in os.environ and "--iterations" not in sys.argv:
        values["iterations"] = 2 if args.mode == "smoke" else 8
    return _validate_config(values), args.skip_db


def check_database(config: Config) -> dict[str, Any]:
    """Executa somente consultas de leitura e conta as tabelas esperadas."""
    result: dict[str, Any] = {
        "status": "failed",
        "database": config.mysql_database,
        "tables": [],
        "counts": {},
        "warnings": [],
    }
    required = (config.mysql_host, config.mysql_database, config.mysql_user, config.mysql_password)
    if not all(required):
        result["message"] = "Configure MYSQL_HOST, MYSQL_DATABASE, MYSQL_USER e MYSQL_PASSWORD no .env local."
        return result
    if not config.expected_tables:
        result["message"] = "Defina MYSQL_EXPECTED_TABLES para limitar contagens às tabelas críticas esperadas."
        return result

    try:
        import pymysql

        connection = pymysql.connect(
            host=config.mysql_host,
            port=config.mysql_port,
            user=config.mysql_user,
            password=config.mysql_password,
            database=config.mysql_database,
            connect_timeout=config.mysql_connect_timeout,
            read_timeout=config.mysql_query_timeout,
            write_timeout=config.mysql_query_timeout,
            charset="utf8mb4",
        )
    except Exception as exc:  # noqa: BLE001 - erro resumido para não expor detalhes de conexão
        result["message"] = f"Falha de conexão MySQL ({type(exc).__name__}); detalhes omitidos."
        return result

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            health = cursor.fetchone()
            if not health or health[0] != 1:
                result["message"] = "MySQL conectou, mas SELECT 1 falhou."
                return result
            cursor.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
                (config.mysql_database,),
            )
            tables = [row[0] for row in cursor.fetchall()]
            result["tables"] = tables
            if not tables:
                result["warnings"].append("Nenhuma tabela encontrada no schema.")
            missing = sorted(set(config.expected_tables) - set(tables))
            if missing:
                result["warnings"].append(f"Tabelas críticas ausentes: {', '.join(missing)}")
            for table in config.expected_tables:
                if table not in tables:
                    continue
                cursor.execute(f"SELECT COUNT(*) FROM `{table}`")
                count = int(cursor.fetchone()[0])
                result["counts"][table] = count
                if count == 0:
                    result["warnings"].append(f"Tabela crítica vazia: {table}")
        result["status"] = "ok" if not result["warnings"] else "warning"
    except Exception as exc:  # noqa: BLE001 - não imprime SQL, dados de linha ou conexão
        result["message"] = f"Falha na consulta MySQL ({type(exc).__name__}); detalhes omitidos."
    finally:
        connection.close()
    return result


def _health_is_ready(response: httpx.Response) -> tuple[bool, str]:
    if response.status_code != 200:
        return False, f"healthcheck respondeu HTTP {response.status_code}"
    try:
        payload = response.json()
    except ValueError:
        return False, "healthcheck não retornou JSON"
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return False, "healthcheck não informou status ok"
    llm = payload.get("llm")
    if isinstance(llm, dict) and llm.get("configured") is False:
        return False, "agente/LLM não configurado"
    return True, "healthcheck saudável"


def _probe_agent(client: httpx.Client, config: Config) -> tuple[bool, str]:
    if not config.base_url:
        return False, "LOAD_BASE_URL não definida; teste do agente ignorado"
    health_url = urljoin(f"{config.base_url}/", config.health_endpoint.lstrip("/"))
    try:
        response = client.get(health_url, timeout=config.timeout)
    except httpx.HTTPError as exc:
        return False, f"healthcheck indisponível ({type(exc).__name__}); carga ignorada"
    return _health_is_ready(response)


def check_site_health(config: Config, client_factory: Any = httpx.Client) -> dict[str, Any]:
    """Confere rotas públicas sem depender do agente e com iterações limitadas."""
    summary: dict[str, Any] = {
        "status": "skipped",
        "reason": "",
        "iterations": 0,
        "http_statuses": {},
        "average_latency_seconds": None,
        "p95_latency_seconds": None,
        "error_rate": 0.0,
    }
    if not config.site_base_url:
        summary["reason"] = "SITE_BASE_URL não definida"
        return summary

    urls = [
        endpoint if endpoint.startswith(("http://", "https://")) else urljoin(
            f"{config.site_base_url}/", endpoint.lstrip("/")
        )
        for endpoint in config.site_endpoints
    ]
    results: list[dict[str, Any]] = []
    try:
        with client_factory(timeout=config.timeout, follow_redirects=True) as client:
            for index in range(config.site_iterations):
                if index:
                    time.sleep(config.delay_seconds)
                started = time.monotonic()
                try:
                    response = client.get(urls[index % len(urls)], timeout=config.timeout)
                    status = response.status_code
                    error = None if 200 <= status < 300 else f"HTTP {status}"
                except httpx.HTTPError as exc:
                    status = None
                    error = type(exc).__name__
                results.append({"status": status, "latency_seconds": time.monotonic() - started, "error": error})
    except httpx.HTTPError as exc:
        summary["reason"] = f"checagem do site indisponível ({type(exc).__name__})"
        return summary

    latencies = [item["latency_seconds"] for item in results]
    ordered_latencies = sorted(latencies)
    statuses: dict[str, int] = {}
    errors = 0
    for item in results:
        status = str(item["status"] or "no-response")
        statuses[status] = statuses.get(status, 0) + 1
        errors += item["error"] is not None
    p95_index = max(0, math.ceil(0.95 * len(ordered_latencies)) - 1)
    summary.update(
        status="ok" if errors == 0 else "failed",
        reason=f"rotas verificadas: {', '.join(config.site_endpoints)}",
        iterations=len(results),
        http_statuses=statuses,
        average_latency_seconds=statistics.fmean(latencies),
        p95_latency_seconds=ordered_latencies[p95_index],
        error_rate=errors / len(results),
    )
    return summary


def _one_request(config: Config, start_at: float, client_factory: Any = httpx.Client) -> dict[str, Any]:
    wait = start_at - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    endpoint = urljoin(f"{config.base_url}/", config.agent_endpoint.lstrip("/"))
    payload = {
        "model": config.model,
        "stream": True,
        "max_tokens": config.max_tokens,
        "messages": [{"role": "user", "content": config.message[:240]}],
    }
    began = time.monotonic()
    first_event: float | None = None
    status: int | None = None
    error: str | None = None
    try:
        with client_factory(timeout=config.timeout) as client:
            with client.stream("POST", endpoint, json=payload) as response:
                status = response.status_code
                if status < 200 or status >= 300:
                    error = f"HTTP {status}"
                else:
                    for line in response.iter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            event = json.loads(data)
                        except ValueError:
                            continue
                        if event.get("error"):
                            error = "agente retornou erro no stream"
                            break
                        choices = event.get("choices") or []
                        delta = choices[0].get("delta", {}) if choices else {}
                        content = delta.get("content") if isinstance(delta, dict) else None
                        if isinstance(content, str) and content:
                            first_event = time.monotonic() - began
                            break
                    if first_event is None:
                        error = error or "stream sem token de conteúdo"
    except httpx.HTTPError as exc:
        error = type(exc).__name__
    elapsed = time.monotonic() - began
    return {"status": status, "latency_seconds": elapsed, "ttft_seconds": first_event, "error": error}


def run_agent_load(config: Config, client_factory: Any = httpx.Client) -> dict[str, Any]:
    """Sonda readiness e executa no máximo o número total de iterações configurado."""
    summary: dict[str, Any] = {
        "status": "skipped",
        "reason": "",
        "mode": config.mode,
        "requested_vus": config.vus,
        "iterations": 0,
        "http_statuses": {},
        "average_latency_seconds": None,
        "p95_latency_seconds": None,
        "average_ttft_seconds": None,
        "error_rate": 0.0,
    }
    if not config.agent_enabled:
        summary["reason"] = "AGENT_ENABLED=0"
        return summary
    if not config.base_url:
        summary["reason"] = "AGENT_BASE_URL não definida"
        return summary
    try:
        with client_factory(timeout=config.timeout) as client:
            ready, reason = _probe_agent(client, config)
    except httpx.HTTPError as exc:
        ready, reason = False, f"healthcheck indisponível ({type(exc).__name__})"
    if not ready:
        summary["reason"] = reason
        return summary

    summary["reason"] = reason
    workers = min(config.vus, config.iterations)
    counts = [config.iterations // workers] * workers
    for index in range(config.iterations % workers):
        counts[index] += 1
    ramp_origin = time.monotonic()
    results: list[dict[str, Any]] = []

    def run_user(user_index: int, request_count: int) -> list[dict[str, Any]]:
        first_start = ramp_origin + (config.ramp_up_seconds * user_index / max(workers - 1, 1))
        user_results = []
        for request_index in range(request_count):
            scheduled = first_start + request_index * config.delay_seconds
            user_results.append(_one_request(config, scheduled, client_factory=client_factory))
        return user_results

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_user, index, count) for index, count in enumerate(counts)]
        for future in as_completed(futures):
            results.extend(future.result())

    latencies = [item["latency_seconds"] for item in results]
    ttfts = [item["ttft_seconds"] for item in results if item["ttft_seconds"] is not None]
    statuses: dict[str, int] = {}
    errors = 0
    for item in results:
        status = str(item["status"] or "no-response")
        statuses[status] = statuses.get(status, 0) + 1
        errors += item["error"] is not None
    sorted_latencies = sorted(latencies)
    p95_index = max(0, math.ceil(0.95 * len(sorted_latencies)) - 1)
    summary.update(
        status="ok" if errors == 0 else "failed",
        iterations=len(results),
        http_statuses=statuses,
        average_latency_seconds=statistics.fmean(latencies) if latencies else None,
        p95_latency_seconds=sorted_latencies[p95_index] if sorted_latencies else None,
        average_ttft_seconds=statistics.fmean(ttfts) if ttfts else None,
        error_rate=errors / len(results) if results else 0.0,
    )
    return summary


def _print_report(
    database: dict[str, Any] | None,
    site: dict[str, Any],
    agent: dict[str, Any],
) -> None:
    print("[1] Banco MySQL")
    if database is None:
        print("MySQL: ignorado (--skip-db)")
    else:
        print(f"MySQL: {database['status']}" + (f" - {database['message']}" if database.get("message") else ""))
        print(f"Tabelas encontradas: {', '.join(database['tables']) or '(nenhuma)'}")
        for table, count in database["counts"].items():
            print(f"  {table}: {count} linha(s)")
        for warning in database["warnings"]:
            print(f"[aviso] {warning}")
    print("[2] Saúde do Site")
    print(f"SITE: {site['status']} - {site['reason']}")
    if site["iterations"]:
        print(f"  requisições: {site['iterations']} | HTTP: {site['http_statuses']} | erro: {site['error_rate']:.1%}")
        print(f"  latência média/p95: {site['average_latency_seconds']:.3f}s / {site['p95_latency_seconds']:.3f}s")
    print("[3] Agente de IA")
    if agent["status"] == "skipped":
        print(f"AGENTE: INATIVO / PULADO - {agent['reason']}")
    else:
        print(f"AGENTE: {agent['status'].upper()} - {agent['reason']}")
    if agent["iterations"]:
        print(f"  requisições: {agent['iterations']} | HTTP: {agent['http_statuses']} | erro: {agent['error_rate']:.1%}")
        print(f"  latência média/p95: {agent['average_latency_seconds']:.3f}s / {agent['p95_latency_seconds']:.3f}s")
        if agent["average_ttft_seconds"] is not None:
            print(f"  TTFT médio: {agent['average_ttft_seconds']:.3f}s")


def main() -> int:
    try:
        config, skip_db = _config_from_args()
    except (ValueError, TypeError) as exc:
        print(f"Configuração inválida: {exc}", file=sys.stderr)
        return 2
    database = None if skip_db else check_database(config)
    site = check_site_health(config)
    agent = run_agent_load(config)
    _print_report(database, site, agent)
    report = {"database": database, "site": site, "agent": agent}
    if config.report_json:
        report_path = Path(config.report_json)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Relatório JSON: {report_path}")
    db_failed = database is not None and database["status"] != "ok"
    site_failed = site["status"] == "failed"
    agent_failed = agent["status"] == "failed"
    return 1 if db_failed or site_failed or agent_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())