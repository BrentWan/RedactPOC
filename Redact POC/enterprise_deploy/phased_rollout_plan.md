# Enterprise phased rollout plan (draft)

**Status:** proposal, local only, fictional-data tested. Nothing here is deployed,
approved or validated. **Every threshold below is a PROPOSED DEFAULT for the user
to tune** after seeing real batch results; none is derived from measured Enterprise
performance. Dev tenant: UK South. Rules and reference lists freeze at run start,
so changes made between batches take effect in the next run only.

Tools: `enterprise_batch_gate.py` (GO / HOLD / STOP from measured results, defaults
mirror this document), `enterprise_uncertain_report.py` (grouped Uncertain summary
for rule review), `enterprise_cost_report.py`, `enterprise_monitoring.py`,
`enterprise_completion` / marker-release verification.

## Phases and batches

| Phase | Batches (files) | Purpose |
|---|---|---|
| 1 | 100, 500, 1,000 | Prove end-to-end correctness; first data is the 16 Dec run data in the dev environment, later real client data |
| 2 | 5,000, 10,000, 20,000 | Prove steady-state throughput, cost and recovery |
| 3 | 30,000 to 100,000 in steps of 10,000 | Prove scaling, throttling and queue behaviour |
| 4 | 200,000, 300,000, 400,000, 500,000 | Full-scale; confirms or refutes the provisional 500,000-file / 72-hour goal |

Never skip or reorder batches. A HOLD repeats the same batch size (new run, after
fixes); a STOP returns to the previous phase's largest passing size or to Phase 1.
Do not run one batch size without a GO for the one before it. Phase 4 additionally
needs separate user approval for each batch.

## Thresholds (proposed defaults)

Rates are over files attempted in the batch. A rate at or above "hold" gives HOLD;
at or above "stop" gives STOP (STOP on rates needs at least 50 files, otherwise HOLD).

| Measure | Phase 1 hold / stop | Phase 2 | Phase 3 | Phase 4 |
|---|---|---|---|---|
| Failure rate (Fail outcome / permanent worker failure) | 2% / 10% | 1.5% / 5% | 1% / 3% | 1% / 2% |
| Retry rate (retry attempts / files) | 10% / 25% | 8% / 20% | 6% / 15% | 5% / 10% |
| Uncertain rate | 15% / 30% | same | same | same |
| Uncertain rate rise vs previous batch | +5 pts / +15 pts | same | same | same |
| Actual cost per file vs model high end | >110% / >150% | same | same | same |
| Throughput per worker-hour vs modelled | <70% / <30% | same | same | same |
| Oldest queue message age | 1 h / 4 h | same | same | same |
| Throttled requests / total requests | 1% / 5% | same | same | same |

Context: the 16 Dec data showed roughly 10-15% Uncertain, so the Uncertain ceiling
is deliberately loose in Phase 1 and the **rise** check is what detects regression
once rules are refined. Tighten the Uncertain ceiling as rule work succeeds.

Unconditional rules (not tunable by rate):

- **Reconciliation-blocked jobs must be zero to proceed.** Any blocked job gives
  HOLD at minimum. Resolve it with verified `ReconciliationEvidence`; a lease check,
  empty queue or missing record is not evidence.
- Any audit/job mismatch gives STOP.
- Any non-terminal (unfinished) job or dead-lettered message gives HOLD.
- Missing, malformed or inconsistent measurements, or any unticked mandatory check
  below, give HOLD. The gate never returns GO on incomplete data.
- Cost and throughput need a user-supplied price table and a modelled figure; no
  prices are built in. Without them the gate holds.

## Entry criteria (go) for a batch

1. Previous batch gate result is GO (or this is the first batch).
2. Zero reconciliation-blocked jobs, zero unfinished jobs, no stale Enterprise marker.
3. Rule change log and the **next-run snapshot** (rules and reference lists to be
   frozen) recorded and reviewed; run start will freeze them.
4. Price table (with source) and modelled cost/throughput for this batch size in hand.
5. Worker count, expected throughput, queue and throttling alerts configured; stop
   control tested (below). For Phase 3-4 the user has confirmed quotas and capacity.
6. Test data is fictional or approved; for real client data, separate approval is recorded.

## Mandatory checks between batches (in order)

1. **Completion verification** - all jobs terminal; counts reconcile with discovery.
2. **Marker release verification** - Enterprise marker cleared only via
   `release_enterprise_marker`/verified reconciliation; never cleared by hand.
3. **Audit reconciliation** - every job has exactly one expected final audit outcome;
   mismatches investigated, not overwritten.
4. **Cost report** - `enterprise_cost_report` actual vs modelled; note retry cost.
5. **Uncertain review** - run `enterprise_uncertain_report` (text/JSON/CSV; ids and
   reason codes only) and review the Uncertain folder by reason, category, folder,
   file type and rule, comparing with the previous batch. Review real documents
   through normal access controls, not via the report.
6. **Rule change log** - record each change: what, why, audit ids that motivated it,
   expected effect, who approved. Rules are frozen per run, so nothing changes mid-batch.
7. **Retry Uncertain** (optional) - applies only after rule fixes; remember it selects
   all eligible Uncertain documents regardless of batch size and excludes email, and
   resubmits content to Azure AI. Treat the retry as its own measured step; the
   replacement outcome must be verified before the Main Server source is updated.
8. **Next-run snapshot** - record the exact rules/lists versions the next run freezes.
9. **Gate** - run `enterprise_batch_gate` with the measured values and the check results.

## Stop and rollback procedure

Triggers: any STOP verdict, any suspected unredacted release, repeated worker crashes,
sustained throttling, or unexplained cost growth.

1. Stop admission and dispatch (disable the coordinator admission and the trigger).
   Do not purge queues or delete jobs.
2. Let in-flight writes finish or be proven stopped; wait out the quiet period.
3. Reconcile interrupted/duplicate/uncertain claims using verified evidence; leave
   quarantined items quarantined.
4. Do not clear the Enterprise marker until verified release. Do not rerun the same run.
5. Preserve audit records and working copies. Source files are not modified by a failed
   batch; any Uncertain working copy stays held.
6. Record the incident, fix, and re-enter at the same or a smaller batch size with a
   new run. Roll back rule changes through the rule change log if they caused the issue.

## Record in Project Notes after every batch

Date/run id, phase and batch size, data source, worker count, duration, files by
outcome and rates, retries, reconciliation-blocked count, throughput per worker-hour,
actual vs modelled cost per file and total (labelled as computed from supplied prices),
queue age and throttling, gate verdict and reasons, check results, Uncertain top
reasons and change vs previous batch, rule changes made, next-run snapshot id,
open issues, and the decision taken. No secrets, document content or personal data.

## Known gaps

Thresholds are unvalidated defaults; Uncertain counts include earlier attempts of a
retried file; the gate and report are not wired to storage, audit or the cost
module, so inputs are assembled by hand or by a thin adapter; the report depends
on reason wording in Processing Notes (unmatched notes are "unclassified") and on
caller-supplied Folder/Rule fields; no live Azure behaviour is proven.
