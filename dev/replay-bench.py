#!/usr/bin/env python3
"""Unified replay / bench / A/B harness for OSWorld and SWE-bench on asdax.

Thin CLI wrapper around dev/replaybench/.  Select the dataset with
``--dataset osworld|swe-bench`` (default ``osworld``):

    # OSWorld (same behavior and defaults as dev/osworld-smoke.py)
    sudo -E dev/replay-bench.py --dataset osworld "$SUITE" \
        --stage ab -o build/osworld-smoke/runs/my-ab --ab-modes ublk,pmem --force

    # SWE-bench subset: daxfs (--backing-pmem) vs ublk with developer bench
    sudo -E dev/replay-bench.py --dataset swe-bench "$SUITE" \
        --stage ab -o build/swe-bench/runs/demo-ab \
        --only vaskoz__dailycodingproblem-go-763 \
        --bench-kind developer --duration 5m --base-count 2 --ratios 1,2 --repeats 1
"""
import sys

from replaybench import main

if __name__ == "__main__":
    sys.exit(main())
