from dataclasses import replace

from factories import col, hits, make_profile, objects, snap, table

from sentinel.models import DataCheck


def with_checks(*checks):
    return replace(
        snap(table("app.customers", col("id", "int8"), col("email"), col("status"), col("note"))),
        data_checks=tuple(checks),
    )


def test_not_null_candidate_only_when_no_nulls() -> None:
    s = with_checks(
        DataCheck("not_null_candidate", "app.customers.email", "app.customers", "email", 500, 0),
        DataCheck("not_null_candidate", "app.customers.note", "app.customers", "note", 500, 3),
    )
    [hit] = hits("DAT_NOT_NULL_CANDIDATE", s)
    assert hit.object_name == "app.customers.email"
    assert hit.fix_sql.startswith("ALTER TABLE app.customers ALTER COLUMN email SET NOT NULL;")


def test_duplicates_orphans_domain_and_pii() -> None:
    s = with_checks(
        DataCheck("duplicate_key", "app.customers(email)", "app.customers", "email", 0, 1000),
        DataCheck("orphan_rows", "app.orders.seller_id", "app.orders", "seller_id", 0, 7, "app.sellers"),
        DataCheck("domain", "app.customers.status", "app.customers", "status", 200, 4, "allowed: new,paid"),
        DataCheck("pii:email", "app.customers.note", "app.customers", "note", 200, 12),
    )
    [dup] = hits("DAT_DUPLICATE_NATURAL_KEY", s)
    assert dup.message == "1000+ duplicated key groups"
    assert "CREATE UNIQUE INDEX CONCURRENTLY customers_email_key ON app.customers (email);" in dup.fix_sql
    [orphan] = hits("DAT_ORPHAN_ROWS", s)
    assert orphan.message == "7 rows reference missing app.sellers"
    [domain] = hits("DAT_DOMAIN_VIOLATION", s)
    assert domain.message == "4 of 200 sampled values outside the allowed domain"
    [pii] = hits("DAT_PII_DETECTED", s)
    assert pii.message.startswith("email found in 12 of 200 sampled values")


def test_natural_key_fix_on_partitioned_table_is_not_concurrent() -> None:
    s = replace(
        snap(table("app.events", col("id", "int8"), col("ref"), partitioned=True)),
        data_checks=(DataCheck("duplicate_key", "app.events(ref)", "app.events", "ref", 0, 3),),
    )
    [dup] = hits("DAT_DUPLICATE_NATURAL_KEY", s)
    assert "CONCURRENTLY is not supported" in dup.fix_sql.splitlines()[1]
    assert "CREATE UNIQUE INDEX events_ref_key ON app.events (ref);" in dup.fix_sql
    assert "INDEX CONCURRENTLY" not in dup.fix_sql


def test_domain_fix_quotes_profile_values() -> None:
    s = with_checks(DataCheck("domain", "app.customers.status", "app.customers", "status", 200, 4))
    p = make_profile({"data": {"domains": {"app.customers.status": ["new", "it's"]}}})
    [hit] = hits("DAT_DOMAIN_VIOLATION", s, p)
    assert "CHECK (status IN ('new', 'it''s')) NOT VALID;" in hit.fix_sql


def test_no_checks_means_no_findings() -> None:
    assert not objects("DAT_PII_DETECTED", with_checks())


def test_relationship_orphans_rule() -> None:
    s = with_checks(
        DataCheck("rel_orphans", "rel:dw.f->dw.d", "dw.f", "k", 50, 4, "dw.d"),
        DataCheck("rel_orphans", "rel:dw.g->dw.d", "dw.g", "k", 50, 0, "dw.d"),
    )
    [h] = hits("DAT_RELATIONSHIP_ORPHANS", s)
    assert h.message == "4 of 50 rows in dw.f have no match in dw.d"
