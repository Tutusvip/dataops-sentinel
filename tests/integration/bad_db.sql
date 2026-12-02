-- WARNING: DESTRUCTIVE. Drops schemas app, staging, marts and public."TbCliente" with CASCADE.
-- Only ever load this into the disposable sentinel_test database (the test fixture refuses others).
-- Planted violations for the integration test. Re-runnable.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
DROP SCHEMA IF EXISTS marts CASCADE;
DROP SCHEMA IF EXISTS staging CASCADE;
DROP SCHEMA IF EXISTS app CASCADE;
DROP TABLE IF EXISTS public."TbCliente" CASCADE;

CREATE SCHEMA app;
CREATE SCHEMA staging;
CREATE SCHEMA marts;

CREATE TABLE app.customers (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL,
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE app.customers IS 'Customers';
CREATE INDEX customers_lower_name_idx ON app.customers (lower(name));  -- expression index

CREATE TABLE app.orders (
    order_id serial PRIMARY KEY,                                   -- NAM_PK_NAME, STR_IDENTITY
    customer_id bigint NOT NULL REFERENCES app.customers (id),     -- STR_FK_NOT_INDEXED
    "user" text,                                                   -- NAM_RESERVED_WORD
    placed timestamp,                                              -- STR_TIMESTAMPTZ, NAM_TEMPORAL_SUFFIX
    payload json,                                                  -- STR_JSONB
    total_price double precision,                                  -- STR_MONEY_TYPE
    paid boolean,                                                  -- NAM_BOOLEAN_PREFIX
    status char(3),                                                -- STR_NO_CHAR_N
    seller_id bigint                                               -- STR_IMPLICIT_FK
);
COMMENT ON TABLE app.orders IS 'Orders';
CREATE INDEX orders_status_a ON app.orders (status);              -- NAM_INDEX_NAME, STR_UNUSED_INDEX
CREATE INDEX orders_status_b_idx ON app.orders (status);          -- STR_DUPLICATE_INDEX

CREATE TABLE app.events (
    id bigint GENERATED ALWAYS AS IDENTITY,
    created_at timestamptz NOT NULL,
    customer_id bigint REFERENCES app.customers (id),             -- STR_FK_NOT_INDEXED on a partitioned table
    PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);
CREATE INDEX events_created_idx ON app.events (created_at);        -- parent index: no scan stats, must not be flagged unused
COMMENT ON TABLE app.events IS 'Events';
CREATE TABLE app.events_2026 PARTITION OF app.events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');

CREATE TABLE public."TbCliente" ("NomeCliente" text);              -- NAM_SNAKE_CASE x2, NAM_NO_HUNGARIAN, STR_NO_PK, STR_PUBLIC_SCHEMA

CREATE VIEW staging.stg_orders AS SELECT order_id, customer_id FROM app.orders;
CREATE VIEW staging.stg_orders_enriched AS SELECT * FROM staging.stg_orders;   -- LAY_DEPENDENCY_DIRECTION
CREATE VIEW marts.fct_orders AS SELECT * FROM staging.stg_orders;
CREATE VIEW marts.orders_summary AS SELECT count(*) AS n FROM marts.fct_orders;  -- LAY_PREFIX_MATCH

-- Phase 2: SQL sources, lineage cycle, ACL
CREATE VIEW app.v_all_orders AS SELECT * FROM app.orders;                        -- pg_get_viewdef expands the *, so no QRY_SELECT_STAR here
CREATE FUNCTION app.f_all_orders() RETURNS SETOF app.orders LANGUAGE sql AS 'SELECT * FROM app.orders';  -- QRY_SELECT_STAR (function; body kept verbatim)
CREATE FUNCTION app.purge_orders() RETURNS void LANGUAGE sql AS 'DELETE FROM app.orders';  -- QRY_UPDATE_DELETE_NO_WHERE (function)
CREATE FUNCTION app.f_atomic_purge() RETURNS void LANGUAGE sql BEGIN ATOMIC DELETE FROM app.orders; END;  -- QRY_UPDATE_DELETE_NO_WHERE (SQL-standard body, empty prosrc; the * of a SELECT * is expanded by PG)
CREATE VIEW app.v_cycle AS SELECT 1::bigint AS x;
CREATE FUNCTION app.f_cycle() RETURNS bigint LANGUAGE sql AS 'SELECT count(*) FROM app.v_cycle';
CREATE OR REPLACE VIEW app.v_cycle AS SELECT app.f_cycle() AS x;               -- LAY_CYCLE v_cycle <-> f_cycle
GRANT SELECT ON app.customers TO PUBLIC;                                        -- SEC_PUBLIC_GRANT

-- Phase 2: data checks (DAT)
CREATE TABLE app.sellers (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY);   -- lets orphan detection infer app.orders.seller_id -> app.sellers
COMMENT ON TABLE app.sellers IS 'Sellers';
ALTER TABLE app.customers ADD COLUMN note text;
ALTER TABLE app.customers ADD COLUMN status text;
INSERT INTO app.customers (name, note, status)
SELECT 'cliente ' || g, CASE WHEN g % 10 = 0 THEN 'contato joao.silva@example.com' END, CASE WHEN g % 50 = 0 THEN 'weird' ELSE 'new' END
FROM generate_series(1, 200) g;
INSERT INTO app.customers (name) VALUES ('dup'), ('dup');
INSERT INTO app.orders (customer_id, seller_id) VALUES (1, 999999);
