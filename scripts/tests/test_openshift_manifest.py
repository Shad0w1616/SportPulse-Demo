import importlib.util
from pathlib import Path


def manifest():
    path = Path(__file__).resolve().parents[1] / "openshift_manifest.py"
    spec = importlib.util.spec_from_file_location("manifest", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_public_deployment_has_one_entry_point_and_secure_route():
    module = manifest()
    items = module.render(
        "fixture",
        "sportnews.example.invalid",
        "registry.example.invalid/app@sha256:fixture",
    )
    deployments = [item for item in items if item["kind"] == "Deployment"]
    assert len(deployments) == 4
    api = next(
        item for item in deployments if item["metadata"]["name"].endswith("-api")
    )
    pod = api["spec"]["template"]["spec"]
    assert api["spec"]["revisionHistoryLimit"] == 2
    assert any(
        volume.get("persistentVolumeClaim", {}).get("claimName") == "sportnews-photos"
        for volume in pod["volumes"]
    )
    container = pod["containers"][0]
    assert "app.main:create_app" in container["command"]
    assert container["securityContext"]["runAsNonRoot"] is True
    assert pod["automountServiceAccountToken"] is False
    route = next(item for item in items if item["kind"] == "Route")
    assert route["spec"]["tls"] == {
        "termination": "edge",
        "insecureEdgeTerminationPolicy": "Redirect",
    }
    config = next(item for item in items if item["kind"] == "ConfigMap")
    assert config["data"]["APP_ENV"] == "production"
    assert "PRIVATE_ACCESS_KEY" not in str(items)
    assert "/dashboard-docs" not in str(items)
    cron = next(item for item in items if item["kind"] == "CronJob")
    assert cron["spec"]["schedule"] == "0 4 * * *"
    assert cron["spec"]["timeZone"] == "Europe/Moscow"
    assert cron["spec"]["concurrencyPolicy"] == "Forbid"
    job = cron["spec"]["jobTemplate"]["spec"]
    assert job["activeDeadlineSeconds"] == 900
    command = job["template"]["spec"]["containers"][0]["command"]
    assert "once" in command and "--network" in command and "24" in command
    assert "--file" not in command


def test_secrets_are_external_and_cannot_be_overwritten(tmp_path):
    module = manifest()
    module.write_secrets(tmp_path)
    assert {path.name for path in tmp_path.iterdir()} == {
        "db.env",
        "auth.env",
        "telegram.env",
    }
    assert "PRIVATE_ACCESS_KEY" not in (tmp_path / "auth.env").read_text()
    original = (tmp_path / "db.env").read_bytes()
    import pytest

    with pytest.raises(ValueError, match="already exist"):
        module.write_secrets(tmp_path)
    assert (tmp_path / "db.env").read_bytes() == original
