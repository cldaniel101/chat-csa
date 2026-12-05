-- Chat CSA — estrutura da tabela de auditoria do painel administrativo para MySQL/MariaDB.
--
-- Escopo: SOMENTE a tabela chat_csa_audit_logs, sem dados e sem alterar outras
-- tabelas. Pode ser executado mais de uma vez com segurança.
--
-- Importação:
--   mysql -u USUARIO -p BANCO < 003_chat_csa_audit_logs_mysql.sql
--   (ou abrir o arquivo no Workbench / HeidiSQL / DBeaver e executar)
--
-- Compatível com o subconjunto comum de MariaDB 10.3+, MySQL 5.7 e MySQL 8.0+:
--   * BIGINT AUTO_INCREMENT substitui BIGSERIAL do PostgreSQL;
--   * JSON substitui JSONB, sem default para preservar compatibilidade;
--   * DATETIME(6) substitui TIMESTAMPTZ e é gravado em UTC pela aplicação;
--   * índices ficam dentro do CREATE TABLE, pois MySQL não aceita
--     CREATE INDEX IF NOT EXISTS;
--   * o prefixo em resource_id permite indexar a coluna TEXT em MySQL 5.7.

CREATE TABLE IF NOT EXISTS chat_csa_audit_logs (
    id              BIGINT                                                NOT NULL AUTO_INCREMENT,
    user_id         VARCHAR(36)  CHARACTER SET ascii COLLATE ascii_bin    NOT NULL,
    username        VARCHAR(64)  CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    user_role       VARCHAR(32)                                           NOT NULL,
    action          VARCHAR(64)                                           NOT NULL,
    resource_type   VARCHAR(64)                                           NOT NULL,
    resource_id     TEXT                                                  NULL,
    details         JSON                                                  NOT NULL,
    created_at      DATETIME(6)                                           NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    KEY idx_chat_csa_audit_logs_created_at (created_at),
    KEY idx_chat_csa_audit_logs_user_id (user_id),
    KEY idx_chat_csa_audit_logs_action (action),
    KEY idx_chat_csa_audit_logs_resource (resource_type, resource_id(191))
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;
