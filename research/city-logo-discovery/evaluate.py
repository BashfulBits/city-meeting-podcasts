"""Manual visual-verification labels + summary metrics for the logo benchmark."""

from __future__ import annotations

import json

from common import OUT, SITES

BENCH = OUT / "benchmark"
SLUGS = [s["slug"] for s in SITES]

# Visual labels after inspecting every result against the official current mark.
# full = current full logo/wordmark; icon = current official icon/monogram only;
# wrong = outdated seal, wrong mark, poster/campaign, bad crop or unusable tiny faicon;
# none = not found / unreachable.
LABELS = {
    "wiki_seal": {
        "addison-tx": "none",
        "arlington-tx": "none",
        "austin-tx": "wrong",
        "dallas-tx": "wrong",
        "denton-county-tx": "wrong",
        "denton-tx": "wrong",
        "fort-worth-tx": "wrong",
        "gainesville-tx": "none",
        "pflugerville-tx": "none",
        "san-antonio-tx": "wrong",
        "travis-county-tx": "wrong",
        "waco-tx": "wrong",
        "houston-tx": "full",
        "plano-tx": "none",
        "frisco-tx": "none",
        "garland-tx": "none",
        "el-paso-tx": "wrong",
        "amarillo-tx": "wrong",
        "corpus-christi-tx": "wrong",
        "abilene-tx": "none",
        "round-rock-tx": "none",
        "san-marcos-tx": "wrong",
        "college-station-tx": "none",
        "sugar-land-tx": "wrong",
        "grand-prairie-tx": "none",
        "mesquite-tx": "none",
        "killeen-tx": "none",
        "new-braunfels-tx": "wrong",
        "league-city-tx": "none",
    },
    "wikidata": {
        "addison-tx": "none",
        "arlington-tx": "none",
        "austin-tx": "wrong",
        "dallas-tx": "wrong",
        "denton-county-tx": "none",
        "denton-tx": "none",
        "fort-worth-tx": "wrong",
        "gainesville-tx": "none",
        "pflugerville-tx": "none",
        "san-antonio-tx": "wrong",
        "travis-county-tx": "wrong",
        "waco-tx": "wrong",
        "houston-tx": "full",
        "plano-tx": "none",
        "frisco-tx": "full",
        "garland-tx": "none",
        "el-paso-tx": "wrong",
        "amarillo-tx": "none",
        "corpus-christi-tx": "wrong",
        "abilene-tx": "none",
        "round-rock-tx": "none",
        "san-marcos-tx": "none",
        "college-station-tx": "none",
        "sugar-land-tx": "none",
        "grand-prairie-tx": "full",
        "mesquite-tx": "none",
        "killeen-tx": "none",
        "new-braunfels-tx": "wrong",
        "league-city-tx": "none",
    },
    "site_metadata": {
        "addison-tx": "full",
        "arlington-tx": "icon",
        "austin-tx": "full",
        "dallas-tx": "full",
        "denton-county-tx": "wrong",
        "denton-tx": "none",
        "fort-worth-tx": "icon",
        "gainesville-tx": "icon",
        "pflugerville-tx": "icon",
        "san-antonio-tx": "icon",
        "travis-county-tx": "icon",
        "waco-tx": "icon",
        "houston-tx": "icon",
        "plano-tx": "icon",
        "frisco-tx": "full",
        "garland-tx": "icon",
        "el-paso-tx": "full",
        "amarillo-tx": "wrong",
        "corpus-christi-tx": "full",
        "abilene-tx": "wrong",
        "round-rock-tx": "icon",
        "san-marcos-tx": "icon",
        "college-station-tx": "icon",
        "sugar-land-tx": "wrong",
        "grand-prairie-tx": "full",
        "mesquite-tx": "wrong",
        "killeen-tx": "icon",
        "new-braunfels-tx": "none",
        "league-city-tx": "icon",
    },
    "site_crawl": {
        "addison-tx": "full",
        "arlington-tx": "full",
        "austin-tx": "full",
        "dallas-tx": "none",
        "denton-county-tx": "full",
        "denton-tx": "none",
        "fort-worth-tx": "full",
        "gainesville-tx": "full",
        "pflugerville-tx": "full",
        "san-antonio-tx": "full",
        "travis-county-tx": "full",
        "waco-tx": "full",
        "houston-tx": "full",
        "plano-tx": "full",
        "frisco-tx": "full",
        "garland-tx": "full",
        "el-paso-tx": "full",
        "amarillo-tx": "full",
        "corpus-christi-tx": "full",
        "abilene-tx": "full",
        "round-rock-tx": "full",
        "san-marcos-tx": "full",
        "college-station-tx": "full",
        "sugar-land-tx": "full",
        "grand-prairie-tx": "full",
        "mesquite-tx": "full",
        "killeen-tx": "full",
        "new-braunfels-tx": "full",
        "league-city-tx": "full",
    },
    "logo_cdn": {
        "addison-tx": "full",
        "arlington-tx": "wrong",
        "austin-tx": "full",
        "dallas-tx": "icon",
        "denton-county-tx": "full",
        "denton-tx": "full",
        "fort-worth-tx": "full",
        "gainesville-tx": "full",
        "pflugerville-tx": "full",
        "san-antonio-tx": "icon",
        "travis-county-tx": "wrong",
        "waco-tx": "wrong",
        "houston-tx": "wrong",
        "plano-tx": "icon",
        "frisco-tx": "wrong",
        "garland-tx": "full",
        "el-paso-tx": "full",
        "amarillo-tx": "full",
        "corpus-christi-tx": "full",
        "abilene-tx": "full",
        "round-rock-tx": "full",
        "san-marcos-tx": "full",
        "college-station-tx": "icon",
        "sugar-land-tx": "full",
        "grand-prairie-tx": "wrong",
        "mesquite-tx": "full",
        "killeen-tx": "full",
        "new-braunfels-tx": "wrong",
        "league-city-tx": "full",
    },
    "image_search": {
        "addison-tx": "none",
        "arlington-tx": "none",
        "austin-tx": "none",
        "dallas-tx": "none",
        "denton-county-tx": "none",
        "denton-tx": "none",
        "fort-worth-tx": "none",
        "gainesville-tx": "none",
        "pflugerville-tx": "none",
        "san-antonio-tx": "none",
        "travis-county-tx": "none",
        "waco-tx": "wrong",
        "houston-tx": "none",
        "plano-tx": "none",
        "frisco-tx": "none",
        "garland-tx": "none",
        "el-paso-tx": "none",
        "amarillo-tx": "none",
        "corpus-christi-tx": "wrong",
        "abilene-tx": "none",
        "round-rock-tx": "none",
        "san-marcos-tx": "none",
        "college-station-tx": "none",
        "sugar-land-tx": "none",
        "grand-prairie-tx": "none",
        "mesquite-tx": "none",
        "killeen-tx": "none",
        "new-braunfels-tx": "none",
        "league-city-tx": "none",
    },
}

CATALOG_SLUGS = [s["slug"] for s in SITES if s["catalog"]]


def usable(rec: dict) -> bool:
    if rec.get("kind") == "svg":
        return True
    w, h = rec.get("width") or 0, rec.get("height") or 0
    return max(w, h) >= 400


def main():
    results = json.loads((BENCH / "results.json").read_text())
    (OUT / "labels.json").write_text(json.dumps(LABELS, indent=2))
    metrics = {}
    for method, labels in LABELS.items():
        recs = results[method]
        found = sum(1 for s in SLUGS if recs[s].get("status") == "found")
        current = sum(1 for s in SLUGS if labels[s] in ("full", "icon"))
        full = sum(1 for s in SLUGS if labels[s] == "full")
        correct_usable = sum(1 for s in SLUGS if labels[s] in ("full", "icon") and usable(recs[s]))
        cat_found = sum(1 for s in CATALOG_SLUGS if recs[s].get("status") == "found")
        cat_current = sum(1 for s in CATALOG_SLUGS if labels[s] in ("full", "icon"))
        cat_usable = sum(
            1 for s in CATALOG_SLUGS if labels[s] in ("full", "icon") and usable(recs[s])
        )
        found_acc = round(current / found * 100) if found else 0
        metrics[method] = {
            "found": found,
            "current_correct": current,
            "full_logo": full,
            "correct_and_usable_ge400_or_vector": correct_usable,
            "found_acc_pct": found_acc,
            "coverage_pct": round(found / len(SLUGS) * 100),
            "current_correct_pct": round(current / len(SLUGS) * 100),
            "usable_pct": round(correct_usable / len(SLUGS) * 100),
            "catalog_found": cat_found,
            "catalog_current_correct": cat_current,
            "catalog_usable": cat_usable,
        }
    # Fallback chain: site_crawl -> site_metadata -> logo_cdn
    chain = ("site_crawl", "site_metadata", "logo_cdn")
    chain_pick = {}
    for slug in SLUGS:
        pick = None
        for m in chain:
            if LABELS[m][slug] in ("full", "icon"):
                pick = m
                break
        chain_pick[slug] = pick
    chain_current = sum(1 for s in SLUGS if chain_pick[s])
    chain_usable = sum(1 for s in SLUGS if chain_pick[s] and usable(results[chain_pick[s]][s]))
    cat_chain_current = sum(1 for s in CATALOG_SLUGS if chain_pick[s])
    cat_chain_usable = sum(
        1 for s in CATALOG_SLUGS if chain_pick[s] and usable(results[chain_pick[s]][s])
    )
    metrics["fallback_chain"] = {
        "order": list(chain),
        "current_correct": chain_current,
        "usable": chain_usable,
        "catalog_current_correct": cat_chain_current,
        "catalog_usable": cat_chain_usable,
        "picks_by_city": chain_pick,
    }
    (OUT / "metrics.json").write_text(json.dumps(metrics, indent=2))
    print(
        f"{'method':15} {'found':>5} {'current':>8} {'full':>5} {'usable':>7} {'acc%':>5} "
        f"{'catalog':>8}"
    )
    for m, v in metrics.items():
        if m == "fallback_chain":
            continue
        print(
            f"{m:15} {v['found']:>5} {v['current_correct']:>8} {v['full_logo']:>5} "
            f"{v['correct_and_usable_ge400_or_vector']:>7} {v['found_acc_pct']:>5} "
            f"{v['catalog_current_correct']:>8}"
        )
    print(
        "fallback chain:",
        chain_current,
        "current,",
        chain_usable,
        "usable;",
        "catalog",
        cat_chain_current,
        "current,",
        cat_chain_usable,
        "usable",
    )


if __name__ == "__main__":
    main()
