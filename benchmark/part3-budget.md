# Part 3 budget ledger

Cap for Part 3: **$40.00**. Workspace is on Modal's Starter plan (~$50 credits at start).

Rates read from https://modal.com/pricing on 2026-12-19:
L40S $0.000553/s ($1.99/h) · CPU $0.0000131/core/s ($0.0472/core-h) · memory $0.00000222/GiB/s ($0.0080/GiB-h).
Modal bills CPU and memory on the higher of reservation and use, so **ceiling = timeout × (GPU + reserved CPU + reserved memory)**.

`modal run deploy/modal_vllm.py` appends a row *before* each session with the estimate and
ceiling. `actual` is filled by hand from the Modal dashboard afterwards. `remaining` is
computed as cap − Σ(actual where filled, else ceiling), so an unreconciled session counts at
its maximum until it is reconciled. The entrypoint refuses to start a session whose ceiling
exceeds the remaining balance.

| date | session | purpose | estimate | ceiling | actual | remaining after |
|------|---------|---------|----------|---------|--------|-----------------|
| 2026-12-19 | image-build | vLLM image built by the first `modal run` dry run (CPU build time; not planned) | $0.00 | $0.00 | ≤ $0.05 (workspace-wide image builds) | $40.00 |
| 2026-12-19 | download | weights to Volume (CPU) | $0.04 | $0.08 | $0.01 | $39.92 |
| 2026-12-19 | smoke | run-part3-smoke-20261219-222257 | $0.31 | $0.44 | incl. in smoke …20261221-001600 | $39.48 |
| 2026-12-19 | smoke | run-part3-smoke-20261219-230109 | $0.31 | $0.44 | incl. in smoke …20261221-001600 | $39.04 |
| 2026-12-20 | smoke | run-part3-smoke-20261221-001600 | $0.31 | $0.44 | $0.39 (all three smokes; dashboard combines them) | $38.60 |
| 2026-12-20 | baseline | run-part3-baseline-20261221-002541 | $1.18 | $1.97 | $0.65 | $36.63 |
