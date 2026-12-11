"""Word error rate and omissions of one ASR run against the gold windows.

    python evals/asr-gold/score.py RUN_DIR [BASELINE_DIR]

Text is normalized with Whisper's English normalizer (needs ``transformers``). Only samples that
every given run has are scored.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
WILDCARD = "zzwildzz"  # stands in for [?] so it survives normalization


def errors(reference: list[str], hypothesis: list[str]) -> tuple[int, int]:
    """``(edit distance, deleted words)``; a wildcard matches any words, or none, for free."""
    rows, cols = len(reference), len(hypothesis)
    table = [[(0, 0)] * (cols + 1) for _ in range(rows + 1)]
    for j in range(1, cols + 1):
        table[0][j] = (j, 0)
    for i in range(1, rows + 1):
        wild = reference[i - 1] == WILDCARD
        cost = 0 if wild else 1
        table[i][0] = (table[i - 1][0][0] + cost, table[i - 1][0][1] + cost)
        for j in range(1, cols + 1):
            miss = 0 if wild or reference[i - 1] == hypothesis[j - 1] else 1
            substitute = (table[i - 1][j - 1][0] + miss, table[i - 1][j - 1][1])
            delete = (table[i - 1][j][0] + cost, table[i - 1][j][1] + cost)
            insert = (table[i][j - 1][0] + cost, table[i][j - 1][1])
            table[i][j] = min(substitute, delete, insert, key=lambda pair: pair[0])
    return table[rows][cols]


def main(runs: list[Path]) -> int:
    from transformers.models.whisper.english_normalizer import EnglishTextNormalizer

    normalize = EnglishTextNormalizer({})
    gold = {}
    for line in (HERE / "samples.jsonl").read_text(encoding="utf-8").splitlines():
        sample = json.loads(line)
        if sample.get("status") == "gold":
            text = sample["gold"].replace("[?]", f" {WILDCARD} ")
            gold[sample["sample_id"]] = normalize(text).split()
    scored = [sid for sid in gold if all((run / f"{sid}.json").exists() for run in runs)]
    if not scored:
        print("no sample is present in every run")
        return 1
    words = sum(word != WILDCARD for sid in scored for word in gold[sid])
    for run in runs:
        total = deleted = 0
        for sid in scored:
            text = json.loads((run / f"{sid}.json").read_text(encoding="utf-8"))["text"]
            distance, dropped = errors(gold[sid], normalize(text).split())
            total, deleted = total + distance, deleted + dropped
        print(f"{run}: WER {total / words:.2%}, omitted {deleted / words:.2%}, n={len(scored)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main([Path(arg) for arg in sys.argv[1:]]))
