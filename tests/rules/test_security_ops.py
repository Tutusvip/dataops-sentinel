from dataclasses import replace

from factories import hits, make_profile, objects, snap, table

from sentinel.models import Grant, RoleInfo, TableStats


def test_public_grants_are_flagged_with_revoke_fix() -> None:
    s = replace(
        snap(table("app.orders"), table("public.TbCliente")),
        grants=(
            Grant("app.orders", "table", "PUBLIC", "SELECT,INSERT"),
            Grant("app.orders", "table", "reporting", "SELECT"),
            Grant("public.TbCliente", "table", "PUBLIC", "SELECT"),
        ),
    )
    by_object = {h.object_name: h for h in hits("SEC_PUBLIC_GRANT", s)}
    assert set(by_object) == {"app.orders", "public.TbCliente"}
    assert by_object["app.orders"].message == "PUBLIC has SELECT,INSERT"
    assert by_object["public.TbCliente"].fix_sql == 'REVOKE ALL ON TABLE public."TbCliente" FROM PUBLIC;'


def test_login_superusers_are_flagged() -> None:
    s = replace(
        snap(),
        roles=(
            RoleInfo("postgres", True, True),
            RoleInfo("etl_admin", True, True),
            RoleInfo("app", False, True),
            RoleInfo("nologin_su", True, False),
        ),
    )
    assert objects("SEC_SUPERUSER_ROLE", s) == {"postgres", "etl_admin"}
    [hit] = [h for h in hits("SEC_SUPERUSER_ROLE", s) if h.object_name == "postgres"]
    assert hit.fix_sql.startswith("ALTER ROLE postgres NOSUPERUSER;")


def test_a_single_login_superuser_is_the_accepted_break_glass_account() -> None:
    s = replace(snap(), roles=(RoleInfo("postgres", True, True), RoleInfo("app", False, True)))
    assert hits("SEC_SUPERUSER_ROLE", s) == []


def test_bloat_uses_profile_thresholds() -> None:
    s = replace(
        snap(table("app.big"), table("app.small"), table("app.clean")),
        table_stats=(
            TableStats("app.big", 10_000, 5_000, 0, "2026-10-01T00:00:00+00:00"),
            TableStats("app.small", 10, 50, 0, "2026-10-01T00:00:00+00:00"),
            TableStats("app.clean", 10_000, 100, 0, "2026-10-01T00:00:00+00:00"),
        ),
    )
    [hit] = hits("OPS_TABLE_BLOAT", s)
    assert hit.object_name == "app.big"
    assert hit.message == "5000 dead tuples (33% of rows)"
    assert hit.fix_sql == "VACUUM (ANALYZE) app.big;"
    relaxed = make_profile({"operations": {"min_dead_tuples": 10}})
    assert objects("OPS_TABLE_BLOAT", s, relaxed) == {"app.big", "app.small"}


def test_stale_stats() -> None:
    s = replace(
        snap(table("app.never"), table("app.tiny"), table("app.empty"), table("app.churn"), table("app.fresh")),
        table_stats=(
            TableStats("app.never", 5000, 0, 0, None),
            TableStats("app.tiny", 500, 0, 0, None),
            TableStats("app.empty", 0, 0, 0, None),
            TableStats("app.churn", 10_000, 0, 5_000, "2026-10-01T00:00:00+00:00"),
            TableStats("app.fresh", 10_000, 0, 10, "2026-10-01T00:00:00+00:00"),
        ),
    )
    by_object = {h.object_name: h for h in hits("OPS_STALE_STATS", s)}
    assert set(by_object) == {"app.never", "app.churn"}
    assert by_object["app.never"].message == "never analyzed"
    assert by_object["app.churn"].fix_sql == "ANALYZE app.churn;"
