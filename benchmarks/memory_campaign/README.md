# Memory campaign toolkit

Reusable memory evaluation for selected frozen Core runs, with optional Qwen RAG references
and controls. Every script takes a round directory;
counts, personas, categories and delays come from that round's bank, budgets and settings
from its `round.json`. Nothing about a particular bank is written in code.

## Round directory

```
<round>/
  round.json            settings (below)
  build_bank.py         this round's stories (uses authoring.py)  — optional, any generator
  bank/                 the bank (layout below), frozen by bank.py
  arms/<name>/          frozen source snapshots, run configs, per-persona results
  rag/                  optional RAG reference requests/responses/answers
  grading/              blind mapping, raw grades, review.jsonl, overrides.jsonl
  deepseek-usage.jsonl  qwen-usage.jsonl   conservative spend ledgers
  results.json summary.json memory-report.html evidence-diagnosis.md
```

Minimal `round.json` (all other keys have defaults in `roundcfg.py`):

```json
{
  "name": "memory-round-4",
  "arms": {"core": "<native PostgreSQL commit>"},
  "references": [],
  "postgres": {"connections_file": "E:/Companion Core/.local/private/persona-databases.json"},
  "budget": {"deepseek_total_cny": 49, "deepseek_inference_cny": 47, "qwen_total_cny": 50},
  "smoke": {"bank": "E:/Companion Core/.local/<an already exposed round>/bank"},
  "sensitivity_exclude_categories": [],
  "limitations": ["..."]
}
```

Useful optional keys: `bank` (path, default `bank`), `source_checkout`, `history_grant`
(signed history scope given to both arms), `native` (Core overrides), `rag` (models,
`top_k`, `top_n`, `observed_arm`, `qwen_key_file`), `grading.rubric` (`v1`|`v2`|`v3`),
`review` (`persona`, `delay_days`, `changed_per_family`), `parser`, `telemetry`.

Core runs require one operator-prepared, distinct PostgreSQL database per persona.
`postgres.connections_file` names a private JSON map from persona IDs to libpq connection
strings. Keep this file outside the round and exported artifacts. Allocation and empty-target
checks finish before inference; the run retains its databases and independent journals for
accounting review. `state_directory` lives separately under each persona's result directory.
The isolated PostgreSQL test configuration also supplies the eighteen lifecycle checks.

`arms: {"core": "<commit>"}`, `references: []`, and `controls: []` run and grade one candidate.
Coverage comes from the complete bank, including failed questions. Historical comparisons
can select multiple native revisions and `references: ["rag"]`; reports derive their columns
from that selection. Three independent judge votes and fixed reviewed anchors remain
available for a single candidate.

Judging and controls:
- `controls: ["closed"]` adds a closed-book control: the RAG generator and prompt with no
  history. It is graded blind with the arms; questions it passes are listed as answerable
  without memory and a memory-dependent score excludes them.
- `grading.judges: ["deepseek", "deepseek", "qwen"]` names the judge of each vote
  (definitions under `judges`; Qwen spend goes to the Qwen ledger).
- `grading.anchors: <file>` mixes `anchors_per_batch` answers with known verdicts into
  every batch; a batch that misjudges one is discarded and re-judged (up to
  `anchor_retries`), and each vote must beat the majority-class baseline by
  `anchor_gate_margin` or the grading manifest says `ANCHOR_GATE_FAILED`. Build the file
  from an earlier reviewed round: `python make_anchors.py --round <old round> --out <file>`.

## Bank layout

```
bank/asr-observations.jsonl            one row per WAV: asset, sha256, text, ... (real ASR)
bank/suite-v1/inputs/<persona>.jsonl   turns 1..n, strictly increasing "now"
bank/suite-v1/questions.jsonl          id, persona, group_id, now, cutoff_turn, question,
                                       source_ids, category, category_id, family,
                                       delay_days, kind, input_modalities
bank/suite-v1/review-only/criteria.jsonl  id, required[], forbidden[], source_ids,
                                       optional exact[[alt, ...]] and strata{}
bank/suite-v1/assets/                  png / txt / wav referenced by input rows
```

Input row: `id, turn, now, modality, text, asset, caption, assistant_reply` and, for
`quote`/`forward`, optional `quoted: {"text", "name", "uin"}`. With `quoted`, `text` is
the owner's own words around it; the quoted node keeps its original speaker (`uin`
10001 = the owner quoting themself, any other uin = a third party). Rows without
`quoted` keep the old behaviour (whole text inside a third-party node).

Authoring rules that keep answers well defined:
- one event per story: never reuse a project/activity name across stories, or a later
  story silently changes an earlier story's correct answer;
- no message may describe something that has not happened yet at its own time;
- answers that depend on "now" (e.g. "next month") must state which time they refer to;
- test the owner's own corrections and relayed third-party corrections separately.

`authoring.py` also offers `Ask` (more questions on one story's sources), per-story
`offsets`/`window`, `"{S2}"` date placeholders, `exact` groups checked verbatim beside the
judge, `strata` for breakdowns, and `chain(...)`: one attribute corrected several times by
the owner (optionally a later relayed claim), asked as current value, first value, value
on a given day and full change order. `report.py` adds per-stratum scores and a one-sided
z for "longest chains score below shortest".

## Workflow

```
python prepare.py source --round R            # freeze arm commits before writing the bank
python R/build_bank.py                        # author the bank (or any generator)
powershell -File synthesize_audio.ps1 -Round R
<voice venv python> transcribe_audio.py --round R
python bank.py freeze --round R               # validates, then hashes everything
python smoke.py --round R                     # optional, on an already exposed bank
python prepare.py arms --round R              # parser probe, frozen snapshots, execution freeze
python run.py --round R                       # lifecycle, native arms, RAG, answer freeze
python run.py --round R --resume              # verify native completion, then continue references
python grade.py --round R                     # blind judging with the configured rubric
python report.py --round R --prepare-review   # writes grading/review-selection.json
#   review: write grading/review.jsonl (every selected key) and overrides.jsonl (changes)
<python with matplotlib> report.py --round R  # results.json, summary.json, charts, HTML
python diagnose.py --round R                  # evidence chain by required fields
```

Resume checks every native worker's exit code, terminal answer coverage and native accounting
before starting a reference or control. An existing answer freeze is verified in place so
completed blind grades retain their original keys.

`grade.py --rubric v2 --out grading-v2` regrades a finished round into a new directory;
`report.py --grading grading-v2` and `diagnose.py --grading grading-v2` read it.

An attempted judge batch without a saved response stops ordinary resume before any new
provider request. After inspecting the original request, response and usage files,
`grade.py --round R --close-interrupted` can continue only never-attempted keys. It preserves
all original usage and UNKNOWN holds, records recovery hashes, and marks every incomplete
key for explicit review. A missing minority vote still requires review when the other votes
determine the majority. Reporting requires an override for each such key, including a
reviewed failure. This option neither repeats an attempted key nor creates budget authority.

Native Core approval uses the current resource policy. The campaign transport retains its
separate cumulative CNY cap and UNKNOWN liabilities; `campaign_budget_cny` records that
outer limit. Before synthetic question erasure, `context-plans.jsonl` exports the original
planner receipt by case and event. Actual provider payloads remain in `requests.jsonl`.

### Frozen scoring and denominators

Before judging or reporting, the toolkit checks the answer-file inventory and hashes,
the answer-to-corpus freeze link, the original bank manifest and every listed file,
the frozen questions and criteria, and the history-file inventory used for report
evidence. Resuming a grading directory additionally requires the same rubric text, grading settings, anchor
file, judge configuration and resolved vote count (including a `--votes` override).
The final manifest binds the raw grades and grading freeze; duplicate/missing keys
or an unsuccessful anchor gate prevent publication of a normal report.
`--prepare-review` still works after a failed anchor gate so the evidence can be inspected.
Unresolved judgments or verdicts retained from a misjudged anchor batch need an explicit
review override (even when confirming failure), so judge failures do not become semantic
failures silently. A failed whole-vote anchor gate still requires a valid new grading run.

Never retrofit hashes into an old archive. Archives without these bindings remain
readable with their original toolkit and reports; a new grading run uses a fresh
`--out` directory. A changed corpus requires a new round. These checks do not authorize
paid regrading: obtain the round's explicit provider budget before making model calls.

The main `rate` keeps all planned question instances in its denominator, including
execution failures and successful requests with empty answers. Each score also gives
`answered`, `unanswered`, `execution_failures`, `empty_answers`, `semantic_failures` and
`answered_rate` (null when nothing was answered). `all_arms_answered` compares the
same nonempty, successful question IDs in all three arms; the IDs are saved alongside
it. Reports include per-persona scores and counts of instances, personas and fact groups
(scoped by persona). Repeated questions/delays within a fact group are correlated;
the exploratory stratum z values do not correct for this dependence.

Reference: [chat-memory-benchmark methodology](https://github.com/Ornn8/chat-memory-benchmark/blob/2d61dfabd8b62bb3624263102426ad72c0ba98ec/docs/methodology.md)
and [hash-bound grading](https://github.com/Ornn8/chat-memory-benchmark/blob/2d61dfabd8b62bb3624263102426ad72c0ba98ec/grading/README.md),
reviewed at commit `2d61dfabd8b62bb3624263102426ad72c0ba98ec`. We reuse these evaluation
principles within the existing campaign; no upstream dataset or implementation is copied.
Our full-cohort rate remains distinct from its submitted-and-graded denominator.

Spend: every paid call goes through the round's ledgers and caps; failed and uncertain
calls stay counted. Native inference never resumes; a stopped native run is a new round.

Native arms and personas execute serially so their local pre-provider timings do not
include competition from other arms/personas in this harness. The CLI accepts an explicitly
authorized provider total up to80CNY. For a separate smoke ledger, reserve its full cap
outside the main ledger cap so their sum stays within the user's provider allowance.

The bundled runner and native Core tools share the `scripts` namespace through the
standard library's [pkgutil.extend_path](https://docs.python.org/3.12/library/pkgutil.html#pkgutil.extend_path).
Loading campaign configuration first keeps the native SDK probe available in the same
interpreter. Fresh-process checks cover both import orders and bind each imported module
to its expected checkout path; no provider call is needed for these checks.

`python repair_v6_bank.py ORIGINAL_BANK NEW_BANK` creates a separately labeled
`v6.1-evidence-ambiguities` scoring bank. It retains original source bytes, excludes C21 items
whose differently named letters have no supported co-reference, and removes a C03 requirement
to repeat a workplace already supplied in the question. `corrections.json` records every change
and original file hash. The destination must be new. Original v6 questions, scores and evidence
remain immutable. Apply the derived bank uniformly to both old and new answers, and report that
score separately; an original-v6 targeted run continues to use its original criteria.

For new rounds, rubric `v4` supplies original question and source-message clocks to the
judge for both candidate cases and anchors. Generate anchors into a new file with
`make_anchors.py`; v4 refuses anchors without timezone-aware clocks. `question_at` anchors
relative dates in an answer; source-message times do not override an explicit date inside
the utterance. Review verdicts, source arm labels and review explanations remain hidden.
Existing v1/v2/v3 grading archives retain their original payloads and semantics.

V4 clarifies semantic entailment and requires the boolean verdict to agree with the
required/forbidden annotations. An unexplained false or an invalid criterion index is an
unresolved judge response, subject to the existing bounded recovery and review rules.
It is never silently counted as an answer failure or converted into a pass. The existing
anchor gate margin, majority baseline, batch rejection and publication restrictions stay
unchanged. A preflight calibration on the complete frozen anchor pool qualifies a judge
configuration for a new run; actual mixed-batch gates and review still apply to that run.

The 2026-11-09 preflight froze scorer `3334b5a0` and preserved all 40 historical anchors,
their labels and answer text (20 positive, 20 negative), adding only original clocks.
One Qwen pass and two DeepSeek passes each judged the complete pool under shuffled blind
keys, without replacement votes. The existing gates passed at 82.5%, 82.5% and 77.5%
against a 50% majority baseline plus the unchanged 15-point margin. These are preflight
results on anchor-only batches, not a new v6/v6.1 score or permission to bypass actual
mixed-batch gates. Raw wrong judgments and the previous failed calibration remain intact.
The preflight cost CNY 0.22995828, bringing this targeted repair's cumulative cost to
CNY 1.89940128 under its CNY 2 cap, with no new UNKNOWN or RESERVED entries.

The v6.1 follow-up uses rubric `v5`: an answer that lists the correct value among alternatives
but refuses the required final conclusion has not supplied that conclusion. Exact identifiers
cannot be obtained by deleting or guessing noisy characters to fit a criterion. Legal equivalent
number/unit formats remain acceptable. V4 and its preflight receipts stay unchanged.

One historical anchor describing a duration as "两个多小时四十五分钟" has an ambiguous failed
label despite correct endpoints and midnight crossing. The v6.1 run records that adjudication
in a new anchor audit and omits this one item from its scored anchor pool; the original40 remain
immutable. The other39 keep their original labels (20 positive/19 negative), including the hard
undecided-conclusion and noisy-identifier negatives. The existing majority-baseline-plus-0.15
gate is retained. Formal mixed-batch checks cover the normal eight-candidate/two-anchor shape,
rejection of a misjudged anchor batch, bounded recovery, and mandatory unresolved-item review.

Named archived native cohorts can use the existing `references` list. Their original answers
live under `arms/<name>/results/<persona>/answers.jsonl`, with a completed collection manifest
at `<name>/manifest.json`. Preparation binds the copied source hashes and original provenance;
the execution freeze includes those files before new provider calls. Missing or incomplete
native references stop the runner instead of generating replacement answers. Final freezing,
grading and report integrity use the same native answer paths. RAG and zero-material controls
retain their existing paths and meaning.
