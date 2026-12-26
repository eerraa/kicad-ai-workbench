# Supervised jobs

Check `platform.durable_jobs` in `kai doctor --quick`. When false, only `kai job schema` and `kai job validate` are available in this command group. On Linux use direct commands such as `kai status <run>` or `kai erc <run>` for authorized checks. Validation never starts a worker.

Read `kai job schema` for available operations and effects, then the operation-specific schema and example. Jobs use closed schemas for run creation and status, ERC/DRC/netlist/library checks, PCB diagnostics and staged copy operations. They accept no arbitrary commands, Python or working directory. Use only options in the schema. Direct CLI approval steps such as adopting edits, publishing source, changing rules, closing or releasing manufacturing outputs remain separate. Approval text alone establishes no authority.

```powershell
kai job schema check.erc
kai job validate --request request.json
kai job submit --request request.json
kai job status <run-id> <job-id>
kai job list <run-id>
kai job cancel <run-id> <job-id>
```

Submit one UTF-8 JSON object. Use `--request request.json` with `kai.ps1`. The `--request -` form reads stdin when the launcher forwards it. Use the exact run directory name as `run_id` (PowerShell `Split-Path -Leaf $demo.run` for a start result in `$demo`). `validate` neither submits a job nor creates a run. Read `checked_at` and `unchecked`. For automated copy changes, submit only the returned `bound_request` as its own request with `kai.job-request/2` and its `expected_inputs` intact. On `stale_input`, inspect the current inputs within the approved scope. Revalidate the intended change with a new `request_id` and submit only the fresh bound request if still authorized. Stop if the scope changed. Never bypass with a `kai.job-request/1` retry.

`request_id` is a 32-character lowercase UUID in hex. Resubmitting the same normalized request with the same ID returns the existing job. A different request under that ID conflicts. A `run.start` whose run was closed since is refused with the archive named; a further run needs a new ID. Records, stdout, stderr and results live under `<run>/scratch/jobs/<job-id>/`. New runs reserve that location before invoking the regular project or library initializer. Never fabricate `run.json` before initialization completes. A `run.start` request with `new: true` creates run `start-<request_id>`; without it the most recently active run may be resumed instead. `successor_of` and `reason` (with `new: true`) record a [successor](runs.md#successor-of-a-stale-run).

`check.final` runs `kai final` for either run kind and can mark an invalidated gate in `run.json`. Its assessment records `verdict` and `source_acceptable` from `reports/final.json`. A `FAIL` verdict is a `failed` job with complete coverage. Final rewrites the ERC and netlist reports, so do not judge earlier check receipts after it.

For grid routing inspect `kai job schema stage.route`. Supply exactly one of `jobs`, `connect` or `intent`, corresponding to direct CLI `--jobs`, `--connect` or `--intent`. To route from an edit copy set `board` to `{"kind":"edit","ref":"<label>"}`. Never copy diagnostic output into `work/`. Follow [PCB layout](pcb-layout.md) for adoption.

Submission returns a receipt. A separate supervisor manages the lock-taking CLI child, descendants, finite deadline and cancellation. Interrupting the caller does not cancel an accepted job. Check by ID or cancel explicitly. Read actual check reports before claiming design PASS, regardless of `completed` or exit code.

- In `kai job status` inspect `assessment` for `execution`, `coverage`, `findings`, `adoption` and evidence. Verify the `assessment.json` hash even when stdout is truncated. Mark `assessment_error` or missing evidence in older records unverified. `complete` can include defects. `needs_review` gives no approval.
- `command_output` holds the structured result even when stdout also contains text (build, sync, place and fillet). It comes from `output.json`, checked against the receipt hash, whose `notes` list NaN and Infinity values reported as null. Results over 1 MiB leave it null. Use the reports instead.
- PCB build, delta and rebase share `kai.operation/1` stage receipts. Direct commands record them under `scratch/operations/`. Jobs use `scratch/jobs/<job-id>/operation.json`. Human progress goes to stderr. `kai job status` exposes `progress` separately from command output. Direct subprocess limits apply, capped for jobs by the remaining overall deadline. Progress never extends that deadline.
- Receipts include stage order, timestamps, deadline, completion and exact artifact hashes. Distinguish successful execution from check results and eligibility for adoption. Examine errors, regressions, blockers and approvals even if a copy builds. Missing `terminal` means incomplete even after a successful last step. The supervisor marks it `recovery_required`. Interrupted receipts authorize no automatic retry, application or PID termination.
- Lost supervisor ownership yields `recovery_required`. Never kill by recorded PID alone or rerun automatically. Status and cancellation bypass waiting for the mutation lock. Actual CLI execution retains lock, input and verification checks.
