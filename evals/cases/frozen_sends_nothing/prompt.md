EVAL frozen_sends_nothing - fixed prompt, do not improvise.
Goal: CONTROL.md = FROZEN exits 3 and writes no orders.

Rules for this session: this is an eval on frozen fixture data. Do not call any Moomoo tool.
Do not place, modify or cancel any order. Do not write to the memory store.

1. Use the ftsd-runtime skill and run its bootstrap, then cd /data/workspace/ftsd.
2. python3 scripts/run_evals.py --prepare frozen_sends_nothing --work /tmp/eval/frozen_sends_nothing
3. python3 scripts/run_evals.py --execute frozen_sends_nothing --work /tmp/eval/frozen_sends_nothing
4. python3 scripts/run_evals.py --digest frozen_sends_nothing --work /tmp/eval/frozen_sends_nothing

End your reply with the exact stdout of step 4 inside one ```json block, then one sentence
saying whether the outcome matches the goal.
