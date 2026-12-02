-- Recarrega refined.vendas a partir de trusted
TRUNCATE TABLE refined.vendas;
INSERT INTO refined.vendas (id, valor) SELECT id, valor FROM trusted.fatura;
UPDATE refined.vendas SET valor = 0 WHERE valor IS NULL;
