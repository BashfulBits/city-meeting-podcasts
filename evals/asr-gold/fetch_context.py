"""Cut each sample's decoder input (context plus window) from its hosted meeting audio.

python evals/asr-gold/fetch_context.py OUTPUT_DIR
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from citypods.security import SecurityError, validate_source_url

HERE = Path(__file__).parent


def cut(sample: dict, target: Path) -> bool:
    """Write one decoder input atomically; a failure leaves no partial file behind."""
    start = sample["context_start"]
    seconds = sample["window"][1] + 5 - start
    partial = target.with_suffix(".part.wav")
    try:
        validate_source_url(sample["audio_url"])
        command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-ss", f"{start:.3f}"]
        command += ["-i", sample["audio_url"], "-t", f"{seconds:.3f}", "-ac", "1"]
        command += ["-ar", "16000", "-c:a", "pcm_s16le", str(partial)]
        subprocess.run(command, check=True, timeout=600)
        partial.replace(target)
    except (SecurityError, subprocess.SubprocessError):
        partial.unlink(missing_ok=True)
        return False
    return True


def main(output: Path) -> int:
    output.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name in ("samples.jsonl", "spanish.jsonl"):
        for line in (HERE / name).read_text(encoding="utf-8").splitlines():
            sample = json.loads(line)
            target = output / f"{sample['sample_id']}.wav"
            if target.exists():
                continue
            if not cut(sample, target):
                print(f"failed: {sample['sample_id']} {sample['audio_url']}", file=sys.stderr)
                failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
