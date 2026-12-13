"""Render reviewable OpenShift resources; never runs oc or changes a cluster."""

import argparse
import json
import os
import re
import secrets
from pathlib import Path

APP = os.environ.get("SPORTNEWS_APP", "sportnews")


def labels(component):
    return {"app.kubernetes.io/part-of": APP, "app.kubernetes.io/component": component}


def resource(kind, name, namespace, **values):
    return {
        "apiVersion": "v1",
        "kind": kind,
        "metadata": {"name": name, "namespace": namespace},
        **values,
    }


def route(namespace, host=None):
    spec = {
        "to": {"kind": "Service", "name": APP},
        "port": {"targetPort": "http"},
        "tls": {"termination": "edge", "insecureEdgeTerminationPolicy": "Redirect"},
    }
    if host:
        spec["host"] = host
    item = resource("Route", APP, namespace, spec=spec)
    item["apiVersion"] = "route.openshift.io/v1"
    return item


def env_secret(name, optional=False):
    return {"secretRef": {"name": name, "optional": optional}}


def service(namespace, name, component, port, target):
    return resource(
        "Service",
        name,
        namespace,
        spec={
            "selector": labels(component),
            "ports": [
                {
                    "name": "http" if port == 8080 else "postgres",
                    "port": port,
                    "targetPort": target,
                }
            ],
        },
    )


WAIT = """import os
import time
from sqlalchemy import create_engine
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.migration import MigrationContext
from app.core.config import Settings
heads = set(ScriptDirectory.from_config(Config('alembic.ini')).get_heads())
engine = create_engine(Settings().database_url, hide_parameters=True, connect_args={'connect_timeout': 2})
for attempt in range(150):
    try:
        with engine.connect() as db:
            if os.getenv('WAIT_SCHEMA', 'true') == 'true':
                assert set(MigrationContext.configure(db).get_current_heads()) == heads
                assert db.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM sports WHERE slug = 'hockey' AND is_active)").scalar()
            else:
                db.exec_driver_sql('SELECT 1')
        break
    except Exception:
        time.sleep(2)
else:
    raise SystemExit('Database migrations are not ready')
engine.dispose()
"""


def container(name, image, command, *, db=True):
    item = {
        "name": name,
        "image": image,
        "imagePullPolicy": "Always",
        "command": command,
        "resources": {
            "requests": {"cpu": "100m", "memory": "128Mi"},
            "limits": {"cpu": "500m", "memory": "512Mi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "runAsNonRoot": True,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }
    if db:
        item["envFrom"] = [env_secret(APP + "-db")]
        item["env"] = [{"name": "APP_ENV", "value": "production"}]
    return item


def deployment(namespace, component, item, image, *, volumes=None, replicas=1):
    spec = {
        "containers": [item],
        "terminationGracePeriodSeconds": 45,
        "automountServiceAccountToken": False,
    }
    if component != "db":
        spec["initContainers"] = [
            container("wait-schema", image, ["python", "-c", WAIT])
        ]
    if volumes:
        spec["volumes"] = volumes
    result = resource(
        "Deployment",
        APP + "-" + component,
        namespace,
        spec={
            "replicas": replicas,
            "strategy": {"type": "Recreate"},
            "revisionHistoryLimit": 2,
            "selector": {"matchLabels": labels(component)},
            "template": {"metadata": {"labels": labels(component)}, "spec": spec},
        },
    )
    result["apiVersion"] = "apps/v1"
    return result


def roster_schedule(namespace, item, image):
    result = resource(
        "CronJob",
        APP + "-rosters-daily",
        namespace,
        spec={
            "schedule": "0 4 * * *",
            "timeZone": "Europe/Moscow",
            "concurrencyPolicy": "Forbid",
            "startingDeadlineSeconds": 86400,
            "successfulJobsHistoryLimit": 2,
            "failedJobsHistoryLimit": 3,
            "jobTemplate": {
                "spec": {
                    "backoffLimit": 2,
                    "activeDeadlineSeconds": 900,
                    "ttlSecondsAfterFinished": 604800,
                    "template": {
                        "metadata": {"labels": labels("rosters")},
                        "spec": {
                            "restartPolicy": "Never",
                            "automountServiceAccountToken": False,
                            "initContainers": [
                                container("wait-schema", image, ["python", "-c", WAIT])
                            ],
                            "containers": [item],
                        },
                    },
                }
            },
        },
    )
    result["apiVersion"] = "batch/v1"
    return result


def render(namespace, host, image, *, telegram=False):
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host) or "." not in host:
        raise ValueError("Provide the exact Route hostname, without scheme or path")
    if not image or any(char.isspace() for char in image):
        raise ValueError("Provide a pullable application image")
    pvc = resource(
        "PersistentVolumeClaim",
        APP + "-db",
        namespace,
        spec={
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": "20Gi"}},
        },
    )
    config = resource(
        "ConfigMap",
        APP + "-config",
        namespace,
        data={
            "APP_ENV": "production",
            "AUTH_ORIGIN": "https://" + host,
            "PUBLIC_HOSTS": json.dumps([host]),
            "DASHBOARD_DATA_DIR": "/member-data",
            "NEWS_PHOTO_DIR": "/photo-cache",
        },
    )
    db = container(
        "postgres", "postgres:17", ["docker-entrypoint.sh", "postgres"], db=False
    )
    db["envFrom"] = [env_secret(APP + "-db")]
    db["env"] = [{"name": "PGDATA", "value": "/var/lib/postgresql/data/pgdata"}]
    db["volumeMounts"] = [{"name": "data", "mountPath": "/var/lib/postgresql/data"}]
    db["resources"] = {
        "requests": {"cpu": "250m", "memory": "256Mi"},
        "limits": {"cpu": "1", "memory": "1000Mi"},
    }
    db["readinessProbe"] = {
        "exec": {
            "command": ["sh", "-c", 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"']
        },
        "initialDelaySeconds": 5,
        "periodSeconds": 5,
    }
    api = container(
        "api",
        image,
        [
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
    )
    api["envFrom"] += [
        {"configMapRef": {"name": APP + "-config"}},
        env_secret(APP + "-auth"),
        env_secret(APP + "-telegram", optional=True),
    ]
    api["resources"] = {
        "requests": {"cpu": "250m", "memory": "256Mi"},
        "limits": {"cpu": "1", "memory": "1000Mi"},
    }
    api["volumeMounts"] = [
        {"name": "observations", "mountPath": "/member-data", "readOnly": True},
        {"name": "photos", "mountPath": "/photo-cache"},
    ]
    for name, path in (
        ("readinessProbe", "/health/ready"),
        ("livenessProbe", "/health/live"),
    ):
        api[name] = {
            "httpGet": {
                "path": path,
                "port": 8080,
                "httpHeaders": [{"name": "Host", "value": host}],
            },
            "initialDelaySeconds": 10,
            "periodSeconds": 10,
        }
    news = container(
        "news",
        image,
        [
            "python",
            "-m",
            "app.news.pipeline",
            "serve",
            "--sport",
            "hockey",
            "--telegram",
            "--allow-network",
            "--limit",
            "300",
        ],
    )
    roster = container(
        "rosters",
        image,
        [
            "python",
            "-m",
            "app.roster_worker",
            "once",
            "--network",
            "--daily",
            "--force",
            "--hours",
            "24",
        ],
    )
    delivery = container(
        "delivery",
        image,
        ["python", "-m", "app.delivery.worker", "serve", "--telegram"],
    )
    delivery["envFrom"] += [
        {"configMapRef": {"name": APP + "-config"}},
        env_secret(APP + "-telegram"),
    ]
    data_volume = {"name": "observations", "configMap": {"name": APP + "-observations"}}
    migration = container(
        "migrate",
        image,
        ["sh", "-ec", "alembic upgrade head\npython -m app.seed_reference"],
    )
    database_ready = container("wait-database", image, ["python", "-c", WAIT])
    database_ready["env"].append({"name": "WAIT_SCHEMA", "value": "false"})
    job = resource(
        "Job",
        APP + "-migrate",
        namespace,
        spec={
            "backoffLimit": 2,
            "activeDeadlineSeconds": 600,
            "template": {
                "metadata": {"labels": labels("migrate")},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "initContainers": [database_ready],
                    "containers": [migration],
                },
            },
        },
    )
    job["apiVersion"] = "batch/v1"
    db_policy = resource(
        "NetworkPolicy",
        APP + "-db",
        namespace,
        spec={
            "podSelector": {"matchLabels": labels("db")},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [
                        {
                            "podSelector": {
                                "matchLabels": {"app.kubernetes.io/part-of": APP}
                            }
                        }
                    ],
                    "ports": [{"protocol": "TCP", "port": 5432}],
                }
            ],
        },
    )
    api_policy = resource(
        "NetworkPolicy",
        APP + "-api",
        namespace,
        spec={
            "podSelector": {"matchLabels": labels("api")},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {
                                    "policy-group.network.openshift.io/ingress": ""
                                }
                            }
                        }
                    ],
                    "ports": [{"protocol": "TCP", "port": 8080}],
                }
            ],
        },
    )
    db_policy["apiVersion"] = api_policy["apiVersion"] = "networking.k8s.io/v1"
    return [
        config,
        pvc,
        resource(
            "PersistentVolumeClaim",
            APP + "-photos",
            namespace,
            spec={
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "1Gi"}},
            },
        ),
        db_policy,
        api_policy,
        service(namespace, APP + "-db", "db", 5432, 5432),
        deployment(
            namespace,
            "db",
            db,
            image,
            volumes=[
                {"name": "data", "persistentVolumeClaim": {"claimName": APP + "-db"}}
            ],
        ),
        job,
        service(namespace, APP, "api", 8080, 8080),
        deployment(
            namespace,
            "api",
            api,
            image,
            volumes=[
                data_volume,
                {
                    "name": "photos",
                    "persistentVolumeClaim": {"claimName": APP + "-photos"},
                },
            ],
        ),
        deployment(namespace, "news", news, image),
        roster_schedule(namespace, roster, image),
        deployment(namespace, "delivery", delivery, image, replicas=int(telegram)),
        route(namespace, host),
    ]


def write_secrets(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        "db.env": {
            "POSTGRES_HOST": APP + "-db",
            "POSTGRES_DB": "sportnews_production",
            "POSTGRES_USER": "sportnews_api",
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        },
        "auth.env": {
            "AUTH_RATE_KEY": secrets.token_urlsafe(32),
        },
        "telegram.env": {
            "TELEGRAM_BOT_TOKEN": "",
            "TELEGRAM_BOT_USERNAME": "",
            "TELEGRAM_WEBHOOK_SECRET": "",
            "TELEGRAM_DELIVERY_ENABLED": "false",
            "TELEGRAM_DIGEST_MODE": "link",
        },
    }
    if any((directory / name).exists() for name in files):
        raise ValueError("Secret files already exist; refusing to replace credentials")
    for name, values in files.items():
        path = directory / name
        with path.open("x", encoding="utf-8") as output:
            output.write("".join(f"{key}={value}\n" for key, value in values.items()))
        path.chmod(0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("route", "render", "secrets"))
    parser.add_argument(
        "--namespace", default=os.environ.get("SPORTNEWS_NAMESPACE", "sportnews")
    )
    parser.add_argument("--host")
    parser.add_argument("--image")
    parser.add_argument("--enable-telegram", action="store_true")
    parser.add_argument("--directory", default="../SportNews-data/credentials")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", args.namespace):
        parser.error("Invalid namespace")
    try:
        if args.command == "secrets":
            write_secrets(args.directory)
            print("Local secret files created; no cluster changes performed")
        else:
            items = (
                [route(args.namespace)]
                if args.command == "route"
                else render(
                    args.namespace,
                    args.host or "",
                    args.image or "",
                    telegram=args.enable_telegram,
                )
            )
            print(
                json.dumps(
                    {"apiVersion": "v1", "kind": "List", "items": items}, indent=2
                )
            )
    except (ValueError, OSError) as error:
        parser.exit(2, str(error) + "\n")


if __name__ == "__main__":
    main()
