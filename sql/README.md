# Schema do painel administrativo

O backend usa **MySQL**. A aplicação não cria tabelas em runtime: o usuário do
banco precisa apenas de `SELECT`, `INSERT`, `UPDATE` e `DELETE`, e o schema é
provisionado por estes scripts.

## Arquivos ativos

1. `002_chat_csa_admin_users_mysql.sql`: contas dos usuários administrativos.
2. `003_chat_csa_audit_logs_mysql.sql`: eventos de auditoria.

Os scripts são independentes e idempotentes (`CREATE TABLE IF NOT EXISTS`), não
contêm `DROP` ou `ALTER` e **não inserem dados**. Por isso, é esperado que as
tabelas estejam vazias logo após a importação. O superadministrador principal
continua sendo carregado das variáveis de ambiente `CHAT_CSA_ADMIN_USERNAME` e
`CHAT_CSA_ADMIN_PASSWORD_HASH`; ele não é inserido no banco.

No banco atual, o script `002` já foi aplicado. Falta aplicar somente o `003`:

```bash
mysql -u USUARIO -p CHAT_CSA < sql/003_chat_csa_audit_logs_mysql.sql
```

Também é possível abrir o arquivo no Workbench, HeidiSQL ou DBeaver e executá-lo.
Sem a tabela de auditoria, o login e a gestão de contas continuam funcionando;
somente os eventos de auditoria usam temporariamente o fallback em memória.

## Datas e JSON

A conexão da aplicação configura a sessão MySQL para UTC. Como `DATETIME(6)` não
armazena fuso, qualquer consulta manual deve interpretar `created_at` e
`updated_at` como UTC. O campo `details` é JSON e recebe um objeto serializado
pelo backend.

## Arquivo histórico

`001_chat_csa_admin_audit.sql` descreve o schema PostgreSQL anterior e é mantido
somente como referência histórica. **Não deve ser executado no MySQL.**
