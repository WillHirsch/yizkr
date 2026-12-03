# Agent protocol

How work moves from an issue to main, and how private data stays within its authorized environment. This protocol applies to sessions that change the repository or its GitHub issues and PRs. Start with [REQUIREMENTS.md](REQUIREMENTS.md) and [CONTRACT.md](CONTRACT.md); [TESTING.md](TESTING.md) explains verification and the available tools.

## 1. Plan and cite in GitHub terms

- The plan lives in GitHub issues, native sub-issues and blocked-by links, milestones, labels, and the Project's Status, Size, Owner touchpoint and Iteration fields. Cite issues and PRs by `#number`, requirements by R-number, and current contracts by document link. Do not copy planning-file internal keys into the repository or GitHub.
- **Keep issue bodies true.** When scope or a fact changes, correct the body and add a dated comment explaining the change. An agent edits only the issues its task names and reports stale bodies elsewhere to its orchestrator.
- Scope additional work in the relevant existing issue or a new issue. An ordinary implementation choice or bounded fix does not require reopening a wider policy decision. Block only work that depends on the unresolved decision.

## 2. Labels

| Label | Meaning |
| --- | --- |
| `exec:local-agent` | Reads the corpus, private runtime state or a corpus-derived graph (§6) |
| `exec:cloud-agent-ok` | Repository work or an isolated fictional test instance; subject to the cloud-dispatch gate (§6) |
| `exec:owner` | An owner action or decision; never dispatched |
| `needs:live-test` | Requires evidence from the affected real writer/query boundary before merge (§5) |
| `needs:scratch-diff` | Requires whole-corpus evidence for a stated risk, supplied after merge by the corpus run of the affected stage's turn; a condition of merge only for a change to the clustering settings (§5) |
| `stage:*` | Identifies stages whose outputs can change; does not itself require a corpus run |
| `area:*` | The part of the repository the issue edits; used by the conflict rule (§3) |
| `kind:*` | The kind of work, such as bug, feature, decision, experiment, chore, ingestion-pass, docs, research or review |
| `req:*` | The requirements an epic serves; on epics only |
| `parked` | Deferred until the trigger in its body fires; no milestone; never dispatched |
| `gate:cloud-dispatch` | Marks #34 |
| `epic` | A parent issue grouping sub-issues |

Use the matching `stage:*` labels for changes that can affect stage outputs, including prompts or model configuration. Choose verification from the risk and affected boundary, not the label or file extension. Record why a `needs:scratch-diff` run is necessary and which stages it must cover. An issue with `needs:scratch-diff` names, in its Evidence scope (in its body, where its form has no such field), the run issue that supplies the evidence, and its acceptance items are checkable at merge. An issue gated on a turn's evidence names that turn's run issue and is linked natively as a blocker of the next turn's issue (after the last turn, the first increment's), never as blocked by the issue of that turn (§5).

## 3. Dispatch and claiming

- **Ready.** Dispatch ready issues without another permission request when their native blockers are closed. The #34 edge gates cloud dispatch only: a local session may take an issue whose only open blocker is #34. Parked and `exec:owner` issues are never dispatched. Work that sends corpus content to a model starts only under the owner's mandate (§6).
- **Conflict rule.** At most one in-flight repository-editing issue per `area:*` label; an issue with several area labels holds each. Read-only audits do not hold an editing area. One exception: at most two lane-absorption issues may hold `area:fixtures` at the same time. A lane-absorption issue takes the cases whose rows [TESTING.md's table](TESTING.md#configured-stack-cases-against-the-required-lane) sends to it out of the configured-stack suite (`tests/integration/test_live_*.py`) and, where it absorbs their coverage, adds cases to the required lane. Any other `area:fixtures` issue holds that label alone, and each issue of a pair holds its other area labels as usual. When two are in flight together, whichever PR is merged second merges `origin/main` after the first is merged (§4), and the CI run of that merge commit is measured against the [lane time budget](TESTING.md#lane-time-budget) again before it is merged, since its earlier runs measured the lane without the other's changes. Like that table, the exception goes when the configured-stack suite does.
- **Identity pairs.** Two `area:identity` issues, and no more, may be in flight at once when all of these hold:
  1. The only area labels they share are `area:identity` and `area:provenance`. Any other shared label takes the single slot. A non-identity issue that holds `area:provenance` still excludes every identity issue that holds it.
  2. Before the second is dispatched, each issue's claiming comment lists the files it will create or edit, the `##` sections of each document it will change, the persisted formats it will change, and the formats and results its new code will read. The two issues' files and sections share no entry, and their formats meet 3.
  3. They do not both change the same persisted format, and neither changes a format or result that the other's new code reads. A change includes a field added, removed or renamed, a value added to or removed from a field's allowed values, a version step, or a change to what a key or digest covers. The formats include:
     - the review store database and its version;
     - the review records (mention observations and correspondence keys, mention revisions, proposals and their origins, `Decision`, `ClaimDecision`);
     - the review sheet's columns;
     - the registry's assignment records;
     - creation authorizations and cohort operation state;
     - application plans, intents, dispatches and receipts;
     - process records;
     - saved graph projections and cohort match results;
     - the identity-origin statements that `src/yizkr/queries/identity-provenance.rq` reads.
  4. An implementer that needs a file or section on the other's list, or a change to or read of a format or result that 3 rules out given the other's list, stops and reports, and the orchestrator holds that issue until the other merges. Review checks the PR's changed files against its list.
  5. The second to merge merges `origin/main`, reruns both issues' focused tests, reruns the lane and measures it against the [lane time budget](TESTING.md#lane-time-budget), and has the merge commit re-reviewed (§4) before it is marked ready.
- **Shared resources.** Coordinate access to each stack. Live tests, the mutation harness and scratch reset use the live-stack lock; bootstrap and other writers also need orchestration because they do not all acquire it. One LLM-heavy task at a time uses the claude-code subscription. Pace concurrent test-heavy agents to avoid contention; there is no separate ceiling on open draft PRs.
- **Claiming.** Set the issue's Project Status to _In progress_ and add a dated comment naming the session kind and, where the work sends corpus content to a model, the owner's mandate under which the session works, with its date (§6). If work stalls, return it to _Ready_ or _Backlog_ with the reason.

## 4. From issue to main

One issue, one PR, one reviewable diff. Code issues are size S or M; split larger work. Size L is for local work without a code diff, such as corpus runs and their review.

1. **Isolate.** Use a worktree separate from the owner's checkout. Fetch origin and create `<issue-number>-<slug>` from `origin/main`.
2. **Stay in scope.** Change only the files and GitHub entities the task authorizes. Update documentation that the change makes inaccurate. CLAUDE.md changes require owner approval; an existing approval of the wording is sufficient.
3. **Verify and self-review.** Use the relevant evidence in [TESTING.md](TESTING.md#verification-by-risk). Check formatting for the changed files, inspect the diff, and complete the privacy self-review in §7 when applicable. Use CI's broad offline result for the revision under review; a push or fix round alone does not require a duplicate full local run.
4. **Keep the branch current.** Fetch before review. If main has moved, merge `origin/main` rather than rebasing pushed history. Recheck the behavior affected by the merge.
5. **Push only the task branch.** Never push to main, force-push, rewrite pushed history or push to another task's branch. Check an existing PR's state before pushing. After it merges, follow-up work uses a fresh branch.
6. **Open a draft PR.** Use the PR template, start the body with `Closes #n`, identify the exec label and requirement, and report relevant evidence and limitations. Move the issue to _In review_.
7. **Review and fix.** The reviewer names the commit reviewed. Every subsequent commit, merges included, receives a bounded re-review of its changes and the required fixes before the PR becomes ready.
8. **Ready and merge.** The orchestrator marks the PR ready after review and fixes are complete. The owner merges. Cite issues and PRs rather than relying on branch SHAs surviving the merge.

**Review scope.** Required fixes address a current contract or permission violation, a correctness bug, a regression, a broken or vacuous test, or an inaccurate claim. Other suggestions are advisory or separately scoped work. Performance is a required fix when evidence shows a relevant budget is broken, not merely because an implementation differs. Re-review covers the new commits and their consequences rather than restarting the review. Reuse the implementer and reviewer sessions where practical.

**Verification in review.** Required checks must pass for the revision under review. Read CI's result, then run focused probes where they resolve a concern. Mutation testing is optional; no mutation table or spec is required for every edited test. Required integration evidence must exercise the intended checks: a passing command with those checks skipped is not sufficient. Record remaining limits rather than claiming a fake writer or canned model exercised the real boundary.

**Hooks and templates.** `make hooks` installs Ruff/Prettier pre-commit hooks and the pre-push hook that refuses changes to main. Hooks are shared across worktrees and are a tripwire, not access control; agents never bypass them with `--no-verify`. New issues follow `.github/ISSUE_TEMPLATE/`, including when filed through a CLI. PRs use `.github/pull_request_template.md`.

## 5. Integration and corpus evidence

**Real boundaries.** Writer, query, migration and persistent-identity changes need repeatable fictional checks against the affected real boundary where unit tests cannot establish the behavior. Apply `needs:live-test` when that evidence is required and report the tested commit, command, relevant checks and result. Arrange the appropriate CI or central runs early enough to inform implementation and review; repeat them when a subsequent change affects their conclusion.

**Isolated integration target.** CI runs `make test-integration` in parallel lane jobs, each for its declared share of the groups of required cases, and its `fictional-integration` job verifies their evidence together; each group gets its own fresh fictional Wikibase/WDQS stack. The same command, with no selection, runs every group locally or in a cloud session subject to §6. The dedicated lane uses separate volumes, fixed connection settings, instance-state records and locks, and stages only allowlisted repository material without archive credentials, mounts or connection defaults. Its required invocation fails if setup is unavailable or a required case fails, skips or does not run. Automatic teardown removes its disposable stacks; `make integration-down` with the same state selection recovers after a hard kill. [TESTING.md](TESTING.md#live-integration-and-the-transition) gives setup, synchronization, teardown and evidence commands.

The lane checks real bootstrap, registration, contradictory sourced writes, production query results and repeated writes. It does not claim model quality, a complete ingestion pipeline or coverage of every persistence boundary. Report the tested revision and command with the recorded source hash, image IDs and non-skipped case results; use CI's evidence artifact for the reviewed revision. A successful demonstration must precede #159 retaining the shared instance.

Additional centralized live checks may supply evidence on an explicitly disposable local target. A persistence-boundary change waits when its necessary evidence cannot be obtained; unrelated work need not wait. Test runs, mutants and development resets must not mutate retained data. The existing configured-stack live fixtures can skip when configuration or the stack is missing, so verify which checks actually ran; their zero exit status does not satisfy a required check by itself.

**Corpus evidence.** Require a whole-corpus run when risk depends on cross-document interactions or remains materially uncertain after bounded evidence, such as broad identity/source-boundary changes, an unexplained corpus regression or the readiness of an instance to be designated retained. A changed pre-write file, prompt or model alone does not impose this requirement. Small semantic acceptance checks and bounded observed model outputs are permitted alongside corpus review.

Changes and corpus runs follow the order of the evidence the changes need:

- **Order by evidence.** The stages of a whole-corpus scratch run on the designated disposable instance are each run on main, at their turn: extraction and critique first (the document stages, up to the barrier), then clustering, then the write side. Every planned change that needs no evidence from a corpus run merges before the first turn, whatever stage it affects, so that each turn's model calls are made once, for every change that does not need that turn's evidence. A change that needs evidence from a turn, and from no later one, merges before the next turn. A change that needs evidence from the last turn, or that the owner files from a walk of the views, merges before the first increment onto the retained instance, which counts as the next run. A stage that has run, and that no planned change alters, is not run again.
- **New capabilities.** Every change to existing functionality, and every new capability that a turn needs or runs, merges before the first turn unless it depends on corpus evidence. A new capability that serves only review or a retained instance, and anything waiting on it, merges before the first increment instead.
- **Owner decisions and late filings.** An owner decision that a change due before the first turn waits on, before its PR or at its merge, is a precondition of that turn. A change that needs no corpus evidence and is filed after a turn has started merges before the next turn that has not started.
- **Evidence after merge.** Whole-corpus evidence is read after merge and is not a condition of merge. A local check on real data before merge, such as a `yizkr scratch estimate` on a PR's branch, is not evidence from a corpus run. A run's verdict covers every change merged since its baseline and attributes counts to changes where it can. A regression it shows is fixed by a follow-up change, after which only what that change affects is run again. Nothing is repaired in the disposable graph. Each turn stops where the next begins, the first at the barrier, so a regression found in extraction is fixed before clustering reads it.
- **Gated follow-ups.** A change gated on one turn's evidence is linked natively as a blocker of the next turn's issue, which after the last turn is the first increment's. It is never linked as blocked by the issue of the turn whose evidence it needs: the issue of each turn before the last stays open until its follow-ups have been run again, so that link would deadlock.
- **The one exception** to evidence after merge is a change to the clustering settings (`src/yizkr/pipeline/clustering.yaml`): its scratch diff and the owner's sign-off come before merge, so it is gated on a clustering run.

When whole-corpus evidence is needed:

1. A local session records the reason, affected stages, tested revision and baseline. The tested revision of each turn is a commit of main, and the run covers every change merged since its baseline; the session lists those changes and records each turn's commit.
2. Run the affected stages and necessary downstream work, reusing compatible model responses. Stop before writes when graph effects are irrelevant. Any write-side run uses an explicitly disposable target; retaining another dataset does not authorize resetting it.
3. Generate `yizkr scratch report <run>` and `yizkr scratch diff <baseline> <run>`. Review using [RUN_DIFF.md](RUN_DIFF.md). Detailed reports and diffs remain local-only.
4. Post only the aggregate report, diff summary and verdict, on the run's own issue (kind `ingestion-pass`; a run taken in turns has one for each turn), which lists for each change the run covers what that change asked to be read. File the follow-ups the verdict calls for and link them as gated follow-ups are linked (above). Correct pipeline regressions in code and regenerate affected outputs; do not conceal them by repairing the disposable graph.

For a change to the clustering settings, the candidate is the PR's head, and the verdict and the owner's sign-off go on the PR before merge.

Use _Needs local verify_ only while a PR awaits local-only evidence that is a condition of its merge: a `needs:live-test` check that only a local session can run on a disposable target, the scratch diff of a clustering-settings change, or a `yizkr scratch estimate` that the issue's acceptance asks a local session for before merge, which makes no model call and writes nothing. Cloud sessions may supply evidence from permitted fictional fixtures, but never read corpus reports to supply the local review.

## 6. The data boundary

A _local session_ runs on the owner's machine and may read authorized private data. A _cloud session_ sees repository material and, under the exception below, an isolated fictional test instance.

**Local-only data.** Only local sessions read these; never copy their contents into the repository, GitHub or a cloud session:

- The corpus in `import/` or the configured `YIZKR_CORPUS_DIR`.
- Private runtime state in `var/` and `bundle/`: caches, model responses and transcripts, runs, document views, status pages, detailed reports/diffs, review sheets, galleries and plan state. Only an aggregate report and diff summary may leave the machine, subject to §7.
- `~/yizkr-private/`, private archives, audit inventories and experiment outputs, backups and the exclusion list.
- Archive or corpus-run instance records, including `~/.local/state/yizkr/instances` or `$YIZKR_INSTANCE_STATE`, retained-state markers, connection details and reset backups.
- Archive and corpus-derived graphs, query services, volumes and dumps.

**Fictional-instance exception.** An isolated test instance populated exclusively from repository fictional fixtures may run in a cloud session under the existing dispatch and connection controls. Its state and outputs must remain separate from archive and corpus-run state. It must not inherit archive credentials, mounts or connection defaults. This exception does not permit a cloud session to inspect a real development graph because a particular test writes fictional rows into it.

**Model calls on corpus content.** A mandate to work on the resolution of an issue that requires model calls is itself the owner's authorization for those model calls, including calls that send corpus content to a model; no separate authorization is requested or recorded. The mandate is the owner's instruction to work on that issue. Work that sends corpus content to a model is done only by a local session that the owner has started or instructed for that work, directly or through the session that launches it; an issue's filing, labels, closed blockers and Ready status are not that instruction. The authorization covers the calls that the issue's resolution requires, through the engine and models that the pipeline is configured to use; a further run or experiment that the issue does not ask for is not covered. A mandate does not relax the rest of this section: only local sessions read corpus content, and exclusions fail closed. It authorizes no retention, publication or disclosure to anyone else ([CONTRACT.md](CONTRACT.md#human-authority-and-privacy)). Sending personal data to a model in any other case requires the owner's separate authorization.

**Cloud-dispatch gate.** The cloud-dispatch gate, #34, has been closed since 2026-09-28, so `exec:cloud-agent-ok` issues may be dispatched to cloud sessions under §3. A new `exec:cloud-agent-ok` issue links to #34 directly or through a blocker already gated by it. This edge does not block local work. GitHub allows an issue at most 100 blocking relations, so the link to #34 may be removed from an issue once it is closed.

**Exclusions fail closed.** Never register, transcribe, extract or send an excluded document to a model. Ingestion entry points use the shared exclusion check; production and extract-all modes refuse missing exclusion configuration. Do not bypass that refusal. The owner maintains the list outside the repository. If a document appears to require exclusion, stop and report it rather than ingesting it to investigate.

## 7. Real data in anything that leaves the machine

Examples in code, prompts, tests, documentation, commit messages and GitHub text come from [EXAMPLES.md](EXAMPLES.md) and the fictional fixtures. Never partially anonymize real family data. Add a missing fictional pattern to the example universe before using it.

Never quote, paraphrase or identify corpus content outside the private area. In GitHub text, cite people by QID; artifacts by QID, a slug containing no personal name, or SHA-1 prefix plus a generic descriptor. Give metrics as aggregates, not rows about one person or document. Do not include real names or dates of family members.

A session that has handled real data re-reads the entire commit range it will push, including messages, and every issue, PR and comment text it will post. Confirm that none exposes corpus content or internal planning codes, and record that check in the PR or report. Review aggregate reports for the same boundary.

If private data appears in an unpushed commit, remove it before pushing. If it has been pushed or posted, stop and tell the owner. Do not force-push, delete or edit it yourself: removing it from revision history is an owner action.

## 8. Current documentation

Repository documentation describes the current contract, implemented behavior, active limitations and the rationale needed to understand them. Architectural changes update the relevant current documents; they do not require a new ADR or a supersession history. Historical discussion belongs in Git history, issues and PRs.

Document active compatibility paths and migrations while supported. Deprecated material may remain temporarily only with an open removal TODO naming its issue and a concrete removal condition. Update affected links when removing it. A separately tracked documentation cleanup does not block an unrelated bounded fix.

## 9. The owner's attention

Group owner actions into Project touchpoints with time estimates. A report or PR lists all required owner decisions and commands in one place. Existing authorization persists; do not ask again for an action the owner has already approved.

## 10. Scaffolding scripts

Scripts that create or edit labels, milestones, Project fields or issues must be safe to rerun. Pause at least one second between GitHub mutations, keep a resumable checkpoint after each step, and review every outgoing title and body for private data.
