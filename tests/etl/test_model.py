from sentinel.etl.model import (
    EtlConnection, EtlFile, EtlHop, EtlJob, EtlJobEntry, EtlProject, EtlStatement, EtlStep, EtlUnit, EtlWrite,
)
from sentinel.models import Snapshot


def sample_project() -> EtlProject:
    unit = EtlUnit(
        "TRUSTED/HANA_TRUSTED_Fin.ktr", "pentaho_transformation", "HANA_TRUSTED_Fin", "promove", "trusted",
        steps=(EtlStep("RAW 1", "TableInput", True, True, (("sql", "SELECT * FROM raw.oinv"),)),),
        connections=(EtlConnection("db", "POSTGRESQL", "localhost", "analytics_db", True, False),),
        reads=("raw.oinv",), writes=(EtlWrite("trusted.fatura", "truncate_insert", "TRUSTED 1"),),
        statements=(EtlStatement("SELECT * FROM raw.oinv", "RAW 1", "source"),),
        disabled_hops=(("A", "B"),),
    )
    job = EtlJob(
        "JOBS/CARGA.kjb", "CARGA", "", None,
        entries=(EtlJobEntry("T", "transformation", "C:\\BI\\ETL\\TRUSTED\\HANA_TRUSTED_Fin.ktr", "TRUSTED/HANA_TRUSTED_Fin.ktr"),),
        hops=(EtlHop("Start", "T", "always", True),), has_logging=False,
    )
    return EtlProject("C:/etl", units=(unit,), jobs=(job,), files=(EtlFile("TRUSTED/HANA_TRUSTED_Fin.ktr", 10, False, "pentaho"),), notes=("x",))


def test_step_option_lookup() -> None:
    step = sample_project().units[0].steps[0]
    assert step.option("sql") == "SELECT * FROM raw.oinv"
    assert step.option("missing", "d") == "d"


def test_project_roundtrip_through_snapshot_json() -> None:
    snap = Snapshot("db", etl=sample_project())
    assert Snapshot.from_json(snap.to_json()) == snap
    assert Snapshot.from_json(Snapshot("db").to_json()).etl is None


def test_lookup_helpers() -> None:
    p = sample_project()
    assert p.unit("TRUSTED/HANA_TRUSTED_Fin.ktr").name == "HANA_TRUSTED_Fin"
    assert p.job("JOBS/CARGA.kjb").name == "CARGA"
    assert p.unit("nope") is None
