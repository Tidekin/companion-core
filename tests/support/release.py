"""Synthetic Docker inspect records for rolling and EDGE releases."""

from scripts import rolling_worker_release as rolling

OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def row(service, image=OLD, **state):
    return {"Id": service + "-id", "Image": image,
            "Config": {"Labels": {"com.docker.compose.service": service,
                                  "com.docker.compose.project": "companion-main",
                                  rolling.CONFIG_LABEL: "/srv/a.json,/srv/b.json",
                                  rolling.WORKDIR_LABEL: "/srv"},
                       "Env": ["B=2", "A=1"], "User": "10001", "Cmd": ["worker"],
                       "Entrypoint": ["/app/.venv/bin/python", "-m", "companion"]},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"},
                           "NetworkMode": "companion-main_default"},
            "Mounts": [{"Type": "bind", "Source": "/data", "Destination": "/data",
                        "RW": True}],
            "State": {"Running": True, **state}, "RestartCount": 0}
