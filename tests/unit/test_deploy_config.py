"""Offline checks of the deploy files against the plan. Docker is not run."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from blastradius.checker.app import CheckerSettings
from blastradius.gateway.app import GatewaySettings
from blastradius.mock_llm.app import MockLlmSettings

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
COMPOSE = yaml.safe_load((DEPLOY / "compose.yaml").read_text())
SERVICES = COMPOSE["services"]

PLAN_LIMITS = {  # PLAN.md resource table
    "gateway": ("256m", 1.0),
    "checker": ("256m", 1.0),
    "mock_llm": ("256m", 0.5),
    "redis": ("128m", 0.5),
    "toxiproxy": ("256m", 0.5),  # D-108, D-119
    "jaeger": ("1536m", 1.0),  # D-119
    "prometheus": ("512m", 0.5),
    "loadgen": ("256m", 0.5),
}


def _mb(value: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([mg])", value).groups()
    return int(number) * (1024 if unit == "g" else 1)


def test_services_and_limits_match_plan() -> None:
    assert set(SERVICES) == set(PLAN_LIMITS)
    for name, (mem, cpus) in PLAN_LIMITS.items():
        assert SERVICES[name]["mem_limit"] == mem, name
        assert SERVICES[name]["cpus"] == cpus, name
    assert sum(_mb(s["mem_limit"]) for s in SERVICES.values()) == 3456


def test_every_published_port_on_localhost() -> None:
    published = []
    for name, svc in SERVICES.items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)
            published.append(int(str(port).split(":")[1]))
    assert sorted(published) == [8474, 9090, 16686, 18080, 19002, 19003]  # D-077
    assert "ports" not in SERVICES["redis"]


def test_restart_policy_no_everywhere() -> None:
    for name, svc in SERVICES.items():
        assert svc["restart"] == "no", name


def test_third_party_images_pinned_by_tag_and_digest() -> None:
    for name, svc in SERVICES.items():
        if "build" in svc:
            continue
        assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", svc["image"]), name
    dockerfile = (DEPLOY / "Dockerfile").read_text()
    froms = re.findall(r"^FROM (\S+)", dockerfile, flags=re.M)
    assert froms and all(re.search(r":[\w.-]+@sha256:[0-9a-f]{64}$", f) for f in froms)
    assert "stress-ng" in dockerfile and "procps" in dockerfile


def test_toxiproxy_matches_gateway_settings() -> None:
    proxies = {p["name"]: p for p in json.loads((DEPLOY / "toxiproxy.json").read_text())}
    gw = GatewaySettings()
    assert proxies["redis"]["listen"].endswith(f":{gw.redis_port}")
    assert gw.checker_url.endswith(proxies["checker"]["listen"].split(":")[1])
    assert gw.llm_url.endswith(proxies["llm"]["listen"].split(":")[1])
    assert proxies["gateway"]["upstream"] == f"gateway:{gw.port}"
    assert proxies["checker"]["upstream"] == f"checker:{CheckerSettings().port}"
    assert proxies["llm"]["upstream"] == f"mock_llm:{MockLlmSettings().port}"
    assert proxies["redis"]["upstream"] == "redis:6379"
    assert "127.0.0.1:18080:18080" in SERVICES["toxiproxy"]["ports"]


def test_prometheus_scrapes_services_directly_every_5s() -> None:
    prom = yaml.safe_load((DEPLOY / "prometheus.yml").read_text())
    assert prom["global"]["scrape_interval"] == "5s"
    targets = {j["job_name"]: j["static_configs"][0]["targets"] for j in prom["scrape_configs"]}
    assert targets == {
        "gateway": ["gateway:8000"],
        "checker": ["checker:8001"],
        "mock_llm": ["mock_llm:8002"],
    }


def test_jaeger_memory_store_cap() -> None:
    cfg = yaml.safe_load((DEPLOY / "jaeger.yaml").read_text())
    assert cfg["extensions"]["jaeger_storage"]["backends"]["memstore"]["memory"] == {
        "max_traces": 25000
    }


def test_checker_policy_mounted_as_directory_and_admin_ports() -> None:
    assert "../runtime/checker:/etc/checker:ro" in SERVICES["checker"]["volumes"]
    assert SERVICES["checker"]["environment"]["CHECKER_POLICY_PATH"] == "/etc/checker/policy.yaml"
    assert "127.0.0.1:19002:19002" in SERVICES["checker"]["ports"]
    assert "127.0.0.1:19003:19003" in SERVICES["mock_llm"]["ports"]
    assert CheckerSettings().admin_port == 19002 and MockLlmSettings().admin_port == 19003


def test_app_services_export_traces_to_jaeger() -> None:
    for name in ("gateway", "checker", "mock_llm"):
        env = SERVICES[name]["environment"]
        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://jaeger:4318", name


def test_gateway_redis_timeout_raised_by_rule_d103() -> None:
    assert SERVICES["gateway"]["environment"]["GATEWAY_REDIS_TIMEOUT_S"] == "0.2"


def test_sum_of_memory_limits_at_most_4_gb() -> None:
    """D-159: limits total at most 4 GB; actual peak is reported per run."""
    assert sum(_mb(s["mem_limit"]) for s in SERVICES.values()) <= 4 * 1024
