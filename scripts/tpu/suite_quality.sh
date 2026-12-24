#!/bin/bash
# Gold-set quality for the speed variants (decode + TPU word timing, no diarization).  Usage: suite_quality.sh CHIP
CHIP=${1:?chip}; cd ~; . ~/venv/bin/activate
export PYTHONPATH=$HOME:$HOME/scripts/tpu:$HOME/wj JAX_COMPILATION_CACHE_DIR=$HOME/jaxcache
O=~/out/$CHIP; mkdir -p $O; W="python scripts/tpu/worker.py"
run() { name=$1; shift; [ -f $O/$name/_summary.json ] && { echo "skip $name"; return; }
        echo "== $name $(date +%T)" | tee -a $O/quality.log
        rm -rf $O/$name; $W gold-up/*.flac --no-diar "$@" --out $O/$name --warm > $O/$name.log 2>&1
        grep -E "^SUMMARY" $O/$name.log | cut -c1-200 | tee -a $O/quality.log; }
run q_c22        --chunk-s 22
run q_beam1      --beams 1
run q_ml256      --max-length 256
run q_c22_ml256  --chunk-s 22 --max-length 256
run q_c22_beam1  --chunk-s 22 --beams 1
echo QUALITY_DONE | tee -a $O/quality.log
