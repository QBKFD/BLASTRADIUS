"""The methods on v0.2 recordings (D-179): topology, callees, jobs, ports, the
app-only job list, the LLM component list, the random baseline's candidates,
the rules reading block share and queue depth on their own, and the statistical
method scoring the gauges. v0.1 reproduction is test_v01_golden.py."""

from __future__ import annotations

import json

from v02_mini import write_run

from blastradius.rca import llm_method, random_baseline, rules, statistical
from blastradius.rca.features import Evidence
from blastradius.rca.recording import APP_ONLY, FULL, load_incident_time, load_view
from blastradius.rca.topology import V01, V02
from blastradius.rca.types import Candidate


def view_of(tmp_path, kind="none", view=FULL, topology=V02):
    run = write_run(tmp_path, f"r_{kind}_{view}", kind)
    return load_view(run, view, topology=topology), load_incident_time(run)


def test_v02_topology() -> None:
    assert V02.components == ("gateway", "checker", "retriever", "mock_llm", "redis", "worker")
    assert V02.descendants("gateway") == {"redis", "checker", "retriever", "mock_llm"}
    assert V02.descendants("worker") == {"redis", "mock_llm", "retriever"}
    assert V01.descendants("gateway") == {"redis", "checker", "mock_llm"}
    assert V02.client_target({"url.full": "http://toxiproxy:18003/search"}) == "retriever"
    assert V01.client_target({"url.full": "http://toxiproxy:18003/search"}) is None
    assert V02.container_component("blastradius-worker-1") == "worker"
    assert V02.container_component("blastradius-mock_llm-1") == "mock_llm"
    assert "retriever" in V02.describe() and "worker" in V02.describe()


def test_evidence_covers_retriever_and_worker(tmp_path) -> None:
    view, inc = view_of(tmp_path, "queue")
    ev = Evidence(view)
    assert ev.features("retriever", inc - 100, inc - 5)["served_rate"] > 0
    assert "m_gauge:worker_queue_pending" in ev.features("worker", inc, inc + 115)
    assert "d_mem_frac" in ev.features("worker", inc, inc + 115)
    # the same recording read as v0.1 has neither component
    v1 = Evidence(view_of(tmp_path, "queue", topology=V01)[0])
    assert "retriever" not in v1.topology.components and "worker" not in v1.served


def test_app_only_keeps_the_v02_jobs(tmp_path) -> None:
    v2, _ = view_of(tmp_path, "none", APP_ONLY, V02)
    v1, _ = view_of(tmp_path, "none", APP_ONLY, V01)
    jobs = lambda v: {s.labels.get("job") for s in v.series}  # noqa: E731
    assert "worker" in jobs(v2) and "worker" not in jobs(v1)
    assert v2.docker is None


def test_rules_read_block_share_on_their_own(tmp_path) -> None:
    view, inc = view_of(tmp_path, "block_drop")
    d = rules.diagnose(view, inc)  # v0.2 defaults
    assert d.top == Candidate("checker", "misconfiguration")
    assert d.evidence["checker"][0][0] == "misconfiguration"
    # frozen v0.1 parameters do not read it (the shift is under share_rise 0.3)
    old = rules.diagnose(view, inc, rules.RuleParams())
    assert old.top.component == "none"
    # fires even when an error rule fired for the same component
    fb = {"attr:checker.verdict=block": 0.05, "err5xx_share": 0.0}
    fw = {"attr:checker.verdict=block": 0.01, "err5xx_share": 0.5}
    fired = rules.component_rules(fb, fw, rules.V02_RULE_PARAMS, True)
    assert [f[1] for f in fired] == ["error_responses", "misconfiguration"]
    assert [f[1] for f in rules.component_rules(fb, fw, rules.RuleParams(), True)] == [
        "error_responses"
    ]


def test_rules_read_queue_depth(tmp_path) -> None:
    view, inc = view_of(tmp_path, "queue")
    d = rules.diagnose(view, inc)
    assert Candidate("worker", "added_latency") in d.candidates
    mem, inc2 = view_of(tmp_path, "memory")
    assert rules.diagnose(mem, inc2).top == Candidate("worker", "memory_saturation")


def test_rules_blame_the_deepest_fired_component() -> None:
    fired = {"gateway": [(3, "error_responses", 0.5)], "checker": [(3, "error_responses", 0.4)],
             "retriever": [(1, "unavailable", 1.0)], "worker": []}  # fmt: skip
    roots = [c for c in V02.rule_order if fired.get(c)
             and not any(fired.get(d) for d in V02.descendants(c))]  # fmt: skip
    assert roots == ["retriever"]


def test_statistical_scores_the_queue_gauge(tmp_path) -> None:
    view, inc = view_of(tmp_path, "queue")
    d = statistical.diagnose(view, inc)
    assert d.top == Candidate("worker", "added_latency")
    assert any(k.startswith("m_gauge:") for k, _ in d.evidence["worker"]["top"])
    assert statistical.spec("m_gauge:worker_queue_pending") == (1, statistical.LATENCY, "count")


def test_random_baseline_uses_the_topology(tmp_path) -> None:
    view, inc = view_of(tmp_path, "none")
    comps = random_baseline.diagnose(view, inc).components()
    assert sorted(comps) == sorted([*V02.components, "none"])


def test_llm_prompt_schema_and_parser_per_topology(tmp_path) -> None:
    view, inc = view_of(tmp_path, "queue")
    req = llm_method.build_request(view, inc, variant="v2")
    enum = req["output_config"]["format"]["schema"]["properties"]["candidates"]["items"][
        "properties"
    ]["component"]["enum"]
    assert enum == [*V02.components, "none"]
    assert "retriever" in req["system"] and "worker" in req["system"]
    text = req["messages"][0]["content"]
    assert "### worker" in text and "### retriever" in text
    assert "m_gauge:<name>" in text and "m_gauge:worker_queue_pending" in text
    answer = json.dumps({"candidates": [{"component": "retriever", "fault_type": "unavailable"}]})
    assert llm_method.parse_answer(answer, "end_turn", V02).diagnosis is not None
    assert llm_method.parse_answer(answer, "end_turn", V01).failure.startswith("invalid candidate")
    assert llm_method.prompt_sha256("v2", V02) != llm_method.prompt_sha256("v2", V01)
    assert llm_method.system_prompt(V01) is llm_method.SYSTEM_PROMPT
