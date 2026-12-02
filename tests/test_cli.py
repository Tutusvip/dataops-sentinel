from pathlib import Path

import pytest
from factories import bad_snapshot
from typer.testing import CliRunner

import sentinel.cli as cli
from sentinel.rules import REGISTRY

runner = CliRunner()


def _config(tmp_path: Path, extra: str = "") -> Path:
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(
        f"store_path: '{(tmp_path / 's.db').as_posix()}'\n"
        f"report_dir: '{(tmp_path / 'reports').as_posix()}'\n" + extra,
        encoding="utf-8",
    )
    return cfg


seen: list = []


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> None:
    seen.clear()
    async def fake_snapshot(dsn, profile, schemas, categories=None):
        seen.append(categories)
        return bad_snapshot()

    monkeypatch.setattr(cli, "snapshot_from_dsn", fake_snapshot)
    monkeypatch.setenv("SENTINEL_DSN", "postgresql://x@y/z")


def test_audit_end_to_end_with_a_fake_database(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path)
    result = runner.invoke(cli.app, ["audit", "-c", str(cfg)])
    assert result.exit_code == 1, result.output  # STR_NO_PK is HIGH
    assert "run 1;" in result.output
    assert (tmp_path / "reports" / "sentinel-run-1.md").exists()

    relaxed = runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE", "--format", "json"])
    assert relaxed.exit_code == 0, relaxed.output
    assert (tmp_path / "reports" / "sentinel-run-2.json").exists()


def test_audit_without_dsn_explains_what_to_do(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SENTINEL_DSN", raising=False)
    result = runner.invoke(cli.app, ["audit", "-c", str(_config(tmp_path))])
    assert result.exit_code == 2
    assert "Set the SENTINEL_DSN environment variable" in result.output


def test_bad_config_and_bad_options_exit_2(tmp_path: Path, fake_db: None) -> None:
    bad = _config(tmp_path, "rules:\n  NAM_SNAKECASE: {enabled: false}\n")
    result = runner.invoke(cli.app, ["audit", "-c", str(bad)])
    assert result.exit_code == 2
    assert "did you mean NAM_SNAKE_CASE" in result.output

    good = _config(tmp_path)
    assert runner.invoke(cli.app, ["audit", "-c", str(good), "--format", "pdf"]).exit_code == 2
    assert runner.invoke(cli.app, ["audit", "-c", str(good), "--fail-on", "URGENT"]).exit_code == 2


def test_profile_and_rules_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    profile = runner.invoke(cli.app, ["profile"])
    assert profile.exit_code == 0
    assert "max_response_tokens: 4000" in profile.output
    rules = runner.invoke(cli.app, ["rules"])
    assert rules.exit_code == 0
    assert "STR_NO_PK\tHIGH\t" in rules.output
    assert len(rules.output.strip().splitlines()) == len(REGISTRY)


def test_unwritable_report_dir_exits_2_with_guidance(tmp_path: Path, fake_db: None) -> None:
    (tmp_path / "reports").write_text("i am a file")
    result = runner.invoke(cli.app, ["audit", "-c", str(_config(tmp_path))])
    assert result.exit_code == 2, result.output
    assert "cannot write report" in result.output
    assert "report_dir" in result.output


def test_unusable_store_path_exits_2(tmp_path: Path, fake_db: None) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(f"store_path: '{(blocker / 's.db').as_posix()}'\n", encoding="utf-8")
    result = runner.invoke(cli.app, ["audit", "-c", str(cfg)])
    assert result.exit_code == 2, result.output
    assert "cannot open store" in result.output


def test_check_query_command(tmp_path: Path) -> None:
    ok = runner.invoke(cli.app, ["check-query", "SELECT id FROM app.t WHERE id = 1"])
    assert ok.exit_code == 0 and "query: no issues" in ok.output
    bad = runner.invoke(cli.app, ["check-query", "DELETE FROM app.t"])
    assert bad.exit_code == 1 and "QRY_UPDATE_DELETE_NO_WHERE" in bad.output
    sql_file = tmp_path / "q.sql"
    sql_file.write_text("SELECT * FROM app.t", encoding="utf-8")
    assert runner.invoke(cli.app, ["check-query", "--file", str(sql_file), "--fail-on", "NONE"]).exit_code == 0
    assert runner.invoke(cli.app, ["check-query"]).exit_code == 2


def test_audit_passes_selected_categories_to_the_collector(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path)
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--category", "STR,NAM", "--fail-on", "NONE"])
    assert seen[-1] is not None and {c.value for c in seen[-1]} == {"STR", "NAM"}


def test_diff_command(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path)
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    first = runner.invoke(cli.app, ["diff", "-c", str(cfg)])
    assert first.exit_code == 2 and "only one audit" in first.output
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    second = runner.invoke(cli.app, ["diff", "-c", str(cfg)])
    assert second.exit_code == 0 and second.output.startswith("runs 1 -> 2:")


def test_diff_rejects_reversed_runs(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path)
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    result = runner.invoke(cli.app, ["diff", "-c", str(cfg), "--a", "2", "--b", "1"])
    assert result.exit_code == 2 and "older than run_b" in result.output


def test_issues_dry_run_and_apply_requirements(tmp_path: Path, fake_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path, "issues:\n  provider: github\n  min_runs: 1\n  github: {repo: acme/data}\n")
    assert runner.invoke(cli.app, ["issues", "-c", str(cfg)]).exit_code == 2  # no audit yet
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    dry = runner.invoke(cli.app, ["issues", "-c", str(cfg)])
    assert dry.exit_code == 0, dry.output
    assert "would-sync" in dry.output and "dry run: pass --apply" in dry.output
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    applied = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--apply"])
    assert applied.exit_code == 2 and "set GITHUB_TOKEN" in applied.output


def test_suggest_profile_command(tmp_path: Path, fake_db: None) -> None:
    out = tmp_path / "suggested.yaml"
    first = runner.invoke(cli.app, ["suggest-profile", "-c", str(_config(tmp_path)), "-o", str(out)])
    assert first.exit_code == 0, first.output
    assert out.read_text(encoding="utf-8").startswith("# Suggested by sentinel suggest-profile")
    again = runner.invoke(cli.app, ["suggest-profile", "-c", str(_config(tmp_path)), "-o", str(out)])
    assert again.exit_code == 2 and "pass --force" in again.output
    assert runner.invoke(cli.app, ["suggest-profile", "-c", str(_config(tmp_path)), "-o", str(out), "--force"]).exit_code == 0


def test_suggest_profile_rejects_directory_output(tmp_path: Path, fake_db: None) -> None:
    result = runner.invoke(cli.app, ["suggest-profile", "-c", str(_config(tmp_path)), "-o", str(tmp_path)])
    assert result.exit_code == 2 and "is a directory" in result.output


def test_issues_apply_prints_progress_before_a_later_failure(tmp_path: Path, fake_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from sentinel.errors import SentinelError

    cfg = _config(tmp_path, "issues:\n  provider: github\n  min_runs: 1\n  github: {repo: acme/data}\n")
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])

    class Flaky:
        n = 0
        closed = False

        def find_open(self, label):
            return None

        def create(self, draft):
            Flaky.n += 1
            if Flaky.n == 2:
                raise SentinelError("github API returned 502 for POST /x; try again later")
            return "#1"

        def comment(self, key, text):
            pass

        def close(self):
            Flaky.closed = True

    monkeypatch.setattr(cli, "make_tracker", lambda profile: Flaky())
    real = cli.build_drafts
    monkeypatch.setattr(cli, "build_drafts", lambda *a, **k: [d for d in real(*a, **k)] * 3)
    result = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--apply"])
    assert result.exit_code == 2, result.output
    assert "created|#1|" in result.output
    assert result.output.index("created|#1|") < result.output.index("502")
    assert Flaky.closed


def test_issues_run_validation(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path, "issues:\n  provider: github\n  min_runs: 1\n  github: {repo: acme/data}\n")
    neg = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--run", "-1"])
    assert neg.exit_code == 2 and "run ids are positive" in neg.output
    missing = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--run", "99"])
    assert missing.exit_code == 2 and "sentinel-run-<id>.md" in missing.output and "pass a run id from sentinel audit output" in missing.output


ISSUES_CFG = "issues:\n  provider: github\n  min_runs: 1\n  github: {repo: acme/data}\n"


def test_issues_without_dsn_or_run_refuses_to_guess_the_database(tmp_path: Path, fake_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path, ISSUES_CFG)
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    monkeypatch.delenv("SENTINEL_DSN")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    for extra in ([], ["--apply"]):
        result = runner.invoke(cli.app, ["issues", "-c", str(cfg), *extra])
        assert result.exit_code == 2, result.output
        assert "set SENTINEL_DSN or pass --run N so Sentinel knows which database's findings to sync" in result.output
    ok = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--run", "1"])
    assert ok.exit_code == 0, ok.output
    assert ok.output.splitlines()[0].startswith("run 1 on ") and "(target " in ok.output.splitlines()[0]


def test_issues_prints_a_header_with_run_database_and_target(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path, ISSUES_CFG)
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    result = runner.invoke(cli.app, ["issues", "-c", str(cfg)])
    first = result.output.splitlines()[0]
    assert first.startswith("run 1 on ") and "(target " in first and "would-sync" in result.output


def test_issues_run_window_ends_at_the_chosen_run(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path, "issues:\n  provider: github\n  min_runs: 2\n  github: {repo: acme/data}\n")
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    old = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--run", "1"])
    assert "no recurring findings" in old.output  # run 2 must not count toward run 1
    new = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--run", "2"])
    assert "would-sync" in new.output


def test_diff_cli_wording(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path)
    empty = runner.invoke(cli.app, ["diff", "-c", str(cfg)])
    assert "Run sentinel audit first." in empty.output and "run_audit" not in empty.output
    runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"])
    one = runner.invoke(cli.app, ["diff", "-c", str(cfg)])
    assert "run sentinel audit again later to compare" in one.output


ETL_CFG = "layers:\n  - {name: raw, schema: raw}\n  - {name: trusted, schema: trusted, reads_from: [raw, trusted]}\n"


def test_etl_audit_on_pentaho_fixture(tmp_path: Path) -> None:
    from etl_fixtures import PENTAHO

    cfg = _config(tmp_path, ETL_CFG)
    result = runner.invoke(cli.app, ["etl", "audit", str(PENTAHO), "-c", str(cfg)])
    assert result.exit_code == 1, result.output  # HIGH findings in the fixture
    assert "db etl:pentaho" in result.output
    assert (tmp_path / "reports" / "sentinel-run-1.md").exists()
    relaxed = runner.invoke(cli.app, ["etl", "audit", str(PENTAHO), "-c", str(cfg), "--fail-on", "NONE"])
    assert relaxed.exit_code == 0, relaxed.output


def test_etl_audit_uses_etl_root_and_requires_a_folder(tmp_path: Path) -> None:
    from etl_fixtures import PENTAHO

    missing = runner.invoke(cli.app, ["etl", "audit", "-c", str(_config(tmp_path))])
    assert missing.exit_code == 2
    assert "pass the ETL folder or set etl.root in sentinel.yaml" in missing.output
    cfg = _config(tmp_path, f"etl:\n  root: '{PENTAHO.as_posix()}'\n")
    assert runner.invoke(cli.app, ["etl", "audit", "-c", str(cfg), "--fail-on", "NONE"]).exit_code == 0


def test_audit_attaches_etl_when_root_is_configured(tmp_path: Path, fake_db: None) -> None:
    from etl_fixtures import PENTAHO

    cfg = _config(tmp_path, f"etl:\n  root: '{PENTAHO.as_posix()}'\n")
    assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE"]).exit_code == 0
    from sentinel.store import Store

    store = Store((tmp_path / "s.db").as_posix())
    rows, _ = store.query_findings(1, limit=500)
    assert any(f.rule_id.startswith("ETL_") for f in rows)

    # a category filter that excludes ETL and QRY leaves the ETL out
    assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--fail-on", "NONE", "--category", "STR"]).exit_code == 0
    rows2, _ = store.query_findings(2, limit=500)
    assert not any(f.rule_id.startswith("ETL_") for f in rows2)


# ---- audit --from-dump ----------------------------------------------------

@pytest.fixture
def fake_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    from contextlib import contextmanager

    from sentinel.dump.restore import Restored

    state: dict = {"calls": [], "dsns": []}

    @contextmanager
    def fake_restored(path, *, keep=False, pg_major=None, **kw):
        state["calls"].append((Path(path).name, keep, pg_major))
        yield Restored(dsn="postgresql://postgres:pw@127.0.0.1:1/restored", container="sentinel-dump-test", notes=("restore reported 2 errors; some objects may be missing",))

    async def fake_snapshot(dsn, profile, schemas, categories=None):
        state["dsns"].append(dsn)
        state["profile"] = profile
        return bad_snapshot()

    monkeypatch.setattr(cli, "restored_database", fake_restored)
    monkeypatch.setattr(cli, "snapshot_from_dsn", fake_snapshot)
    monkeypatch.setenv("SENTINEL_DSN", "postgresql://env@ignored/db")
    return state


def _dump(tmp_path: Path, name: str = "a.sql", dbname: str = "vendas") -> Path:
    p = tmp_path / name
    p.write_text(f"-- PostgreSQL database dump\n-- Dumped from database version 16.4\n{chr(92)}connect {dbname}\n", encoding="utf-8")
    return p


def test_from_dump_audits_the_restored_copy_and_skips_stats_rules(tmp_path: Path, fake_restore: dict) -> None:
    cfg = _config(tmp_path)
    dump = _dump(tmp_path)
    result = runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(dump), "--fail-on", "NONE", "--format", "json", "--pg-version", "15"])
    assert result.exit_code == 0, result.output
    assert fake_restore["calls"] == [("a.sql", False, 15)]
    assert fake_restore["dsns"] == ["postgresql://postgres:pw@127.0.0.1:1/restored"]  # env DSN ignored
    assert "pw" not in result.output
    from sentinel.dump import RESTORED_NOTE
    from sentinel.store import Store

    store = Store((tmp_path / "s.db").as_posix())
    assert RESTORED_NOTE in (tmp_path / "reports" / "sentinel-run-1.json").read_text(encoding="utf-8")
    assert "restore reported 2 errors" in (tmp_path / "reports" / "sentinel-run-1.json").read_text(encoding="utf-8")
    rows, _ = store.query_findings(1, limit=500)
    assert not {f.rule_id for f in rows} & {"STR_UNUSED_INDEX", "OPS_TABLE_BLOAT", "OPS_STALE_STATS", "QRY_TOP_COST"}


def test_restored_profile_disables_stats_rules_even_over_user_overrides() -> None:
    from factories import make_profile

    from sentinel.dump import STATS_RULES, restored_profile
    from sentinel.engine import severity_for

    base = make_profile({"rules": {"OPS_TABLE_BLOAT": {"enabled": True, "severity": "HIGH"}}})
    p = restored_profile(base)
    for rid in STATS_RULES:
        assert severity_for(rid, REGISTRY[rid].severity, p) is None
    assert severity_for("OPS_TABLE_BLOAT", REGISTRY["OPS_TABLE_BLOAT"].severity, base) is not None  # original untouched


def test_from_dump_flags_validation(tmp_path: Path, fake_restore: dict) -> None:
    cfg = _config(tmp_path)
    for flag in (["--keep"], ["--pg-version", "16"]):
        r = runner.invoke(cli.app, ["audit", "-c", str(cfg), *flag])
        assert r.exit_code == 2 and "--from-dump" in r.output
    missing = runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(tmp_path / "nope.sql")])
    assert missing.exit_code == 2 and "error:" in missing.output


def test_from_dump_keep_prints_how_to_inspect(tmp_path: Path, fake_restore: dict) -> None:
    r = runner.invoke(cli.app, ["audit", "-c", str(_config(tmp_path)), "--from-dump", str(_dump(tmp_path)), "--keep", "--fail-on", "NONE"])
    assert r.exit_code == 0, r.output
    assert "docker exec -it sentinel-dump-test psql -U postgres restored" in r.output
    assert "docker rm -f sentinel-dump-test" in r.output
    assert "pw@" not in r.output


def test_dump_target_is_stable_across_file_names() -> None:
    from sentinel.dump import dump_target
    from sentinel.dump.inspect import DumpInfo

    info = DumpInfo("plain", 16, "Vendas", frozenset())
    assert dump_target(info, Path("a.sql")) == dump_target(info, Path("b-2026.sql"))
    assert dump_target(info, Path("a.sql")) != dump_target(DumpInfo("plain", 16, "other", frozenset()), Path("a.sql"))
    assert dump_target(DumpInfo("custom", None, None, frozenset()), Path("x.dump")) == dump_target(DumpInfo("custom", None, None, frozenset()), Path("X.dump"))


def test_from_dump_runs_etl_cross_checks(tmp_path: Path, fake_restore: dict) -> None:
    from etl_fixtures import PENTAHO

    cfg = _config(tmp_path, f"etl:\n  root: '{PENTAHO.as_posix()}'\n")
    assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(_dump(tmp_path)), "--fail-on", "NONE"]).exit_code == 0
    from sentinel.store import Store

    rows, _ = Store((tmp_path / "s.db").as_posix()).query_findings(1, limit=500)
    assert any(f.rule_id.startswith("ETL_") for f in rows)


def test_from_dump_name_overrides_history_and_database(tmp_path: Path, fake_restore: dict) -> None:
    cfg = _config(tmp_path)
    a, b = _dump(tmp_path, "a.sql", "vendas"), _dump(tmp_path, "b.sql", "other")
    for d in (a, b):
        assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(d), "--name", "prod", "--fail-on", "NONE"]).exit_code == 0
    from sentinel.store import Store

    store = Store((tmp_path / "s.db").as_posix())
    assert store.get_run(1).target == store.get_run(2).target
    assert store.get_run(1).database == "prod"
    r = runner.invoke(cli.app, ["diff", "-c", str(cfg), "--from-dump", str(b), "--name", "prod"])
    assert r.exit_code == 0, r.output
    assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--name", "x"]).exit_code == 2


def test_from_dump_without_name_adds_note_and_uses_dbname(tmp_path: Path, fake_restore: dict) -> None:
    cfg = _config(tmp_path)
    nameless = tmp_path / "n.sql"
    nameless.write_text("-- PostgreSQL database dump\n-- Dumped from database version 16.4\n", encoding="utf-8")
    assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(nameless), "--fail-on", "NONE", "--format", "json"]).exit_code == 0
    assert "pass --name" in (tmp_path / "reports" / "sentinel-run-1.json").read_text(encoding="utf-8")
    assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(_dump(tmp_path)), "--fail-on", "NONE", "--format", "json"]).exit_code == 0
    text = (tmp_path / "reports" / "sentinel-run-2.json").read_text(encoding="utf-8")
    assert "pass --name" not in text and "vendas" in text


def test_diff_and_issues_from_dump_select_the_dump_history(tmp_path: Path, fake_restore: dict) -> None:
    cfg = _config(tmp_path)
    d = _dump(tmp_path)
    for _ in range(2):
        assert runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(d), "--fail-on", "NONE"]).exit_code == 0
    assert len(fake_restore["calls"]) == 2
    r = runner.invoke(cli.app, ["diff", "-c", str(cfg), "--from-dump", str(d)])
    assert r.exit_code == 0, r.output
    r = runner.invoke(cli.app, ["issues", "-c", str(cfg), "--from-dump", str(d)])
    assert r.exit_code == 0, r.output
    assert len(fake_restore["calls"]) == 2  # no restore for diff/issues
    other = _dump(tmp_path, "o.sql", "outra")
    r = runner.invoke(cli.app, ["diff", "-c", str(cfg), "--from-dump", str(other)])
    assert r.exit_code == 2 and "No completed audit" in r.output


def test_pg_version_below_13_rejected(tmp_path: Path, fake_restore: dict) -> None:
    r = runner.invoke(cli.app, ["audit", "-c", str(_config(tmp_path)), "--from-dump", str(_dump(tmp_path)), "--pg-version", "9"])
    assert r.exit_code == 2


def test_from_dump_never_stores_the_password(tmp_path: Path, fake_restore: dict) -> None:
    import sqlite3

    cfg = _config(tmp_path)
    for fmt in ("json", "html", "md"):
        r = runner.invoke(cli.app, ["audit", "-c", str(cfg), "--from-dump", str(_dump(tmp_path)), "--fail-on", "NONE", "--format", fmt])
        assert r.exit_code == 0
    blobs = [p.read_bytes() for p in (tmp_path / "reports").iterdir()]
    blobs.append((tmp_path / "s.db").read_bytes())
    con = sqlite3.connect(tmp_path / "s.db")
    for table in [row[0] for row in con.execute("select name from sqlite_master where type='table'")]:
        blobs.append(repr(con.execute(f'select * from "{table}"').fetchall()).encode())
    con.close()
    assert len(blobs) >= 5
    for blob in blobs:
        assert b":pw@" not in blob and b"postgres:pw" not in blob


def _etl_copy(tmp_path: Path) -> Path:
    import shutil

    from etl_fixtures import PENTAHO

    target = tmp_path / "etl"
    shutil.copytree(PENTAHO, target)
    return target


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_etl_organize_dry_run_prints_plan_and_changes_nothing(tmp_path: Path) -> None:
    root = _etl_copy(tmp_path)
    before = _tree(root)
    result = runner.invoke(cli.app, ["etl", "organize", str(root), "-c", str(_config(tmp_path))])
    assert result.exit_code == 0, result.output
    assert "kind|path|old|new|status" in result.output
    assert "planned" in result.output and "plan hash: " in result.output
    assert "apply with: sentinel etl organize" in result.output and "--apply --plan-hash " in result.output
    assert result.output.isascii()
    assert _tree(root) == before


def test_etl_organize_apply_requires_plan_hash(tmp_path: Path) -> None:
    root = _etl_copy(tmp_path)
    before = _tree(root)
    result = runner.invoke(cli.app, ["etl", "organize", str(root), "--apply", "-c", str(_config(tmp_path))])
    assert result.exit_code == 2
    assert "--plan-hash" in result.output
    assert _tree(root) == before


def test_etl_organize_apply_with_hash_and_wrong_hash(tmp_path: Path) -> None:
    root = _etl_copy(tmp_path)
    cfg = str(_config(tmp_path))
    before = _tree(root)
    bad = runner.invoke(cli.app, ["etl", "organize", str(root), "--apply", "--plan-hash", "000000000000", "-c", cfg])
    assert bad.exit_code == 2 and "plan changed" in bad.output
    assert _tree(root) == before
    dry = runner.invoke(cli.app, ["etl", "organize", str(root), "-c", cfg])
    digest = dry.output.split("plan hash: ")[1].split()[0]
    done = runner.invoke(cli.app, ["etl", "organize", str(root), "--apply", "--plan-hash", digest, "-c", cfg])
    assert done.exit_code == 0, done.output
    assert "backup: " in done.output and "applied" in done.output and done.output.isascii()
    assert _tree(root) != before
