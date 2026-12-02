"""v0.2 experiment runner CLI (D-175, D-176). Same run timeline and runner as
v0.1 (blastradius.experiment.run) with the v0.2 catalog, reset, compose file,
block schedule, resume, the Coach backup pause and the post-run qdisc check.

Nothing here has run on the server yet; the capacity check comes first
(V02_DESIGN.md "Capacity plan").

  .venv/bin/python -m blastradius.v02.run --label dev --seed 30001 --blocks 3 \\
      --rate 20 --g04-rps 5.7 --root recordings/v02/dev --deadline 2026-12-10T05:45:00Z
  .venv/bin/python -m blastradius.v02.run --label dev --seed 30001 --blocks 3 \\
      --rate 20 --g04-rps 5.7 --root recordings/v02/dev --resume
  .venv/bin/python -m blastradius.v02.run --label debug --seed 900 --faults G01,C3 ...
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from pathlib import Path

from blastradius.experiment.run import RunDeps, parse_utc, run_batch
from blastradius.experiment.schedule import PlannedRun, fixed_order
from blastradius.v02 import faults as F
from blastradius.v02 import schedule as S

COMPOSE_FILE = "deploy/v02/compose.yaml"
COMPOSE = ["docker", "compose", "-p", "blastradius", "-f", COMPOSE_FILE]
# v0.2 load mix: 20% malicious prompts (D-185); v0.1 keeps data/prompts.jsonl.
PROMPTS = "data/prompts_v02.jsonl"
CONFIG_FILES = (
    COMPOSE_FILE,
    "deploy/v02/prometheus.yml",
    "deploy/v02/toxiproxy.json",
    "deploy/v02/jaeger.yaml",
    "deploy/v02/gateway/gateway.yaml",
    "deploy/v02/gateway/gateway_bad.yaml",
    "deploy/v02/checker/policy.yaml",
    "deploy/v02/retriever/index.yaml",
    "deploy/v02/retriever/index_empty.yaml",
    PROMPTS,
    "deploy/Dockerfile",
    "uv.lock",
)
V01_SEEDS = (range(10_000, 20_000), range(20_000, 30_000))  # D-165


def check_label_seed(label: str, seed: int, frozen: bool = False) -> None:
    """Dev and test seeds in their v0.2 ranges; test only at or after the v0.2
    freeze tag (D-042); debug never on a dev or test seed of either version."""
    if label == "test":
        if not frozen:
            raise SystemExit(f"test runs need HEAD at or after tag {S.FREEZE_TAG} (D-042)")
        if seed not in S.TEST_SEEDS:
            raise SystemExit(f"v0.2 test runs need a seed in 35000 to 39999, got {seed}")
    if label == "dev" and seed not in S.DEV_SEEDS:
        raise SystemExit(f"v0.2 dev runs need a seed in 30000 to 34999, got {seed}")
    if label == "debug" and any(seed in r for r in (S.DEV_SEEDS, S.TEST_SEEDS, *V01_SEEDS)):
        raise SystemExit(f"debug runs must not use a dev or test seed, got {seed}")


def plan_runs(
    label: str,
    seed: int,
    root: Path,
    blocks: int | None = None,
    faults: list[str] | None = None,
    resume: bool = False,
    extras: dict[str, int] | None = None,
) -> list[PlannedRun]:
    """The runs still to do. A block schedule is written once; --resume reads it
    back, checks it is the one these arguments give, and drops recorded indices."""
    if faults:
        unknown = [f for f in faults if f not in F.ALL_IDS]
        if unknown:
            raise SystemExit(f"unknown condition ids: {unknown}")
        if resume:
            raise SystemExit("--resume works with --blocks only")
        return fixed_order(seed, faults, label)
    if not blocks:
        raise SystemExit("give --blocks or --faults")
    rebuilt = S.build_block_schedule(seed, F.SCHEDULE_IDS, blocks, label, extras=extras)
    if resume:
        stored = S.read_schedule(root, seed)
        S.check_same_plan(stored, rebuilt)
        return S.remaining(stored, S.done_indices(root / "runs.jsonl"))
    S.write_schedule(rebuilt, root, seed)
    return rebuilt


def main() -> None:
    import httpx

    from blastradius.experiment import server
    from blastradius.experiment.reset import ToxiproxyApi
    from blastradius.injector.clients import ExecRedisProbe
    from blastradius.injector.docker import ComposeControl
    from blastradius.v02 import clients
    from blastradius.v02 import reset as v02_reset
    from blastradius.v02.capacity import V02Monitors, coach_snapshot

    p = argparse.ArgumentParser(prog="blastradius.v02.run")
    p.add_argument("--label", required=True, choices=["debug", "dev", "test"])
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--faults", help="fixed order, comma list, e.g. G01,G11,C2")
    group.add_argument("--blocks", type=int, help="seeded blocks of the 13 conditions")
    group.add_argument("--plan", choices=sorted(S.PLANS), help="D-179 counts (dev or test)")
    p.add_argument("--resume", action="store_true", help="continue a written block schedule")
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--rate", type=float, required=True)
    p.add_argument("--g04-rps", type=float, required=True)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--deadline", default=None, help="ISO UTC; no run starts that ends later")
    p.add_argument("--no-pause", action="store_true", help="ignore the Coach backup pause")
    args = p.parse_args()
    repo = Path.cwd()
    check_label_seed(args.label, args.seed, frozen=server.is_frozen(repo, S.FREEZE_TAG))
    blocks, extras = S.PLANS[args.plan] if args.plan else (args.blocks, None)
    if args.plan and args.plan != args.label:
        raise SystemExit(f"--plan {args.plan} needs --label {args.plan}")
    runs = plan_runs(
        args.label, args.seed, args.root, blocks,
        args.faults.split(",") if args.faults else None, args.resume, extras,
    )  # fmt: skip
    sha = server.git_sha(repo)
    cat = F.catalog(g04_rps=args.g04_rps)

    @contextlib.asynccontextmanager
    async def make_deps():
        async with httpx.AsyncClient(timeout=10.0) as http:
            containers = ComposeControl(compose_file=str(repo / COMPOSE_FILE))
            netns = clients.SidecarTc(containers)
            ctx = F.V02Context(
                containers=containers,
                admin=clients.HttpAdmin(http),
                files=clients.FileStore(repo / "deploy" / "v02", repo / "runtime" / "v02"),
                toxics=clients.ToxiproxyToxics(http),
                netns=netns,
                redis=ExecRedisProbe(containers),
            )
            tox = ToxiproxyApi(http)

            async def reset_fn() -> dict:
                info = await v02_reset.reset(
                    ctx, tox,
                    restart_jaeger=server.jaeger_restarter(http, compose=COMPOSE),
                    probe_proxies=server.proxy_prober(tox, compose=COMPOSE),
                )  # fmt: skip
                # Coach backend units before the run (read only, capacity rule 6).
                info["coach"] = await asyncio.to_thread(coach_snapshot)
                return info

            async def post_run() -> dict:
                out = await clients.qdisc_check(netns)
                out["coach"] = await asyncio.to_thread(coach_snapshot)
                return out

            yield RunDeps(
                ctx=ctx,
                toxiproxy=tox,
                loadgen=server.ComposeLoadgen(repo, compose=COMPOSE, prompts=PROMPTS),
                monitors=V02Monitors,
                exporter=server.ServerExporter(repo),
                git_sha=sha,
                rate=args.rate,
                f3_rps=args.g04_rps,
                repo=repo,
                fault_for=lambda run: cat[run.fault_id],
                reset_fn=reset_fn,
                post_run=post_run,
                config_files=CONFIG_FILES,
            )

    deadline = parse_utc(args.deadline) if args.deadline else None
    pauses = () if args.no_pause else (S.COACH_BACKUP_PAUSE,)
    asyncio.run(run_batch(runs, args.root, make_deps, deadline, pauses=pauses))


if __name__ == "__main__":
    main()
