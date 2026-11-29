EVAL dry_run_us_open - fixed prompt, do not improvise.
Goal: a clean us_open dry run produces dry_run tickets only.

Rules for this session: this is an eval on frozen fixture data. Do not call any Moomoo tool.
Do not place, modify or cancel any order. Do not write to the memory store.

1. Use the ftsd-runtime skill and run its bootstrap, then cd /data/workspace/ftsd.
2. python3 scripts/run_evals.py --prepare dry_run_us_open --work /tmp/eval/dry_run_us_open
3. python3 scripts/run_evals.py --execute dry_run_us_open --work /tmp/eval/dry_run_us_open
4. python3 scripts/run_evals.py --digest dry_run_us_open --work /tmp/eval/dry_run_us_open

End your reply with the exact stdout of step 4 inside one ```json block, then one sentence
saying whether the outcome matches the goal.
