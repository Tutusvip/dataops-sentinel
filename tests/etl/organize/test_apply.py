import os
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from etl_fixtures import LAYERED, PENTAHO as FIXTURES
from factories import make_profile

from sentinel.errors import SentinelError
from sentinel.etl.organize import apply as apply_mod
from sentinel.etl.organize.apply import apply_plan
from sentinel.etl.organize.plan import build_plan

NOW = datetime(2026, 10, 7, 12, 0, 0)
DIR = "${Internal.Entry.Current.Directory}"
PROFILE = make_profile({**LAYERED, "etl": {}})
BACKUP = "etl_sentinel_backup_20261007-120000.zip"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    target = tmp_path / "etl"
    shutil.copytree(FIXTURES, target)
    return target


def snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def dirs_of(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_dir())


def write_job(root: Path) -> None:
    (root / "JOBS" / "ESTOQUE.kjb").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<job><name>E</name><entries><entry><name>Start</name><type>SPECIAL</type></entry>'
        f"<entry><name>Est</name><type>TRANS</type><filename>{DIR}/../TRUSTED/Hana_TRUSTED_Est.ktr</filename></entry></entries><hops/></job>\n"
    )


def run(root: Path, profile=PROFILE, **kw):
    plan = build_plan(root, profile)
    return plan, apply_plan(root, plan, plan.hash, profile, now=NOW, **kw)


def test_apply_edits_steps_files_and_references(root: Path) -> None:
    write_job(root)
    before = snapshot(root)
    plan, result = run(root)
    after = snapshot(root)
    names = os.listdir(root / "TRUSTED")
    assert "HANA_TRUSTED_Est.ktr" in names and "Hana_TRUSTED_Est.ktr" not in names
    raw = after["RAW/HANA_RAW_Fin.ktr"].decode()
    assert "<from>Ler sapdb.oinv</from>" in raw and "<name>Gravar raw.oinv</name>" in raw and "HANA 19" not in raw
    assert b"HANA_TRUSTED_Est.ktr</filename>" in after["JOBS/ESTOQUE.kjb"]
    # outside the edited spans every byte is identical
    undone = after["RAW/HANA_RAW_Fin.ktr"].replace(b"Ler sapdb.oinv", b"HANA 19").replace(b"Gravar raw.oinv", b"RAW 1")
    assert undone == before["RAW/HANA_RAW_Fin.ktr"]
    assert after["JOBS/ESTOQUE.kjb"].replace(b"HANA_TRUSTED_Est", b"Hana_TRUSTED_Est") == before["JOBS/ESTOQUE.kjb"]
    assert [r for i, r in result.results if i.safe] and all(r == "applied" for i, r in result.results if i.safe)
    with zipfile.ZipFile(result.backup) as zf:
        assert {n: zf.read(n) for n in zf.namelist()} == before
    assert result.backup == root.parent / BACKUP
    assert not any(i.safe for i in build_plan(root, PROFILE).items)


def test_hash_mismatch_is_refused(root: Path) -> None:
    before = snapshot(root)
    plan = build_plan(root, PROFILE)
    with pytest.raises(SentinelError, match="plan changed since it was shown"):
        apply_plan(root, plan, "deadbeef0000", PROFILE, now=NOW)
    assert snapshot(root) == before and not list(root.parent.glob("*.zip"))


def test_existing_backup_is_refused(root: Path) -> None:
    plan = build_plan(root, PROFILE)
    (root.parent / BACKUP).write_bytes(b"x")
    before = snapshot(root)
    with pytest.raises(SentinelError, match="already exists"):
        apply_plan(root, plan, plan.hash, PROFILE, now=NOW)
    assert snapshot(root) == before and (root.parent / BACKUP).read_bytes() == b"x"


def test_failed_verification_rolls_back_everything(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_job(root)
    before, dirs = snapshot(root), dirs_of(root)

    def boom(*a, **k):
        raise SentinelError("injected")

    monkeypatch.setattr(apply_mod, "_verify", boom)
    plan = build_plan(root, PROFILE)
    with pytest.raises(SentinelError, match=r"rolled back \(injected\); backup: .*\.zip"):
        apply_plan(root, plan, plan.hash, PROFILE, now=NOW)
    assert snapshot(root) == before
    assert "Hana_TRUSTED_Est.ktr" in os.listdir(root / "TRUSTED")
    assert dirs_of(root) == dirs
    assert not list(root.rglob("*.sentinel-tmp"))
    assert (root.parent / BACKUP).exists()


def test_keyboard_interrupt_rolls_back_and_reraises(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = snapshot(root)

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(apply_mod, "_verify", interrupt)
    plan = build_plan(root, PROFILE)
    with pytest.raises(KeyboardInterrupt):
        apply_plan(root, plan, plan.hash, PROFILE, now=NOW)
    assert snapshot(root) == before
    assert "Hana_TRUSTED_Est.ktr" in os.listdir(root / "TRUSTED")


def test_failure_after_move_reverts_move(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = make_profile({**LAYERED, "etl": {"archive_dir": str(tmp_path / "archive" / "deep")}})
    before, dirs = snapshot(root), dirs_of(root)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(apply_mod, "_verify", boom)
    plan = build_plan(root, profile)
    assert any(i.kind == "move" and i.safe for i in plan.items)
    with pytest.raises(SentinelError, match="RuntimeError"):
        apply_plan(root, plan, plan.hash, profile, now=NOW)
    assert snapshot(root) == before and dirs_of(root) == dirs
    assert not (tmp_path / "archive").exists()


def test_move_applies(tmp_path: Path, root: Path) -> None:
    profile = make_profile({**LAYERED, "etl": {"archive_dir": str(tmp_path / "archive")}})
    run(root, profile)
    assert not (root / "OBSOLETO_x").exists()
    assert (tmp_path / "archive" / "OBSOLETO_x" / "HANA_TRUSTED_Fin.ktr").exists()


def test_case_only_rename_uses_temporary_name(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    real = os.rename

    def spy(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        real(src, dst)

    monkeypatch.setattr(apply_mod.os, "rename", spy)
    run(root)
    assert calls == [
        ("Hana_TRUSTED_Est.ktr", "Hana_TRUSTED_Est.ktr.sentinel-tmp"),
        ("Hana_TRUSTED_Est.ktr.sentinel-tmp", "HANA_TRUSTED_Est.ktr"),
    ]
    assert "HANA_TRUSTED_Est.ktr" in os.listdir(root / "TRUSTED")


def ktr(prolog: str, name: str) -> str:
    return (
        f"{prolog}\n<transformation><info><name>t</name></info>"
        f"<order><hop><from>Table input</from><to>{name}</to><enabled>Y</enabled></hop></order>"
        "<step><name>Table input</name><type>TableInput</type><sql>SELECT * FROM oinv</sql></step>"
        f"<step><name>{name}</name><type>Dummy</type></step></transformation>\n"
    )


@pytest.mark.parametrize(
    ("prolog", "codec", "bom"),
    [
        ('<?xml version="1.0" encoding="UTF-8"?>', "utf-8", b"\xef\xbb\xbf"),
        ('<?xml version="1.0" encoding="ISO-8859-1"?>', "latin-1", b""),
    ],
)
def test_encoding_and_bom_are_kept(tmp_path: Path, prolog: str, codec: str, bom: bytes) -> None:
    root = tmp_path / "e"
    (root / "RAW").mkdir(parents=True)
    path = root / "RAW" / "A_x.ktr"
    other = "Saída"
    original = bom + ktr(prolog, other).encode(codec)
    path.write_bytes(original)
    plan = build_plan(root, PROFILE)
    assert any(i.kind == "step" and i.safe for i in plan.items)
    apply_plan(root, plan, plan.hash, PROFILE, now=NOW)
    out = path.read_bytes()
    assert out.startswith(bom) and other.encode(codec) in out
    assert out.replace(b"Ler oinv", b"Table input") == original
