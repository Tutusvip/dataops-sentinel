--
-- PostgreSQL database dump
--

-- Dumped from database version 16.4
-- Dumped by pg_dump version 16.4

SET statement_timeout = 0;

CREATE SCHEMA vendas;
ALTER SCHEMA vendas OWNER TO app_owner;

CREATE TABLE vendas.pedido (
    id integer NOT NULL,
    cliente text,
    total numeric(12,2)
);
ALTER TABLE vendas.pedido OWNER TO app_owner;

GRANT USAGE ON SCHEMA vendas TO app_reader;
GRANT SELECT ON TABLE vendas.pedido TO app_reader, "Report User";
