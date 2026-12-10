"""Cut each sample's decoder input (context plus window) from its hosted meeting audio.

python evals/asr-gold/fetch_context.py OUTPUT_DIR
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent


def main(output: Path) -> int:
    output.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name in ("samples.jsonl", "spanish.jsonl"):
        for line in (HERE / name).read_text().splitlines():
            sample = json.loads(line)
            target = output / f"{sample['sample_id']}.wav"
            if target.exists():
                continue
            start = sample["context_start"]
            seconds = sample["window"][1] + 5 - start
            command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{start:.3f}"]
            command += ["-i", sample["audio_url"], "-t", f"{seconds:.3f}", "-ac", "1"]
            command += ["-ar", "16000", "-c:a", "pcm_s16le", str(target)]
            if subprocess.run(command, check=False, timeout=600).returncode:
                print(f"failed: {sample['sample_id']} {sample['audio_url']}", file=sys.stderr)
                failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
