"""Step 2.9: the deployment is configuration, and configuration is tested like code.

Nothing here touches Vercel. It checks that the pieces agree with each other and with the application: the function entry point,
vercel.json, the runtime dependencies, the environment contract, the deploy pipeline's order of steps, and the start-up checks.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api import routes
from app.api.settings import Settings
from app.persistence import migrate
from tests.support.logs import preserve_logging

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
WORKFLOW = yaml.safe_load((REPO / ".github" / "workflows" / "deploy-staging.yml").read_text(encoding="utf-8"))
MANIFEST = json.loads((REPO / "infra" / "staging" / "env.manifest.json").read_text(encoding="utf-8"))
GOOD = {"APP_ENV": "staging", "DATABASE_URL": "postgresql://app@h/db", "WORKER_DATABASE_URL": "postgresql://worker@h/db", "AUTH_ISSUER": "https://idp/",
        "AUTH_AUDIENCE": "api", "AUTH_JWKS_URL": "https://idp/jwks", "CRON_SECRET": "x" * 24, "STORAGE_BACKEND": "s3", "S3_ENDPOINT": "https://s3.example",
        "S3_BUCKET": "b", "S3_ACCESS_KEY_ID": "id", "S3_SECRET_ACCESS_KEY": "secret"}


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, BACKEND / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- the environment contract

def test_the_manifest_lists_exactly_the_variables_the_application_reads():
    read = set(re.findall(r'env\("([A-Z0-9_]+)"', (BACKEND / "app" / "api" / "settings.py").read_text(encoding="utf-8")))
    assert read == {v["name"] for v in MANIFEST["runtime"] + MANIFEST["platform"]}


def test_every_secret_setting_is_marked_secret_and_no_example_holds_a_real_looking_value():
    secrets = {"DATABASE_URL", "WORKER_DATABASE_URL", "CRON_SECRET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "SENTRY_DSN"}
    assert {v["name"] for v in MANIFEST["runtime"] if v["secret"]} == secrets
    assert {v["name"] for v in MANIFEST["pipeline"] if v["secret"]} >= {"VERCEL_TOKEN", "STAGING_DATABASE_OWNER_URL"}
    for variable in MANIFEST["runtime"]:
        assert "@" not in variable["example"] or "..." in variable["example"] or "<" in variable["example"]      # placeholders, never a real credential


def test_the_manifests_required_settings_are_what_the_application_enforces():
    required = {v["name"] for v in MANIFEST["runtime"] if v["required"]}
    assert Settings.from_env(GOOD).problems() == []
    for name in required - {"APP_ENV"}:
        broken = {k: v for k, v in GOOD.items() if k != name}
        if name in ("DATABASE_URL", "AUTH_ISSUER", "AUTH_AUDIENCE"):
            with pytest.raises(RuntimeError, match=name):
                Settings.from_env(broken)
        else:
            with pytest.raises(RuntimeError, match=name.replace("S3_", "S3_") if name != "STORAGE_BACKEND" else "STORAGE_BACKEND"):
                Settings.from_env(broken)


def test_a_deployment_that_forgot_app_env_does_not_quietly_run_as_development():
    forgot = {k: v for k, v in GOOD.items() if k != "APP_ENV"}
    assert Settings.from_env(forgot).app_env == "dev"                                           # a laptop: fine
    for platform in ("production", "preview"):
        with pytest.raises(RuntimeError, match="APP_ENV is required on Vercel"):
            Settings.from_env({**forgot, "VERCEL_ENV": platform})
    assert Settings.from_env({**GOOD, "VERCEL_ENV": "production"}).app_env == "staging"


@pytest.mark.parametrize("change,message", [
    ({"STORAGE_BACKEND": "local", "STORAGE_DIR": "/tmp/x"}, "STORAGE_BACKEND must be s3"),
    ({"CRON_SECRET": "short"}, "at least 16 characters"),
    ({"WORKER_DATABASE_URL": "postgresql://app@h/db"}, "must be different roles"),
    ({"APP_ENV": "prod"}, "APP_ENV must be one of"),
])
def test_an_unsafe_staging_or_production_configuration_refuses_to_start(change, message):
    with pytest.raises(RuntimeError, match=message):
        Settings.from_env({**GOOD, **change})


def test_development_may_run_half_configured_but_production_may_not():
    dev = {"DATABASE_URL": "postgresql://app@h/db", "AUTH_ISSUER": "i", "AUTH_AUDIENCE": "a"}
    assert Settings.from_env(dev).app_env == "dev"
    with pytest.raises(RuntimeError):
        Settings.from_env({**dev, "APP_ENV": "production"})


def test_the_environment_check_names_problems_without_printing_values(tmp_path, capsys):
    check = load_script("check_env")
    env_file = tmp_path / ".env.production.local"
    env_file.write_text("\n".join(f'{k}="{v}"' for k, v in GOOD.items()) + "\n# a comment\n\nexport EXTRA=1\n", encoding="utf-8")
    assert check.main(["--env-file", str(env_file)]) == 0
    broken = dict(GOOD, CRON_SECRET="abc123xyz", S3_BUCKET="")
    env_file.write_text("\n".join(f'{k}="{v}"' for k, v in broken.items()), encoding="utf-8")
    assert check.main(["--env-file", str(env_file)]) == 1
    err = capsys.readouterr().err
    assert "CRON_SECRET" in err and "S3_BUCKET" in err and "abc123xyz" not in err and GOOD["S3_SECRET_ACCESS_KEY"] not in err
    env_file.write_text("APP_ENV=dev\nDATABASE_URL=x\nAUTH_ISSUER=i\nAUTH_AUDIENCE=a\n", encoding="utf-8")
    assert check.main(["--env-file", str(env_file)]) == 1                                       # a pulled staging environment must say staging
    assert check.check({}) == ["DATABASE_URL is missing", "AUTH_ISSUER is missing", "AUTH_AUDIENCE is missing"]
    assert any("AUTH_JWKS_URL" in p for p in check.check({"DATABASE_URL": "x", "AUTH_ISSUER": "i", "AUTH_AUDIENCE": "a"}))


# ---------------------------------------------------------------- the function and its configuration

def test_the_function_entry_point_serves_the_application(monkeypatch):
    for key, value in GOOD.items():
        monkeypatch.setenv(key, value)
    monkeypatch.syspath_prepend(str(BACKEND))
    sys.modules.pop("api.index", None)
    with preserve_logging():                                                                   # starting the function configures logging globally
        module = importlib.import_module("api.index")
        handlers = [h for h in __import__("logging").getLogger().handlers if getattr(h, "_stockpilot_json_handler", False)]
        assert len(handlers) == 1                                                                # structured logging is on in a deployed function
    client = TestClient(module.app, raise_server_exceptions=False)
    assert client.get("/health").json() == {"ok": True}
    assert client.get("/internal/jobs/drain").status_code == 401                               # the secret route answers without touching the database
    assert module.app.state.storage.__class__.__name__ == "S3Storage"


def test_the_function_entry_point_connects_the_error_tracker_when_a_dsn_is_set(monkeypatch):
    from app.observability import errors
    for key, value in {**GOOD, "SENTRY_DSN": "https://pubkey@tracker.example/77", "VERCEL_GIT_COMMIT_SHA": "abc1234", "LOG_LEVEL": "warning"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.syspath_prepend(str(BACKEND))
    sys.modules.pop("api.index", None)
    with preserve_logging():
        importlib.import_module("api.index")
        reporter = errors._reporter
        assert reporter.__class__.__name__ == "SentryReporter" and reporter.url == "https://tracker.example/api/77/envelope/"
        assert (reporter._environment, reporter._release) == ("staging", "abc1234")
        assert __import__("logging").getLogger().level == __import__("logging").WARNING
    assert errors._reporter.__class__.__name__ == "NullReporter"


def test_the_function_entry_point_refuses_to_start_misconfigured(monkeypatch):
    for key in GOOD:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@h/db")
    monkeypatch.setenv("AUTH_ISSUER", "i")
    monkeypatch.setenv("AUTH_AUDIENCE", "a")
    monkeypatch.syspath_prepend(str(BACKEND))
    sys.modules.pop("api.index", None)
    with pytest.raises(RuntimeError, match="configuration problems"):
        importlib.import_module("api.index")


def test_vercel_json_sends_every_path_to_the_function_and_drains_jobs_on_the_secret_route():
    config = json.loads((BACKEND / "vercel.json").read_text(encoding="utf-8"))
    assert (BACKEND / "api" / "index.py").is_file() and "api/index.py" in config["functions"]
    assert config["rewrites"] == [{"source": "/(.*)", "destination": "/api/index"}]
    assert 20 < config["functions"]["api/index.py"]["maxDuration"] <= 60                       # longer than the drain's default budget (20 s)
    [cron] = config["crons"]
    assert ("GET", cron["path"]) in routes.SECRET_ROUTES                                      # Vercel calls crons with GET and the bearer secret
    assert len(cron["schedule"].split()) == 5


def test_the_deployed_bundle_leaves_out_tests_scripts_and_secrets():
    ignored = (BACKEND / ".vercelignore").read_text(encoding="utf-8").split()
    assert {"tests/", "scripts/", ".env", ".env.*"} <= set(ignored)
    assert (BACKEND / "migrations" / "versions").is_dir()                                      # /ready reads the migration chain, so it must ship


def test_the_runtime_requirements_are_exactly_the_projects_dependencies():
    declared = tomllib.loads((BACKEND / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    listed = [line for line in (BACKEND / "requirements.txt").read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    assert sorted(listed) == sorted(declared)
    assert not any(name in " ".join(listed) for name in ("alembic", "sqlalchemy", "pytest"))       # migrations run in the pipeline, not in the function


def test_the_head_revision_is_the_last_migration_and_the_chain_is_single():
    head = migrate.head_revision()
    versions = sorted(p.name for p in (BACKEND / "migrations" / "versions").glob("0*.py"))
    assert head == versions[-1][:4] and len(versions) == int(head)


# ---------------------------------------------------------------- the pipeline

def steps():
    return WORKFLOW["jobs"]["deploy"]["steps"]


def index(fragment):
    return next(i for i, s in enumerate(steps()) if fragment in (s.get("name", "") + s.get("run", "")))


def test_the_pipeline_runs_only_after_the_tests_pass_on_main_or_by_hand():
    on = WORKFLOW[True] if True in WORKFLOW else WORKFLOW["on"]                                 # YAML reads the key `on` as True
    assert on["workflow_run"] == {"workflows": ["backend-tests"], "types": ["completed"], "branches": ["main"]} and "workflow_dispatch" in on
    assert "conclusion == 'success'" in WORKFLOW["jobs"]["deploy"]["if"]
    assert WORKFLOW["concurrency"]["cancel-in-progress"] is False                              # two deploys never overlap, and none is cut short


def test_the_pipeline_checks_configuration_then_migrates_then_deploys_then_smoke_tests():
    migrate_step = next(i for i, st in enumerate(steps()) if st.get("run") == "python scripts/migrate_db.py")
    order = [index("check_env.py"), migrate_step, index("vercel@latest build"), index("Smoke test")]
    assert order == sorted(order) and len(set(order)) == 4
    assert index("Is staging set up?") == 0 and index("pull") < index("check_env.py")


def test_every_step_after_the_gate_is_skipped_until_staging_is_configured():
    gate = steps()[0]
    assert gate["working-directory"] == "${{ github.workspace }}"                              # the default folder does not exist before checkout (CI found this)
    assert gate["id"] == "gate" and "::notice" in gate["run"] and "exit 1" not in gate["run"]      # a missing account is a notice, not a failure
    for step in steps()[1:]:
        assert step["if"] == "steps.gate.outputs.configured == 'true'", step["name"] if "name" in step else step


def test_the_pipeline_uses_a_protected_environment_and_only_the_documented_secrets():
    job = WORKFLOW["jobs"]["deploy"]
    assert job["environment"] == "staging" and WORKFLOW["permissions"] == {"contents": "read"}
    used = set(re.findall(r"secrets\.([A-Z_]+)", (REPO / ".github" / "workflows" / "deploy-staging.yml").read_text(encoding="utf-8")))
    assert used == {v["name"] for v in MANIFEST["pipeline"]}


def test_the_smoke_test_covers_liveness_and_readiness_and_fails_the_job():
    text = steps()[index("Smoke test")]["run"]
    assert "/health /ready" in text and "exit 1" in text and "200" in text
