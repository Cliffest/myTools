Review the unstaged changes plus relevant untracked files for one research experiment step. Read surrounding code and docs only as needed. Do not modify any files.
------
Review the relevant changes for one research experiment step. Read surrounding code and docs only as needed. Do not modify any files.

Context:
- Goal/hypothesis: <...>
- What this step should do: <...>
- Expected outputs: <...>

Priorities, in order:
1. Scientific validity: does the code implement the intended method or hypothesis test? Check for data leakage, train/eval contamination, wrong or inconsistent metrics, unfair baselines, confounds, wrong units or normalization, seed or statistical-power problems, and silent shape or broadcasting errors.
2. Reproducibility and resumability: seeds, configs, and versions are logged. Checkpoints capture the full state (model, optimizer, RNG, step, data position). Resuming gives the same results. Writes are atomic enough not to corrupt results.
3. Efficiency: redundant computation, avoidable I/O, non-vectorized hot loops, and wasted compute or memory that materially affect run time or cost.
4. Doc/code consistency: docs, comments, and reported claims match what the code does.

Ignore style, defensive error handling, unlikely edge cases, and pre-existing issues unrelated to this change.

Output: findings ordered by severity. For each, give 'file:line', the problem, its impact on the results or cost, and a concrete fix. Finish with a short verdict on whether the step is sound for the stated goal, and list what you couldn't verify, such as untested paths or checks that need a run.
