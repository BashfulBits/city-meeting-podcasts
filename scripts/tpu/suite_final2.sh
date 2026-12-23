#!/bin/bash
# Recommended config after the sherpa-faithful diarization rewrite (highest precision). Usage: suite_final2.sh CHIP
CHIP=${1:?chip}; cd ~; . ~/venv/bin/activate
export PYTHONPATH=$HOME:$HOME/scripts/tpu:$HOME/wj JAX_COMPILATION_CACHE_DIR=$HOME/jaxcache
O=~/out/$CHIP; mkdir -p $O; W="python scripts/tpu/worker.py"; R="--beams 1 --max-length 256 --host-gather"
[ -f /dev/shm/long2h.wav ] || python scripts/tpu/make_long.py /dev/shm/long2h.wav gold-up --hours 2.0
run() { name=$1; shift; [ -f $O/$name/_summary.json ] && { echo "skip $name"; return; }
        echo "== $name $(date +%T)" | tee -a $O/final2.log
        rm -rf $O/$name; $W "$@" --out $O/$name --warm > $O/$name.log 2>&1
        grep -E "^SUMMARY" $O/$name.log | cut -c1-230 | tee -a $O/final2.log; }
run rec2_long_diaronly /dev/shm/long2h.wav --diar-only --host-gather
run rec2_long_full     /dev/shm/long2h.wav $R
run rec2_gold_diaronly gold-up/*.flac --diar-only --host-gather
run rec2_gold_full     gold-up/*.flac $R --telemetry-url http://127.0.0.1:9/ping
echo FINAL2_DONE | tee -a $O/final2.log
