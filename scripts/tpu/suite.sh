#!/bin/bash
# Identical test suite for any TPU chip.  Usage: bash scripts/tpu/suite.sh CHIP   (CHIP = v6e | v5e)
# Outputs: ~/out/CHIP/<run>/ (_summary.json per run) and ~/out/CHIP/suite.log. Resumable: finished runs are skipped.
CHIP=${1:?chip}; cd ~; . ~/venv/bin/activate
export PYTHONPATH=$HOME:$HOME/scripts/tpu:$HOME/wj JAX_COMPILATION_CACHE_DIR=$HOME/jaxcache
O=~/out/$CHIP; mkdir -p $O
W="python scripts/tpu/worker.py"
[ -f /dev/shm/long2h.wav ] || python scripts/tpu/make_long.py /dev/shm/long2h.wav gold-up --hours 2.0
nvcpu=$(nproc); echo "CHIP=$CHIP vcpu=$nvcpu" | tee -a $O/suite.log
run() { name=$1; shift; [ -f $O/$name/_summary.json ] && { echo "skip $name"; return; }
        echo "== $name $(date +%T)" | tee -a $O/suite.log
        rm -rf $O/$name; $W "$@" --out $O/$name --warm > $O/$name.log 2>&1
        grep -E "^(READY|WARM|SUMMARY)" $O/$name.log | cut -c1-600 | tee -a $O/suite.log; }
# quality + scale: the 109-clip gold set (8.4 h), full pipeline, dead telemetry endpoint to prove a failing push is harmless
run gold_full gold-up/*.flac --telemetry-url http://127.0.0.1:9/ping
# speed on a ~2 h recording.  Whisper knobs are measured decode-only (no word timing, no diarization) so they are not masked
run long_full      /dev/shm/long2h.wav
run long_diaronly  /dev/shm/long2h.wav --diar-only
run long_decode    /dev/shm/long2h.wav --no-words --no-diar
run long_words     /dev/shm/long2h.wav --no-diar
run long_b8        /dev/shm/long2h.wav --no-words --no-diar --batch 8
run long_ml256     /dev/shm/long2h.wav --no-words --no-diar --max-length 256
run long_beam1     /dev/shm/long2h.wav --no-words --no-diar --beams 1
run long_c22       /dev/shm/long2h.wav --no-words --no-diar --chunk-s 22
run long_f32       /dev/shm/long2h.wav --no-words --no-diar --dtype f32
echo SUITE_DONE | tee -a $O/suite.log
