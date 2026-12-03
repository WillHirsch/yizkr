# The run manifest (`run.json`)

Every run directory holds a `run.json`: the run manifest. It says what shaped the run, in enough detail for a later tool to tell two runs apart by their configuration, and it plans the documents the run takes through its stages. `yizkr stages state`, the scratch driver, the live monitor ([docs/MONITOR.md](MONITOR.md)), the call estimate (`yizkr scratch estimate`, docs/runbooks/scratch-run.md), the run report (`yizkr scratch report`, [docs/RUN_REPORT.md](RUN_REPORT.md)) and the run-to-run diff (`yizkr scratch diff`, [docs/RUN_DIFF.md](RUN_DIFF.md)) read it; `yizkr stages manifest <run dir>` prints it for a person.

The other files of the run directory (`events.jsonl`, `alerts.jsonl`, `control.jsonl`) and the LLM cache are described in [`docs/LLM_CACHE.md`](LLM_CACHE.md). ADR-0025 and [the views and cache guide](LLM_CACHE.md) give the reasons for both.

Code: `yizkr.pipeline.rundir` stores manifests and checks settings; `yizkr.pipeline.scratch` records scratch configuration and invocation outcomes; `yizkr.pipeline.run_resources` records the model clients actually used.

## What it records, and what it never does

The manifest records settings, hashes and paths:

- the mode (`scratch run`) and project stage (`development`); reviewed increments onto a retained instance remain separate work under #876 and #158;
- the engine, and the claude CLI version the pass is pinned to;
- for each role the engine is called in (`transcribe`, `extract`, `critique`): the model the run configures, the effort, the epoch and whether the run refreshes it, and, once the role's engine client has started, what that client applies: its model, its effort, its configuration hash (`config_hash`, `yizkr.pipeline.llm`) and its model identifier;
- the LLM cache's absolute path, or `null` when the run has no cache;
- the corpus folder, and the never-ingest list's file and hash;
- the code version: the package version, the git commit, whether the checkout differs from it in tracked files, in untracked files that can change behaviour or in ignored code or prompts under `src/` and `scripts/`, and a SHA-256 digest of those differences;
- the run's other configuration (language, concurrency, refresh and explicit slide-vision selections);
- the planned documents;
- when the run and each of its invocations started and ended, and how each invocation ended.

It never records a prompt, the engine's system prompt, any document content, an entry of the never-ingest list, or the code difference itself; only their hashes, where a hash is useful. The system prompt the engine appends reaches the manifest only through the configuration hash, which covers it among the CLI's other arguments.

`run.json` still lives in the run directory under `var/`, and it names local paths (the corpus folder, the never-ingest list, the cache) and the files of the corpus. It is local-only data, like everything else in `var/` (docs/AGENT_PROTOCOL.md §6). Only aggregates from it may leave the machine.

## When it is written

`run.json` is replaced atomically on every write, so a reader sees it whole or not at all.

1. **When an invocation starts.** Every invocation of the run directory (each scratch resume, for example) merges its settings and plan into the manifest, appends itself to `invocations`, writes the start marker to `control.jsonl`, and emits `run-start`. The run keeps its `run_id` and its first `started_at`.
2. **When a role's engine client starts.** Engine clients start lazily, inside the first stage that calls them, so an engine that cannot start fails that stage. When one starts, its role's `client` and the engine's `cli_version` are recorded. A role whose views all stand in an invocation starts no client, and its `client` stays `null`.
3. **When the invocation ends.** Its `ended_at` and `outcome` are recorded (below), and so is the run's `ended_at`. Then the event that closes the invocation's events (`run-end`, or `run-interrupted` for Ctrl-C) gives the same `outcome` and `reason`, however the invocation ended, a paused pass included (docs/LLM_CACHE.md).

A model named by an alias is refused before anything is written (below).

## One run, several invocations

The manifest describes the run **as its latest invocation ran it**.

**Every run keeps its settings.** Once a run has started, an invocation must ask for the settings the run recorded, or it is refused with `RunSettingsConflict` before anything is written or called. The refusal lists each setting that differs, with the recorded value and the one asked for, and says what to do: invoke the run again with its settings, or start a new run in a new run directory (the LLM cache answers every call the change leaves the same). The recorded clients and CLI version are kept across invocations. A client that runs another claude CLI version than the one recorded, or applies another model, effort or configuration hash than the one recorded for its role, is refused the same way when it starts, before its first call. The likeliest such refusal is a CLI that updated itself between invocations, as the claude CLI does while other Claude Code sessions share the machine. The refusal then lists `engine.cli_version` first (a client's configuration hash covers the CLI version, so a role's recorded hash differs too) and says what to do: install the recorded version, keep auto-update off (`DISABLE_AUTOUPDATER=1`) and invoke the run again, or start a new run on the new version, none of whose calls the LLM cache answers from this run's, since its keys name the CLI version. A CLI that changes while an invocation runs is the engine's own pin's to catch: it pauses the pass (`CliVersionMismatch`, a `PassPaused`). `RunSettingsConflict`, like a paused pass, is no document's failure: it stops the invocation.

The settings a run keeps are `mode`, `project_stage`, `engine`, `roles`, `corpus`, `code` and `config`, with these exceptions, which may change between its invocations:

| May change | Why |
| --- | --- |
| `roles.*.refresh`, `config.refresh` | A refresh belongs to its invocation ([controls](LLM_CACHE.md#controls)) |
| `config.chunk_concurrency`, `config.extract_concurrency` | How many calls run at once shapes pacing, not what is made |
| `engine.cli_version`, `roles.*.client` | What the engine applies is checked when a client starts |
| `cache` | The cache only saves engine calls ([the LLM cache](LLM_CACHE.md)) |

A `run.json` written before format 1 lacks these settings, so a run refuses to resume from one.

When selected PPTX vision is requested, `config.slide_vision` records the normalized map from original source SHA-1 to explicit sorted physical `positions` or `mode: "layout"`, with renderer `settings`. The layout policy's effective positions and reasons belong to the transcription's process provenance; they are not a new user selection. A supported mixed slide uses the same selection and records its native-block arrangement in page provenance; no image-owner selection is added. Selection-file and render-workspace paths are not part of this configuration. Resume must supply the same values; changing a selection requires a new run. An unselected run omits the field. See the [selection-file format and reuse rules](SOURCE_READING.md#pptx-selected-slide-vision).

**A scratch run past its barrier.** A scratch run keeps its code with one exception, so that a corpus stage registered after the run reached its barrier can still run on it. When every document has ended its per-document stages in the run's events, all of them done or failed, or one failed (the stages after a failed one are never dispatched), and the code is the only setting an invocation changes, the invocation goes past the barrier alone: it dispatches no document's stage, and runs the corpus stages over the views as they are. The run's `code` stays the code the documents' stages ran on, and the invocation records its own under `scratch.code`, with `scratch.past_barrier_only`. Such an invocation refuses `--refresh`, which would make views again. With any other setting changed, or a document's stage still to run, a change of code is refused as any other change is: start a new run, whose fresh state directories make every view again with the new code, the LLM cache answering every call the change leaves the same.

## Model ids, never aliases

A run refuses to start when its configuration names a model by an alias: the extraction model (`--extract-model`) or the run's main model (`$YIZKR_LLM_MODEL`, which serves every role without a model of its own). An alias lets the engine choose the model, and neither the manifest nor the LLM cache's keys could then say which model answered. The scratch command exits with the reason, naming the setting, the roles it serves and what to configure instead.

A name is an alias when it asks for the latest model (it ends in `-latest`) or names no version at all (the claude CLI's `sonnet`, `opus`, `haiku`, `default` and the like), once a context-window selector such as `[1m]` is set aside. A full model id names its version: `claude-sonnet-5`, `claude-opus-5-5`, `claude-haiku-4-5-20251001`.

Two cases pass the check and stay visible elsewhere:

- **No model at all.** The engine then runs its own default. The run records the role's `model` as `null`, and the LLM cache warns once per role that its keys name no model (docs/LLM_CACHE.md, Keys). A scratch run, whose answers later runs reuse, refuses this too: its preflight asks every role for a model.
- **An undated name of a model that also has dated snapshots.** Its form cannot tell it from a full id.

In either case, the model each call ran on is in its `call` event and its cache entry, as the call's stream reported it (docs/LLM_CACHE.md), and the `model-mismatch` anomaly check compares it with the one the manifest names for the role (docs/ANOMALIES.md): an undated name that a call's stream reports running on a dated snapshot raises it. A role the manifest names no model for has none to compare with: the model its first call ran on, the one the engine resolved, stands for it.

## Format 1

A reader checks `format`. A later format may add fields; a reader that meets fields it does not know ignores them. Fields a reader needs and does not find are absent because the manifest was written by an earlier version of the code: `run.json` files from before format 1 hold only `run_id`, `mode`, `cache`, `config` and `documents`.

| Field | What it holds |
| --- | --- |
| `format` | `1` |
| `run_id` | Set at the first invocation and kept: `<UTC time>-<6 hex digits>`. A scratch run's is its directory's name, and its hex digits give the microsecond it started; when the clock reads at or before the latest run id already in the runs directory (a clock set back), the id is the first after that one instead, so that runs always sort as they were started. A run refuses to start, naming the entry, when an entry in the runs directory is named like a run id that no id sorts after (the last microsecond of the year 9999, or past it) |
| `mode` | What wrote the manifest: `scratch run` |
| `project_stage` | `development`, the only value a run records; the report also knows `kept` (ADR-0024 §7, ADR-0025 §6) |
| `engine` | `{name, cli_version}`: `claude-code` or `anthropic`, or `borrowed` for a run whose caller lends it its engine clients, as `SourceIngestion.prepare` does, so that it makes no engine; the claude CLI version the pass is pinned to, once a claude-code client started in the invocation (`null` otherwise, and for the API engine) |
| `roles` | Per role (`transcribe`, `extract`, `critique`), see below |
| `cache` | The configured LLM cache's absolute path; deterministic-only invocations need not open it. `null` for a run with borrowed engines and no cache |
| `corpus` | `{folder, exclusions}`: the corpus folder's absolute path; the never-ingest list as `{file, sha256}`, see below |
| `code` | `{version, commit, dirty, diff_sha256}`, see below |
| `config` | Declared generation settings: engine, language, fallback language, efforts, extraction model, refresh, role epochs, chunk concurrency and optional `slide_vision` source selections |
| `pacing` | A scratch run's: the engine's pacing, as the latest invocation ran it (not a setting it keeps): `reserve`, the share of each usage window left to development sessions (`$YIZKR_CLAUDE_RESERVE`), and `max_wait`, the longest a call waits for the subscription, in seconds (`$YIZKR_CLAUDE_MAX_WAIT`); `null` for the API engine and for a borrowed engine |
| `scratch` | A scratch run's latest invocation (not a setting it keeps): `until` (the stage it was asked to stop after, or `null`), `canaries` (the SHA-1s of the documents that went first, and of the first excerpt of the invocation, added as it is found), `corpus_stages` (the names of those registered, which the live monitor lists with `until` as the corpus stages the invocation is to run), `past_barrier_only` and, when it is true, `code` (the invocation's own code, see above), and `complete` (whether it went through every stage there is, which `yizkr scratch run` reads to resume the latest run or start a new one) |
| `documents` | One entry per planned document, `{sha1, file, kind, stages}`: its media SHA-1, its file name, its slice (`text`, `media`, `pdf`, `presentation`, `gedcom`, `excerpt`) and the stages planned for it. An excerpt is an eligible independent PDF/PPTX image with a retained document reading, including an illegible reading; readings whose pages are all blank or not document pages produce no excerpt. Size, page coverage and visible placement do not determine source ownership ([container sources](ARTIFACTS.md#container-sources)). It is added as its container's transcription finds it, under its bound owner's SHA-1; an invocation plans the excerpts its directories hold from its start. A document whose source or `state.json` cannot be read is not planned; a `document-failed` event names it (docs/LLM_CACHE.md) |
| `started_at` | When the first invocation started (UTC, ISO 8601, to the second) |
| `ended_at` | When the latest invocation ended; `null` while it runs, or when it was killed |
| `invocations` | One entry per invocation, in order, see below |

**`roles.<role>`:**

| Field | What it holds |
| --- | --- |
| `model` | The model the run configures for the role, the key's `model` component in docs/LLM_CACHE.md: the role's own (`--extract-model` for `extract`), else `$YIZKR_LLM_MODEL`; `null` when neither names one and the engine picks its default, and for a borrowed engine, whose model is its caller's |
| `effort` | The reasoning effort the run asks for (`--extract-effort` for `transcribe` and `extract`, `--review-effort` for `critique`). The API engine takes none; `client.effort` says what was applied |
| `epoch` | The role's programmatically configured cache epoch, 0 by default |
| `refresh` | Whether the invocation makes the role's views again (`--refresh`) |
| `client` | What the role's engine client applies, once it started in the invocation, else `null`: `model` (the model its calls name; for the API engine without a configured model, its default), `effort`, `config_hash` and `model_identifier` (for claude-code, `claude-code/<CLI version>:<model>`) |

**`corpus.exclusions`:** `file` is the list's absolute path (`null` for a list given in code). `sha256` is the SHA-256 of the canonical JSON of `{"sha1s": [...], "patterns": [...]}`, each sorted, with patterns case-folded as the list matches them. Two lists that exclude the same hash the same whatever their comments, blank lines and order. The entries are not recorded. `corpus.exclusions` is `null` for a run without a list, which scratch execution refuses.

**`code`:** `version` is the package version. `commit` is `git rev-parse HEAD` of the checkout the package runs from. `dirty` says whether the checkout differs from that commit, counting three kinds of difference: tracked differences (`git diff HEAD`); untracked files that can change behaviour, which are any untracked file under `src/` or `scripts/`, an untracked file anywhere with a code, configuration, query or template suffix such as `.py`, `.sh`, `.yaml`, `.json`, `.rq` or `.html` (untracked tests included), and top-level build files such as `Makefile`, `Dockerfile`, `uv.lock` and `requirements*.txt`; and ignored files under `src/` and `scripts/` with those suffixes or names, or prompt text (`.md` or `.txt` in a `prompts` folder), but not bytecode (`.pyc`, `.pyo` or anything in `__pycache__`). Untracked prose elsewhere and ignored runtime files do not count. `diff_sha256` is a SHA-256 digest of those differences, so two runs of one commit with different edits tell apart, and it is `null` when the tree is clean. Neither the paths nor the contents of the differences are recorded. Outside a git checkout, or without git, `commit` and `dirty` are `null`. Once the commit has been read, an inspection that fails leaves `dirty` and `diff_sha256` `null`, never `false`: an unavailable observation is not a clean one. The code version `run.json` records is measured once per process; the check before a retained operation (`core.instance.require_clean_code`) observes it afresh ([Admission and limits](RUN_PROVENANCE.md#admission-and-limits)).

**`invocations[]`:**

| Field | What it holds |
| --- | --- |
| `invocation` | The invocation's id, which every event it emits carries |
| `started_at`, `ended_at` | Its start and end; `ended_at` stays `null` while it runs, or if it was killed |
| `owner` | Process identity captured at start: `format: 1`, host, boot ID, PID namespace, PID and process start ticks. It is `null` when identity cannot be captured and absent in older manifests; it is operational metadata, not an execution lock |
| `outcome` | `finished` (it went through its documents, whatever their statuses, and no request for the whole run held any of them), `stopped` (explicit programmatic cancellation, or a control request for the whole run stopped it: before a document, or by holding a stage of one, the last document's included; a request for one stage or kind holds documents at it, and the invocation still finishes; in a scratch run, whose barrier waits for every document, a request that aborts a stage or kind stops the invocation too, once nothing else is left to do), `interrupted` (Ctrl-C), `paused` (the pass paused, `PassPaused`: the claude CLI changed while the invocation ran, say, or a subscription limit would hold a call longer than the engine waits, `UsageLimitReached`, whose call event gives the time the run can go on; docs/LLM_CACHE.md, Subscription limits), `refused` (`RunSettingsConflict`: other settings than the run recorded, a claude CLI updated since it recorded its version included) or `failed` (another error escaped it, or a scratch run's corpus stage failed); `null` while it runs |
| `reason` | When it did not finish: the control request that stopped it (`run aborted`, `run paused`; in a scratch run, the slices whose aborts held it, such as `kind:media aborted`), or the name of the exception, never its message, which may quote a document |

Status readers verify an unfinished invocation's owner against Linux `/proc`. The boot, host and PID namespace must match before its PID is inspected; start ticks distinguish a reused PID from the original process. An absent or exited process makes unfinished work interrupted. Foreign or inaccessible context, unsupported platforms and missing or malformed identity make it unknown, never evidence that a process is still active. Recorded ends and outcomes remain authoritative. Observation changes no manifest or event, invents no termination timestamp, and grants no permission to resume around the existing execution locks. A fresh invocation records its own identity and preserves earlier entries.

## An example

With placeholder paths and hashes:

```json
{
  "format": 1,
  "run_id": "20260927T101500Z-1a2b3c",
  "mode": "scratch run",
  "project_stage": "development",
  "engine": {"name": "claude-code", "cli_version": "2.1.0"},
  "roles": {
    "transcribe": {"model": "claude-opus-5-5", "effort": "low", "epoch": 0,
                   "refresh": false, "client": null},
    "extract": {"model": "claude-sonnet-5", "effort": "low", "epoch": 0,
                "refresh": false,
                "client": {"model": "claude-sonnet-5", "effort": "low",
                           "config_hash": "<sha256>",
                           "model_identifier": "claude-code/2.1.0:claude-sonnet-5"}},
    "critique": {"model": "claude-opus-5-5", "effort": "high", "epoch": 0,
                 "refresh": false,
                 "client": {"model": "claude-opus-5-5", "effort": "high",
                            "config_hash": "<sha256>",
                            "model_identifier": "claude-code/2.1.0:claude-opus-5-5"}}
  },
  "cache": "/home/<user>/yizkr/var/llm-cache",
  "corpus": {"folder": "/home/<user>/corpus",
             "exclusions": {"file": "/home/<user>/never-ingest.txt",
                            "sha256": "<sha256>"}},
  "code": {"version": "0.1.0", "commit": "<40 hex digits>", "dirty": false,
           "diff_sha256": null},
  "config": {"engine": "claude-code", "language": "auto", "...": "..."},
  "documents": [{"sha1": "<40 hex digits>", "file": "letter.txt",
                 "kind": "text",
                 "stages": ["transcription", "extraction", "critique"]}],
  "started_at": "2026-09-27T10:15:00+00:00",
  "ended_at": "2026-09-27T10:42:10+00:00",
  "invocations": [
    {"invocation": "<12 hex digits>", "started_at": "2026-09-27T10:15:00+00:00",
     "ended_at": "2026-09-27T10:42:10+00:00", "outcome": "finished"}
  ]
}
```

`yizkr stages manifest <run dir>` prints the same run one setting per line, showing each role's client where it started and the configuration otherwise.

## Operational limits

Scheduling of reviewed increments onto a retained instance remains under #876 and #158. Scratch pacing records subscription reserve and maximum-wait settings, which affect when calls run rather than their content. A usage-credit notice stops dispatch after it arrives; already-active calls may have used credits. Disable extra usage on the account to prevent that spending, and confirm its state before restarting a run paused for credits.
