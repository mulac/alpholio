"""Generate a one-shot K3s Job. Pipe stdout to kubectl create -f -."""

import argparse
import hashlib
import json
from pathlib import Path

DIGEST = "d7ced1b510814b756ae335e40bdb0153810558321228236e068b03c6ec43ef06"


def job(account, image):
    observer = Path(__file__).with_name("collect.py").read_bytes()
    if hashlib.sha256(observer).hexdigest() != DIGEST:
        raise ValueError("Unexpected collector revision")
    if account not in ("isa", "invest"):
        raise ValueError("Unknown account")
    import re
    if not re.fullmatch(r"docker.io/library/python@sha256:[0-9a-f]{64}", image):
        raise ValueError("Pin the official Python image by digest")
    container = {
        "name": "observer",
        "image": image,
        "command": ["python3", "-I", "-S", "-c", observer.decode()],
        "env": [{"name": field, "valueFrom": {"secretKeyRef": {
            "name": "trading212-" + account, "key": field,
        }}} for field in ("KEY", "SECRET")],
        "resources": {"limits": {"cpu": "500m", "memory": "128Mi"}},
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
    }
    pod = {
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "restartPolicy": "Never",
        "securityContext": {
            "runAsNonRoot": True, "runAsUser": 65532,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [container],
    }
    return {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"namespace": "alpholio-observer", "generateName": "observe-"},
        "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 120,
                 "ttlSecondsAfterFinished": 600, "template": {"spec": pod}},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account", choices=["isa", "invest"])
    parser.add_argument("image")
    args = parser.parse_args()
    print(json.dumps(job(args.account, args.image)))
