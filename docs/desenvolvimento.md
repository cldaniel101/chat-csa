# Desenvolvimento

Este documento cobre o ambiente de desenvolvimento local do Chat CSA: pré-requisitos, instalação, execução dos dois agentes e do frontend, e os atalhos do Makefile usados no dia a dia. Ele assume que os arquivos de configuração existem como documentado em [configuracao.md](./configuracao.md); para a visão geral da arquitetura, veja [arquitetura.md](./arquitetura.md).

## Pré-requisitos

| Ferramenta | Versão / observação | Evidência |
|---|---|---|
| Python | 3.11 (fixado) — `pyproject.toml` aceita `>=3.10` | `.python-version`, `pyproject.toml` (`requires-python`) |
| uv | gerenciador de pacotes do projeto | `pyproject.toml` (`[dependency-groups]`, `[tool.uv]`), `uv.lock` |
| Node + npm | 20 (imagem `node:20-alpine` do frontend) | `frontend/Dockerfile` |
| Chave do OpenRouter (API compatível com OpenAI) | provedor de LLM; o default é OpenRouter | `.env.example` |

O projeto usa **uv** em vez de pip/venv porque o `pyproject.toml` já declara o grupo de dependências de dev e o `uv.lock` versiona a árvore inteira — a mesma resolução vale para qualquer máquina e para o CI do scraper (`.github/workflows/scrape-csa.yml` roda `uv sync --frozen`).

## Passo a passo (backend)

```bash
cp .env.example .env      # um único agente + KB_* da base remota
uv sync --group dev       # equivalente a `make dev`

make run-consumer         # consumer em :8002
```

O alvo lê `CONSUMER_CONFIG_DIR`/`CONSUMER_PORT` do ambiente (o `.env` é carregado pelo python-dotenv em runtime). Para conferir o system prompt composto sem subir servidor:

```bash
make prompt-consumer
# equivalente direto:
uv run chat-csa print-prompt --config-dir .consumer
```

Verificação rápida com a API no ar:

```bash
curl http://localhost:8002/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"chat-csa","messages":[{"role":"user","content":"quais documentos para matrícula?"}]}'
```

## Variáveis de ambiente do desenvolvimento

O `.env.example` é a referência completa. As essenciais para rodar localmente:

| Variável | Papel | Default no `.env.example` |
|---|---|---|
| `LLM_PROVIDER` | provedor compartilhado (`openrouter` ou `openai`) | `openrouter` |
| `LLM_MODEL` / `OPENROUTER_MODEL` | modelo usado quando o agente não define o próprio | `openrouter/free` |
| `OPENROUTER_BASE_URL` | endpoint compatível com OpenAI | `https://openrouter.ai/api/v1` |
| `OPENROUTER_API_KEY` | chave do OpenRouter (só no `.env`, nunca versionada) | vazio |
| `OPENAI_API_KEY` / `OPENAI_MODEL` / `OPENAI_BASE_URL` | alternativa OpenAI-compatible | comentados |
| `AGENT_CONFIG_DIR` | config dir do agente | `.consumer` |
| `CONSUMER_CONFIG_DIR` / `CONSUMER_PORT` | dir e porta do consumer | `.consumer` / `8002` |
| `CONSUMER_*` (ex.: `CONSUMER_LLM_PROVIDER`) | override do consumer | comentados |
| `KB_BACKEND` | `github` (deploy) ou `local` (dev/testes sem rede) | `github` |
| `KB_REPO` / `KB_BRANCH` | repositório e branch da base | `cldaniel101/chat-csa` / `data` |
| `KB_TOKEN` / `KB_WRITE_TOKEN` | leitura / escrita da base | vazios |
| `KB_LOCAL_PATH` | diretório da base no backend local | `knowledge` |
| `CHAT_CSA_ADMIN_USERNAME` / `CHAT_CSA_ADMIN_PASSWORD_HASH` | credencial do painel `/admin` | vazios (painel desabilitado) |
| `CHAT_CSA_AUTH_SECRET` / `CHAT_CSA_AUTH_SESSION_TTL` | assinatura e validade das sessões | vazio / `28800` |
| `MYSQL_HOST` / `MYSQL_PORT` / `MYSQL_DATABASE` / `MYSQL_USER` / `MYSQL_PASSWORD` | persistência de usuários e auditoria | vazios (fallback em memória) |
| `CHAT_CSA_CORS_ORIGINS` | origens autorizadas a chamar a API | `http://localhost:5173` |

A base remota é a fonte primária; em dev, `KB_BACKEND=local` + `KB_LOCAL_PATH=knowledge` (pasta gitignored) permitem trabalhar sem rede. O `.env.example` é a referência completa, incluindo `KB_CACHE_TTL` e `CHAT_CSA_PORTAL_TOOLS`.

## Frontend

O frontend React atende o consumer (o agente único). Veja [design-system.md](./design-system.md) e [api.md](./api.md).

```bash
cp frontend/.env.example frontend/.env   # VITE_CONSUMER_URL=http://localhost:8002
make frontend-install                    # cd frontend && npm install
make frontend-dev                        # http://localhost:5173
make frontend-build                      # bundle de produção em frontend/dist
```

Scripts disponíveis em `frontend/package.json`: `dev` (vite), `build` (`tsc -b && vite build`), `lint` (oxlint), `preview`.

## Qualidade e limpeza

```bash
make lint     # uv run ruff check src
make format   # uv run ruff check --fix src
make test     # uv run pytest -v   (detalhes em testes.md)
make clean    # remove .venv, caches e frontend/dist
```

## Verificação MySQL, site e agente

A suíte `scripts/health_load_check.py` usa as dependências já instaladas (`PyMySQL`, `httpx` e `python-dotenv`) e sempre tenta o MySQL primeiro. Configure as credenciais **somente no `.env` local da raiz** (arquivo ignorado pelo Git), nas variáveis `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_USER`, `MYSQL_PASSWORD` e `MYSQL_DATABASE`. O `.env.example` mantém esses cinco campos sem valores. `MYSQL_EXPECTED_TABLES` define, em lista separada por vírgulas, as tabelas críticas cujas linhas serão contadas; o script também lista todas as tabelas do schema e alerta se não houver tabelas ou se uma crítica estiver vazia.

```bash
cp .env.example .env       # se ainda não existir; preencha MySQL apenas neste .env
uv sync --group dev
# Defina SITE_BASE_URL e, opcionalmente, SITE_HEALTH_ENDPOINTS (ex.: /,/health).
# Para testar um agente, defina AGENT_BASE_URL; AGENT_ENABLED=0 o desativa sem probe.
make check-load-db
```

O relatório sai em três blocos: `[1] Banco MySQL`, `[2] Saúde do Site` e `[3] Agente de IA`. A checagem do site roda independentemente do banco e do agente, com 3 requisições por padrão (`SITE_ITERATIONS`, máximo 20), timeout limitado e métricas HTTP/latência média/p95. O agente só recebe carga se `AGENT_ENABLED` estiver ativo e o probe configurado responder HTTP 200 com `status: ok`; resposta 404/503, conexão recusada ou configuração desabilitada gera `AGENTE: INATIVO / PULADO`, sem falha crítica nem prompt. O modo `smoke` usa 1 usuário virtual e 2 requisições; `light` usa 2 usuários e 8 iterações por padrão. Os limites rígidos são 5 usuários, 50 iterações e 128 tokens. `LOAD_VUS`, `LOAD_ITERATIONS`, `LOAD_DELAY_SECONDS`, `LOAD_RAMP_UP_SECONDS`, `LOAD_TIMEOUT_SECONDS` e `LOAD_MAX_TOKENS` podem ser ajustados no `.env` ou por opções CLI. A etapa MySQL é somente leitura (`SELECT 1`, catálogo e `COUNT(*)` nas tabelas esperadas); contagens exatas podem custar mais em tabelas grandes, então mantenha a lista crítica curta.

Para salvar um relatório sem credenciais, defina `LOAD_REPORT_JSON=logs/health-load.json`. No CI, injete as variáveis MySQL como secrets do job; não coloque valores reais no `.env.example` nem nos logs. Também há opções CLI como `--site-url`, `--site-endpoints` e `--agent-base-url`.

## Alternativa sem uv: Docker

O `Dockerfile` da raiz instala o pacote com `pip install .` e já inclui `poppler-utils` (necessário para extrair texto de PDFs). O caminho sem uv é `make docker-build` + `make docker-run` (consumer) ou `make docker-run-both` (compose). Detalhes de deploy em [deploy.md](./deploy.md).

## Fontes

- `Makefile`
- `pyproject.toml`
- `.python-version`
- `.env.example`
- `frontend/package.json`
- `frontend/.env.example`
- `frontend/Dockerfile`
- `README.md` (quickstart, seção "Makefile DX")
- `src/chat_csa/cli.py`
