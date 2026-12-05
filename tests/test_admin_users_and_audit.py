"""Testes de gerenciamento de usuários, proteção do superusuário, auditoria e MySQL."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pymysql.err import OperationalError

from chat_csa.kb import KBSettings, KnowledgeBase, _LocalBackend, reset_kb
from chat_csa.server import audit as audit_store
from chat_csa.server import auth as auth_store
from chat_csa.server import db, kb_api
from chat_csa.server.app import create_app


@pytest.fixture(autouse=True)
def _clean_admin_state(monkeypatch):
    """Garante isolamento entre testes, sem configuração de banco ou logs residuais."""
    for name in (
        "MYSQL_HOST",
        "MYSQL_PORT",
        "MYSQL_DATABASE",
        "MYSQL_USER",
        "MYSQL_PASSWORD",
        "MYSQL_CONNECT_TIMEOUT",
        "CHAT_CSA_DATABASE_URL",
        "DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    audit_store.clear_fallback_audit_logs()
    yield
    audit_store.clear_fallback_audit_logs()
    reset_kb()


def _set_mysql_env(monkeypatch) -> None:
    """Configura valores fictícios sem depender de credenciais ou rede reais."""
    monkeypatch.setenv("MYSQL_HOST", "mysql.teste.local")
    monkeypatch.setenv("MYSQL_PORT", "3306")
    monkeypatch.setenv("MYSQL_DATABASE", "chat_csa_teste")
    monkeypatch.setenv("MYSQL_USER", "usuario-teste")
    monkeypatch.setenv("MYSQL_PASSWORD", "senha-ficticia-de-teste")


def _login(client: TestClient, username: str, password: str) -> dict[str, Any]:
    res = client.post("/auth/login", json={"username": username, "password": password})
    return {"status": res.status_code, "body": res.json()}


def _auth_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    res = _login(client, username, password)
    assert res["status"] == 200, res
    return {"Authorization": f"Bearer {res['body']['access_token']}"}


def _setup_local_kb(tmp_path: Path) -> Path:
    kb_dir = tmp_path / "kb_data"
    kb_dir.mkdir(parents=True, exist_ok=True)
    (kb_dir / ".okf" / "template").mkdir(parents=True, exist_ok=True)
    (kb_dir / ".okf" / "template" / "content.md").write_text(
        "---\n"
        "type: Documento\n"
        'title: "<titulo>"\n'
        'description: "<resumo>"\n'
        'resource: "<url>"\n'
        'url: "<url>"\n'
        'source_page: "<url>"\n'
        "tags: [geral]\n"
        'timestamp: "<AAAA-MM-DD>"\n'
        "---\n\n# <Titulo>\n",
        encoding="utf-8",
    )
    (kb_dir / "index.md").write_text("# Base\n\n## Editais\n\n", encoding="utf-8")
    (kb_dir / "editais").mkdir(parents=True, exist_ok=True)
    (kb_dir / "editais" / "edital1.md").write_text("# Edital 1\n", encoding="utf-8")
    (kb_dir / "editais" / "edital2.md").write_text("# Edital 2\n", encoding="utf-8")

    settings = KBSettings(backend="local", local_path=kb_dir, root="", cache_ttl=0)
    kb = KnowledgeBase(settings=settings, backend=_LocalBackend(settings))
    import chat_csa.kb as kb_module

    kb_module._kb = kb
    return kb_dir


# ---------------------------------------------------------------------------
# Simulador leve de MySQL para validar queries SQL reais e persistência
# ---------------------------------------------------------------------------


class _FakeUniqueViolation(Exception):
    def __init__(self, _message: str = "") -> None:
        super().__init__(1062, "Duplicate entry for key 'uq_chat_csa_admin_users_username'")


class _FakeMySQLState:
    def __init__(self) -> None:
        self.queries: list[str] = []
        self.users: dict[str, dict[str, Any]] = {}
        self.audit_logs: list[dict[str, Any]] = []
        self.audit_seq = 0
        self.audit_available = True


class _FakeCursor:
    def __init__(self, state: _FakeMySQLState) -> None:
        self._state = state
        self._rows: list[dict[str, Any]] = []
        self.rowcount = -1
        self.lastrowid = 0

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        sql = " ".join(query.strip().split())
        self._rows = []
        self.rowcount = -1
        self.lastrowid = 0
        self._state.queries.append(sql)

        assert not sql.startswith("CREATE TABLE"), "A aplicação não deve criar tabelas em runtime"

        if "chat_csa_audit_logs" in sql and not self._state.audit_available:
            raise RuntimeError("chat_csa_audit_logs não existe")

        if sql.startswith("INSERT INTO chat_csa_admin_users"):
            uid, username, password_hash, role, created_by = params
            if any(u["username"] == username for u in self._state.users.values()):
                raise _FakeUniqueViolation("duplicate key value violates unique constraint")
            now = datetime.now(timezone.utc)
            row = {
                "id": uid,
                "username": username,
                "password_hash": password_hash,
                "role": role,
                "is_superadmin": False,
                "is_active": True,
                "token_version": 1,
                "created_at": now,
                "updated_at": now,
                "created_by": created_by,
            }
            self._state.users[uid] = row
            self.rowcount = 1
            return

        if sql.startswith("SELECT") and "FROM chat_csa_admin_users" in sql and "WHERE username = %s" in sql:
            username = params[0]
            match = next((dict(u) for u in self._state.users.values() if u["username"] == username), None)
            self._rows = [match] if match else []
            self.rowcount = len(self._rows)
            return

        if sql.startswith("SELECT") and "FROM chat_csa_admin_users" in sql and "WHERE id = %s" in sql:
            uid = params[0]
            match = self._state.users.get(uid)
            self._rows = [dict(match)] if match else []
            self.rowcount = len(self._rows)
            return

        if sql.startswith("SELECT") and "FROM chat_csa_admin_users" in sql and "ORDER BY" in sql:
            self._rows = [
                dict(u)
                for u in sorted(
                    self._state.users.values(),
                    key=lambda item: (item["created_at"], item["username"]),
                )
            ]
            self.rowcount = len(self._rows)
            return

        if sql.startswith("UPDATE chat_csa_admin_users"):
            new_username, new_hash, new_role, new_active, new_ver, uid = params
            target = self._state.users.get(uid)
            if not target or target["is_superadmin"]:
                self.rowcount = 0
                return
            if any(u["username"] == new_username and u["id"] != uid for u in self._state.users.values()):
                raise _FakeUniqueViolation("duplicate key value violates unique constraint")
            target.update(
                {
                    "username": new_username,
                    "password_hash": new_hash,
                    "role": new_role,
                    "is_active": new_active,
                    "token_version": new_ver,
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            self.rowcount = 1
            return

        if sql.startswith("DELETE FROM chat_csa_admin_users"):
            uid = params[0]
            target = self._state.users.get(uid)
            if not target or target["is_superadmin"]:
                self.rowcount = 0
                return
            del self._state.users[uid]
            self.rowcount = 1
            return

        if sql.startswith("INSERT INTO chat_csa_audit_logs"):
            user_id, username, user_role, action, resource_type, resource_id, details_json = params
            self._state.audit_seq += 1
            row = {
                "id": self._state.audit_seq,
                "user_id": user_id,
                "username": username,
                "user_role": user_role,
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "details": json.loads(details_json),
                "created_at": datetime.now(timezone.utc),
            }
            self._state.audit_logs.append(row)
            self.rowcount = 1
            self.lastrowid = row["id"]
            return

        if "FROM chat_csa_audit_logs" in sql and "WHERE id = %s" in sql:
            event_id = params[0]
            match = next((entry for entry in self._state.audit_logs if entry["id"] == event_id), None)
            self._rows = [dict(match)] if match else []
            self.rowcount = len(self._rows)
            return

        if "FROM chat_csa_audit_logs" in sql:
            idx = 0
            action_filter = None
            user_filter = None
            resource_filter = None
            if "action = %s" in sql:
                action_filter = params[idx]
                idx += 1
            if "user_id = %s" in sql:
                user_filter = params[idx]
                idx += 1
            if "resource_type = %s" in sql:
                resource_filter = params[idx]
                idx += 1
            limit = int(params[idx])
            offset = int(params[idx + 1])

            filtered = [
                dict(entry)
                for entry in reversed(self._state.audit_logs)
                if (not action_filter or entry["action"] == action_filter)
                and (not user_filter or entry["user_id"] == user_filter)
                and (not resource_filter or entry["resource_type"] == resource_filter)
            ]
            self._rows = filtered[offset : offset + limit]
            self.rowcount = len(self._rows)
            return

        raise AssertionError(f"SQL não esperado no simulador: {sql}")

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeConnection:
    def __init__(self, state: _FakeMySQLState) -> None:
        self._state = state
        self.committed = False
        self.closed = False
        self.rolled_back = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._state)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Login multiusuário, RBAC e proteção do superusuário
# ---------------------------------------------------------------------------


def test_multi_user_login_and_strict_superadmin_permissions():
    client = TestClient(create_app(".consumer"))

    # Login do superusuário principal
    super_login = _login(client, "admin-teste", "senha-ficticia-de-teste")
    assert super_login["status"] == 200
    assert super_login["body"]["user"]["is_superadmin"] is True
    assert super_login["body"]["user"]["role"] == "admin"
    super_headers = {"Authorization": f"Bearer {super_login['body']['access_token']}"}

    # Superusuário cria um admin secundário e um editor comum
    res_admin = client.post(
        "/admin/users",
        json={"username": "admin-secundario", "password": "senha-admin-secundario-01", "role": "admin"},
        headers=super_headers,
    )
    assert res_admin.status_code == 200
    admin_user = res_admin.json()
    assert admin_user["role"] == "admin"
    assert admin_user["is_superadmin"] is False

    res_editor = client.post(
        "/admin/users",
        json={"username": "editor-maria", "password": "senha-editor-maria-01", "role": "editor"},
        headers=super_headers,
    )
    assert res_editor.status_code == 200
    editor_user = res_editor.json()
    assert editor_user["role"] == "editor"
    assert editor_user["is_superadmin"] is False

    # Ambos os usuários secundários conseguem logar e consultar /auth/me
    admin_sec_headers = _auth_headers(client, "admin-secundario", "senha-admin-secundario-01")
    editor_headers = _auth_headers(client, "editor-maria", "senha-editor-maria-01")

    me_admin = client.get("/auth/me", headers=admin_sec_headers)
    assert me_admin.status_code == 200
    assert me_admin.json()["user"]["username"] == "admin-secundario"

    me_editor = client.get("/auth/me", headers=editor_headers)
    assert me_editor.status_code == 200
    assert me_editor.json()["user"]["username"] == "editor-maria"

    # Usuários secundários (tanto admin quanto editor) NÃO podem gerenciar usuários -> 403
    for non_super_headers in (admin_sec_headers, editor_headers):
        assert client.get("/admin/users", headers=non_super_headers).status_code == 403
        assert (
            client.post(
                "/admin/users",
                json={"username": "intruso", "password": "senha-ficticia-intruso", "role": "editor"},
                headers=non_super_headers,
            ).status_code
            == 403
        )
        assert (
            client.put(
                f"/admin/users/{editor_user['id']}",
                json={"role": "admin"},
                headers=non_super_headers,
            ).status_code
            == 403
        )
        assert client.delete(f"/admin/users/{editor_user['id']}", headers=non_super_headers).status_code == 403
        assert client.delete("/admin/users/env-admin", headers=non_super_headers).status_code == 403

    # Auditoria: editor recebe 403; admin secundário e superusuário podem consultar
    assert client.get("/admin/audit", headers=editor_headers).status_code == 403
    assert client.get("/admin/audit", headers=admin_sec_headers).status_code == 200
    assert client.get("/admin/audit", headers=super_headers).status_code == 200


def test_superadmin_cannot_be_deleted_deactivated_downgraded_or_cloned():
    client = TestClient(create_app(".consumer"))
    super_headers = _auth_headers(client, "admin-teste", "senha-ficticia-de-teste")

    # Superusuário não pode remover a si mesmo nem o env-admin
    assert client.delete("/admin/users/env-admin", headers=super_headers).status_code == 403

    # Superusuário não pode rebaixar ou desativar o env-admin
    assert client.put("/admin/users/env-admin", json={"role": "editor"}, headers=super_headers).status_code == 403
    assert client.put("/admin/users/env-admin", json={"is_active": False}, headers=super_headers).status_code == 403
    assert (
        client.put("/admin/users/env-admin", json={"password": "nova-senha-muito-longa"}, headers=super_headers).status_code
        == 403
    )

    # Não é permitido criar outro superusuário pela API
    assert (
        client.post(
            "/admin/users",
            json={
                "username": "clone-super",
                "password": "senha-clone-super-01",
                "role": "admin",
                "is_superadmin": True,
            },
            headers=super_headers,
        ).status_code
        == 403
    )

    # Não é permitido promover usuário comum para superusuário
    created = client.post(
        "/admin/users",
        json={"username": "operador-joao", "password": "senha-operador-joao-01", "role": "editor"},
        headers=super_headers,
    ).json()
    assert (
        client.put(
            f"/admin/users/{created['id']}",
            json={"is_superadmin": True},
            headers=super_headers,
        ).status_code
        == 403
    )


def test_deactivated_user_loses_session_and_cannot_login():
    client = TestClient(create_app(".consumer"))
    super_headers = _auth_headers(client, "admin-teste", "senha-ficticia-de-teste")

    created = client.post(
        "/admin/users",
        json={"username": "editor-temp", "password": "senha-editor-temp-01", "role": "editor"},
        headers=super_headers,
    ).json()
    editor_headers = _auth_headers(client, "editor-temp", "senha-editor-temp-01")
    assert client.get("/auth/me", headers=editor_headers).status_code == 200

    # Superusuário desativa o usuário
    upd = client.put(
        f"/admin/users/{created['id']}",
        json={"is_active": False},
        headers=super_headers,
    )
    assert upd.status_code == 200
    assert upd.json()["is_active"] is False

    # Token antigo é invalidado e novo login é recusado
    assert client.get("/auth/me", headers=editor_headers).status_code == 401
    assert _login(client, "editor-temp", "senha-editor-temp-01")["status"] == 401


# ---------------------------------------------------------------------------
# 2. Auditoria obrigatória de upload, exclusão e mutações de arquivos e usuários
# ---------------------------------------------------------------------------


def test_audit_records_file_upload_delete_and_user_operations_with_author(tmp_path: Path, monkeypatch):
    _setup_local_kb(tmp_path)
    monkeypatch.setattr(kb_api, "default_model_call", lambda: (lambda prompt, images: "# Conteúdo"))

    client = TestClient(create_app(".consumer"))
    super_headers = _auth_headers(client, "admin-teste", "senha-ficticia-de-teste")

    # Cria usuário secundário (editor) e faz login com ele
    editor = client.post(
        "/admin/users",
        json={"username": "curadora-ana", "password": "senha-curadora-ana-01", "role": "editor"},
        headers=super_headers,
    ).json()
    editor_headers = _auth_headers(client, "curadora-ana", "senha-curadora-ana-01")

    # 1) Upload de arquivo realizado pela usuária secundária
    upload_res = client.post(
        "/kb/upload",
        files=[("files", ("editais/Edital 2027.txt", b"Texto do edital 2027", "text/plain"))],
        data={"message": "upload edital 2027"},
        headers=editor_headers,
    )
    assert upload_res.status_code == 200
    assert upload_res.json()["ok"] is True

    # 2) Edição direta e exclusão para lixeira feitas pela usuária secundária
    edit_res = client.put(
        "/kb/file",
        json={"path": "editais/edital1.md", "content": "# Edital 1 Revisado"},
        headers=editor_headers,
    )
    assert edit_res.status_code == 200

    soft_del = client.delete("/kb/file?path=editais/edital1.md", headers=editor_headers)
    assert soft_del.status_code == 200

    # 3) Exclusão permanente feita pelo superusuário
    perm_del = client.delete("/kb/file?path=editais/edital2.md&permanent=true", headers=super_headers)
    assert perm_del.status_code == 200

    # 4) Remoção do usuário secundário feita pelo superusuário
    del_user = client.delete(f"/admin/users/{editor['id']}", headers=super_headers)
    assert del_user.status_code == 200

    # Consulta logs de auditoria
    audit_res = client.get("/admin/audit?limit=50", headers=super_headers)
    assert audit_res.status_code == 200
    logs = audit_res.json()["logs"]

    # Valida registro explícito de upload com autora = curadora-ana
    upload_logs = [entry for entry in logs if entry["action"] == "kb.file.upload"]
    assert len(upload_logs) == 1
    assert upload_logs[0]["user_id"] == editor["id"]
    assert upload_logs[0]["username"] == "curadora-ana"
    assert upload_logs[0]["resource_type"] == "kb_file"
    assert upload_logs[0]["resource_id"] == "editais/Edital 2027.txt"
    assert upload_logs[0]["details"]["file_name"] == "editais/Edital 2027.txt"
    assert upload_logs[0]["timestamp"]

    # Valida registro explícito de exclusão (soft delete) com autora = curadora-ana
    soft_del_logs = [entry for entry in logs if entry["action"] == "kb.file.delete"]
    assert len(soft_del_logs) == 1
    assert soft_del_logs[0]["username"] == "curadora-ana"
    assert soft_del_logs[0]["resource_id"] == "editais/edital1.md"
    assert soft_del_logs[0]["details"]["trashed"] is True

    # Valida registro explícito de exclusão permanente com autor = admin-teste
    perm_del_logs = [entry for entry in logs if entry["action"] == "kb.file.delete_permanent"]
    assert len(perm_del_logs) == 1
    assert perm_del_logs[0]["username"] == "admin-teste"
    assert perm_del_logs[0]["resource_id"] == "editais/edital2.md"
    assert perm_del_logs[0]["details"]["permanent"] is True

    # Valida que filtro por action e user_id funciona
    filtered = client.get(
        f"/admin/audit?action=kb.file.upload&user_id={editor['id']}",
        headers=super_headers,
    )
    assert filtered.status_code == 200
    assert len(filtered.json()["logs"]) == 1

    # Valida criação e remoção de usuário auditadas (sem vazar senha nos detalhes)
    user_create_logs = [entry for entry in logs if entry["action"] == "user.create"]
    assert len(user_create_logs) == 1
    assert user_create_logs[0]["username"] == "admin-teste"
    assert "password" not in json.dumps(user_create_logs[0]["details"])

    user_delete_logs = [entry for entry in logs if entry["action"] == "user.delete"]
    assert len(user_delete_logs) == 1
    assert user_delete_logs[0]["resource_id"] == editor["id"]


# ---------------------------------------------------------------------------
# 3. Configuração MySQL, SQL idempotente, persistência e fallback gracioso
# ---------------------------------------------------------------------------


def test_database_config_uses_exclusively_mysql_env_and_validates_missing_values(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://outro-projeto:segredo@localhost:5432/outro")
    monkeypatch.setenv("CHAT_CSA_DATABASE_URL", "postgresql://csa:segredo@localhost:5432/csa")
    assert db.is_database_configured() is False

    monkeypatch.setenv("MYSQL_HOST", "mysql.teste.local")
    assert db.is_database_configured() is False
    with pytest.raises(db.DatabaseUnavailableError, match="MYSQL_PORT"):
        db._get_settings()

    _set_mysql_env(monkeypatch)
    assert db.is_database_configured() is True
    settings = db._get_settings()
    assert settings.host == "mysql.teste.local"
    assert settings.port == 3306

    monkeypatch.setenv("MYSQL_PORT", "porta-invalida")
    with pytest.raises(db.DatabaseUnavailableError, match="MYSQL_PORT"):
        db._get_settings()


def test_mysql_migration_files_are_isolated_and_idempotent():
    sql_dir = Path(__file__).resolve().parents[1] / "sql"
    expected_tables = {
        "002_chat_csa_admin_users_mysql.sql": "chat_csa_admin_users",
        "003_chat_csa_audit_logs_mysql.sql": "chat_csa_audit_logs",
    }

    for filename, table in expected_tables.items():
        content = (sql_dir / filename).read_text(encoding="utf-8")
        assert f"CREATE TABLE IF NOT EXISTS {table}" in content
        assert "DROP TABLE" not in content.upper()
        assert "ALTER TABLE" not in content.upper()
        assert not any(line.lstrip().upper().startswith("INSERT INTO") for line in content.splitlines())


def test_mysql_persistence_flow_survives_reconfiguration(tmp_path: Path, monkeypatch):
    _setup_local_kb(tmp_path)
    fake_state = _FakeMySQLState()
    _set_mysql_env(monkeypatch)
    monkeypatch.setattr(db, "_open_connection", lambda settings: _FakeConnection(fake_state))

    client = TestClient(create_app(".consumer"))
    super_headers = _auth_headers(client, "admin-teste", "senha-ficticia-de-teste")

    # Cria usuário secundário sem RETURNING e rejeita duplicidade MySQL 1062.
    payload = {"username": "editor-mysql", "password": "senha-editor-mysql-01", "role": "editor"}
    created = client.post("/admin/users", json=payload, headers=super_headers)
    assert created.status_code == 200
    uid = created.json()["id"]
    assert uid in fake_state.users
    assert fake_state.users[uid]["password_hash"].startswith("scrypt$")
    assert client.post("/admin/users", json=payload, headers=super_headers).status_code == 400
    assert len(fake_state.users) == 1

    # Atualização também funciona sem RETURNING e incrementa a versão da sessão.
    updated = client.put(
        f"/admin/users/{uid}",
        json={"username": "editor-mysql-2", "password": "nova-senha-editor-02", "role": "editor"},
        headers=super_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["username"] == "editor-mysql-2"
    assert fake_state.users[uid]["token_version"] == 2

    # Simula reinicialização / nova instância serverless: o usuário persiste no MySQL.
    auth_store.configure_from_env()
    editor_headers = _auth_headers(client, "editor-mysql-2", "nova-senha-editor-02")
    assert client.get("/auth/me", headers=editor_headers).status_code == 200

    # Exclusão de arquivo grava JSON e recupera o evento pelo lastrowid.
    del_res = client.delete("/kb/file?path=editais/edital1.md", headers=editor_headers)
    assert del_res.status_code == 200

    audit_res = client.get("/admin/audit", headers=super_headers)
    assert audit_res.status_code == 200
    assert audit_res.json()["storage"] == "mysql"
    assert any(
        entry["action"] == "kb.file.delete"
        and entry["username"] == "editor-mysql-2"
        and entry["resource_id"] == "editais/edital1.md"
        for entry in audit_res.json()["logs"]
    )
    assert any("VALUES (%s, %s, %s, %s, %s, %s, %s, UTC_TIMESTAMP(6))" in query for query in fake_state.queries)
    assert not any("CAST(%s AS JSON)" in query for query in fake_state.queries)
    assert any("UTC_TIMESTAMP(6)" in query for query in fake_state.queries)
    assert not any(query.startswith("CREATE TABLE") for query in fake_state.queries)

    # Remoção sem RETURNING apaga o registro persistido.
    assert client.delete(f"/admin/users/{uid}", headers=super_headers).status_code == 200
    assert uid not in fake_state.users


def test_missing_audit_table_does_not_break_user_management(tmp_path: Path, monkeypatch):
    _setup_local_kb(tmp_path)
    fake_state = _FakeMySQLState()
    fake_state.audit_available = False
    _set_mysql_env(monkeypatch)
    monkeypatch.setattr(db, "_open_connection", lambda settings: _FakeConnection(fake_state))

    client = TestClient(create_app(".consumer"))
    super_headers = _auth_headers(client, "admin-teste", "senha-ficticia-de-teste")
    created = client.post(
        "/admin/users",
        json={"username": "editor-sem-auditoria", "password": "senha-editor-teste-01", "role": "editor"},
        headers=super_headers,
    )
    assert created.status_code == 200
    assert created.json()["id"] in fake_state.users

    assert client.delete("/kb/file?path=editais/edital1.md", headers=super_headers).status_code == 200
    audit_res = client.get("/admin/audit", headers=super_headers)
    assert audit_res.status_code == 200
    assert audit_res.json()["storage"] == "memory_fallback"
    assert any(entry["action"] == "kb.file.delete" for entry in audit_res.json()["logs"])


def test_mysql_naive_datetime_is_interpreted_as_utc():
    row = {
        "id": 1,
        "user_id": "env-admin",
        "username": "admin-teste",
        "user_role": "admin",
        "action": "user.create",
        "resource_type": "user",
        "resource_id": "id-teste",
        "details": "{}",
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
    }
    assert audit_store._normalize_row(row)["timestamp"] == "2026-01-02T03:04:05+00:00"


def test_open_connection_sets_timeouts_and_optional_verified_tls(monkeypatch):
    _set_mysql_env(monkeypatch)
    monkeypatch.setenv("MYSQL_SSL_CA", "/caminho/ficticio/ca.pem")
    captured: dict[str, Any] = {}

    def _connect(**options: Any) -> object:
        captured.update(options)
        return object()

    monkeypatch.setattr("pymysql.connect", _connect)
    assert db._open_connection(db._get_settings()) is not None
    assert captured["connect_timeout"] == 3
    assert captured["read_timeout"] == 10
    assert captured["write_timeout"] == 10
    assert captured["ssl_ca"] == "/caminho/ficticio/ca.pem"
    assert captured["ssl_verify_cert"] is True
    assert captured["ssl_verify_identity"] is True


def test_operational_error_during_query_rolls_back_and_closes(monkeypatch):
    _set_mysql_env(monkeypatch)
    connection = _FakeConnection(_FakeMySQLState())
    monkeypatch.setattr(db, "_open_connection", lambda settings: connection)

    with pytest.raises(db.DatabaseUnavailableError):
        with db.get_connection():
            raise OperationalError(2006, "MySQL server has gone away")

    assert connection.rolled_back is True
    assert connection.closed is True


def test_graceful_fallback_when_mysql_is_unavailable(tmp_path: Path, monkeypatch, caplog):
    _setup_local_kb(tmp_path)
    _set_mysql_env(monkeypatch)
    monkeypatch.setenv("MYSQL_PASSWORD", "super-segredo-ficticio")

    def _failing_connect(_settings: Any) -> Any:
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(db, "_open_connection", _failing_connect)

    with caplog.at_level(logging.WARNING):
        client = TestClient(create_app(".consumer"))

        # Superusuário continua autenticando mesmo com MySQL fora do ar.
        super_headers = _auth_headers(client, "admin-teste", "senha-ficticia-de-teste")

        # Operação de arquivo não quebra e registra auditoria no fallback.
        del_res = client.delete("/kb/file?path=editais/edital1.md", headers=super_headers)
        assert del_res.status_code == 200

        # Consulta de auditoria degrada graciosamente para memória.
        audit_res = client.get("/admin/audit", headers=super_headers)
        assert audit_res.status_code == 200
        assert audit_res.json()["storage"] == "memory_fallback"
        assert any(
            entry["action"] == "kb.file.delete" and entry["resource_id"] == "editais/edital1.md"
            for entry in audit_res.json()["logs"]
        )

        # Gestão de usuários degrada sem derrubar o painel.
        listed = client.get("/admin/users", headers=super_headers)
        assert listed.status_code == 200
        assert any(u["username"] == "admin-teste" for u in listed.json())

    # Nenhuma senha deve aparecer nos logs.
    assert "super-segredo-ficticio" not in caplog.text
