"""The deployment files agree with each other and with the settings of the code."""

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

from af_common.settings import Settings
from af_common.tokens import verify_token

ROOT = Path(__file__).parents[2]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")
PYTHON_SERVICES = ("api", "scheduler", "worker-cpu", "worker-gpu", "agent")


def make_env():
    spec = importlib.util.spec_from_file_location("make_env", ROOT / "scripts/make_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def values(text):
    return dict(line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))


@pytest.mark.parametrize("name", PYTHON_SERVICES)
def test_variables_of_a_service_are_known_settings(name):
    env = COMPOSE["services"][name]["environment"]
    unknown = [k for k in env if k.removeprefix("AF_").lower() not in Settings.model_fields]
    assert not unknown


def test_every_required_variable_is_in_the_example():
    needed = set(re.findall(r"\$\{(\w+):\?", (ROOT / "docker-compose.yml").read_text(encoding="utf-8")))
    assert needed and needed <= set(values(EXAMPLE))
    used = set(re.findall(r"\$\{(\w+)", (ROOT / "docker-compose.yml").read_text(encoding="utf-8")))
    assert set(values(EXAMPLE)) <= used  # nothing in the example is ignored


def test_generated_env_is_complete_and_the_admin_token_fits_the_hash():
    text, admin = make_env().build(EXAMPLE)
    env = values(text)
    assert "change-me" not in env.values() and admin not in text
    assert verify_token(admin, env["AF_ADMIN_TOKEN_HASH"])
    assert verify_token(env["AF_AGENT_SERVICE_TOKEN"], env["AF_AGENT_SERVICE_TOKEN_HASH"])
    assert len(env["AF_S3_API_ACCESS_KEY"]) == 20 and len(env["MINIO_ROOT_PASSWORD"]) == 40
    assert values(make_env().build(EXAMPLE)[0])["POSTGRES_PASSWORD"] != env["POSTGRES_PASSWORD"]


def test_images_are_pinned_and_storage_root_stays_with_the_storage():
    for name, svc in COMPOSE["services"].items():
        if "build" not in svc:
            assert "@sha256:" in svc["image"], name
        if name not in ("minio", "minio-init"):
            assert "MINIO_ROOT" not in str(svc["environment"] if "environment" in svc else ""), name


def test_only_caddy_is_reachable_and_only_the_agent_can_go_out():
    services = COMPOSE["services"]
    assert [n for n, s in services.items() if "ports" in s] == ["caddy"]
    assert COMPOSE["networks"]["internal"] == {"internal": True}
    assert {n for n, s in services.items() if s["networks"] != ["internal"]} == {"caddy", "agent"}


def test_python_packages_used_by_the_services_are_declared():
    """The image has no development packages, so an undeclared import breaks only there."""
    import tomllib

    optional = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    for extra in ("api", "pipeline"):
        assert "celery[redis]>=5.4" in optional[extra]
