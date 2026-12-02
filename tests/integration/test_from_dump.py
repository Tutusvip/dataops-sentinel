import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import sentinel.cli as cli

pytestmark = pytest.mark.integration

runner = CliRunner()
FIXTURE = Path(__file__).parents[1] / "fixtures" / "dump" / "small.sql"
PG_CONTAINER = "projetomcp-postgres-1"
NOTE = "restored copy: usage statistics unavailable"


def _docker(*args: str, timeout: float = 120) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(["docker", *args], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


@pytest.fixture(autouse=True)
def _docker_required():
    res = _docker("version", "--format", "{{.Server.Version}}", timeout=20)
    if res is None or res.returncode != 0:
        pytest.skip("Docker is not available")
    yield
    left = _docker("ps", "-a", "--filter", "name=sentinel-dump-", "-q")
    assert left is not None and left.stdout.strip() == b"", "a sentinel-dump-* container was left behind"


def _config(tmp_path: Path) -> Path:
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(
        f"store_path: '{(tmp_path / 's.db').as_posix()}'\nreport_dir: '{(tmp_path / 'reports').as_posix()}'\n",
        encoding="utf-8",
    )
    return cfg


def _report(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "reports" / "sentinel-run-1.json").read_text(encoding="utf-8"))


def test_audit_from_plain_dump(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["audit", "-c", str(_config(tmp_path)), "--from-dump", str(FIXTURE), "--format", "json"])
    assert result.exit_code in (0, 1), result.output
    text = json.dumps(_report(tmp_path))
    assert "STR_NO_PK" in text and "vendas.pedido" in text
    assert NOTE in text


def test_audit_from_custom_dump(tmp_path: Path) -> None:
    probe = _docker("exec", PG_CONTAINER, "true", timeout=20)
    if probe is None or probe.returncode != 0:
        pytest.skip(f"{PG_CONTAINER} is not running")
    dump = _docker("exec", PG_CONTAINER, "pg_dump", "-Fc", "-U", "sentinel", "sentinel_test")
    assert dump is not None and dump.returncode == 0 and dump.stdout.startswith(b"PGDMP")
    path = tmp_path / "sentinel_test.dump"
    path.write_bytes(dump.stdout)
    result = runner.invoke(
        cli.app, ["audit", "-c", str(_config(tmp_path)), "--from-dump", str(path), "--pg-version", "16", "--format", "json"]
    )
    assert result.exit_code in (0, 1), result.output
    assert NOTE in json.dumps(_report(tmp_path))
