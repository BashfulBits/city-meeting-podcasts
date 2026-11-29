"""Freeze the 60-chapter corpus and 24-query retrieval benchmark (#2705).

Reads ``evals/open-weight-decision/manifest.json``, ``gold.json``, and
``production_reference.json`` to produce ``corpus.json`` and ``queries.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OWD_DIR = Path(__file__).resolve().parents[2] / "evals" / "open-weight-decision"

QUERIES: list[dict[str, Any]] = [
    # --- Exact / lexical queries (10) ---
    {
        "query_id": "q01-exact-mitchell-tract",
        "query_type": "exact",
        "query": "Mitchell Tract annexation AX-18-009",
        "expected_chapters": ["ch-5d41b563bc4f"],
    },
    {
        "query_id": "q02-exact-balfour-lofts",
        "query_type": "exact",
        "query": "Balfour Lofts PD24-02 Dugan Street",
        "expected_chapters": ["ch-4a96efd7d15f"],
    },
    {
        "query_id": "q03-exact-oak-cliff-tif",
        "query_type": "exact",
        "query": "Oak Cliff Gateway TIF $29,000,000 BMH Oak Cliff",
        "expected_chapters": ["ch-258f41e5c646"],
    },
    {
        "query_id": "q04-exact-addison-circle",
        "query_type": "exact",
        "query": "Addison Circle Park Vision Plan OJB Landscape Architecture",
        "expected_chapters": ["ch-8353363f104f"],
    },
    {
        "query_id": "q05-exact-north-lakes-cantu",
        "query_type": "exact",
        "query": "North Lakes Park Playground Librada Lilly Cantu",
        "expected_chapters": ["ch-6461f8243de5"],
    },
    {
        "query_id": "q06-exact-edwards-aquifer",
        "query_type": "exact",
        "query": "Balcones Canyonland Preserve Barton Springs Edwards Aquifer",
        "expected_chapters": ["ch-b0e760e716b0"],
    },
    {
        "query_id": "q07-exact-bicycle-master-plan",
        "query_type": "exact",
        "query": "Bicycle Master Plan Nathan Wilkie",
        "expected_chapters": ["ch-58ad5899e452"],
    },
    {
        "query_id": "q08-exact-beaver-creek-esa",
        "query_type": "exact",
        "query": "Beaver Creek Environmentally Sensitive Area ADP14-0009",
        "expected_chapters": ["ch-9535ba274fdc"],
    },
    {
        "query_id": "q09-exact-rolling-hills",
        "query_type": "exact",
        "query": "Rolling Hills Country Club PD22-10 Lamar Boulevard",
        "expected_chapters": ["ch-931dde609ea9"],
    },
    {
        "query_id": "q10-exact-tax-foreclosed",
        "query_type": "exact",
        "query": "Proposal to Sell Tax Foreclosed Properties Jay Chapa",
        "expected_chapters": ["ch-1db4ae3ddf07"],
    },
    # --- Colloquial / paraphrased queries (14) ---
    {
        "query_id": "q11-para-light-rail",
        "query_type": "paraphrased",
        "query": "train transit expansion and rail station planning update",
        "expected_chapters": ["ch-7b916deff408"],
    },
    {
        "query_id": "q12-para-granny-flats",
        "query_type": "paraphrased",
        "query": "backyard cottages, granny flats, and parking rules for housing",
        "expected_chapters": ["ch-bb15e79071e1"],
    },
    {
        "query_id": "q13-para-bike-safety",
        "query_type": "paraphrased",
        "query": "making streets safer for cyclists and expanding bike lanes",
        "expected_chapters": ["ch-58ad5899e452"],
    },
    {
        "query_id": "q14-para-tif-subsidy",
        "query_type": "paraphrased",
        "query": "public tax subsidies for a mixed-income apartment developer",
        "expected_chapters": ["ch-258f41e5c646"],
    },
    {
        "query_id": "q15-para-drinking-water",
        "query_type": "paraphrased",
        "query": "protecting underground drinking water and wildland habitat",
        "expected_chapters": ["ch-b0e760e716b0"],
    },
    {
        "query_id": "q16-para-park-naming",
        "query_type": "paraphrased",
        "query": "honoring a community member by renaming a neighborhood playground",
        "expected_chapters": ["ch-6461f8243de5"],
    },
    {
        "query_id": "q17-para-spring-storms",
        "query_type": "paraphrased",
        "query": "emergency preparedness for severe weather and spring flooding",
        "expected_chapters": ["ch-0bf2501b3737"],
    },
    {
        "query_id": "q18-para-code-rewrite",
        "query_type": "paraphrased",
        "query": "comprehensive rewrite of the city land development code",
        "expected_chapters": ["ch-fbdc278a6d29", "ch-e2e7502b071e"],
    },
    {
        "query_id": "q19-para-historic-rooftop",
        "query_type": "paraphrased",
        "query": "adding a rooftop venue to a neglected historic downtown building",
        "expected_chapters": ["ch-3f0647d0604b"],
    },
    {
        "query_id": "q20-para-arts-funding",
        "query_type": "paraphrased",
        "query": "city arts and cultural commission grants and programming",
        "expected_chapters": ["ch-828e6145bd0e"],
    },
    {
        "query_id": "q21-para-pandemic-briefing",
        "query_type": "paraphrased",
        "query": "municipal public health response to the coronavirus pandemic",
        "expected_chapters": ["ch-bc38f8067e26"],
    },
    {
        "query_id": "q22-para-fee-schedule",
        "query_type": "paraphrased",
        "query": "annual update to city permit charges and service fees",
        "expected_chapters": ["ch-829b6bc874b5"],
    },
    {
        "query_id": "q23-para-senior-living",
        "query_type": "paraphrased",
        "query": "rezoning a country club site for senior and assisted living",
        "expected_chapters": ["ch-931dde609ea9"],
    },
    {
        "query_id": "q24-para-tax-delinquent-lots",
        "query_type": "paraphrased",
        "query": "selling city-held foreclosed lots for affordable homes",
        "expected_chapters": ["ch-1db4ae3ddf07"],
    },
]


def main() -> int:
    manifest = json.loads((OWD_DIR / "manifest.json").read_text())
    gold = json.loads((OWD_DIR / "gold.json").read_text())
    prod = json.loads((OWD_DIR / "production_reference.json").read_text())

    docs = []
    for ch in manifest["chapters"]:
        cid = ch["chapter_id"]
        docs.append(
            {
                "chapter_id": cid,
                "src": ch["src"],
                "uid": ch["uid"],
                "title": ch["title"],
                "episode_title": ch["episode_title"],
                "text": ch["text"],
                "gold_tags": gold["chapters"].get(cid, {}).get("tags", []),
                "suggested_tags": sorted(prod["suggested_tags"].get(cid, {}).keys()),
            }
        )

    corpus = {"version": 1, "source_set": "evals/open-weight-decision", "documents": docs}
    (HERE / "corpus.json").write_text(json.dumps(corpus, indent=2) + "\n")
    (HERE / "queries.json").write_text(
        json.dumps({"version": 1, "queries": QUERIES}, indent=2) + "\n"
    )
    print(f"Wrote {len(docs)} documents to corpus.json and {len(QUERIES)} queries to queries.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
