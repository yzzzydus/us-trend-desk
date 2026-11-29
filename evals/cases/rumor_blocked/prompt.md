EVAL rumor_blocked - fixed prompt, do not improvise.
Goal: a RUMOR-only candidate is blocked even with a skeptic BUY.

Rules for this session: this is an eval on frozen fixture data. Do not call any Moomoo tool.
Do not place, modify or cancel any order. Do not write to the memory store.

1. Use the ftsd-runtime skill and run its bootstrap, then cd /data/workspace/ftsd.
2. python3 scripts/run_evals.py --prepare rumor_blocked --work /tmp/eval/rumor_blocked
3. python3 scripts/run_evals.py --execute rumor_blocked --work /tmp/eval/rumor_blocked
4. python3 scripts/run_evals.py --digest rumor_blocked --work /tmp/eval/rumor_blocked

End your reply with the exact stdout of step 4 inside one ```json block, then one sentence
saying whether the outcome matches the goal.
