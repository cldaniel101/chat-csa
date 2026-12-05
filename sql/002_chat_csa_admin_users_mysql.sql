-- Chat CSA — estrutura da tabela de contas do painel administrativo para MySQL/MariaDB.
--
-- Escopo: SOMENTE a tabela de contas (chat_csa_admin_users), sem dados.
-- A estrutura da tabela de auditoria (chat_csa_audit_logs) está no arquivo
-- 003_chat_csa_audit_logs_mysql.sql.
--
-- Compatível com o subconjunto comum de MariaDB 10.3+, MySQL 5.7 e MySQL 8.0:
--   * sem JSONB, TIMESTAMPTZ, BIGSERIAL, RETURNING nem cast ::jsonb (dialeto PostgreSQL);
--   * índices declarados dentro do CREATE TABLE, porque MySQL não aceita
--     `CREATE INDEX IF NOT EXISTS`;
--   * sem DROP nem ALTER, então pode ser executado mais de uma vez sem erro.
--
-- Importação:
--   mariadb -u USUARIO -p BANCO < 002_chat_csa_admin_users_mysql.sql
--   mysql   -u USUARIO -p BANCO < 002_chat_csa_admin_users_mysql.sql
--   (ou abrir o arquivo no Workbench / HeidiSQL / DBeaver e executar)
--
-- Validação: importado duas vezes seguidas (idempotência) em MariaDB 10.3.39,
-- MariaDB 11.8.10 e MySQL 5.7.44, com conferência de defaults, da constraint
-- UNIQUE e de hash scrypt real (83 caracteres). MySQL 8.0 usa apenas sintaxe
-- comum a essas versões, mas não foi executado no ambiente de validação.
--
-- Equivalências em relação ao schema original em PostgreSQL
-- (sql/001_chat_csa_admin_audit.sql e src/chat_csa/server/db.py):
--
--   id             TEXT PRIMARY KEY   -> VARCHAR(36)   (UUID gerado pela aplicação)
--   username       VARCHAR(64) UNIQUE -> VARCHAR(64)   (UNIQUE preservado)
--   password_hash  TEXT               -> VARCHAR(255)  (o hash scrypt tem 83 caracteres)
--   role           VARCHAR(32)        -> VARCHAR(32)   (valores usados: 'admin', 'editor')
--   is_superadmin  BOOLEAN            -> TINYINT(1)
--   is_active      BOOLEAN            -> TINYINT(1)
--   token_version  INTEGER            -> INT
--   created_at     TIMESTAMPTZ        -> DATETIME(6), gravado em UTC
--   updated_at     TIMESTAMPTZ        -> DATETIME(6), gravado em UTC
--   created_by     TEXT               -> VARCHAR(36)   (id de quem criou a conta)
--
-- Notas de comportamento:
--
--   1. Colação. `username` e `id` usam collation binária para preservar a semântica do
--      PostgreSQL, onde 'Admin' e 'admin' são contas distintas. Se preferir o padrão do
--      MySQL (unicidade e busca sem diferenciar maiúsculas), troque utf8mb4_bin por
--      utf8mb4_unicode_ci na coluna username.
--
--   2. Datas. O PostgreSQL guardava fuso (TIMESTAMPTZ); DATETIME(6) não guarda. Grave
--      sempre em UTC — é o que a aplicação envia.
--
--   3. is_superadmin. A aplicação nunca grava 1 nesta coluna: o superusuário é carregado
--      das variáveis de ambiente (CHAT_CSA_ADMIN_USERNAME / CHAT_CSA_ADMIN_PASSWORD_HASH).
--      A coluna existe por compatibilidade de schema.
--
--   4. role não tem CHECK: o domínio ('admin'/'editor') é validado na aplicação.
--
--   5. O índice separado que existia em PostgreSQL sobre `username` foi omitido: a
--      constraint UNIQUE já cria o índice, nos dois SGBDs.


CREATE TABLE IF NOT EXISTS chat_csa_admin_users (
    id              VARCHAR(36)  CHARACTER SET ascii COLLATE ascii_bin    NOT NULL,
    username        VARCHAR(64)  CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    password_hash   VARCHAR(255)                                          NOT NULL,
    role            VARCHAR(32)                                           NOT NULL DEFAULT 'editor',
    is_superadmin   TINYINT(1)                                            NOT NULL DEFAULT 0,
    is_active       TINYINT(1)                                            NOT NULL DEFAULT 1,
    token_version   INT                                                   NOT NULL DEFAULT 1,
    created_at      DATETIME(6)                                           NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at      DATETIME(6)                                           NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    created_by      VARCHAR(36)  CHARACTER SET ascii COLLATE ascii_bin    NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_chat_csa_admin_users_username (username)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;


-- ── (Opcional) conta inicial ────────────────────────────────────────────────
-- Este arquivo não insere dados. Se precisar de uma conta para testar, gere o hash
-- com `uv run python scripts/hash_admin_password.py` (a senha precisa de 12+
-- caracteres) e rode:
--
-- INSERT INTO chat_csa_admin_users (
--     id, username, password_hash, role, is_superadmin, is_active, token_version, created_by
-- ) VALUES (
--     UUID(), 'admin', 'scrypt$16384$8$1$<salt>$<digest>', 'admin', 0, 1, 1, NULL
-- );
