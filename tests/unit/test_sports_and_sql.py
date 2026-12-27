from pathlib import Path

import pytest

from af_sports import all_sports, get_sport


def test_manifests_are_consistent():
    for s in all_sports():
        codes = [e.code for e in s.event_types]
        assert len(codes) == len(set(codes))
        assert s.pitch_length_cm > 0 and s.n_periods >= 1
        assert {m.name for m in s.metrics}
    assert {e.code for e in get_sport("football").event_types} >= {"pass", "shot"}
    with pytest.raises(KeyError):
        get_sport("hockey")


def test_migrations_parse_with_postgres_parser():
    pglast = pytest.importorskip("pglast")
    files = sorted(Path(__file__).parents[2].joinpath("infra/migrations/versions").glob("*.sql"))
    assert [f.name[:4] for f in files] == [f"{n:04d}" for n in range(1, len(files) + 1)] and len(files) >= 7
    for f in files:
        assert pglast.parse_sql(f.read_text())


def test_security_definer_functions_pin_search_path():
    for name, expected in (("0004_functions_grants", 6), ("0006_hardening", 7)):
        text = Path(__file__).parents[2].joinpath(f"infra/migrations/versions/{name}.sql").read_text()
        text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
        n_def = text.lower().count("security definer")
        assert n_def == expected
        assert text.count("set search_path = pg_catalog, pg_temp") >= n_def


def test_view_filter_functions_are_executable_by_reader_roles():
    """Functions called inside views are checked against the reader's privileges."""
    text = Path(__file__).parents[2].joinpath("infra/migrations/versions/0004_functions_grants.sql").read_text()
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    flat = " ".join(text.split())
    assert "grant execute on function read.allowed_matches(), read.is_wildcard() to api_rw, agent_ro, eval_rw" in flat
    assert "metrics_ro" not in flat.split("grant execute on function read.allowed_matches()")[1].split(";")[0]


def test_sql_of_the_api_lives_in_its_repo_package():
    root = Path(__file__).parents[2] / "services/api/af_api"
    files = [f for f in root.rglob("*.py") if f.parent.name != "repo"]
    assert len(files) > 10
    assert [f.name for f in files if ".execute(" in f.read_text(encoding="utf-8")] == []
