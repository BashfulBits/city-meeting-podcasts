"""Offline embedding search evaluation (#2705): Gemini vs Cloudflare Workers AI + BM25.

Caches every API response under ``evals/embedding-search/cache/`` and writes
``evals/embedding-search/results/summary.json``. Never prints or commits API keys.

Usage:
    /usr/local/bin/citypods-env python3 evals/embedding-search/run_eval.py
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import struct
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CORPUS_PATH = HERE / "corpus.json"
QUERIES_PATH = HERE / "queries.json"
CACHE_DIR = HERE / "cache"
RESULTS_PATH = HERE / "results" / "summary.json"

SHARD_SOFT_GZIP_BYTES = 1_000_000
SHARD_HARD_GZIP_BYTES = 2_000_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects so credentials stay on the configured origin."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _write_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def _post_json(
    url: str, headers: dict[str, str], body: dict[str, Any]
) -> tuple[int, dict[str, Any], float]:
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    t0 = time.monotonic()
    try:
        with _OPENER.open(req, timeout=60) as resp:
            elapsed = time.monotonic() - t0
            return resp.status, json.loads(resp.read().decode()), elapsed
    except urllib.error.HTTPError as err:
        elapsed = time.monotonic() - t0
        raw = err.read()[:2000].decode(errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw_error": raw}
        return err.code, payload, elapsed
    except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
        elapsed = time.monotonic() - t0
        return 0, {"error": f"{type(err).__name__}: {err}"}, elapsed


def _doc_text(doc: dict[str, Any]) -> str:
    return f"{doc['title']}\n\n{doc['text']}"


def _l2_norm(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return vec
    return [x / norm for x in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _input_hash(model: str, task_type: str, dim: int, texts: list[str]) -> str:
    blob = json.dumps(
        {"model": model, "task_type": task_type, "dim": dim, "texts": texts},
        sort_keys=True,
    ).encode()
    return hashlib.sha256(blob).hexdigest()


def embed_gemini(
    texts: list[str],
    *,
    task_type: str,
    dim: int,
    key: str,
    cache_name: str,
) -> dict[str, Any]:
    cache_path = CACHE_DIR / "gemini" / f"{cache_name}_d{dim}.json"
    inp_hash = _input_hash("gemini-embedding-2", task_type, dim, texts)
    if cache_path.exists():
        cached = json.loads(cache_path.read_text())
        if cached.get("status") == 200 and cached.get("input_sha256") == inp_hash:
            return cached

    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:batchEmbedContents"
    headers = {"Content-Type": "application/json", "x-goog-api-key": key}
    all_vecs: list[list[float]] = []
    latencies: list[float] = []
    batch_size = 6
    for i in range(0, len(texts), batch_size):
        chunk = texts[i : i + batch_size]
        reqs = [
            {
                "model": "models/gemini-embedding-2",
                "content": {"parts": [{"text": t}]},
                "taskType": task_type,
                "outputDimensionality": dim,
            }
            for t in chunk
        ]
        status, payload, elapsed = _post_json(url, headers, {"requests": reqs})
        retries = 0
        while status == 429 and retries < 3:
            retries += 1
            print(f"  Gemini 429 TPM limit on batch {i // batch_size + 1}; sleeping 45s...")
            time.sleep(45.0)
            status, payload, elapsed = _post_json(url, headers, {"requests": reqs})
        latencies.append(round(elapsed, 3))
        if status != 200:
            err_rec = {
                "status": status,
                "error": payload,
                "latencies_s": latencies,
            }
            _write_atomic(cache_path, err_rec)
            return err_rec
        for emb in payload.get("embeddings", []):
            all_vecs.append(_l2_norm(emb["values"]))
        if i + batch_size < len(texts):
            time.sleep(32.0 if len(chunk[0]) > 500 else 1.0)

    out = {
        "status": 200,
        "model": "gemini-embedding-2",
        "dim": dim,
        "input_sha256": inp_hash,
        "count": len(all_vecs),
        "latencies_s": latencies,
        "vectors": all_vecs,
    }
    _write_atomic(cache_path, out)
    return out


def embed_cloudflare(
    texts: list[str],
    *,
    model_id: str = "@cf/google/embeddinggemma-2",
    payload_key: str = "input",
    batch_size: int = 10,
    acct: str,
    tok: str,
    cache_name: str,
) -> dict[str, Any]:
    cache_path = CACHE_DIR / "cloudflare" / f"{cache_name}.json"
    inp_hash = _input_hash(
        model_id, "default", 0 if model_id != "@cf/google/embeddinggemma-2" else 768, texts
    )
    if cache_path.exists():
        cached = json.loads(cache_path.read_text())
        if cached.get("status") == 200 and cached.get("input_sha256") == inp_hash:
            return cached

    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model_id}"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {tok}"}
    all_vecs: list[list[float]] = []
    latencies: list[float] = []
    for i in range(0, len(texts), batch_size):
        chunk = texts[i : i + batch_size]
        status, payload, elapsed = _post_json(url, headers, {payload_key: chunk})
        latencies.append(round(elapsed, 3))
        if status != 200 or not payload.get("success"):
            err_rec = {
                "status": status,
                "error": payload,
                "latencies_s": latencies,
            }
            _write_atomic(cache_path, err_rec)
            return err_rec
        for item in payload["result"]["data"]:
            vec = item["embedding"] if isinstance(item, dict) else item
            all_vecs.append(_l2_norm(vec))
        if i + batch_size < len(texts):
            time.sleep(0.3)

    out = {
        "status": 200,
        "model": model_id,
        "dim": len(all_vecs[0]) if all_vecs else 0,
        "input_sha256": inp_hash,
        "count": len(all_vecs),
        "latencies_s": latencies,
        "vectors": all_vecs,
    }
    _write_atomic(cache_path, out)
    return out


_WORD_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def bm25_rank(docs: list[dict[str, Any]], queries: list[dict[str, Any]]) -> list[list[str]]:
    doc_tokens = [_tokenize(_doc_text(d)) for d in docs]
    n_docs = len(docs)
    avgdl = sum(len(t) for t in doc_tokens) / max(1, n_docs)
    df: Counter[str] = Counter()
    tfs = []
    for toks in doc_tokens:
        c = Counter(toks)
        tfs.append(c)
        for term in c:
            df[term] += 1

    k1, b = 1.5, 0.75
    ranked_ids: list[list[str]] = []
    for q in queries:
        q_toks = _tokenize(q["query"])
        scores = []
        for idx, doc in enumerate(docs):
            dl = len(doc_tokens[idx])
            s = 0.0
            for qt in q_toks:
                if qt not in df:
                    continue
                idf = math.log((n_docs - df[qt] + 0.5) / (df[qt] + 0.5) + 1.0)
                tf = tfs[idx][qt]
                s += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / avgdl))
            scores.append((s, doc["chapter_id"]))
        scores.sort(key=lambda row: row[0], reverse=True)
        ranked_ids.append([cid for _, cid in scores])
    return ranked_ids


def score_retrieval(
    queries: list[dict[str, Any]], rankings: list[list[str]]
) -> dict[str, dict[str, float]]:
    def _subset(q_filter: str | None) -> dict[str, float]:
        r5, r10, mrrs, ndcgs = [], [], [], []
        for q, ranked in zip(queries, rankings, strict=True):
            if q_filter and q["query_type"] != q_filter:
                continue
            exp = set(q["expected_chapters"])
            top5 = ranked[:5]
            top10 = ranked[:10]
            r5.append(len(exp & set(top5)) / len(exp))
            r10.append(len(exp & set(top10)) / len(exp))
            rr = 0.0
            for rank_idx, cid in enumerate(ranked, start=1):
                if cid in exp:
                    rr = 1.0 / rank_idx
                    break
            mrrs.append(rr)
            dcg = sum(
                1.0 / math.log2(rank_idx + 1)
                for rank_idx, cid in enumerate(top10, start=1)
                if cid in exp
            )
            idcg = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(exp), 10) + 1))
            ndcgs.append(dcg / idcg if idcg > 0 else 0.0)
        n = len(r10)
        return {
            "n": n,
            "recall_at_5": round(sum(r5) / max(1, n), 4),
            "recall_at_10": round(sum(r10) / max(1, n), 4),
            "mrr": round(sum(mrrs) / max(1, n), 4),
            "ndcg_at_10": round(sum(ndcgs) / max(1, n), 4),
        }

    return {
        "overall": _subset(None),
        "exact": _subset("exact"),
        "paraphrased": _subset("paraphrased"),
    }


SRC_TO_CITY = {
    "19c2ffe87d08": "pflugerville",
    "1e4cde904833": "austin",
    "3b7588310856": "denton",
    "6540eef2dc2e": "fort_worth",
    "7039dbcce556": "austin",
    "76869ed1994f": "dallas",
    "9a95e7173fe6": "austin",
    "9bf21e6e48e4": "austin",
    "9f866f8efbf2": "austin",
    "aaec584a06da": "austin",
    "abbf5e25e078": "addison",
    "c059c1a28111": "austin",
    "ecc3710ac47f": "arlington",
    "f9afe970563e": "austin",
    "fe4d235eef5a": "austin",
}


def score_cross_city_clustering(
    docs: list[dict[str, Any]], doc_vecs: list[list[float]], k: int = 3
) -> dict[str, Any]:
    """For each doc with tags, measure tag overlap with top-k neighbors from OTHER cities."""
    pairs = 0
    hits = 0
    for i, d in enumerate(docs):
        tags_i = set(d["gold_tags"] or d["suggested_tags"])
        if not tags_i:
            continue
        city_i = SRC_TO_CITY.get(d["src"], d["src"])
        sims = []
        for j, other in enumerate(docs):
            if SRC_TO_CITY.get(other["src"], other["src"]) == city_i:
                continue
            sims.append((_cosine(doc_vecs[i], doc_vecs[j]), other))
        sims.sort(key=lambda row: row[0], reverse=True)
        for _, neighbor in sims[:k]:
            tags_j = set(neighbor["gold_tags"] or neighbor["suggested_tags"])
            pairs += 1
            if tags_i & tags_j:
                hits += 1
    return {
        "cross_city_neighbor_pairs": pairs,
        "topic_overlap_at_3": round(hits / max(1, pairs), 4),
    }


def measure_index_sizes(doc_vecs: list[list[float]], dim: int) -> dict[str, Any]:
    """Measure per-vector and projected per-source/catalog index sizes vs shard limits."""
    n = len(doc_vecs)
    json_bytes = len(json.dumps(doc_vecs).encode())
    json_gz = len(gzip.compress(json.dumps(doc_vecs).encode()))
    raw_f32 = b"".join(struct.pack(f"<{dim}f", *v) for v in doc_vecs)
    raw_f32_gz = len(gzip.compress(raw_f32))
    # Int8 quantized (-127..127)
    q8 = b"".join(
        struct.pack(f"<{dim}b", *(max(-127, min(127, int(round(x * 127)))) for x in v))
        for v in doc_vecs
    )
    q8_gz = len(gzip.compress(q8))
    per_vec_json_gz = json_gz / max(1, n)
    per_vec_q8_gz = q8_gz / max(1, n)
    return {
        "sample_docs": n,
        "dim": dim,
        "json_bytes_per_vec": round(json_bytes / max(1, n), 1),
        "json_gzip_bytes_per_vec": round(per_vec_json_gz, 1),
        "raw_f32_gzip_bytes_per_vec": round(raw_f32_gz / max(1, n), 1),
        "int8_gzip_bytes_per_vec": round(per_vec_q8_gz, 1),
        "max_vecs_1mb_soft_json_gz": int(SHARD_SOFT_GZIP_BYTES // max(1.0, per_vec_json_gz)),
        "max_vecs_2mb_hard_json_gz": int(SHARD_HARD_GZIP_BYTES // max(1.0, per_vec_json_gz)),
        "max_vecs_1mb_soft_int8_gz": int(SHARD_SOFT_GZIP_BYTES // max(1.0, per_vec_q8_gz)),
        "max_vecs_2mb_hard_int8_gz": int(SHARD_HARD_GZIP_BYTES // max(1.0, per_vec_q8_gz)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-cloudflare", action="store_true")
    args = parser.parse_args()

    corpus = json.loads(CORPUS_PATH.read_text())["documents"]
    queries = json.loads(QUERIES_PATH.read_text())["queries"]
    doc_texts = [_doc_text(d) for d in corpus]
    query_texts = [q["query"] for q in queries]
    doc_ids = [d["chapter_id"] for d in corpus]

    summary: dict[str, Any] = {
        "corpus_docs": len(corpus),
        "queries": len(queries),
        "models": {},
    }

    # 1. Lexical BM25 baseline
    bm25_rankings = bm25_rank(corpus, queries)
    summary["models"]["bm25_lexical"] = {
        "retrieval": score_retrieval(queries, bm25_rankings),
    }

    # 2. Gemini gemini-embedding-2 at 256, 768, 3072
    gem_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not gem_key:
        raise SystemExit("GEMINI_API_KEY is not set (run via /usr/local/bin/citypods-env).")

    for dim in (768, 256):
        d_res = embed_gemini(
            doc_texts, task_type="RETRIEVAL_DOCUMENT", dim=dim, key=gem_key, cache_name="docs"
        )
        q_res = embed_gemini(
            query_texts, task_type="RETRIEVAL_QUERY", dim=dim, key=gem_key, cache_name="queries"
        )
        if d_res.get("status") != 200 or q_res.get("status") != 200:
            summary["models"][f"gemini-embedding-2-d{dim}"] = {
                "status": "error",
                "doc_status": d_res.get("status"),
                "query_status": q_res.get("status"),
                "error": d_res.get("error") or q_res.get("error"),
            }
            continue
        d_vecs = d_res["vectors"]
        q_vecs = q_res["vectors"]
        rankings = []
        for qv in q_vecs:
            scored = sorted(
                ((_cosine(qv, dv), cid) for dv, cid in zip(d_vecs, doc_ids, strict=True)),
                key=lambda row: row[0],
                reverse=True,
            )
            rankings.append([cid for _, cid in scored])
        summary["models"][f"gemini-embedding-2-d{dim}"] = {
            "status": "ok",
            "dim": dim,
            "doc_batch_latencies_s": d_res["latencies_s"],
            "query_batch_latencies_s": q_res["latencies_s"],
            "retrieval": score_retrieval(queries, rankings),
            "cross_city_clustering": score_cross_city_clustering(corpus, d_vecs),
            "index_size": measure_index_sizes(d_vecs, dim),
        }

    # 3. Cloudflare Workers AI embedding models
    cf_acct = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    cf_tok = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    cf_specs = [
        ("@cf/google/embeddinggemma-2", "cf-embeddinggemma-2", "input", "", 10, (768, 256)),
        ("@cf/baai/bge-m3", "cf-bge-m3", "text", "bge_m3_", 10, (1024,)),
        ("@cf/qwen/qwen3-embedding-0.6b", "cf-qwen3-0.6b", "text", "qwen3_06b_", 2, (1024, 256)),
        ("@cf/baai/bge-small-en-v1.5", "cf-bge-small-en-v1.5", "text", "bge_small_", 10, (384,)),
        ("@cf/baai/bge-base-en-v1.5", "cf-bge-base-en-v1.5", "text", "bge_base_", 10, (768,)),
        ("@cf/baai/bge-large-en-v1.5", "cf-bge-large-en-v1.5", "text", "bge_large_", 10, (1024,)),
    ]
    if not args.skip_cloudflare and cf_acct and cf_tok:
        for model_id, label, pkey, cprefix, bsize, dims in cf_specs:
            d_cf = embed_cloudflare(
                doc_texts,
                model_id=model_id,
                payload_key=pkey,
                batch_size=bsize,
                acct=cf_acct,
                tok=cf_tok,
                cache_name=f"{cprefix}docs",
            )
            q_cf = embed_cloudflare(
                query_texts,
                model_id=model_id,
                payload_key=pkey,
                batch_size=bsize,
                acct=cf_acct,
                tok=cf_tok,
                cache_name=f"{cprefix}queries",
            )
            if d_cf.get("status") != 200 or q_cf.get("status") != 200:
                summary["models"][label] = {
                    "status": "error",
                    "doc_status": d_cf.get("status"),
                    "query_status": q_cf.get("status"),
                    "error": d_cf.get("error") or q_cf.get("error"),
                }
                continue
            for dim in dims:
                d_vecs = [_l2_norm(v[:dim]) for v in d_cf["vectors"]]
                q_vecs = [_l2_norm(v[:dim]) for v in q_cf["vectors"]]
                rankings = []
                for qv in q_vecs:
                    scored = sorted(
                        ((_cosine(qv, dv), cid) for dv, cid in zip(d_vecs, doc_ids, strict=True)),
                        key=lambda row: row[0],
                        reverse=True,
                    )
                    rankings.append([cid for _, cid in scored])
                summary["models"][f"{label}-d{dim}"] = {
                    "status": "ok",
                    "dim": dim,
                    "doc_batch_latencies_s": d_cf["latencies_s"],
                    "query_batch_latencies_s": q_cf["latencies_s"],
                    "retrieval": score_retrieval(queries, rankings),
                    "cross_city_clustering": score_cross_city_clustering(corpus, d_vecs),
                    "index_size": measure_index_sizes(d_vecs, dim),
                }

    _write_atomic(RESULTS_PATH, summary)
    print(f"Wrote {RESULTS_PATH}")
    for name, m in summary["models"].items():
        if "retrieval" in m:
            ov = m["retrieval"]["overall"]
            pa = m["retrieval"]["paraphrased"]
            ex = m["retrieval"]["exact"]
            print(
                f"  {name:24s} | overall NDCG@10={ov['ndcg_at_10']:.3f} "
                f"R@10={ov['recall_at_10']:.3f} MRR={ov['mrr']:.3f} "
                f"| exact={ex['ndcg_at_10']:.3f} | para={pa['ndcg_at_10']:.3f}"
            )
        else:
            print(f"  {name:24s} | ERROR: {m.get('doc_status')} {m.get('error')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
