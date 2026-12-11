"""``citypods asr-bench`` — diagnostic command for ASR model selection.

Downloads the hosted audio for a known episode and runs fresh transcription
with each specified model, measuring WER against the stored source transcript
and elapsed time.  Use this to choose between ``base.en`` / ``small.en`` /
``large-v3-turbo`` before committing to a model in site_config.yml.

Usage::

    citypods asr-bench --city dallas-tx-city-council --uid uid-abc123
    citypods asr-bench --city dallas-tx-city-council --uid uid-abc123 \\
        --models base.en,small.en,large-v3-turbo --beam-size 1

    # GPU batching canary: same audio/reference, sequential vs batched decoding.
    citypods asr-bench --city dallas-tx-city-council --uid uid-abc123 \\
        --models large-v3-turbo --device cuda --batch-sizes 0,4,8

    # Keep each config's VTT so an offline judge (H15 L2's CTC aligner) can score it.
    citypods asr-bench --city dallas-tx-city-council --uid uid-abc123 \\
        --models large-v3-turbo --device cuda --batch-sizes 0,4,8 --vtt-dir out/vtt

    # Gold/held-out reference instead of the episode's own stored transcript.
    citypods asr-bench --city dallas-tx-city-council --uid uid-abc123 \\
        --models large-v3-turbo --batch-sizes 0,4,8 --reference-file gold.txt

Output example::

    Episode : Dallas: City Council — 2026-05-06
    Duration: 1.8 h
    Ref text: 12 847 words (from stored txt transcript)

    Model              Batch      WER      Time    Speed   Words    Cov     TS  Notes
    base.en                0     9.3 %   6m 12s   17.4x  11 921    93%    88%  sequential
    small.en               0     5.1 %  18m 44s    5.8x  12 503    97%    95%  sequential
    large-v3-turbo         0     2.8 %  34m 02s    3.2x  12 791   100%    99%  sequential
    large-v3-turbo         8     2.8 %  11m 20s    9.5x  12 790   100%    99%  batched

``Cov`` is hypothesis words / reference words (word coverage of the reference) and ``TS`` is the
share of the audio timeline carrying a timed cue (timestamp coverage). Both matter for batching:
the batched pipeline decodes VAD chunks with ``without_timestamps=True`` and derives cue times
from word timings, so a WER-only comparison would hide a transcript that drops text or stops
timing early.
"""

from __future__ import annotations

import itertools
import re
import time
from pathlib import Path

from citypods.durations import episode_duration_hours

# ``_to_vtt`` emits one cue per segment as ``HH:MM:SS.mmm --> HH:MM:SS.mmm``.
_VTT_CUE_TIME_RE = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s+-->\s+(\d{2}):(\d{2}):(\d{2})\.(\d{3})$"
)


def _vtt_timestamp_coverage(vtt: bytes, duration_seconds: float) -> float:
    """Share of the audio timeline covered by timed cues (0.0–1.0).

    Cue spans in the emitted VTT do not overlap, so summing their durations measures how much of
    the meeting actually carries timed text. ``duration_seconds`` of 0 returns 0.0 rather than
    dividing by zero on an episode with no known duration.
    """
    if duration_seconds <= 0:
        return 0.0
    covered = 0.0
    for line in vtt.decode("utf-8", errors="replace").splitlines():
        match = _VTT_CUE_TIME_RE.match(line.strip())
        if not match:
            continue
        start_h, start_m, start_s, start_ms, end_h, end_m, end_s, end_ms = (
            int(group) for group in match.groups()
        )
        start = start_h * 3600 + start_m * 60 + start_s + start_ms / 1000
        end = end_h * 3600 + end_m * 60 + end_s + end_ms / 1000
        if end > start:
            covered += end - start
    return min(1.0, covered / duration_seconds)


def run_bench(
    city_slug: str,
    episode_uid: str,
    models: list[str],
    *,
    site_config_path: str = "config/site_config.yml",
    config_dir: str = "config",
    output_dir: str = "docs",
    compute_type: str = "int8",
    beam_size: int = 5,
    language: str = "en",
    cpu_threads: int = 4,
    device: str = "cpu",
    batch_sizes: list[int] | None = None,
    reference_file: str | None = None,
    vtt_dir: str | None = None,
) -> int:
    if not models:
        print("No models specified.")
        return 1

    batch_sizes = batch_sizes or [0]
    if any(size < 0 for size in batch_sizes):
        print("Batch sizes must be non-negative (0 means sequential).")
        return 1

    from citypods import asr as asr_mod
    from citypods.config import load_city_configs, load_site_config
    from citypods.records import load_records, record_to_episode, source_key
    from citypods.stages import download_hosted_audio
    from citypods.state import resolve_state_dir
    from citypods.text_metrics import require_jiwer, wer_cer

    try:
        require_jiwer()
    except ImportError:
        print("jiwer is required for WER computation. Install: pip install 'citypods[asr-bench]'")
        return 1

    site_config = load_site_config(site_config_path)
    cities = load_city_configs(config_dir, site_config.get("defaults", {}))
    city = next((c for c in cities if c.slug == city_slug), None)
    if city is None:
        print(f"City not found: {city_slug!r}")
        return 1

    state_dir = resolve_state_dir(site_config, Path(output_dir))
    records = load_records(state_dir, source_key(city))
    rec = records.get(episode_uid)
    if rec is None:
        print(f"Episode not found: {episode_uid!r}")
        print(f"Available UIDs in this source: {', '.join(itertools.islice(records, 5))} ...")
        return 1

    ep = record_to_episode(rec)
    if not ep.hosted_audio_url:
        print("Episode has no hosted audio URL — run `citypods enrich` first.")
        return 1

    # Get reference transcript text. A caller-supplied file is the only way to score against a
    # gold/held-out reference; otherwise fall back to the episode's own stored provider transcript.
    if reference_file:
        ref_path = Path(reference_file)
        if not ref_path.exists():
            print(f"Reference file not found: {reference_file!r}")
            return 1
        ref_text = ref_path.read_text(encoding="utf-8").strip()
        ref_label = f"--reference-file {ref_path.name}"
    else:
        ref_text = _get_ref_text(ep)
        ref_label = f"stored {ep.transcript_format or '?'} transcript"
    if not ref_text:
        print(
            "No reference transcript found for WER comparison.\n"
            "Pass --reference-file PATH, or store a plain-text transcript\n"
            "(ep.transcript_format == 'txt') or a stored VTT (timestamps will be stripped)."
        )
        return 1

    duration_h, _duration_source = episode_duration_hours(ep)
    ref_words = len(ref_text.split())

    print(f"\nEpisode : {ep.title}")
    print(f"Duration: {duration_h:.1f} h")
    print(f"Ref text: {ref_words:,} words (from {ref_label})")
    print(
        f"Settings: compute_type={compute_type}, beam_size={beam_size}, "
        f"cpu_threads={cpu_threads}, device={device}, language={language}"
    )
    batch_label = ", ".join(
        f"{size} ({'sequential' if size == 0 else 'batched'})" for size in batch_sizes
    )
    print(f"Batch sizes: {batch_label}")
    print()

    # Column widths
    mw = max(len(m) for m in models)
    print(
        f"{'Model':<{mw}}  {'Batch':>5}  {'WER':>8}  {'Time':>10}  "
        f"{'Speed':>5}  {'Words':>8}  {'Cov':>5}  {'TS':>5}  Notes"
    )
    print("-" * (mw + 60))

    best_wer = float("inf")
    results = []

    with download_hosted_audio(ep.hosted_audio_url) as audio_path:
        for model in models:
            prompt = ". ".join(p for p in (city.podcast_title, ep.body, ep.title) if p)
            try:
                loaded = asr_mod.load_model(model, compute_type, cpu_threads, device=device)
            except ImportError as exc:
                print(f"  {model}: {exc}")
                continue
            for batch_size in batch_sizes:
                t0 = time.perf_counter()
                try:
                    result = asr_mod.transcribe(
                        audio_path,
                        loaded,
                        language,
                        compute_type,
                        beam_size,
                        prompt,
                        cpu_threads,
                        batch_size=batch_size,
                    )
                except ImportError as exc:
                    print(f"  {model} batch={batch_size}: {exc}")
                    continue

                elapsed = time.perf_counter() - t0
                hyp_text = asr_mod.vtt_to_text(result.vtt.decode("utf-8", errors="replace"))
                if vtt_dir:
                    vtt_path = Path(vtt_dir) / f"{model}-b{batch_size}.vtt"
                    vtt_path.parent.mkdir(parents=True, exist_ok=True)
                    vtt_path.write_bytes(result.vtt)
                hyp_words = len(hyp_text.split())

                wer = wer_cer(ref_text, hyp_text)["wer"]
                word_coverage = hyp_words / ref_words if ref_words else 0.0
                timestamp_coverage = _vtt_timestamp_coverage(result.vtt, duration_h * 3600)
                realtime = 0.0
                if elapsed > 0 and duration_h > 0:
                    realtime = duration_h / (elapsed / 3600)

                # CR2-CP-44: this can only ever be a running "so far" indicator, live-printed
                # before later rows are known — a subsequent better result cannot un-print an
                # already-shown marker on a prior row. The authoritative winner is the
                # "Recommended:" line below, computed after every row has run.
                note = "batched" if batch_size > 0 else "sequential"
                if wer < best_wer:
                    note += " <- best WER"
                best_wer = min(best_wer, wer)

                mins = int(elapsed // 60)
                secs = int(elapsed % 60)
                results.append(
                    {
                        "model": model,
                        "batch": batch_size,
                        "wer": wer,
                        "mins": mins,
                        "secs": secs,
                        "realtime": realtime,
                        "words": hyp_words,
                        "note": note,
                    }
                )
                print(
                    f"{model:<{mw}}  {batch_size:>5}  {wer:>7.1%}  "
                    f"{mins:>3}m {secs:>02d}s  {realtime:>5.1f}x  "
                    f"{hyp_words:>8}  {word_coverage:>5.0%}  {timestamp_coverage:>5.0%}  {note}"
                )

    if results:
        best = min(results, key=lambda r: r["wer"])
        fastest = max(results, key=lambda r: r["realtime"])
        print(
            f"\nRecommended (best WER): {best['model']} with batch_size={best['batch']} "
            f"(WER {best['wer']:.1%}, {best['realtime']:.1f}x realtime)"
        )
        print(
            f"Fastest: {fastest['model']} with batch_size={fastest['batch']} "
            f"({fastest['realtime']:.1f}x realtime, WER {fastest['wer']:.1%})"
        )
        if best["wer"] > 0.05:
            print("  Tip: consider running with --models large-v3-turbo for higher accuracy.")

    return 0


def _get_ref_text(ep) -> str | None:
    """Fetch reference transcript text from the stored transcript URL."""
    if not ep.transcript_hosted_url or not ep.transcript_format:
        return None

    import requests

    from citypods import asr as asr_mod
    from citypods.http import make_session

    # CR2-CP-42: only the network fetch can meaningfully fail here (decode uses errors="replace"
    # and an unsupported transcript_format already returns None below) — narrow the catch so a
    # real bug elsewhere in this function surfaces instead of silently returning None like the
    # legitimate "no transcript" case, which the caller can't otherwise distinguish.
    try:
        with make_session() as sess:
            r = sess.get(ep.transcript_hosted_url, timeout=30)
    except requests.RequestException as exc:
        print(f"  (reference transcript fetch failed: {exc})")
        return None
    if r.status_code != 200:
        print(f"  (reference transcript fetch returned HTTP {r.status_code})")
        return None
    content = r.content.decode("utf-8", errors="replace")
    if ep.transcript_format == "txt":
        return content.strip()
    if ep.transcript_format == "vtt":
        return asr_mod.vtt_to_text(content)
    if ep.transcript_format == "srt":
        return asr_mod.srt_to_text(content)
    return None
