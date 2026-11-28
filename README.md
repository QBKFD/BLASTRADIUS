# BLASTRADIUS

A benchmark for root cause analysis (RCA) on a small AI microservice system. Known
faults are injected, ground truth is logged by the injector, and RCA methods (rule
baseline, statistical, LLM) are scored on the same recordings of traces and metrics.

**Scope:** the benchmark measures fault localisation, not detection. RCA methods are
told when the incident started and must find which component caused it.

**Status:** stage 1, Mac-side code and unit tests built. Not yet run on the server.
Nothing is measured yet. No results.

- [PLAN.md](PLAN.md): stages, deliverables, done tests, planned metrics
- [FAULTS.md](FAULTS.md): fault catalog, ground truth format, expected symptoms
- [DECISIONS.md](DECISIONS.md): design decisions, made before or after results

## Development

Requires [uv](https://docs.astral.sh/uv/) and
[gitleaks](https://github.com/gitleaks/gitleaks).

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest
git config core.hooksPath .githooks   # once per clone: gitleaks pre-commit hook
```

Secrets go in `.env` (git-ignored); see `.env.example`.

## Running the stack

```sh
scripts/setup-runtime.sh                       # before every `docker compose up`
docker compose -f deploy/compose.yaml up --build -d
```

`setup-runtime.sh` creates `runtime/checker/` owned by the current user and copies the
default checker policy into it. It is safe to re-run and resets the policy to the
default. If Docker starts first, it creates that directory as root; the script then
stops and prints the `chown` command to fix it.

Jaeger 2.x serves only the v3 query API (`/api/v3/services`, `/api/v3/traces`); the v1
paths return 404. `src/blastradius/jaeger.py` wraps it.

## Licence

MIT, see [LICENSE](LICENSE).
