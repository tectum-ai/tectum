"""The gateway is the service on the open LAN: it must not be able to change what runs.

compose.yaml (and compose.setup.yaml, the wizard) may give it read-write exactly the two
directories /setup and /settings write: config/ (tectum.yaml) and secrets/ (.env,
.env.gateway). Everything else it mounts is read-only, and the checkout itself, its
code and its compose files are not mounted at all. No other service mounts secrets/.
"""

from pathlib import Path

import pytest
from ruamel.yaml import YAML

REPO = Path(__file__).resolve().parents[1]
RW_ALLOWED = {
    "/site/config": "${TECTUM_CONFIG_DIR:-./config}",
    "/site/secrets": "./secrets",
}
RW_ALLOWED_SETUP = {"/site/config": "./config", "/site/secrets": "./secrets"}
RO_ALLOWED = {"/site/tectum.example.yaml": "./tectum.example.yaml",
              "/site/.env.example": "./.env.example"}


def services(name: str) -> dict:
    return YAML(typ="safe", pure=True).load((REPO / name).read_text())["services"]


def mounts(service: dict) -> list[tuple[str, str, bool]]:
    """(source, target, read_only) for every mount, long or short syntax."""
    out = []
    for v in service.get("volumes") or []:
        if isinstance(v, str):
            parts = v.split(":")
            source, target = parts[0], parts[1] if len(parts) > 1 else parts[0]
            out.append((source, target, len(parts) > 2 and "ro" in parts[2].split(",")))
        else:
            out.append((str(v.get("source", "")), str(v["target"]), bool(v.get("read_only", False))))
    return out


@pytest.mark.parametrize("file,rw_allowed", [("compose.yaml", RW_ALLOWED),
                                             ("compose.setup.yaml", RW_ALLOWED_SETUP)])
def test_the_gateway_has_no_read_write_mount_but_config_and_secrets(file, rw_allowed):
    gw = services(file)["gateway"]
    seen = mounts(gw)
    rw = {target: source for source, target, ro in seen if not ro}
    assert rw == rw_allowed, f"{file}: the gateway's read-write mounts must be exactly {rw_allowed}"
    ro = {target: source for source, target, ro in seen if ro}
    assert set(ro) <= set(RO_ALLOWED) and all(RO_ALLOWED[t] == s for t, s in ro.items())
    for source, target, _ in seen:
        assert source.rstrip("/") not in (".", "./", "..", "", "/"), f"{file}: the checkout is mounted"
        assert target != "/site", f"{file}: something is mounted over all of /site"
        assert not source.startswith("/var/run/docker"), f"{file}: the docker socket"
    for key in ("privileged", "cap_add", "devices", "pid", "network_mode"):
        assert key not in gw, f"{file}: the gateway has {key}"


def test_no_other_service_sees_the_secrets_directory():
    for name, svc in services("compose.yaml").items():
        if name == "gateway":
            continue
        for source, target, _ in mounts(svc):
            assert "secrets" not in source and source.rstrip("/") not in (".", "./"), (name, source)
