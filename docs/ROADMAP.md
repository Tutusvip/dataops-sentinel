# DataOps Sentinel: Roadmap

## Objetivo

Uma ferramenta MCP e CLI que **governa todo o ciclo de dados**: o banco PostgreSQL (estrutura, queries, dados, segurança e operação) e os processos de ETL que o alimentam. Ela aplica boas práticas de mercado, regras de negócio e padrões de organização definidos por projeto no `sentinel.yaml`.

A ferramenta só lê. Ela altera algo (renomear arquivos de ETL ou abrir issues) somente com confirmação explícita, e nunca pelo agente MCP.

## Entregue

| Fase | Entrega |
|---|---|
| 1. MVP | Auditoria de estrutura (nomenclatura, estrutura e camadas), ferramentas MCP, CLI, histórico em SQLite e orçamento de tokens testado |
| 2. Queries e dados | Análise de SQL (views, funções, `pg_stat_statements`, `check_query`), ciclos de dependência, SEC/OPS e checagens de dados opt-in com detecção de PII (só contagens) |
| 3. Histórico e integrações | `compare_runs`/`diff`, issues consolidadas no Jira/GitHub (dry-run por padrão), plugins de regras e `suggest-profile` |
| ETL A | Núcleo de ETL, leitores Pentaho (`.ktr`/`.kjb`) e de scripts SQL, e regras de organização, segurança, robustez, camadas e cruzamento com o banco |
| ETL B | Auditoria a partir de backup (`pg_dump` custom ou `.sql`) via Postgres temporário em Docker (`--from-dump`) |
| ETL C | Organização e renomeação seguras de ETL (`etl organize`): plano com hash, `--apply` com backup, verificação e rollback |
| ETL D | Leitores de dbt e de Python/Airflow (via `ast`, sem executar nada) |
| Convenções | Catálogo de convenções em uso por camada, com aderência ao padrão e nomes sugeridos (`sentinel catalog`, `catalog_conventions`) |

**Validação:** testado contra a cópia restaurada de um banco analítico de produção, com cerca de 250 tabelas em camadas raw/trusted/refined e o ETL em Pentaho correspondente. Dados e nomes reais não fazem parte deste repositório.

**Total:** 67 regras, 9 ferramentas MCP (8 no modo somente-análise), CLI com 10+ comandos e mais de 700 testes automatizados.

## Próximos passos

- **Leitor do Power BI** (`.pbip` e `.pbix`): tabelas, colunas, medidas DAX, Power Query e visuais, com prioridade ao formato PBIR, que já é texto.
- **Linhagem ponta a ponta e análise de impacto** (`trace_lineage` e "quem usa" no `describe_object`): da origem no ETL até o visual do relatório.
- **Distribuição:** PyPI/`uvx`, imagem Docker e MCP Registry.
