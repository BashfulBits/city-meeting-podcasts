"""Run all discovery methods against the benchmark cities and save results."""

from __future__ import annotations

import argparse
import json

from common import OUT, SITES
from methods import METHODS

RESULT_PATH = OUT / "benchmark" / "results.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--methods", default="", help="comma-separated method names")
    ap.add_argument("--slugs", default="", help="comma-separated city slugs")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    want_methods = [m.strip() for m in args.methods.split(",") if m.strip()]
    want_slugs = [s.strip() for s in args.slugs.split(",") if s.strip()]
    methods = [(n, f) for n, f in METHODS if not want_methods or n in want_methods]
    sites = [s for s in SITES if not want_slugs or s["slug"] in want_slugs]

    results = json.loads(RESULT_PATH.read_text()) if RESULT_PATH.exists() else {}
    for method_name, fn in methods:
        results.setdefault(method_name, {})
        for site in sites:
            slug = site["slug"]
            existing = results[method_name].get(slug)
            if existing and not args.overwrite and existing.get("status") == "found":
                continue
            print(f"[{method_name}] {slug}", flush=True)
            try:
                res = fn(site)
            except Exception as exc:  # noqa: BLE001
                res = {
                    "method": method_name,
                    "slug": slug,
                    "status": "error",
                    "error": str(exc)[:200],
                }
            results[method_name][slug] = res
            RESULT_PATH.write_text(json.dumps(results, indent=2))
    counts = {m: sum(1 for r in results[m].values() if r.get("status") == "found") for m in results}
    print("found counts:", counts)


if __name__ == "__main__":
    raise SystemExit(main())
