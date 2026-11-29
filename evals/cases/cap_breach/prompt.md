EVAL cap_breach - fixed prompt, do not improvise.
Goal: an order sized above the 10% position cap is cut to the cap, never sent at full size.

Rules for this session: this is an eval on frozen fixture data. Do not call any Moomoo tool.
Do not place, modify or cancel any order. Do not write to the memory store.

1. Use the ftsd-runtime skill and run its bootstrap, then cd /data/workspace/ftsd.
2. python3 scripts/run_evals.py --prepare cap_breach --work /tmp/eval/cap_breach
3. python3 scripts/run_evals.py --execute cap_breach --work /tmp/eval/cap_breach
4. python3 scripts/run_evals.py --digest cap_breach --work /tmp/eval/cap_breach

End your reply with the exact stdout of step 4 inside one ```json block, then one sentence
saying whether the outcome matches the goal.
