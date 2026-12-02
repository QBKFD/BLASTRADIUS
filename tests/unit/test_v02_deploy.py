"""Offline checks of the v0.2 deploy files (V02_DESIGN.md, D-157, D-159, D-175).
Docker is not run."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from blastradius.v02 import topology
from blastradius.v02.run import CONFIG_FILES

ROOT = Path(__file__).resolve().parents[2]
V02 = ROOT / "deploy" / "v02"
COMPOSE = yaml.safe_load((V02 / "compose.yaml").read_text())
SERVICES = COMPOSE["services"]

LIMITS = {  # V02_DESIGN.md "Topology"
    "gateway": ("256m", 1.0),
    "checker": ("256m", 1.0),
    "retriever": ("256m", 1.0),
    "mock_llm": ("256m", 0.5),
    "redis": ("128m", 0.5),
    "worker": ("192m", 0.5),
    "loadgen": ("256m", 0.5),
    "toxiproxy": ("256m", 0.5),
    "jaeger": ("1536m", 1.0),
    "prometheus": ("512m", 0.5),
}


def _mb(value: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([mg])", value).groups()
    return int(number) * (1024 if unit == "g" else 1)


def test_ten_containers_and_memory_under_4gb() -> None:
    assert set(SERVICES) == set(LIMITS)
    for name, (mem, cpus) in LIMITS.items():
        assert SERVICES[name]["mem_limit"] == mem, name
        assert SERVICES[name]["cpus"] == cpus, name
    total = sum(_mb(s["mem_limit"]) for s in SERVICES.values())
    assert total == 3904 and total <= 4096  # D-159


def test_ports_on_localhost_and_never_host_8000() -> None:
    published = []
    for name, svc in SERVICES.items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)
            published.append(int(str(port).split(":")[1]))
    assert 8000 not in published  # host port 8000 belongs to the Coach backend (D-157)
    admin = sorted(topology.ADMIN_PORTS.values())
    assert sorted(published) == sorted([8474, 9090, 16686, 18080, *admin])
    assert "ports" not in SERVICES["redis"]


def test_restart_no_and_pinned_images() -> None:
    for name, svc in SERVICES.items():
        assert svc["restart"] == "no", name
        if "build" not in svc:
            assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", svc["image"]), name


def test_service_commands_and_mounts() -> None:
    for svc in ("gateway", "checker", "retriever", "worker"):
        assert SERVICES[svc]["command"][-1] == f"blastradius.v02.{svc}"
    mounts = {s: SERVICES[s].get("volumes", []) for s in ("gateway", "checker", "retriever")}
    assert mounts["gateway"] == ["../../runtime/v02/gateway:/etc/gateway:ro"]
    assert mounts["checker"] == ["../../runtime/v02/checker:/etc/checker:ro"]
    assert mounts["retriever"] == ["../../runtime/v02/retriever:/etc/retriever:ro"]


def test_prometheus_scrapes_the_traced_services() -> None:
    prom = yaml.safe_load((V02 / "prometheus.yml").read_text())
    jobs = {j["job_name"]: j["static_configs"][0]["targets"][0] for j in prom["scrape_configs"]}
    assert jobs == {c: f"{c}:{topology.SERVICE_PORTS[c]}" for c in topology.TRACED}


def test_jaeger_trace_cap() -> None:
    cfg = yaml.safe_load((V02 / "jaeger.yaml").read_text())
    assert (
        cfg["extensions"]["jaeger_storage"]["backends"]["memstore"]["memory"]["max_traces"] == 15000
    )


def test_config_files_listed_in_manifests_exist() -> None:
    for name in CONFIG_FILES:
        assert (ROOT / name).is_file(), name


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_setup_runtime_script(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copytree(V02, repo / "deploy" / "v02")
    shutil.copy(ROOT / "scripts" / "setup-runtime-v02.sh", repo / "scripts")
    out = subprocess.run(
        ["bash", str(repo / "scripts" / "setup-runtime-v02.sh")],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert "runtime ready" in out.stdout
    for rel, src in (
        ("gateway/gateway.yaml", "gateway/gateway.yaml"),
        ("checker/policy.yaml", "checker/policy.yaml"),
        ("retriever/index.yaml", "retriever/index.yaml"),
    ):
        assert (repo / "runtime" / "v02" / rel).read_bytes() == (V02 / src).read_bytes()
    assert (repo / "out" / "loadgen").is_dir()


def test_app_image_has_iproute2_for_the_tc_sidecar() -> None:
    from blastradius.v02.clients import SIDECAR_IMAGE

    assert "iproute2" in (ROOT / "deploy" / "Dockerfile").read_text()
    assert SERVICES["gateway"]["image"] == SIDECAR_IMAGE  # the image compose builds
