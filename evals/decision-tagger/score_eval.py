"""Score cached OpenRouter Decider results for #2675 and #2705.

Computes per-tag precision/recall against gold, baseline comparison against the
current production tagger, agreement, over-selection rate, tokens/chapter, span
recovery via ``/api/alpha/extractions``, and the pre-filter shortlist variant.

Usage:
    python3 evals/decision-tagger/score_eval.py
"""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OWD_DIR = Path(__file__).resolve().parents[2] / "evals" / "open-weight-decision"
INPUTS_PATH = HERE / "frozen_inputs.json"
CACHE_DIR = HERE / "cache"
OUT_PATH = HERE / "results" / "summary.json"

MODELS = ("v1.3", "flash-v1.3")
THRESHOLDS = (0.3, 0.5, 0.7, 0.8, 0.9)


def _prf(tp: int, fp: int, fn: int) -> dict[str, Any]:
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
    }


def _kappa(tp: int, fp: int, fn: int, tn: int) -> float:
    n = tp + fp + fn + tn
    if n == 0:
        return 0.0
    po = (tp + tn) / n
    pe = ((tp + fp) * (tp + fn) + (fn + tn) * (fp + tn)) / (n * n)
    if pe >= 1.0:
        return 0.0
    return round((po - pe) / (1.0 - pe), 4)


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3:
        return None
    mx, my = statistics.mean(xs), statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0.0 or dy == 0.0:
        return None
    return round(num / (dx * dy), 4)


def _chapter_state(ch: dict[str, Any]) -> str:
    return f"Chapter: {ch['title']}\nTranscript:\n{ch['text']}"


def score_model(
    alias: str,
    inputs: dict[str, Any],
    gold_chapters: dict[str, Any],
    suggested_tags: dict[str, Any],
) -> dict[str, Any]:
    all_tag_ids = [t["id"] for t in inputs["taxonomy"]]
    dec_dir = CACHE_DIR / alias / "decisions"
    ext_dir = CACHE_DIR / alias / "extractions"

    dec_records: dict[str, dict[str, Any]] = {}
    for ch in inputs["chapters"]:
        cid = ch["chapter_id"]
        p = dec_dir / f"{cid}.json"
        if p.exists():
            rec = json.loads(p.read_text())
            if rec.get("status") == 200:
                dec_records[cid] = rec

    # 1. Gold metrics on shown_tags (12 per chapter)
    threshold_metrics: dict[str, Any] = {}
    per_tag_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0})
    for thr in THRESHOLDS:
        tp = fp = fn = 0
        for ch in inputs["chapters"]:
            cid = ch["chapter_id"]
            if cid not in dec_records:
                continue
            shown = set(ch["shown_tags"])
            gold_set = set(gold_chapters.get(cid, {}).get("tags", [])) & shown
            answers = dec_records[cid]["response"].get("answers", {})
            pred_set = {
                tid
                for tid in shown
                if isinstance(answers.get(tid), dict)
                and float(answers[tid].get("noul", 0.0)) >= thr
            }
            tp += len(pred_set & gold_set)
            fp += len(pred_set - gold_set)
            fn += len(gold_set - pred_set)
            if thr == 0.5:
                for tid in shown:
                    in_p, in_g = tid in pred_set, tid in gold_set
                    if in_p and in_g:
                        per_tag_counts[tid]["tp"] += 1
                    elif in_p and not in_g:
                        per_tag_counts[tid]["fp"] += 1
                    elif not in_p and in_g:
                        per_tag_counts[tid]["fn"] += 1
        threshold_metrics[str(thr)] = _prf(tp, fp, fn)

    # Current tagger baseline on the exact same chapters & shown_tags
    cur_tp = cur_fp = cur_fn = 0
    for ch in inputs["chapters"]:
        cid = ch["chapter_id"]
        if cid not in dec_records:
            continue
        shown = set(ch["shown_tags"])
        gold_set = set(gold_chapters.get(cid, {}).get("tags", [])) & shown
        cur_set = set(suggested_tags.get(cid, {}).keys()) & shown
        cur_tp += len(cur_set & gold_set)
        cur_fp += len(cur_set - gold_set)
        cur_fn += len(gold_set - cur_set)
    baseline_prf = _prf(cur_tp, cur_fp, cur_fn)

    # Fine-grained sweep to find precision at recall >= baseline_prf["recall"]
    target_rec = baseline_prf["recall"]
    matched_recall_point = None
    for step in range(99, 0, -1):
        thr = step / 100.0
        tp = fp = fn = 0
        for ch in inputs["chapters"]:
            cid = ch["chapter_id"]
            if cid not in dec_records:
                continue
            shown = set(ch["shown_tags"])
            gold_set = set(gold_chapters.get(cid, {}).get("tags", [])) & shown
            answers = dec_records[cid]["response"].get("answers", {})
            pred_set = {
                tid
                for tid in shown
                if isinstance(answers.get(tid), dict)
                and float(answers[tid].get("noul", 0.0)) >= thr
            }
            tp += len(pred_set & gold_set)
            fp += len(pred_set - gold_set)
            fn += len(gold_set - pred_set)
        m = _prf(tp, fp, fn)
        if m["recall"] >= target_rec:
            matched_recall_point = {"threshold": thr, **m}
            break

    # 2. Agreement with current tagger across all 38 tags + over-selection
    agree_tp = agree_fp = agree_fn = agree_tn = 0
    jaccards: list[float] = []
    sel_counts_05: list[float] = []
    sel_counts_07: list[float] = []
    cur_counts: list[float] = []
    ch_lens: list[float] = []
    in_toks: list[int] = []
    out_toks: list[int] = []
    latencies: list[float] = []

    for ch in inputs["chapters"]:
        cid = ch["chapter_id"]
        if cid not in dec_records:
            continue
        rec = dec_records[cid]
        answers = rec["response"].get("answers", {})
        usage = rec["response"].get("usage", {})
        if isinstance(usage.get("input_tokens"), int):
            in_toks.append(usage["input_tokens"])
        if isinstance(usage.get("output_tokens"), int):
            out_toks.append(usage["output_tokens"])
        if isinstance(rec.get("elapsed_s"), (int, float)):
            latencies.append(float(rec["elapsed_s"]))

        pred_05 = {
            tid
            for tid in all_tag_ids
            if isinstance(answers.get(tid), dict) and float(answers[tid].get("noul", 0.0)) >= 0.5
        }
        pred_07 = {
            tid
            for tid in all_tag_ids
            if isinstance(answers.get(tid), dict) and float(answers[tid].get("noul", 0.0)) >= 0.7
        }
        cur_set = set(suggested_tags.get(cid, {}).keys())
        sel_counts_05.append(float(len(pred_05)))
        sel_counts_07.append(float(len(pred_07)))
        cur_counts.append(float(len(cur_set)))
        ch_lens.append(float(len(ch["text"])))

        union = pred_05 | cur_set
        jaccards.append(len(pred_05 & cur_set) / len(union) if union else 1.0)
        agree_tp += len(pred_05 & cur_set)
        agree_fp += len(pred_05 - cur_set)
        agree_fn += len(cur_set - pred_05)
        agree_tn += len(set(all_tag_ids) - union)

    # 3. Span recovery via /api/alpha/extractions
    span_total = span_non_null = span_has_offsets = span_exact_offset = span_verbatim = 0
    ext_calls = ext_ok = 0
    for ch in inputs["chapters"]:
        cid = ch["chapter_id"]
        ep = ext_dir / f"{cid}.json"
        if not ep.exists():
            continue
        erec = json.loads(ep.read_text())
        if erec.get("status") == "skipped_no_selected":
            continue
        ext_calls += 1
        if erec.get("status") != 200:
            continue
        ext_ok += 1
        state = _chapter_state(ch)
        state_lower = state.lower()
        answers = erec["response"].get("answers", {})
        for tid in erec.get("selected_tags", []):
            span_total += 1
            ans = answers.get(tid, {})
            val = ans.get("value") if isinstance(ans, dict) else None
            if isinstance(val, str) and val.strip():
                span_non_null += 1
                if val.strip().lower() in state_lower:
                    span_verbatim += 1
                sp = ans.get("span")
                if isinstance(sp, list) and len(sp) == 2 and all(isinstance(x, int) for x in sp):
                    span_has_offsets += 1
                    if 0 <= sp[0] < sp[1] <= len(state) and state[sp[0] : sp[1]] == val:
                        span_exact_offset += 1

    # 4. Pre-filter shortlist variant (38 tags -> shortlist)
    prefilter: dict[str, Any] = {}
    for label, mode, param in (
        ("p>=0.05", "thr", 0.05),
        ("p>=0.10", "thr", 0.10),
        ("p>=0.20", "thr", 0.20),
        ("top_5", "topk", 5),
        ("top_8", "topk", 8),
        ("top_10", "topk", 10),
    ):
        sizes: list[int] = []
        g_hits = g_tot = c_hits = c_tot = 0
        for ch in inputs["chapters"]:
            cid = ch["chapter_id"]
            if cid not in dec_records:
                continue
            answers = dec_records[cid]["response"].get("answers", {})
            scored = [
                (float(answers[tid].get("noul", 0.0)), tid)
                for tid in all_tag_ids
                if isinstance(answers.get(tid), dict)
            ]
            scored.sort(key=lambda r: r[0], reverse=True)
            if mode == "thr":
                shortlist = {tid for p, tid in scored if p >= param}
            else:
                shortlist = {tid for _, tid in scored[: int(param)]}
            sizes.append(len(shortlist))
            gold_set = set(gold_chapters.get(cid, {}).get("tags", []))
            cur_set = set(suggested_tags.get(cid, {}).keys())
            g_hits += len(shortlist & gold_set)
            g_tot += len(gold_set)
            c_hits += len(shortlist & cur_set)
            c_tot += len(cur_set)
        prefilter[label] = {
            "mean_shortlist_size": round(statistics.mean(sizes), 2) if sizes else 0.0,
            "shortlist_pct_of_38": round(100 * statistics.mean(sizes) / 38, 1) if sizes else 0.0,
            "gold_recall": round(g_hits / max(1, g_tot), 4),
            "current_tagger_recall": round(c_hits / max(1, c_tot), 4),
        }

    per_tag_out = {
        tid: _prf(c["tp"], c["fp"], c["fn"])
        for tid, c in sorted(per_tag_counts.items())
        if (c["tp"] + c["fp"] + c["fn"]) > 0
    }

    recovery_rate = round(span_verbatim / span_total, 4) if span_total else 0.0
    return {
        "completed_chapters": len(dec_records),
        "threshold_metrics_on_shown_tags": threshold_metrics,
        "current_tagger_baseline_on_shown_tags": baseline_prf,
        "precision_at_baseline_recall": matched_recall_point,
        "per_tag_at_0.5": per_tag_out,
        "agreement_with_current_tagger_all_38": {
            "mean_jaccard": round(statistics.mean(jaccards), 4) if jaccards else 0.0,
            "kappa": _kappa(agree_tp, agree_fp, agree_fn, agree_tn),
            "positive_overlap": _prf(agree_tp, agree_fp, agree_fn),
        },
        "over_selection": {
            "mean_selected_p05": round(statistics.mean(sel_counts_05), 2) if sel_counts_05 else 0.0,
            "mean_selected_p07": round(statistics.mean(sel_counts_07), 2) if sel_counts_07 else 0.0,
            "mean_current_tagger": round(statistics.mean(cur_counts), 2) if cur_counts else 0.0,
            "over_selection_ratio_p05": (
                round(statistics.mean(sel_counts_05) / max(0.01, statistics.mean(cur_counts)), 2)
                if sel_counts_05
                else 0.0
            ),
            "length_correlation_p05": _pearson(ch_lens, sel_counts_05),
        },
        "tokens_and_latency": {
            "mean_input_tokens": round(statistics.mean(in_toks), 1) if in_toks else 0.0,
            "median_input_tokens": round(statistics.median(in_toks), 1) if in_toks else 0.0,
            "mean_output_tokens": round(statistics.mean(out_toks), 1) if out_toks else 0.0,
            "mean_latency_s": round(statistics.mean(latencies), 3) if latencies else 0.0,
        },
        "span_recovery_locate": {
            "extraction_calls": ext_calls,
            "extraction_ok": ext_ok,
            "selected_tags_tested": span_total,
            "non_null_values": span_non_null,
            "span_offsets_present": span_has_offsets,
            "exact_offset_matches": span_exact_offset,
            "verbatim_substring_matches": span_verbatim,
            "verbatim_recovery_rate": recovery_rate,
            "meets_95pct_gate": recovery_rate >= 0.95,
        },
        "prefilter_variant": prefilter,
    }


def main() -> int:
    inputs = json.loads(INPUTS_PATH.read_text())
    gold_chapters = json.loads((OWD_DIR / "gold.json").read_text())["chapters"]
    suggested_tags = json.loads((OWD_DIR / "production_reference.json").read_text())[
        "suggested_tags"
    ]

    summary = {
        "chapters": len(inputs["chapters"]),
        "taxonomy_tags": len(inputs["taxonomy"]),
        "models": {
            alias: score_model(alias, inputs, gold_chapters, suggested_tags) for alias in MODELS
        },
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"Wrote {OUT_PATH}")
    for alias, m in summary["models"].items():
        b = m["current_tagger_baseline_on_shown_tags"]
        m05 = m["threshold_metrics_on_shown_tags"]["0.5"]
        eq = m["precision_at_baseline_recall"]
        sr = m["span_recovery_locate"]
        ov = m["over_selection"]
        print(
            f"[{alias}] n={m['completed_chapters']} | "
            f"p0.5 P={m05['precision']:.3f} R={m05['recall']:.3f} F1={m05['f1']:.3f} | "
            f"base P={b['precision']:.3f} R={b['recall']:.3f} | "
            f"at_eq_R={eq} | over_sel={ov['mean_selected_p05']}/{ov['mean_current_tagger']} | "
            f"span_rec={sr['verbatim_recovery_rate']:.3f} "
            f"({sr['verbatim_substring_matches']}/{sr['selected_tags_tested']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
