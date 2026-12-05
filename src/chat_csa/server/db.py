"""Camada isolada de acesso ao MySQL para o painel administrativo.

Usa exclusivamente as variáveis ``MYSQL_HOST``, ``MYSQL_PORT``,
``MYSQL_DATABASE``, ``MYSQL_USER`` e ``MYSQL_PASSWORD`` para evitar colisão com
outros projetos no mesmo ambiente. O schema é provisionado pelos scripts em
``sql/``: a aplicação não tenta criar tabelas, pois o usuário de runtime pode
ter apenas permissões de leitura e escrita. Quando a configuração está ausente
ou o banco fica indisponível, lança ``DatabaseUnavailableError`` para permitir
fallback gracioso nos chamadores.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_CONNECT_TIMEOUT = 3
_REQUIRED_ENV_VARS = (
    "MYSQL_HOST",
    "MYSQL_PORT",
    "MYSQL_DATABASE",
    "MYSQL_USER",
    "MYSQL_PASSWORD",
)


@dataclass(frozen=True)
class DatabaseSettings:
    """Configuração validada da conexão MySQL, sem representação textual com segredos."""

    host: str
    port: int
    database: str
    user: str
    password: str
    ssl_ca: str | None


class DatabaseUnavailableError(RuntimeError):
    """Indica que o MySQL não está configurado ou está temporariamente indisponível."""


def _missing_env_vars() -> list[str]:
    return [name for name in _REQUIRED_ENV_VARS if not os.getenv(name, "").strip()]


def is_database_configured() -> bool:
    """Informa se todas as variáveis exclusivas da conexão MySQL estão preenchidas."""
    return not _missing_env_vars()


def _connect_timeout() -> int:
    raw = os.getenv("MYSQL_CONNECT_TIMEOUT", "").strip()
    if not raw:
        return _DEFAULT_CONNECT_TIMEOUT
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_CONNECT_TIMEOUT
    return max(1, min(value, 30))


def _query_timeout() -> int:
    raw = os.getenv("MYSQL_QUERY_TIMEOUT", "").strip()
    if not raw:
        return 10
    try:
        value = int(raw)
    except ValueError:
        return 10
    return max(1, min(value, 60))


def _get_settings() -> DatabaseSettings:
    missing = _missing_env_vars()
    if missing:
        raise DatabaseUnavailableError(
            "Configuração MySQL incompleta; variáveis ausentes: " + ", ".join(missing) + "."
        )

    raw_port = os.environ["MYSQL_PORT"].strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise DatabaseUnavailableError("MYSQL_PORT deve ser um número inteiro.") from exc
    if not 1 <= port <= 65535:
        raise DatabaseUnavailableError("MYSQL_PORT deve estar entre 1 e 65535.")

    return DatabaseSettings(
        host=os.environ["MYSQL_HOST"].strip(),
        port=port,
        database=os.environ["MYSQL_DATABASE"].strip(),
        user=os.environ["MYSQL_USER"].strip(),
        password=os.environ["MYSQL_PASSWORD"],
        ssl_ca=os.getenv("MYSQL_SSL_CA", "").strip() or None,
    )


def _open_connection(settings: DatabaseSettings) -> Any:
    """Abre conexão PyMySQL com linhas em dict, sessão UTC e timeout curto."""
    try:
        import pymysql
        from pymysql.cursors import DictCursor
    except ImportError as exc:  # pragma: no cover - driver não instalado
        raise DatabaseUnavailableError("Driver MySQL (PyMySQL) não instalado.") from exc

    options: dict[str, Any] = {
        "host": settings.host,
        "port": settings.port,
        "database": settings.database,
        "user": settings.user,
        "password": settings.password,
        "charset": "utf8mb4",
        "cursorclass": DictCursor,
        "autocommit": False,
        "connect_timeout": _connect_timeout(),
        "read_timeout": _query_timeout(),
        "write_timeout": _query_timeout(),
        "init_command": "SET time_zone = '+00:00'",
    }
    if settings.ssl_ca:
        options.update(
            ssl_ca=settings.ssl_ca,
            ssl_verify_cert=True,
            ssl_verify_identity=True,
        )
    return pymysql.connect(**options)


def _is_operational_driver_error(exc: Exception) -> bool:
    """Distingue indisponibilidade de erros SQL, como violação de unicidade."""
    return type(exc).__module__.startswith("pymysql") and type(exc).__name__ in {
        "OperationalError",
        "InterfaceError",
    }


@contextmanager
def get_connection() -> Iterator[Any]:
    """Abre uma conexão MySQL transacional pronta para uso.

    Converte somente erros operacionais de conexão/interface em
    ``DatabaseUnavailableError``. Erros de integridade e de SQL continuam
    visíveis aos chamadores para preservar respostas como HTTP 400 e evitar que
    bugs sejam mascarados pelo fallback.
    """
    settings = _get_settings()
    conn: Any = None
    try:
        conn = _open_connection(settings)
    except DatabaseUnavailableError:
        raise
    except Exception as exc:
        logger.warning(
            "MySQL indisponível ao abrir conexão administrativa (%s); ativando fallback.",
            type(exc).__name__,
        )
        raise DatabaseUnavailableError("MySQL temporariamente indisponível.") from exc

    try:
        yield conn
        conn.commit()
    except DatabaseUnavailableError:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        if _is_operational_driver_error(exc):
            logger.warning(
                "Erro operacional no MySQL (%s); ativando fallback.",
                type(exc).__name__,
            )
            raise DatabaseUnavailableError("MySQL temporariamente indisponível.") from exc
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass
