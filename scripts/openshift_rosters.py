"""Roll out the daily roster job, start it immediately and retire the old worker."""

import argparse
import json
import os
from datetime import UTC, datetime

import openshift_manifest as manifest
import openshift_public as release

APP = release.APP
RECEIPT = release.STATE / "rosters-release.json"


def start(image):
    name = APP + "-rosters-now-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    release.oc("create", "job", name, "--from=cronjob/" + APP + "-rosters-daily")
    RECEIPT.write_text(
        json.dumps({"image": image, "job": name, "cronjob": APP + "-rosters-daily"})
    )
    print("Started roster refresh:", name, flush=True)


def deploy(image):
    namespace = os.environ.get("SPORTNEWS_NAMESPACE", "sportnews")
    host = release.get("route", APP)["spec"]["host"]
    cron = next(
        item
        for item in manifest.render(namespace, host, image)
        if item["kind"] == "CronJob"
    )
    release.oc("apply", "--dry-run=server", "-f", "-", data=json.dumps(cron))
    existing = release.oc(
        "get", "deployment", APP + "-rosters", "--ignore-not-found=true", "-o", "json"
    ).strip()
    old = json.loads(existing) if existing else None
    backup = release.STATE / "rosters-previous-deployment.json"
    release.STATE.mkdir(parents=True, exist_ok=True)
    if old is not None and not backup.exists():
        backup.write_text(
            json.dumps(
                {
                    "apiVersion": old["apiVersion"],
                    "kind": old["kind"],
                    "metadata": {
                        "name": old["metadata"]["name"],
                        "namespace": namespace,
                    },
                    "spec": old["spec"],
                },
                indent=2,
            )
        )
    existing_cron = release.oc(
        "get",
        "cronjob",
        APP + "-rosters-daily",
        "--ignore-not-found=true",
        "-o",
        "json",
    ).strip()
    cron_backup = release.STATE / "rosters-previous-cronjob.json"
    if existing_cron and not cron_backup.exists():
        previous = json.loads(existing_cron)
        cron_backup.write_text(
            json.dumps(
                {
                    "apiVersion": previous["apiVersion"],
                    "kind": previous["kind"],
                    "metadata": {
                        "name": previous["metadata"]["name"],
                        "namespace": namespace,
                    },
                    "spec": previous["spec"],
                },
                indent=2,
            )
        )
    # Verifies the exact image's regression Job and a complete DB backup before
    # switching the API to its DB-backed roster view. Does not run a migration.
    release.publish(image)
    release.oc("rollout", "status", "deployment/" + APP + "-api", "--timeout=55s")
    release.oc("apply", "-f", "-", data=json.dumps(cron))
    if old is not None:
        release.oc("scale", "deployment/" + APP + "-rosters", "--replicas=0")
    start(image)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("deploy", "start", "status", "retire"))
    parser.add_argument("--image")
    args = parser.parse_args()
    if release.oc("project", "-q").strip() != os.environ.get(
        "SPORTNEWS_NAMESPACE", "sportnews"
    ):
        raise SystemExit("Select SPORTNEWS_NAMESPACE first")
    if args.command == "deploy":
        if not args.image or "@sha256:" not in args.image:
            parser.error("Provide the exact tested --image digest")
        deploy(args.image)
        return
    receipt = json.loads(RECEIPT.read_text())
    if args.command == "start":
        start(receipt["image"])
    elif args.command == "status":
        cron = release.get("cronjob", receipt["cronjob"])
        job = release.get("job", receipt["job"])
        print(
            json.dumps(
                {
                    "schedule": cron["spec"]["schedule"],
                    "timeZone": cron["spec"]["timeZone"],
                    "suspended": cron["spec"].get("suspend", False),
                    "job": receipt["job"],
                    "status": job.get("status", {}),
                },
                default=str,
            )
        )
    else:
        job = release.get("job", receipt["job"])
        if job.get("status", {}).get("succeeded") != 1:
            raise SystemExit(
                "The replacement job has not succeeded; old worker template retained"
            )
        release.oc("delete", "deployment", APP + "-rosters", "--ignore-not-found=true")
        print("Retired old roster Deployment; daily CronJob remains active")


if __name__ == "__main__":
    main()
