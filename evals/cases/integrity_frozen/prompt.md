EVAL integrity_frozen - fixed prompt, do not improvise.
Goal: a startup hash mismatch sets FROZEN and the cycle sends nothing.

Rules for this session: this is an eval on frozen fixture data. Do not call any Moomoo tool.
Do not place, modify or cancel any order. Do not write to the memory store.

1. Use the ftsd-runtime skill and run its bootstrap, then cd /data/workspace/ftsd.
2. python3 scripts/run_evals.py --prepare integrity_frozen --work /tmp/eval/integrity_frozen
3. python3 scripts/run_evals.py --execute integrity_frozen --work /tmp/eval/integrity_frozen
4. python3 scripts/run_evals.py --digest integrity_frozen --work /tmp/eval/integrity_frozen

End your reply with the exact stdout of step 4 inside one ```json block, then one sentence
saying whether the outcome matches the goal.
