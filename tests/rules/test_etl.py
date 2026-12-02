from etl_fixtures import LAYERED, PENTAHO
from factories import col, etl_job, etl_project, etl_unit, hits, make_profile, objects, snap, table, with_etl

from sentinel.etl.model import EtlConnection, EtlFile, EtlHop, EtlJobEntry, EtlStep, EtlWrite
from sentinel.etl.scan import scan
from sentinel.models import Snapshot
from sentinel.rules import REGISTRY


def _fixture() -> Snapshot:
    return with_etl(snap(), scan(PENTAHO, make_profile(LAYERED)))


def test_findings_on_the_pentaho_fixture() -> None:
    s = _fixture()
    assert objects("ETL_STORED_PASSWORD", s) == {"etl:TRUSTED/HANA_TRUSTED_Fin.ktr#analytics_db", "etl:RAW/HANA_RAW_Fin.ktr#sap_hana"}
    assert objects("ETL_HARDCODED_HOST", s) == {"etl:RAW/HANA_RAW_Fin.ktr#sap_hana"}
    assert objects("ETL_POSITIONAL_MAPPING", s) == {"etl:TRUSTED/HANA_TRUSTED_Fin.ktr#TRUSTED 1"}
    assert objects("ETL_SMALL_COMMIT", s) == {"etl:TRUSTED/HANA_TRUSTED_Fin.ktr#TRUSTED 1"}
    assert objects("ETL_ORPHAN_STEP", s) == {"etl:TRUSTED/HANA_TRUSTED_Fin.ktr#Lixo"}
    assert objects("ETL_DISABLED_HOP", s) == {"etl:TRUSTED/HANA_TRUSTED_Fin.ktr#MAP -> Descartar"}
    assert objects("ETL_NO_ERROR_PATH", s) == {"etl:JOBS/CARGA.kjb"}
    assert objects("ETL_NO_LOGGING", s) == {"etl:JOBS/CARGA.kjb"}
    assert objects("ETL_ABSOLUTE_PATH", s) == {"etl:JOBS/CARGA.kjb#RAW Fin", "etl:JOBS/CARGA.kjb#Sumiu"}
    assert objects("ETL_BROKEN_REFERENCE", s) == {"etl:JOBS/CARGA.kjb#Sumiu"}
    # evil_utf16.ktr was added to the fixture after the brief was written; it is skipped as UnsafeXml too
    assert objects("ETL_UNPARSEABLE_FILE", s) == {"etl:evil.ktr", "etl:broken.ktr", "etl:evil_utf16.ktr"}
    assert objects("ETL_OBSOLETE_IN_TREE", s) == {"etl:OBSOLETO_x/"}
    assert objects("ETL_MISSING_DESCRIPTION", s) == {"etl:RAW/HANA_RAW_Fin.ktr", "etl:JOBS/CARGA.kjb"}
    names = {h.object_name: h for h in hits("ETL_GENERIC_STEP_NAME", s)}
    assert set(names) == {
        "etl:RAW/HANA_RAW_Fin.ktr#HANA 19",
        "etl:RAW/HANA_RAW_Fin.ktr#RAW 1",
        "etl:TRUSTED/HANA_TRUSTED_Fin.ktr#RAW 1",
        "etl:TRUSTED/HANA_TRUSTED_Fin.ktr#TRUSTED 1",
    }
    assert "Ler sapdb.oinv" in names["etl:RAW/HANA_RAW_Fin.ktr#HANA 19"].fix_sql
    assert "Gravar trusted.fatura" in names["etl:TRUSTED/HANA_TRUSTED_Fin.ktr#TRUSTED 1"].fix_sql
    assert objects("ETL_FILE_NAMING", s) == {"etl:TRUSTED/Hana_TRUSTED_Est.ktr"}
    assert objects("ETL_FULL_RELOAD", s) == {"etl:TRUSTED/HANA_TRUSTED_Fin.ktr#TRUSTED 1", "etl:RAW/HANA_RAW_Fin.ktr#RAW 1"}


def test_messages_and_fixes_are_ascii_and_never_carry_secrets() -> None:
    s = _fixture()
    count = 0
    for spec in REGISTRY.values():
        if spec.category.value != "ETL":
            continue
        for h in spec.check(s, make_profile(LAYERED)):
            count += 1
            assert "Encrypted" not in f"{h.message} {h.fix_sql}"
            assert h.object_name.startswith("etl:")
            assert h.message.isascii() and (h.fix_sql or "").isascii()
    assert count > 20


def test_no_etl_means_no_hits() -> None:
    s = snap()
    assert s.etl is None
    etl_rules = [spec for spec in REGISTRY.values() if spec.category.value == "ETL"]
    assert len(etl_rules) == 23
    for spec in etl_rules:
        assert list(spec.check(s, make_profile())) == [], spec.id


def test_stored_password_in_jobs() -> None:
    conn = EtlConnection("c", "POSTGRESQL", "h", "d", True, False)
    s = with_etl(snap(), etl_project(etl_job("j.kjb", connections=(conn,))))
    (hit,) = hits("ETL_STORED_PASSWORD", s)
    assert hit.object_name == "etl:j.kjb#c" and hit.object_type == "etl_connection"
    assert "reversible" in hit.message


def test_hardcoded_host_message_and_exemptions() -> None:
    hosts = (("a", "10.0.0.1"), ("b", "localhost"), ("c", "127.0.0.1"), ("d", "${H}"), ("e", ""))
    conns = tuple(EtlConnection(n, "POSTGRESQL", h, "d", False, False) for n, h in hosts)
    s = with_etl(snap(), etl_project(etl_unit("u.ktr", connections=conns)))
    (hit,) = hits("ETL_HARDCODED_HOST", s)
    assert hit.object_name == "etl:u.ktr#a" and hit.message == "connection host is hard-coded (POSTGRESQL 10.0.0.1)"


def _out(name: str, kind: str = "TableOutput", **opts: str) -> EtlStep:
    return EtlStep(name, kind, True, True, tuple(opts.items()))


def test_small_commit_respects_min_commit_size() -> None:
    steps = (_out("w1", commit="500"), _out("w2", "Update", commit="abc"), _out("w3", "Dummy", commit="1"))
    s = with_etl(snap(), etl_project(etl_unit("u.ktr", steps=steps)))
    assert objects("ETL_SMALL_COMMIT", s) == {"etl:u.ktr#w1"}
    assert objects("ETL_SMALL_COMMIT", s, make_profile({"etl": {"min_commit_size": 100}})) == set()
    assert hits("ETL_SMALL_COMMIT", s)[0].message == "commit size 500 (< 1000) slows bulk loads"


def test_full_reload_mentions_rows_when_the_table_is_big() -> None:
    u = etl_unit("u.ktr", writes=(EtlWrite("trusted.fatura", "truncate_insert", "w"), EtlWrite("trusted.x", "insert", "w2")))
    small = with_etl(snap(table("trusted.fatura", col("id"), rows=10)), etl_project(u))
    big = with_etl(snap(table("trusted.fatura", col("id"), rows=2_000_000)), etl_project(u))
    assert hits("ETL_FULL_RELOAD", small)[0].message == "trusted.fatura is fully reloaded (truncate + insert)"
    assert hits("ETL_FULL_RELOAD", big)[0].message.endswith("; ~2000000 rows: consider incremental loads")
    assert objects("ETL_FULL_RELOAD", big) == {"etl:u.ktr#w"}


def test_error_path_logging_and_references() -> None:
    entries = (
        EtlJobEntry("a", "transformation", "/abs/a.ktr", "x/a.ktr"),
        EtlJobEntry("b", "job", "${Internal.Entry.Current.Directory}/b.kjb", "jobs/b.kjb"),
        EtlJobEntry("c", "sql", "\\\\srv\\c.sql", None),
    )
    bare = etl_job("jobs/j.kjb", entries=entries, has_logging=True, hops=(EtlHop("a", "b", "success", True),))
    s = with_etl(snap(), etl_project(bare))
    assert objects("ETL_NO_ERROR_PATH", s) == {"etl:jobs/j.kjb"}
    assert objects("ETL_NO_LOGGING", s) == set()
    assert objects("ETL_ABSOLUTE_PATH", s) == {"etl:jobs/j.kjb#a"}  # sql entries are not checked
    assert hits("ETL_ABSOLUTE_PATH", s)[0].fix_sql == "${Internal.Entry.Current.Directory}/../x/a.ktr"
    ok = etl_job("j2.kjb", has_logging=True, entries=(EtlJobEntry("m", "mail", "", None),))
    ok2 = etl_job("j3.kjb", has_logging=True, hops=(EtlHop("a", "b", "failure", True),))
    assert objects("ETL_NO_ERROR_PATH", with_etl(snap(), etl_project(ok, ok2))) == set()


def test_disabled_job_hops_and_description() -> None:
    j = etl_job("j.kjb", description="", hops=(EtlHop("a", "b", "success", False), EtlHop("b", "c", "success", True)))
    u = etl_unit("s.sql", kind="sql_script", description="")
    s = with_etl(snap(), etl_project(j, u))
    assert objects("ETL_DISABLED_HOP", s) == {"etl:j.kjb#a -> b"}
    assert objects("ETL_MISSING_DESCRIPTION", s) == {"etl:j.kjb"}


def test_generic_names_custom_patterns_and_type_names() -> None:
    steps = (
        EtlStep("Table input 2", "TableInput", True, True, (("sql", "SELECT 1 FROM a.b"),)),
        EtlStep("TableInput", "TableInput", True, True),
        EtlStep("Chamar", "ExecSQL", True, True, (("sql", "CALL x.y();"),)),
        EtlStep("Passo X", "Dummy", True, True),
        EtlStep("Calcula margem", "Calculator", True, True),
        EtlStep("Select values 3", "SelectValues", True, True),
    )
    s = with_etl(snap(), etl_project(etl_unit("u.ktr", steps=steps)))
    got = {h.object_name.split("#")[1]: h for h in hits("ETL_GENERIC_STEP_NAME", s)}
    assert set(got) == {"Table input 2", "TableInput", "Select values 3"}
    assert got["Table input 2"].fix_sql == "-- suggested name: Ler a.b"
    assert got["Select values 3"].fix_sql is None
    custom = make_profile({"etl": {"generic_step_patterns": ["^Passo"]}})
    assert "Passo X" in {h.object_name.split("#")[1] for h in hits("ETL_GENERIC_STEP_NAME", s, custom)}
    call = etl_unit("v.ktr", steps=(EtlStep("Step 1", "ExecSQL", True, True, (("sql", "CALL x.y();"),)),))
    (h,) = hits("ETL_GENERIC_STEP_NAME", with_etl(snap(), etl_project(call)))
    assert h.fix_sql == "-- suggested name: Executar x.y"


def _files(*paths: str, obsolete: bool = False) -> list[EtlFile]:
    return [EtlFile(p, 1, obsolete, "pentaho") for p in paths]


def test_file_naming_with_pattern_and_without() -> None:
    s = with_etl(snap(), etl_project(files=_files("a/OK_one.ktr", "a/bad.ktr", "b/Readme.txt", "c/Other.sql")))
    p = make_profile({"etl": {"file_name_pattern": r"[A-Z]+_[a-z]+\.(ktr|kjb|sql)"}})
    assert objects("ETL_FILE_NAMING", s, p) == {"etl:a/bad.ktr", "etl:c/Other.sql"}
    assert hits("ETL_FILE_NAMING", s, p)[0].message.startswith("file name does not match ")
    tie = with_etl(snap(), etl_project(files=_files("a/Hana_x.ktr", "a/HANA_y.ktr")))
    assert objects("ETL_FILE_NAMING", tie) == set()
    obs = _files("a/HANA_x.ktr", "a/HANA_y.ktr") + _files("old/hana_z.ktr", obsolete=True)
    assert objects("ETL_FILE_NAMING", with_etl(snap(), etl_project(files=obs))) == set()
    three = _files("a/HANA_x.ktr", "a/HANA_y.ktr", "a/Hana_z.ktr")
    (h,) = hits("ETL_FILE_NAMING", with_etl(snap(), etl_project(files=three)))
    assert h.message == "'Hana' spelled differently from most files ('HANA')"


def test_obsolete_folders_counted_once_per_top_folder() -> None:
    files = _files("x/backup/a.ktr", "x/backup/deep/b.ktr", "y/OLD_bkp/c.ktr", "z/ok.ktr", obsolete=True)
    found = {h.object_name: h for h in hits("ETL_OBSOLETE_IN_TREE", with_etl(snap(), etl_project(files=files)))}
    assert set(found) == {"etl:x/backup/", "etl:y/OLD_bkp/"}
    assert found["etl:x/backup/"].message == "2 file(s) in an obsolete/backup folder inside the active ETL tree"
    assert found["etl:x/backup/"].fix_sql == "-- move to archive_dir or version control"


def _generic(steps, unit_kw=None) -> set[str]:
    s = with_etl(snap(), etl_project(etl_unit("u.ktr", steps=tuple(steps), **(unit_kw or {}))))
    return {h.object_name.split("#")[1] for h in hits("ETL_GENERIC_STEP_NAME", s)}


def test_generic_name_needs_word_separator_number() -> None:
    names = ["CRD1", "SAP2", "HANA 10", "RAW_4"]
    got = _generic(EtlStep(n, "Dummy", True, True) for n in names)
    assert got == {"HANA 10", "RAW_4"}


def test_generic_name_exempt_when_equal_to_table() -> None:
    reads = EtlStep("OINV 2", "TableInput", True, True, (("sql", "SELECT a FROM raw.oinv_2"),))
    assert _generic([reads]) == {"OINV 2"}  # not the same name
    same = EtlStep("OINV 2", "TableInput", True, True, (("sql", 'SELECT a FROM raw."OINV 2"'),))
    assert _generic([same]) == set()
    out = EtlStep("Dim 3", "TableOutput", True, True, (("table", "dim 3"),))
    assert _generic([out]) == set()
    writes = EtlStep("Fato 5", "TableOutput", True, True)
    assert _generic([writes], {"writes": (EtlWrite("gold.fato 5", "insert", "Fato 5"),)}) == set()


def test_absolute_path_detects_file_scheme() -> None:
    e = EtlJobEntry("f", "transformation", "file:///srv/a.ktr", None)
    s = with_etl(snap(), etl_project(etl_job("j.kjb", entries=(e,))))
    assert objects("ETL_ABSOLUTE_PATH", s) == {"etl:j.kjb#f"}


def test_unparseable_note_uses_actual_reason() -> None:
    s = with_etl(snap(), etl_project(notes=["big.ktr skipped (too large)"]))
    assert hits("ETL_UNPARSEABLE_FILE", s)[0].message == "file skipped (too large)"
