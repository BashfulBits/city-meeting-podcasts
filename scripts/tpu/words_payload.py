"""Join the worker's segments and words into production's word-sidecar shape.

Production (`citypods.asr._to_words_json`) stores ``{"schema","basis","segments":[{"start","end",
"text","words":[{"w","s","e","p"}]}]}``; the ASR audit (`citypods.asr_repair`), phrase search,
clip cuts and diarization all read that shape.  The TPU worker produces segments (text, start, end)
and words (w, s, e, optional p) separately, so each word joins the segment that contains its midpoint
(or the nearest segment when it falls in a gap).
"""

from __future__ import annotations

import bisect


def to_words_payload(transcript: list[dict], *, schema: str = "2", basis: str = "served") -> dict:
    segs = sorted((s for s in transcript if "text" in s), key=lambda s: s["start"])
    words = [w for s in transcript if "words" in s for w in s["words"]]
    out = [{"start": s["start"], "end": s["end"], "text": s["text"], "words": []} for s in segs]
    if out:
        starts = [s["start"] for s in out]
        for w in sorted(words, key=lambda w: w["s"]):
            mid = (w["s"] + w["e"]) / 2
            i = max(0, bisect.bisect_right(starts, mid) - 1)
            if (
                mid > out[i]["end"]
                and i + 1 < len(out)
                and out[i + 1]["start"] - mid < mid - out[i]["end"]
            ):
                i += 1  # in the gap after segment i: nearer to the next segment's start
            entry = {"w": w["w"], "s": round(w["s"], 3), "e": round(w["e"], 3)}
            if "p" in w:
                entry["p"] = w["p"]
            out[i]["words"].append(entry)
    return {
        "schema": schema,
        "basis": basis,
        "segments": [s for s in out if s["text"] or s["words"]],
    }
