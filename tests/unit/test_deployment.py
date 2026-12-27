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


def test_ci_tests_the_images_of_the_stack():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    for name in ("postgres", "caddy"):
        assert COMPOSE["services"][name]["image"] in ci, name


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
    closed = {n for n, net in COMPOSE["networks"].items() if net.get("internal")}
    assert {n for n, s in services.items() if set(s["networks"]) - closed} == {"caddy", "agent"}


def test_the_queue_is_closed_for_everybody_who_does_not_use_it():
    """A message in the queue starts a task, so the agent, which talks to a language model, must not reach Redis."""
    services = COMPOSE["services"]
    assert {n for n, s in services.items() if "queue" in s["networks"]} == {
        "redis", "api", "scheduler", "worker-cpu", "worker-gpu"}
    redis = services["redis"]
    assert redis["networks"] == ["queue"]
    assert redis["command"][redis["command"].index("--requirepass") + 1] == "${AF_REDIS_PASSWORD}"
    assert "PONG" in redis["healthcheck"]["test"][1]  # `redis-cli ping` alone succeeds without the password too
    for name in ("api", "scheduler", "worker-cpu", "worker-gpu"):
        assert "${AF_REDIS_PASSWORD:?" in services[name]["environment"]["AF_REDIS_URL"], name
    assert "AF_REDIS_URL" not in services["agent"]["environment"]


def test_health_of_the_scheduler_is_not_its_metrics_page():
    assert "9101/healthz" in COMPOSE["services"]["scheduler"]["healthcheck"]["test"][-1]


def test_an_update_adds_only_the_missing_settings(tmp_path, capsys):
    mod, env = make_env(), tmp_path / ".env"
    full = mod.build(EXAMPLE)[0]
    old = "".join(line + "\n" for line in full.splitlines() if not line.startswith(("AF_REDIS_PASSWORD", "AF_BACKUP")))
    env.write_text(old.rstrip("\n"), encoding="utf-8")
    assert mod.add_missing(env, EXAMPLE) == 0
    text = env.read_text(encoding="utf-8")
    assert text.startswith(old) and values(text).keys() == values(EXAMPLE).keys()
    assert len(values(text)["AF_REDIS_PASSWORD"]) == 40 and values(text)["AF_BACKUP_KEEP_DAYS"] == "30"
    assert values(text)["AF_REDIS_PASSWORD"] not in capsys.readouterr().out
    assert mod.add_missing(env, EXAMPLE) == 0 and env.read_text(encoding="utf-8") == text
    # a new password of the database would not match its volume: this is said and not done
    env.write_text(old.replace("POSTGRES_PASSWORD=", "X="), encoding="utf-8")
    assert mod.add_missing(env, EXAMPLE) == 1
    assert "POSTGRES_PASSWORD" in capsys.readouterr().out and "POSTGRES_PASSWORD" not in values(env.read_text(encoding="utf-8"))


def test_every_third_party_import_of_a_service_is_declared_by_its_own_extra():
    """The image has no development packages, so an undeclared import breaks only there. Each service is checked against
    its own extra: the image installs all of them, which would hide a gap."""
    import ast
    import sys
    import tomllib

    first_party = {"af_common", "af_contracts", "af_sports", "af_api", "af_pipeline", "af_agent"}
    # import name -> the requirement that provides it; a sub-package of a distribution names its extra
    provided_by = {
        "fastapi": "fastapi", "starlette": "fastapi", "uvicorn": "uvicorn", "httpx": "httpx",
        "pydantic": "pydantic", "pydantic_settings": "pydantic-settings", "psycopg": "psycopg",
        "psycopg_pool": "psycopg[pool]", "boto3": "boto3", "botocore": "boto3", "celery": "celery",
        "redis": "celery[redis]", "prometheus_client": "prometheus-client", "anthropic": "anthropic",
    }
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    def imports(dirs):
        found = set()
        for d in dirs:
            for path in (ROOT / d).rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                    if isinstance(node, ast.Import):
                        found |= {a.name.split(".")[0] for a in node.names}
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        found.add(node.module.split(".")[0])
        return found

    def declared(extra):
        out: dict[str, set[str]] = {}
        for spec in project["dependencies"] + project["optional-dependencies"].get(extra, []):
            m = re.match(r"([A-Za-z0-9_.-]+)(?:\[([^\]]*)\])?", spec)
            assert m, spec
            out.setdefault(m.group(1).lower().replace("_", "-"), set()).update(
                x.strip() for x in (m.group(2) or "").split(",") if x.strip())
        return out

    shared = ("packages/common", "packages/contracts", "packages/sports")
    for name, (folder, extra) in {"api": ("services/api", "api"), "pipeline": ("services/cv-pipeline", "pipeline"),
                                  "agent": ("services/agent", "agent")}.items():
        names = imports([folder, *shared])
        unknown = {n for n in names - first_party - set(sys.stdlib_module_names) if n not in provided_by}
        assert not unknown, f"{name}: imports that this test does not know: {sorted(unknown)}"
        have = declared(extra)
        for n in sorted(names & set(provided_by)):
            dist, _, extras = provided_by[n].partition("[")
            wanted = {x for x in extras.rstrip("]").split(",") if x}
            assert dist in have and wanted <= have[dist], f"{name}: {n} needs {provided_by[n]} in the {extra} extra"


CADDY = (ROOT / "infra/caddy/Caddyfile").read_text(encoding="utf-8")


def test_media_is_revalidated_at_every_use_so_a_revoked_link_stops_at_once():
    """A browser may keep the bytes, but it asks the api again each time (forward_auth): a revoked link gets no media."""
    assert 'header_down Cache-Control "private, no-cache"' in CADDY
    assert "max-age" not in CADDY.split("handle /media/*")[1].split("handle /actionflow/")[0]


def test_addresses_in_the_access_log_are_masked_in_every_field_that_has_one():
    for field in ("request>remote_ip", "request>client_ip", "request>headers>X-Forwarded-For"):
        block = CADDY.split(f"{field} ip_mask {{")[1].split("}")[0]
        assert "ipv4 24" in block and "ipv6 48" in block, field


def test_the_error_log_of_caddy_has_the_same_filter_as_the_access_log():
    """An error line repeats the request (a share token in the path, the full address): it is filtered too."""
    snippet = CADDY.split("(af_log) {", 1)[1].split("\n}\n", 1)[0]
    assert 'request>uri regexp "/v1/shared/[^/?]+"' in snippet and 'request>uri regexp "\\?.*"' in snippet
    assert "request>headers>Cookie delete" in snippet and "request>headers>Authorization delete" in snippet
    global_block = CADDY.split("{$AF_SITE_ADDRESS", 1)[0]
    assert "import af_log" in global_block and CADDY.count("import af_log") == 2


BACKUP = ROOT / "infra/backup/backup.sh"
STUBS = {
    # a dump is "FAKE DUMP" unless the test breaks it; the database answers with the tables and one migration
    "pg_dump": 'for a in "$@"; do case $a in --file=*) f=${a#--file=} ;; esac; done\n'
               'echo dump >> "$STUB_LOG"\n'
               'sleep "${STUB_SLOW:-0}"\n'
               'if [ -n "$STUB_DOWN" ]; then echo "pg_dump: connection refused" >&2; exit 1; fi\n'
               'if [ -n "$STUB_BROKEN" ]; then out=BROKEN; else out="FAKE DUMP"; fi\n'
               'if [ -n "${f:-}" ]; then echo "$out" > "$f"; else echo "$out"; fi\n',
    "pg_restore": 'for a in "$@"; do last=$a; done\n'
                  'if [ -f "$last" ]; then in=$(cat "$last"); else in=$(cat); fi\n'
                  'case "$in" in *BROKEN*) echo "pg_restore: error: end of file" >&2; exit 1 ;; esac\n',
    "psql": 'case "$*" in *count*) echo "1 1 1" ;; *pg_database_size*) echo "${STUB_NEED_KB:-1}" ;; *) printf "core.match\\npublic.af_schema_migrations\\n" ;; esac\n',
    "createdb": "exit 0\n",
    "dropdb": "exit 0\n",
}


@pytest.fixture
def backup_env(tmp_path, monkeypatch):
    """The script with stand-ins for the Postgres tools: it runs here, where there is no Postgres."""
    bin_dir, backups = tmp_path / "bin", tmp_path / "backups"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "stub.log"
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("BACKUP_DIR", str(backups))
    monkeypatch.setenv("PGDATABASE", "actionflow")
    monkeypatch.delenv("STUB_BROKEN", raising=False)
    monkeypatch.delenv("STUB_DOWN", raising=False)
    monkeypatch.delenv("AF_BACKUP_PASSPHRASE", raising=False)
    return backups, log


def run_backup(*args, **env):
    import os
    import subprocess

    return subprocess.run(["sh", str(BACKUP), *args], env={**os.environ, **env}, capture_output=True, text=True,
                          timeout=60)


def dumps(backups):
    return sorted(p.name for p in backups.glob("actionflow-*")) if backups.exists() else []


def test_a_good_dump_is_written_once_it_restores_and_the_check_is_green(backup_env):
    backups, _ = backup_env
    assert run_backup("once").returncode == 0
    assert len(dumps(backups)) == 1 and dumps(backups)[0].endswith(".dump")
    assert (backups / ".last-result").read_text().startswith("ok ")
    assert run_backup("check").returncode == 0


def test_a_dump_that_does_not_restore_is_removed_and_the_older_dumps_are_kept(backup_env, monkeypatch):
    backups, _ = backup_env
    assert run_backup("once").returncode == 0
    before = dumps(backups)
    monkeypatch.setenv("STUB_BROKEN", "1")
    failed = run_backup("once")
    assert failed.returncode == 1 and "backup FAILED" in failed.stderr
    assert dumps(backups) == before and not list(backups.glob("*.part"))
    assert (backups / ".last-result").read_text().startswith("failed ")
    assert run_backup("check").returncode == 1  # a fresh older dump does not hide the failed attempt


def test_a_dump_that_could_not_be_made_is_not_an_attempt_so_the_loop_tries_again_soon(backup_env, monkeypatch):
    backups, _ = backup_env
    monkeypatch.setenv("STUB_DOWN", "1")
    failed = run_backup("once")
    assert failed.returncode == 1 and "pg_dump" in failed.stderr
    assert not (backups / ".last-attempt").exists()  # no day is lost to a database that was down for a moment
    assert (backups / ".last-result").read_text().startswith("failed ")


def test_a_failed_restore_check_is_an_attempt_and_the_success_line_counts_the_rows(backup_env, monkeypatch):
    backups, _ = backup_env
    ok = run_backup("once")
    assert ok.returncode == 0 and "rows of migrations, core.match" in ok.stdout
    assert "1 1 1" in ok.stdout  # migrations, core.match and perception.run, as the stand-in answers
    monkeypatch.setenv("STUB_BROKEN", "1")
    assert run_backup("once").returncode == 1
    assert (backups / ".last-attempt").exists()


def test_dumps_older_than_the_keep_days_are_removed_after_a_good_one(backup_env):
    import os
    import time

    backups, _ = backup_env
    backups.mkdir(parents=True)
    old = backups / "actionflow-20200101T000000Z.dump"
    old.write_text("old", encoding="utf-8")
    month = time.time() - 40 * 86400
    os.utime(old, (month, month))
    assert run_backup("once", BACKUP_KEEP_DAYS="30").returncode == 0
    assert not old.exists() and len(dumps(backups)) == 1


def test_old_dumps_make_room_before_a_new_one_but_the_newest_is_never_removed(backup_env, monkeypatch):
    """On a full disk the new dump cannot be written: if the old ones went only after it, no backup would ever work again."""
    import os
    import time

    backups, _ = backup_env
    backups.mkdir(parents=True)
    for name, days in (("actionflow-20200101T000000Z.dump", 50), ("actionflow-20200110T000000Z.dump.enc", 40)):
        (backups / name).write_text("old", encoding="utf-8")
        os.utime(backups / name, (time.time() - days * 86400,) * 2)
    monkeypatch.setenv("STUB_DOWN", "1")
    assert run_backup("once", BACKUP_KEEP_DAYS="30").returncode == 1
    assert dumps(backups) == ["actionflow-20200110T000000Z.dump.enc"]


def test_two_backups_at_the_same_time_wait_for_each_other(backup_env):
    from concurrent.futures import ThreadPoolExecutor

    backups, _ = backup_env
    with ThreadPoolExecutor(2) as ex:
        runs = list(ex.map(lambda _: run_backup("once", STUB_SLOW="1"), range(2)))
    assert [r.returncode for r in runs] == [0, 0], [r.stderr for r in runs]
    assert len(dumps(backups)) == 2 and run_backup("check").returncode == 0


def test_the_restore_check_does_not_fill_the_disk_of_the_database(backup_env):
    backups, log = backup_env
    r = run_backup("once", BACKUP_DATA_DIR=str(backups.parent), STUB_NEED_KB=str(10**12))
    assert r.returncode == 1 and "the restore check needs" in r.stderr
    assert not log.exists() and dumps(backups) == []  # nothing was started
    assert not (backups / ".last-attempt").exists() and run_backup("check").returncode == 1
    assert run_backup("once", BACKUP_DATA_DIR=str(backups.parent), STUB_NEED_KB="1").returncode == 0


def test_a_passphrase_that_is_cut_short_is_refused(backup_env):
    """docker compose replaces a $ in a value, so the container may get only the beginning of the passphrase."""
    backups, _ = backup_env
    r = run_backup("once", AF_BACKUP_PASSPHRASE="my-pass")
    assert r.returncode == 1 and "AF_BACKUP_PASSPHRASE" in r.stderr and "my-pass" not in r.stderr
    assert dumps(backups) == []


def test_with_a_passphrase_only_the_encrypted_dump_is_on_disk(backup_env):
    import shutil

    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed here")
    backups, _ = backup_env
    assert run_backup("once", AF_BACKUP_PASSPHRASE="a-test-passphrase").returncode == 0
    names = dumps(backups)
    assert len(names) == 1 and names[0].endswith(".dump.enc")
    assert not any(b"FAKE DUMP" in p.read_bytes() for p in backups.iterdir() if p.is_file())
    restore = run_backup("restore", str(backups / names[0]), "restored", AF_BACKUP_PASSPHRASE="a-test-passphrase")
    assert restore.returncode == 0


def test_the_daemon_makes_no_new_attempt_within_a_day_of_the_last_one(backup_env):
    import os
    import signal
    import subprocess
    import time

    backups, log = backup_env
    backups.mkdir(parents=True)
    (backups / ".last-attempt").write_text(str(int(time.time())), encoding="utf-8")
    proc = subprocess.Popen(["sh", str(BACKUP)], env=os.environ.copy(), start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2)
    os.killpg(proc.pid, signal.SIGTERM)
    proc.wait(timeout=10)
    assert not log.exists() and dumps(backups) == []


ALERTS = yaml.safe_load((ROOT / "infra/observability/alerts.yml").read_text(encoding="utf-8"))["groups"][0]["rules"]
PROMETHEUS = yaml.safe_load((ROOT / "infra/observability/prometheus.yml").read_text(encoding="utf-8"))


def exported_metrics():
    """Every name a scrape of the api or the scheduler can return, from the collectors themselves."""
    from fastapi import FastAPI
    from prometheus_client import REGISTRY

    from af_api import observe
    from af_pipeline import metrics  # noqa: F401 - registers the scheduler metrics in the default registry

    app = FastAPI()
    observe.install(app)
    names = set()
    for registry in (app.state.metrics_registry, REGISTRY):
        for family in registry.collect():
            names |= {family.name, family.name + "_total", family.name + "_bucket", family.name + "_sum",
                      family.name + "_count"}
            names |= {s.name for s in family.samples}
    return names


def selectors(expr):
    """(metric, {label: (operator, value)}) for each selector in a PromQL expression."""
    out = []
    for name, body in re.findall(r"\b(\w+)\{([^}]*)\}", expr):
        labels = {k: (op, v) for k, op, v in re.findall(r'(\w+)\s*(=~|!~|!=|=)\s*"([^"]*)"', body)}
        out.append((name, labels))
    return out


def test_every_metric_in_the_alert_rules_exists_in_the_code():
    known = exported_metrics() | {"up"}  # up is written by Prometheus for every target
    used = {m for rule in ALERTS for m in re.findall(r"\b(af_\w+|up)\b", rule["expr"])}
    assert used and used <= known, sorted(used - known)


def test_label_values_and_jobs_in_the_alert_rules_are_the_ones_the_code_uses():
    from af_contracts import RunStatus, StageStatus

    allowed = {
        ("af_stage_runs", "status"): set(StageStatus),
        ("af_runs", "status"): set(RunStatus),
        ("af_outbox_items", "status"): {"pending", "failed"},
        ("af_watchdog_total", "action"): {"requeued_running", "failed", "requeued_queued"},
        ("af_scheduler_ticks_total", "outcome"): {"ok", "error"},
        ("af_scheduler_ticks_total", "loop"): {"main", "files"},
        ("up", "job"): {job["job_name"] for job in PROMETHEUS["scrape_configs"]},
    }
    for rule in ALERTS:
        for metric, labels in selectors(rule["expr"]):
            for label, (op, value) in labels.items():
                if (metric, label) not in allowed:
                    continue
                values = value.split("|") if op in ("=~", "!~") else [value]
                assert set(values) <= {str(v) for v in allowed[(metric, label)]}, (rule["alert"], metric, values)
        for metric, labels in selectors(rule["expr"]):
            if metric == "af_api_requests_total" and "status" in labels:
                assert all(re.fullmatch(r"[1-5][0-9.]{2}", s) for s in labels["status"][1].split("|")), rule["alert"]


def test_every_alert_has_an_expression_a_duration_when_it_flaps_and_a_severity():
    assert len({r["alert"] for r in ALERTS}) == len(ALERTS)
    for rule in ALERTS:
        assert rule["expr"].strip() and rule["labels"]["severity"] in ("critical", "warning"), rule["alert"]
    assert "alerts.yml" in PROMETHEUS["rule_files"]
    assert {"ApiDown", "ApiServerErrors", "SchedulerDown", "SchedulerStalled", "RunStuck", "StageFailed",
            "WatchdogGaveUp", "AccessRefusalsSpike", "FileRemovalStalled", "VideoNotChecked", "DeletedFilesDelayed", "DeletedFilesRemain"} <= {r["alert"] for r in ALERTS}


def test_every_service_rotates_its_logs():
    """Docker keeps at most five files of 10 MB for each container: a chatty service cannot fill the disk."""
    for name, svc in COMPOSE["services"].items():
        assert svc.get("logging") == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "5"}}, name


def test_database_timeouts_suit_each_service(monkeypatch):
    """The api waits for a lock shortly and gives up on a slow statement; the pipeline writes whole matches. A lock wait
    longer than the heartbeat timeout makes a live worker look dead, so it stays below it."""
    api = COMPOSE["services"]["api"]["environment"]
    pipe = COMPOSE["services"]["scheduler"]["environment"]
    assert float(api["AF_DB_STATEMENT_TIMEOUT_SECONDS"]) < float(pipe["AF_DB_STATEMENT_TIMEOUT_SECONDS"])
    assert float(api["AF_DB_LOCK_TIMEOUT_SECONDS"]) < float(pipe["AF_DB_LOCK_TIMEOUT_SECONDS"])
    assert float(pipe["AF_DB_LOCK_TIMEOUT_SECONDS"]) < Settings().heartbeat_timeout_seconds
    for name in ("worker-cpu", "worker-gpu"):  # the same limits as the scheduler, but a storage key of their own
        env = dict(COMPOSE["services"][name]["environment"])
        assert (env.pop("AF_S3_ACCESS_KEY"), env.pop("AF_S3_SECRET_KEY")) == (
            "${AF_S3_WORKER_ACCESS_KEY}", "${AF_S3_WORKER_SECRET_KEY}")
        assert env.items() <= pipe.items() and len(env) == len(pipe) - 2


def rights(user):
    """{action: [paths]} of a storage user."""
    import json

    out: dict[str, list[str]] = {}
    for st in json.loads((ROOT / f"infra/minio/{user}.json").read_text(encoding="utf-8"))["Statement"]:
        assert st["Effect"] == "Allow" and set(st) == {"Effect", "Action", "Resource"}
        for action in st["Action"]:
            out.setdefault(action, []).extend(r.removeprefix("arn:aws:s3:::actionflow") for r in st["Resource"])
    return out


def test_a_worker_cannot_change_or_delete_a_video():
    """Workers open files that strangers have made. The videos have no copy, so their key can only read them."""
    worker = rights("worker")
    assert worker["s3:GetObject"] == ["/matches/*", "/runs/*"]
    assert worker["s3:PutObject"] == worker["s3:DeleteObject"] == ["/runs/*"]
    assert not any("*" in action for user in ("api", "pipeline", "worker") for action in rights(user))
    assert "s3:PutObject" in rights("api") and rights("api")["s3:PutObject"] == ["/matches/*"]
    init = (ROOT / "infra/minio/init.sh").read_text(encoding="utf-8")
    env = COMPOSE["services"]["minio-init"]["environment"]
    for user in ("api", "pipeline", "worker"):
        up = user.upper()
        assert f'add_user {user} "${up}_ACCESS_KEY" "${up}_SECRET_KEY"' in init and {f"{up}_ACCESS_KEY", f"{up}_SECRET_KEY"} <= set(env)


def test_every_setting_the_runbook_names_reaches_a_container():
    """AF_LLM_MAX_TOKENS was recommended there, and nobody passed it on."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for doc in ("docs/runbook.md", "README.md", "docs/architecture.md"):
        named = set(re.findall(r"\bAF_[A-Z0-9_]*[A-Z0-9]\b(?![_*])", (ROOT / doc).read_text(encoding="utf-8")))
        missing = {n for n in named if not re.search(rf"\b{n}\b", compose)} - {"AF_ADMIN_TOKEN", "AF_TEST_PG_DSN"}
        assert not missing, doc


def test_the_lock_files_fit_the_declared_dependencies_and_each_other():
    import tomllib

    def norm(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    def locked(name):
        text = (ROOT / f"requirements/{name}.txt").read_text(encoding="utf-8")
        blocks = re.split(r"\n(?=[A-Za-z0-9])", "\n" + text)[1:]
        assert all("--hash=sha256:" in b for b in blocks)
        return {norm(re.match(r"[\w.-]+", b).group()): re.search(r"==([^\s;]+)", b).group(1) for b in blocks}

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    image, dev = locked("image"), locked("dev")
    assert image.items() <= dev.items()  # what is tested is what is shipped
    shipped = project["dependencies"] + extras["api"] + extras["pipeline"] + extras["agent"]
    assert {norm(re.match(r"[\w.-]+", d).group()) for d in shipped} <= set(image)
    assert {norm(re.match(r"[\w.-]+", d).group()) for d in shipped + extras["dev"]} <= set(dev)
    assert "pytest" not in image


def test_stop_grace_periods_outlast_the_graceful_shutdown():
    services = COMPOSE["services"]

    def seconds(text):
        return int(text.rstrip("s"))

    assert seconds(services["api"]["stop_grace_period"]) > 10  # uvicorn --timeout-graceful-shutdown 10
    assert seconds(services["agent"]["stop_grace_period"]) > 30  # uvicorn --timeout-graceful-shutdown 30


def test_the_image_tag_and_the_project_can_be_chosen_so_a_test_stack_does_not_overwrite_the_real_one():
    assert COMPOSE["services"]["api"]["image"] == "${AF_IMAGE:-actionflow-app}"
    assert COMPOSE["services"]["migrate"]["image"] == "${AF_IMAGE:-actionflow-app}"


def test_stage_timeouts_setting_takes_the_values_compose_passes(monkeypatch):
    """Compose passes the default {} or a JSON object; an empty string would stop the scheduler at its start."""
    pipe = COMPOSE["services"]["scheduler"]["environment"]
    assert pipe["AF_STAGE_TIMEOUTS"] == "${AF_STAGE_TIMEOUTS:-{}}"
    monkeypatch.setenv("AF_STAGE_TIMEOUTS", "{}")
    assert Settings().stage_timeouts == {}
    monkeypatch.setenv("AF_STAGE_TIMEOUTS", '{"detect": 21600}')
    assert Settings().stage_timeout("detect") == 21600
    assert Settings().stage_timeout("probe") == Settings().stage_timeout_seconds
    assert pipe["AF_PROXY_STAGE"] == "${AF_PROXY_STAGE:-ffmpeg}"
