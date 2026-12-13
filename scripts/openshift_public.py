"""Test, back up, publish or roll back the existing SportNews Sandbox API.

Run from the repository root in WSL with the existing authenticated oc session.
Database schema, source grants, workers, secrets and PVC are preserved.
"""

import argparse
import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

APP = os.environ.get("SPORTNEWS_APP", "sportnews")
DB = "sportnews_public_release_" + datetime.now(UTC).strftime("%H%M%S") + "_test"
STATE = Path(os.environ.get("SPORTNEWS_STATE_DIR", "../SportNews-data/openshift"))


def prefix():
    result = ["oc"]
    return result


def oc(*args, data=None):
    result = subprocess.run(
        [*prefix(), *args],
        input=data,
        text=True,
        capture_output=True,
        timeout=65,
        check=False,
    )
    if result.returncode:
        raise SystemExit(f"OpenShift operation failed: {' '.join(args[:3])}")
    return result.stdout


def get(kind, name):
    return json.loads(oc("get", kind, name, "-o", "json"))


def test(image):
    # Unique test name; createdb refuses to reuse an existing database.
    oc(
        "exec",
        "deployment/" + APP + "-db",
        "--",
        "sh",
        "-ec",
        f'createdb -U "$POSTGRES_USER" {DB}',
    )
    name = "sportnews-public-tests-" + datetime.now(UTC).strftime("%H%M%S")
    item = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": 900,
            "template": {
                "metadata": {"labels": {"app.kubernetes.io/part-of": APP}},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "containers": [
                        {
                            "name": "tests",
                            "image": image,
                            "command": [
                                "python",
                                "-m",
                                "pytest",
                                "-q",
                                "-p",
                                "no:cacheprovider",
                            ],
                            "envFrom": [{"secretRef": {"name": APP + "-db"}}],
                            "env": [
                                {"name": "APP_ENV", "value": "test"},
                                {"name": "POSTGRES_DB", "value": DB},
                                {"name": "SPORTSPULSE_TEST_DB", "value": DB},
                            ],
                            "resources": {
                                "requests": {"cpu": "100m", "memory": "256Mi"},
                                "limits": {"cpu": "1", "memory": "1000Mi"},
                            },
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "runAsNonRoot": True,
                                "capabilities": {"drop": ["ALL"]},
                                "seccompProfile": {"type": "RuntimeDefault"},
                            },
                        }
                    ],
                },
            },
        },
    }
    oc("create", "-f", "-", data=json.dumps(item))
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "test.json").write_text(
        json.dumps({"job": name, "image": image, "database": DB})
    )
    print("Started isolated regression Job:", name, flush=True)


def migrate_schema(image):
    from openshift_manifest import container

    name = APP + "-schema-" + datetime.now(UTC).strftime("%H%M%S")
    migration = container("migrate", image, ["alembic", "upgrade", "head"])
    item = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": 300,
            "template": {
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "containers": [migration],
                }
            },
        },
    }
    oc("create", "-f", "-", data=json.dumps(item))
    print("Schema migration Job:", name, flush=True)
    oc("wait", "--for=condition=complete", "job/" + name, "--timeout=55s")


def publish(image, *, migrate=False):
    test_state = json.loads((STATE / "test.json").read_text())
    job = get("job", test_state["job"])
    if test_state["image"] != image or job["status"].get("succeeded") != 1:
        raise SystemExit("Matching image has not passed the regression Job")
    old = get("deployment", APP + "-api")
    # Store the exact previous pod template so rollback also restores the entry point.
    saved = STATE / "previous-template.json"
    if (
        saved.exists()
        and json.loads(saved.read_text()) != old["spec"]["template"]
        and not (STATE / "published.json").exists()
    ):
        raise SystemExit(
            "Previous publication receipt exists; review it before publishing again"
        )
    backup = STATE / (
        "before-public-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".dump"
    )
    remote = "/tmp/sportnews-" + backup.name
    # Verify the full archive on the DB pod, then check the downloaded bytes.
    # This avoids truncated oc exec stdin streams seen on this Sandbox proxy.
    verified = oc(
        "exec",
        "deployment/" + APP + "-db",
        "--",
        "sh",
        "-ec",
        'umask 077; pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f '
        + remote
        + "; pg_restore --file=/dev/null "
        + remote
        + "; sha256sum "
        + remote
        + "; sleep 1",
    ).split()[0]
    with backup.open("xb") as output:
        result = subprocess.run(
            [
                *prefix(),
                "exec",
                "deployment/" + APP + "-db",
                "--",
                "sh",
                "-ec",
                "cat " + remote + "; sleep 1",
            ],
            stdout=output,
            check=False,
            stderr=subprocess.PIPE,
            timeout=65,
        )
    if result.returncode:
        raise SystemExit("Backup failed; API has not been changed")
    backup.chmod(0o600)
    if hashlib.sha256(backup.read_bytes()).hexdigest() != verified:
        raise SystemExit("Backup archive verification failed; API has not been changed")
    oc("exec", "deployment/" + APP + "-db", "--", "rm", "--", remote)
    if not saved.exists():
        saved.write_text(json.dumps(old["spec"]["template"], indent=2))
    if migrate:
        migrate_schema(image)
    patch = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "api",
                            "image": image,
                            "env": [{"name": "APP_ENV", "value": "production"}],
                            "command": [
                                "uvicorn",
                                "app.main:create_app",
                                "--factory",
                                "--host",
                                "0.0.0.0",
                                "--port",
                                "8080",
                                "--proxy-headers",
                                "--forwarded-allow-ips=*",
                            ],
                        }
                    ],
                    "initContainers": [
                        {
                            "name": "wait-schema",
                            "image": image,
                            "env": [{"name": "APP_ENV", "value": "production"}],
                        }
                    ],
                }
            }
        }
    }
    oc("patch", "deployment", APP + "-api", "--type=strategic", "-p", json.dumps(patch))
    host = get("route", APP)["spec"]["host"]
    (STATE / "published.json").write_text(
        json.dumps(
            {
                "image": image,
                "url": "https://" + host,
                "backup": str(backup),
                "sha256": verified,
                "verification": "pg_restore_full",
                "test_job": test_state["job"],
            }
        )
    )
    print("Backup verified:", backup.name)
    print("API update started:", "https://" + host)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("test", "publish", "rollback"))
    parser.add_argument("--image")
    parser.add_argument(
        "--migrate",
        action="store_true",
        help="Apply migrations after the verified backup",
    )
    args = parser.parse_args()
    if oc("project", "-q").strip() != os.environ.get(
        "SPORTNEWS_NAMESPACE", "sportnews"
    ):
        raise SystemExit("Select the namespace configured in SPORTNEWS_NAMESPACE first")
    if args.command == "rollback":
        template = json.loads((STATE / "previous-template.json").read_text())
        patch = [{"op": "replace", "path": "/spec/template", "value": template}]
        oc("patch", "deployment", APP + "-api", "--type=json", "-p", json.dumps(patch))
        print("Previous API template restored; wait for rollout")
    elif not args.image or "@sha256:" not in args.image:
        parser.error("Provide the exact built image digest with --image")
    elif args.command == "test":
        test(args.image)
    else:
        publish(args.image, migrate=args.migrate)


if __name__ == "__main__":
    main()
