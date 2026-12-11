"""Rebuild the LLM dispatch v2 row-efficiency lab, and optionally run it (see README.md).

    python evals/llm-dispatch-row-efficiency/regenerate.py OUT          # rebuild the sources
    python evals/llm-dispatch-row-efficiency/regenerate.py OUT --test   # and run the worker tests
    python evals/llm-dispatch-row-efficiency/regenerate.py OUT --run    # and run the experiments

OUT must not exist. Nothing here deploys anything or calls a provider: ``--run`` starts
``wrangler dev --local`` on 127.0.0.1 and feeds it synthetic data.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# The main-branch commit the lab was developed on.
BASE_COMMIT = "ecbc24cf6957df755bcdf46d4a1b8501de12d181"
HERE = Path(__file__).resolve().parent
NOW_MS = "1793326413031"
HARNESS_PORT, REPLAY_PORT = 18793, 18794
PACKED = (
    "--compact --packed --packed-scheduler --packed-routes --packed-providers "
    "--lease-registry --packed-failures"
).split()


def rebuild(out: Path) -> None:
    out.mkdir(parents=True)
    # An export, not a git worktree: nothing is added to this clone's metadata.
    root = subprocess.run(
        ["git", "-C", str(HERE), "rev-parse", "--show-toplevel"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    archive = subprocess.Popen(
        ["git", "-C", root, "archive", "--format=tar", BASE_COMMIT],
        stdout=subprocess.PIPE,
    )
    subprocess.run(["tar", "-x", "-C", str(out)], stdin=archive.stdout, check=True)
    if archive.wait():
        sys.exit(f"could not export {BASE_COMMIT}; a shallow clone needs `git fetch --unshallow`")
    # Keep git from applying the patch relative to a repository that happens to enclose OUT.
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(out.parent)}
    subprocess.run(["git", "apply", str(HERE / "lab.patch")], cwd=out, env=env, check=True)


def post(port: int, payload: dict | None, query: str = "") -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/{query}",
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return json.load(response)


@contextlib.contextmanager
def wrangler(worker: Path, config: str, port: int, state: Path):
    log = state / f"wrangler-{port}.log"
    with log.open("w") as output:
        process = subprocess.Popen(
            ["wrangler", "dev", "--local", "--ip", "127.0.0.1", "--port", str(port),
             "--persist-to", str(state / str(port)), "-c", f"bench/route-selection/{config}"],
            cwd=worker, stdout=output, stderr=subprocess.STDOUT,
        )  # fmt: skip
        try:
            deadline = time.monotonic() + 90
            while "Ready on" not in log.read_text():
                if process.poll() is not None or time.monotonic() > deadline:
                    sys.exit(f"wrangler did not start:\n{log.read_text()}")
                time.sleep(0.5)
            yield
        finally:
            process.terminate()
            process.wait(timeout=30)


def run_experiments(out: Path) -> None:
    worker = out / "workers/llm-dispatch-v2"
    results = out / "results"
    results.mkdir()

    def save(name: str, value: dict) -> None:
        (results / f"{name}.json").write_text(json.dumps(value, indent=2))
        print(f"results/{name}.json", flush=True)

    subprocess.run(
        ["node", str(HERE / "synthesize_capture.mjs"), str(out), str(results), "600", NOW_MS],
        check=True,
    )
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        with wrangler(worker, "wrangler.jsonc", HARNESS_PORT, state):
            for scenario in ("exclusive", "overlap", "stuck"):
                for limit in (6, 32):
                    query = f"?scenario={scenario}&n=120&limit={limit}"
                    save(f"selection-{scenario}-{limit}", post(HARNESS_PORT, None, query))
        with wrangler(worker, "replay-wrangler.jsonc", REPLAY_PORT, state):
            for name, extra in (("replay-baseline", []), ("replay-packed", [*PACKED, "--verify"])):
                replay = subprocess.run(
                    [sys.executable, "bench/route-selection/load_replay.py",
                     str(results / "capture.csv"), str(results / "schema.csv"),
                     "--now", NOW_MS, "--prime", "2", "--ticks", "12", "--audit", *extra],
                    cwd=worker, check=True, capture_output=True, text=True,
                )  # fmt: skip
                save(name, json.loads(replay.stdout))
            for name, payload in (
                ("bundle-lab", {"action": "bundle-lab", "ticks": 12}),
                ("group-lab", {"action": "group-lab", "groups": 900, "pageSize": 64}),
                ("migration-lab", {"action": "migration-lab", "jobs": 4000, "pageSize": 32}),
            ):
                save(name, post(REPLAY_PORT, {**payload, "name": f"regen-{name}"}))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path, help="new directory for the rebuilt tree")
    parser.add_argument("--test", action="store_true", help="run the worker's tests")
    parser.add_argument("--run", action="store_true", help="run the synthetic experiments")
    args = parser.parse_args(argv)
    out = args.out.resolve()
    if out.exists():
        parser.error(f"{out} already exists")
    rebuild(out)
    print(f"rebuilt the lab in {out}", flush=True)
    if args.test:
        tests = sorted(str(p) for p in (out / "workers/llm-dispatch-v2/test").glob("*.test.js"))
        subprocess.run(["node", "--test", *tests], check=True)
    if args.run:
        run_experiments(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
