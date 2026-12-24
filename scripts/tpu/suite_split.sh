#!/bin/bash
# CPU/TPU work-split experiments.  Usage: bash scripts/tpu/suite_split.sh CHIP
CHIP=${1:?chip}; cd ~; . ~/venv/bin/activate
export PYTHONPATH=$HOME:$HOME/scripts/tpu:$HOME/wj JAX_COMPILATION_CACHE_DIR=$HOME/jaxcache
O=~/out/$CHIP; mkdir -p $O; W="python scripts/tpu/worker.py"
run() { name=$1; shift; [ -f $O/$name/_summary.json ] && { echo "skip $name"; return; }
        echo "== $name $(date +%T)" | tee -a $O/split.log
        rm -rf $O/$name; $W "$@" --out $O/$name --warm > $O/$name.log 2>&1
        grep -E "^(SUMMARY)" $O/$name.log | cut -c1-260 | tee -a $O/split.log; }
L=/dev/shm/long2h.wav
# diarization-only: where should the span concatenation live?
run sp_diar_device  $L --diar-only
run sp_diar_host1   $L --diar-only --host-gather --prep-threads 1
run sp_diar_host8   $L --diar-only --host-gather --prep-threads 8
run sp_diar_host16  $L --diar-only --host-gather --prep-threads 16
# mixed: Whisper + word timing + diarization sharing the chip
run sp_both_device  $L
run sp_both_host8   $L --host-gather --prep-threads 8
echo SPLIT_DONE | tee -a $O/split.log
