# Architecture and workflow diagrams

These diagrams describe the implemented system. Each has at most ten nodes; the overview abstracts subsystems that the later diagrams and the [pipeline guide](../src/yizkr/pipeline/README.md) expand. Arrows show data flow or processing order unless labelled otherwise.

The [current contract](CONTRACT.md) defines approved outcomes and lifecycle policy; the [ingestion contract](INGESTION_CONTRACT.md) defines target source, identity and stage boundaries. These diagrams show current code, including shared document operations, its writer tied to one identity map and its disposable scratch path. The target is one writer for both modes: the assignment writer, the only writer of retained data, also serves scratch runs in an unreviewed mode, and the map-bound writer is retired ([#822](https://github.com/WillHirsch/yizkr/issues/822)). Recorded graph matching, protected identity additions and the [one-source lifecycle](SOURCE_INGESTION.md) provide the bounded retained path described below.

## System overview

The `yizkr` Python CLI coordinates ingestion, model bootstrap and presentation. Wikibase is the system of record for assertions; document views, proposal batches and model responses are resumable runtime files.

```mermaid
flowchart LR
    sources["Source files"] --> pipeline["Ingestion pipeline<br/>CLI and runtime files"]
    pipeline <-->|model calls and responses| engine["Configured LLM engine"]
    pipeline -->|review sheets| curator["Human reviewer"]
    curator -->|reviewed decisions| pipeline
    pipeline -->|referenced statements and media| wiki["Wikibase"]
    wiki -->|asynchronous RDF updates| query["WDQS query index"]
    query -->|SPARQL results| views["Query UI and private static site"]
    views --> reader["Archive reader"]
```

The review branch applies to reviewed ingestion. Development scratch runs follow the separate [scratch workflow](#whole-corpus-scratch-runs) below. A configured external LLM engine is the explicit opt-in path for sending source content to a model. Face inference runs locally.

The [model manifest](../src/yizkr/model/manifest.yaml) supplies vocabulary keys. [Bootstrap](../src/yizkr/model/README.md) creates their Wikibase properties and items and records the instance's ID mapping on a wiki page; writers and query templates use that mapping. Vocabulary reads check the mapped IDs against their manifest labels, falling back to a full label read when the mapping is missing or disagrees. Local P/Q IDs are not hard-coded into the repository.

## Deployed storage and query services

This expands the Wikibase and WDQS boxes above into the core service paths. WDQS and Elasticsearch are derived indexes; the database and uploaded media hold the underlying wiki content.

```mermaid
flowchart LR
    client["Browser or yizkr CLI"] --> proxy["Traefik"]
    proxy -->|wiki pages and API| wiki["Wikibase / MediaWiki"]
    proxy -->|read-only SPARQL| query["WDQS / Blazegraph"]
    wiki --> database[("MariaDB")]
    wiki --> media[("Uploaded media volume")]
    wiki --> search["Elasticsearch"]
    jobs["MediaWiki jobrunner"] -->|background jobs| wiki
    wiki -->|RDF and recent changes| updater["WDQS updater"]
    updater -->|asynchronous index updates| query
```

Traefik also routes to the bundled WDQS frontend and QuickStatements, omitted here to keep the core paths readable. The query service can lag behind wiki writes. The base Compose stack serves HTTP; the HTTPS and containerised CLI configurations are separate overlays.

Implementation: [Compose services](../deploy/docker-compose.yml), [proxy routes](../deploy/config/traefik-dynamic.yml) and the [deployment runbook](../deploy/README.md).

## Source and process provenance

This is the structure of a machine-written statement. Source and process provenance occupy separate reference blocks; a statement can accumulate several blocks of either kind. Qualifiers record the context or uncertainty asserted by the source.

```mermaid
flowchart LR
    entity["Subject entity"] --> statement["Statement<br/>normal rank by default"]
    statement --> value["Property value"]
    statement --> qualifiers["Qualifiers<br/>dates, uncertainty, context"]
    statement --> source["Source reference<br/>located passage, page or region"]
    source --> artifact["Source artifact"]
    statement --> process["Process reference<br/>optional judgement category and note"]
    process --> run["Extraction or detection run"]
```

Different values or qualifiers remain separate statements. Repeated property/value/qualifier combinations can collect additional provenance. No preferred value is required: contradictory source-attributed values are a supported resting state. Curator-corrected claims retain source attribution without an extraction-run reference.

A citation is a passage read where it stands in the source, with its locator and language. A machine judgement note belongs in the process reference. When a document explicitly says its text was prepared with machine assistance, the pipeline marks the applicable claims and cites that statement in an additional source block; it does not infer the marker from how the text reads.

Before writing, the writer resolves each source's media SHA-1 to its registered artifact item; a page is cited through its parent artifact and page locator. In the map-bound writer, entity mentions resolve through the run's identity map rather than by label alone; the assignment writer resolves them through accepted assignments ([reviewed historical claims](IDENTITY_REVIEW.md#apply-reviewed-historical-claims)). The [clustering diagram](../src/yizkr/pipeline/README.md#corpus-clustering-clusteringpy-the-scratch-runs-identity-map) shows how the map is made.

Extraction and GEDCOM record births and deaths as statements on the person, including an unknown-valued death date when the source gives no date. Documents can also assert facts about themselves, placed media, and documents they record or mention. See [birth and death assertions](LIFE_EVENTS.md#birth-and-death-assertions-adr-0040) and [claims about artifacts](ARTIFACTS.md#claims-about-artifacts-adr-0039).

Implementation: [claim contract](../src/yizkr/claims.py), [claim statements](../src/yizkr/pipeline/claim_statements.py), [writer](../src/yizkr/pipeline/writer.py) and [modeling conventions](MODELING.md).

[Run provenance](RUN_PROVENANCE.md) describes the structured stage metadata on run items and their immutable off-graph records. Recorded producer identity survives saved-product and place-review reuse; current write preparation and human review remain distinct. The run's existing creation binding is preserved when metadata is enriched.

## Reviewed ingestion

The [one-source lifecycle](SOURCE_INGESTION.md) takes one source's complete products without graph access, then requires explicit source registration, identity choices and separate historical-claim approval. Its registration, identity and claim phases depend on one products interface (`source_ingestion.ReviewedProducts`): the source artifact and SHA-256, the reading, the batch, the warnings shown at claim review (extraction attention, critique attention and findings) and a content digest, which registration pins. The products are always a run's saved views of the source, and each phase loads them again through `document_products.load_document_products`, which rechecks current source bytes and exclusions. For a plain-text source, `prepare()` is a thin wrapper over the shared document stages: it runs the scratch driver over that source alone to the critique, in the workspace, borrowing the caller's model clients in place of the engines the driver would make, and admits the views that run saves. Given an explicit document directory, the lifecycle admits the complete saved views of one text or standalone-image document and runs no stage. Admission checks the saved products' own consistency (source bytes, exclusions, every stage recorded complete, each view made from the views it names) and does not recompute freshness against current code. Reopening a workspace admits its complete views without starting the driver, independently of model-response caching. Local products remain separate from the shared review store and server registry, which own consent and graph correspondence.

A new stage or reading route of an admitted kind needs no change to this path's workflow or loader, but the run must save what admission checks. Besides declaring the stage in `stage_planning.STAGES`, its step in the scratch driver must publish its view and record it in `derivations.json`, record a typed result (status and dependencies) under `detail.stage_results` in `state.json` and give its attention reasons, as the transcription, extraction and critique steps do; the driver's per-stage dispatch and its set of stages with typed results must name it too. The shared per-document execution does not record these by itself. Admission then requires that result complete and that view made from the views it names. The [guide](SOURCE_INGESTION.md#for-stage-authors) gives the details. Output that review must show reaches it only through the products interface. A container kind, whose placed images are separate owners, needs registration of several owners before it can be admitted.

The [reviewed assignment write route](IDENTITY_REVIEW.md#apply-reviewed-historical-claims) applies selected approved claims using verified assignments and source-support receipts. [Recorded graph matching](IDENTITY_REVIEW.md#record-graph-context-and-inspect-later-cohort-matches) supplies read-only candidate evidence for identity choices; [protected cohort application](IDENTITY_REVIEW.md#apply-later-cohort-identity-additions) refreshes relevant graph context under server exclusion before accepting identities. The current orchestration supports one supplied text source or standalone image; retained orchestration of containers and GEDCOM remains separate work: containers and the images they place ([#854](https://github.com/WillHirsch/yizkr/issues/854)), structured sources ([#859](https://github.com/WillHirsch/yizkr/issues/859), [#878](https://github.com/WillHirsch/yizkr/issues/878)) and many sources ([#876](https://github.com/WillHirsch/yizkr/issues/876)).

The [pipeline guide](../src/yizkr/pipeline/README.md) describes the shared document operations and standalone CLI adapters. Map-bound writes retain their one-map and retained-state guards. As policy, the assignment-aware route is the only writer of historical claims on a retained instance, and the map-bound writer is retired once scratch runs use the assignment writer ([#822](https://github.com/WillHirsch/yizkr/issues/822)).

## Item creation and interrupted-write recovery

The shared [creation registry](../src/yizkr/core/write_recovery.py) stores its authority in immutable MediaWiki pages under `Project:Yizkr write recovery/`. Before creating an item, it reserves an operation intent with an opaque entity ID, deployment ID, generation and initial-payload digest. A create-only dispatch page permits one creation attempt across independent clients. The initial item revision carries the intent marker in its edit summary; a receipt binds the entity ID to that QID and creation revision. Labels and descriptions are display text, never recovery evidence.

```mermaid
flowchart LR
    operation["Source / fragment / cluster / run operation"] --> intent["Immutable intent<br/>entity ID + initial-payload digest"]
    generation["Deployment + generation"] --> intent
    intent --> dispatch["Create-only dispatch reservation"]
    dispatch --> item["Item + marked creation revision"]
    item --> receipt["Immutable QID / revision receipt"]
    intent --> recovery["Resume: authoritative revision checks"]
    item --> recovery
    recovery -->|one verified effect| receipt
    recovery -->|missing / ambiguous / incompatible| blocked["Refuse affected operation"]
```

Registration, page fragments, extracted entities and process-run items use this registry. A stopped write can recover the original item after a curator edits its label or description, then finish missing self-references or claims. Recovery reads authoritative wiki pages and revisions, without relying on WDQS freshness. An existing dispatch with no visible creation is uncertain, even if a request might never have reached the server: another creation is refused. Multiple matches, hidden or edited evidence, incompatible records and generation changes also refuse recovery.

Updates to existing items send the read revision as `baserevid` and disable automatic request retries. A conflict or uncertain response stops affected work for rereading and reconciliation. This protects individual updates; it does not serialize a whole batch or make it atomic. Completed effects remain, and cancellation after dispatch does not prove that nothing was written.

The generation can initialize on an empty or vocabulary-only graph, where the smoke-test marker item, which `yizkr smoke-test` writes as the last step of a scratch reset, does not count. The check reads the entity data of each item outside the vocabulary, where any property refuses, and recognises the marker by its whole content, its English label and description and nothing else, so an item that ingestion wrote cannot pass for one. An existing ingested graph without that authority is disposable and is rebuilt, and matching display terms cannot supply the authority. The verified migration, which binds only map-written mentions whose clusters already have creation receipts, is deprecated until [#860](https://github.com/WillHirsch/yizkr/issues/860) removes it. The same registry also indexes verified bindings by entity ID and accepts reviewed assignment deltas through one immutable successor page per append. Its creation receipts retain their original meaning; binding and assignment revisions are separate records. [Assignment acceptance](IDENTITY_REVIEW.md#accept-assignments-to-existing-entities) pins current review evidence, preserves durable negative constraints and detects competing appends. [Verified migration and identity provenance](IDENTITY_REVIEW.md#migrate-an-existing-map-and-expose-its-provenance), deprecated until [#860](https://github.com/WillHirsch/yizkr/issues/860) removes the migration, connect explicitly reviewed current occurrences to original bindings, preserve available map methods and publish separate human confirmation references on existing kind statements. A migration receipt establishes accepted assignments; graph projection is a separately retryable operation.

[Reviewed historical application](IDENTITY_REVIEW.md#apply-reviewed-historical-claims) uses `claim_review`, `assignment_writes` and the claim serialization and admission in [`claim_statements`](../src/yizkr/pipeline/claim_statements.py), which the map-bound `BatchWriter` also calls. Exact statement support is inspected and applied in [`core/exact_support.py`](../src/yizkr/core/exact_support.py), which the registry also uses to reread support before it stores a receipt. The same registry stores immutable application plans, per-claim support intents, dispatch reservations and observed receipts; it is not another claim database. Subject, object and item-valued-qualifier assignments remain explicit. A reservation permits one attempt at a target item revision across competing plans; authoritative rereads identify exact statement GUIDs and individual source-reference hashes. Already-present support can receive a receipt without another graph write. Missing effects after dispatch, stale target revisions and ambiguous support refuse automatic resend or rebase. Completed receipts survive a partial batch, while source blocks, ranks and curator terms remain intact. This route creates neither historical entities nor implicit aliases/types; legacy map preflight and one-map guards remain unchanged.

The generation is checked against the target instance URI and travels with the database and its backups. Restoring a complete database also restores its generation; an out-of-band rollback or clone retaining the same instance identity is not automatically detected. Existing scratch reset/reuse and retained-state guards still apply. The one-source workflow composes these recovery paths for one reviewed addition; they do not designate an instance retained.

## Container inventory

Run preparation persists a versioned `container-inventory.json` for PDFs and PPTX files before choosing or reusing a reading. The common record separates original source parts, placement occurrences, eligibility, preparation limitations and reading outcomes. Repeated placement of the same bytes produces separate occurrence records. Structural locators come from the original package or PDF content operations before eligibility or reading-route filters.

```mermaid
flowchart LR
    original["Original PDF or PPTX bytes"] --> parse["Inventory structure<br/>deterministic"]
    parse --> body["Page or slide bodies"]
    parse --> notes["Annotations or speaker notes"]
    parse --> placements["Embedded resources<br/>and placement occurrences"]
    parse --> limits["Eligibility, outcomes<br/>and explicit limitations"]
    body --> inventory[("container-inventory.json")]
    notes --> inventory
    placements --> inventory
    limits --> inventory
```

PPTX slide bodies and speaker notes are distinct source parts. Their original package bytes and ordered XML content remain separate from model commentary also called notes. PDF parts retain physical page positions, native object references or content-operation paths, original stream bytes and dictionary context, and available geometry. Raw transforms, crops, content operators and bounds do not establish composed clipping, visibility or visual reading order. Every original embedded image is an independent source, including full-page scans and picture backgrounds. A generated page render is a representation of its input sources. Preparation records explicit media-owner bindings for independent sources without creating graph items.

Available original bytes are kept under `container-parts/` unless the part is identified as excluded; keeping bytes does not establish permission to read them. PDF image streams use `<sha1>.pdf-stream`; their dictionary context and original-PDF identity are needed to interpret them. A decoded image, prepared page image or rebuilt whole PDF is a separate representation under `representations/`, with its own byte reference, transformation method and eligibility. Its digest never replaces the original source part. Excluded PDF content retains its metadata without publishing its bytes as an eligible representation.

### PDF preparation and admission

```mermaid
flowchart LR
    pdf["Original PDF bytes"] --> structure["Parse source structure<br/>deterministic"]
    structure --> original[("Original streams<br/>and dictionary context")]
    structure --> inventory[("Parts and placements<br/>container-inventory.json")]
    original --> inventory
    inventory --> plan["Check current eligibility<br/>and preparation limits"]
    plan --> native["Native text and<br/>eligible independent images"]
    plan --> render["Checked page or<br/>whole-document render"]
    native --> read["Existing reading operations"]
    render --> read
```

The PDF admission and rendering paths consume the prepared inventory and exclusion plan for those source bytes. Unresolved structure makes the inventory incomplete. Failed image preparation can leave a fully inventoried part unreadable; its eligibility and unsupported outcome remain explicit and cannot authorize a model call through fallback. Whole-document vision still receives only checked page pixels in a rebuilt PDF. [The model-input boundary](LLM_CACHE.md#pdf-model-input-exclusions) describes supported representations and refusal. Missing, invalid or incompatible persisted inventory is reconstructed from the original source, independently of existing reading and review products.

Inventory completeness, eligibility and successful reading remain separate facts. A page-wide vision result is not an independent successful reading of every image it contains. Multiple contextual representations without an unambiguous independent input remain explicitly unresolved; no consumer selects the first as proof that all were read.

### Shared source consumers

```mermaid
flowchart LR
    inventory[("Parts, bindings and placements")] --> sources["Verify eligible source inputs"]
    readings[("Existing reading products")] --> sources
    sources --> excerpt["Discover and adopt excerpts"]
    sources --> context["Locate body, notes and image support"]
    context --> claims["Extract and validate attributed claims"]
    sources --> register["Register bound owners and occurrences"]
    claims --> register
```

PDF and PPTX consumers project the same source/placement view from the inventory. Each independent source keeps its canonical media-owner bytes separately from its current reading representation. Verified legacy image products can establish a compatibility binding; a later re-encoding preserves that owner and existing excerpt directory. Missing canonical bytes, ambiguous legacy matches or unresolved contextual inputs block the affected source instead of allocating another owner. The pipeline neither writes nor reads `derived-media.json`; `--placed` takes the inventory, its document directory or explicit SHA-1 pairs.

Original images keep independent source ownership regardless of size, page coverage, background assignment or visibility. Eligible, decodable images can be read and registered without a paint occurrence; their composition references retain original-part support and omit page qualifiers. Unpainted PDF resources without a verified decoding remain inventoried without a prepared reading input or owner binding. Native vector shapes remain container content. Repeated images share the established owner while retaining every actual occurrence.

Equal prepared image bytes do not establish that distinct original parts share an owner. Preparation checks the run's known container inventories and standalone originals for these collisions; ambiguous derived matches refuse affected ownership rather than merge witnesses. Registration can reuse an existing graph owner for a freshly prepared part only when the graph also records the matching original container and source part. Original-media identity and verified legacy-reading bindings retain their explicit compatibility routes. These checks require the available corpus evidence and do not establish general visual equivalence.

Transcriptions carry located `source_context` spans and structural placement references. Extraction and critique use these references instead of filtered image indices. Code assigns claim `source.support` from the supporting text and current context; model-provided support is discarded. Body and speaker-note spans remain separate, and a composite reading whose authorship cannot be separated is explicitly unsupported. A proposed claim with ambiguous support makes extraction incomplete, with supported claims retained only as diagnostics. Registration and writing preserve source-part and occurrence support alongside the established media-owner identity.

PPTX inventory resolution follows declared picture-background definitions through the slide, layout, master and applicable theme fill. Occurrences retain the actual slide position and original XML origin. Unresolved declared inheritance refuses slide reading rather than silently dropping a possible image. A separate [render-preparation API](SOURCE_READING.md#pptx-render-preparation) admits supported contributions, renders locally through LibreOffice/PDFium and persists verified slide representations. Direct shared-media callers and the whole-corpus driver can [select slides for vision](SOURCE_READING.md#pptx-selected-slide-vision) with native speaker-note support. For supported mixed slides, vision arranges verified native block IDs; code assembles the exact native wording while original images remain independent sources. Native XML remains the default; an opt-in [layout policy](SOURCE_READING.md#pptx-layout-routing) selects supported spatial text layouts and records native fallbacks with visual limitations.

A PDF page proven to contain only one readable original image uses the `image-source` route: the image is read once and its excerpt owns the claims. Empty container text does not produce a duplicate parent extraction. Invisible OCR may accompany the image; visible text, shapes, annotations or unknown drawing operations prevent that proof.

Verified surrounding page readings remain available as a separate interpretation-context product. Matching container transcriptions precede the image's extraction, and the context records actual placements, source owners, reading revisions and unavailable boundaries. Extraction and critique receive the same context; their reuse depends on it. Claims must quote the target image's text, preserving its ownership when a subject or sentence continues across pages. See the [context data-product diagram](SCRATCH_WORKFLOW.md#interpretation-context-for-scanned-pages).

Equivalent metadata reconstruction preserves readings, proposals and human review. A real change of attribution requires review of the affected results. These media bindings are compatible with existing byte-addressed artifacts; they do not implement retained identity migration, general owner-equivalence decisions or retroactive graph correction.

Implementation: [inventory schema and persistence](../src/yizkr/pipeline/container_inventory.py), [run preparation, publication and reading outcomes](../src/yizkr/pipeline/container_lifecycle.py), [shared source projection](../src/yizkr/pipeline/container_sources.py), [saved-reading verification and excerpt discovery](../src/yizkr/pipeline/reading_checks.py), [interpretation-context content](../src/yizkr/pipeline/interpretation_context.py), [a run's parent index, completed container readings and published interpretation contexts](../src/yizkr/pipeline/interpretation_contexts.py), [located extraction context](../src/yizkr/pipeline/source_context.py), [PPTX producer](../src/yizkr/pipeline/pptx_inventory.py), [PDF producer](../src/yizkr/pipeline/pdf_inventory.py) and [PDF reading/admission](../src/yizkr/pipeline/textlayer.py).

## Shared document-stage operations

[text_stages.py](../src/yizkr/pipeline/text_stages.py), [media_stages.py](../src/yizkr/pipeline/media_stages.py) and [gedcom_stages.py](../src/yizkr/pipeline/gedcom_stages.py) provide ordinary Python operations used by standalone commands and the scratch driver, which the reviewed lifecycle's preparation also runs. Requests carry explicit source inputs, configuration and diagnostic destinations. Model clients are borrowed from the invocation, which owns their lifetime; media operations acquire them lazily through a supplied factory. Operations receive no graph client or orchestrator. Format-specific readers remain adapters behind the media operations. CLI commands select explicit routes and publish results. Standalone `ingest transcribe --engine llm` retains whole-source vision and its archive refusal; run ingestion chooses the paged PDF/PPTX route.

```mermaid
flowchart LR
    callers["Standalone / reviewed / scratch"] --> read["Read text, media or excerpt<br/>deterministic + optional model"]
    read --> reading["Transcription + language resolution"]
    reading --> extract["extract<br/>model or prepared file + validation"]
    extract -->|complete| batch["Proposed ClaimBatch"]
    extract -->|incomplete| diagnostic["Diagnostic envelope<br/>no accepted batch"]
    batch --> critic["critique<br/>advisory model + validation"]
    reading --> critic
    critic --> findings["Findings + completion status"]
```

| Operation | Explicit inputs | Result |
| --- | --- | --- |
| `read_text` | Media path, separate text representation or curator correction, language settings | Located transcription, language resolution and input dependency metadata. The media bytes identify the source even when its text comes from another file. |
| `prepare_container` | Original source identity, current exclusions, existing compatibility products | Prepared PDF/PPTX inventory, canonical source bindings and representation bytes, without publishing files or calling a model. |
| `read_media` | Source identity, explicit paged or whole-vision route, prepared container when applicable, language settings and lazy borrowed client | Transcription, language resolution, attention, dependencies and temporary reading products. The caller publishes products and closes their resources. |
| `read_excerpt` | Original image owner and ordered verified container readings, language settings | Adopted transcription and dependencies, without a second vision call. The selected reading remains tied to its original source and support. |
| `extract` | Transcription, source identity and optional interpretation context, strategy, chunk/retry/concurrency settings, preparation pointer, borrowed client or prepared claims file, diagnostic destinations | Complete proposed batch, or an incomplete result with a separate diagnostic batch; attention, failed-chunk reasons, gaps, emitted artifact paths and dependencies. |
| `critique` | Complete proposed batch, full transcription, optional interpretation context and borrowed client | Advisory findings, explicit complete/incomplete status, attention and dependencies. No approval or modification of the batch. |
| `derive_gedcom` | Source path and optional expected artifact identity | Complete validated proposed batch, warnings, unsupported-tag and adaptation-outcome counts, and source/text dependencies. The operation reads and hashes one byte snapshot; source mismatch, decoding, parsing or validation failure raises without publishing a product. |

Run ingestion explicitly selects entity-first chunked extraction because its identity and review steps use entity records. Standalone extraction retains `auto`, `single`, `chunked` and prepared-file modes; use the same explicit strategy/settings to compare equivalent invocations. Neither a failed chunk nor an unfinished single-call answer can supply an accepted batch. An unfinished critique preserves its findings and reports attention; it does not create another human gate.

The callers retain exclusion policy, scheduling, publication, view reuse and review invalidation. Operations enforce the supplied eligibility and identity checks before reading. Reviewed ingestion schedules critique after deriving a complete batch; scratch schedules it as its own stage. Excerpt discovery, deduplication, parent-reading prerequisites and corpus barriers remain driver decisions. Scratch's refresh decision consults the successful-refresh record without changing the invocation's settings. A refresh is recorded only after its output and document state are saved.

Result dependency metadata describes the computation; `derivations.json` records persisted-view inputs and generation dependencies for every supported document kind. A fixed stage registry and shared freshness planner support execution and estimation, as described below. The registry declares GEDCOM's sole document stage as deterministic, producing `batch.json` without a transcription or critique dependency; it still shares the `extract` refresh role. This does not implement an atomic multi-file generation store or a general workflow engine. [Cancellation and execution ownership](#cancellation-and-execution-ownership) apply across these operations. [Provider conversations](#provider-conversation-ownership) have a separate execution owner; model prompts and response-cache keys are unchanged.

Media preparation and reading return explicit products rather than publishing into a driver's directory. The same operations are available to estimation without writes; deterministic routes do not acquire a model client.

```mermaid
flowchart LR
    source["Original source bytes"] --> prepare["Prepare container<br/>deterministic"]
    prior["Verified compatibility products"] --> prepare
    policy["Current exclusions"] --> prepare
    prepare --> prepared["Inventory + bindings + representations"]
    prepared --> read["Read media<br/>native and/or model"]
    client["Borrowed client<br/>acquired only if needed"] --> read
    read --> result["Typed result + temporary products"]
    result --> publish["Caller publishes and closes resources"]
```

## Cancellation and execution ownership

An invocation owns a `Cancellation` signal. Each active stage and worker group borrows a child scope, so aborting one stage or document kind can stop its calls without stopping unrelated work. A pause holds future dispatch; an abort also signals active work. Ctrl-C stops the invocation. Subscription pauses retain their original reason and may resume through a fresh scope.

```mermaid
flowchart TD
    operator["Abort request / Ctrl-C / Python caller"] --> invocation["Invocation cancellation"]
    operator --> scope["Matching stage scope"]
    invocation --> scope
    scope --> workers["Bounded worker dispatch"]
    workers --> calls["Provider call scope"]
    scope --> calls
    calls --> process["Owned CLI process group"]
    calls --> api["Async API task and transport"]
    scope --> publish["Publication and graph-effect checks"]
    publish --> products[("Completed products and cached answers")]
```

The driver watches abort requests while calls are active. Context is copied into workers, and only available worker slots are submitted. An exception that ends a worker group stops siblings before shutdown; it retains the distinction between cancellation, subscription pause, interrupt and ordinary failure. `cancelled` stage/call events appear in the monitor and report. Completed products and cached responses survive; a response arriving after its scope was cancelled cannot be cached or published as a completed proposal.

Claude calls and version probes run in owned process groups. Cancellation signals the group, escalates from TERM to KILL when needed, and bounds pipe draining and child reaping. Anthropic requests retain the synchronous Python API while owning an asynchronous request task and transport internally; cancellation awaits their cleanup. Neither local cancellation proves that a remote provider stopped processing nor that no usage was billed. Request text, effective model configuration and response-cache keys do not include lifecycle signals.

Worker joining has a five-second bound after cancellation. Python cannot forcibly kill arbitrary custom worker threads: an uncooperative worker causes an explicit `WorkerShutdownTimeout`, prevents automatic pause/resume, and defers shared conversation cleanup until the worker exits. Such custom work is outside the supported bounded-shutdown guarantee and may keep the Python process alive. Normal cleanup never cancels a parent invocation merely because one borrowed child scope finishes.

Registrar and writer checkpoints stop before their next graph mutation or upload. An already-dispatched graph request or destructive reset may still complete under its existing safeguards; cancellation is not rollback and does not prove that no effect occurred. [Item creation recovery](#item-creation-and-interrupted-write-recovery) reconciles reserved creation attempts; existing-item updates require fresh revision checks. The [session service](#provider-conversation-ownership) owns restoration, replay and release. Engine shutdown precedes session-service cleanup; an active borrowed conversation is released only after its last borrower exits.

## Whole-corpus scratch runs

A new scratch run starts with fresh document state, while reusing unchanged model calls from the shared cache. By default, `yizkr scratch run` resumes the latest incomplete run when one exists. This diagram shows a full development run and its subsequent assessment.

For each stage's inputs, process type and intermediate files, see the [scratch-run stage and data-product breakdown](SCRATCH_WORKFLOW.md).

```mermaid
flowchart TD
    corpus["Corpus after exclusions"] --> documents["Per-document stages<br/>transcribe, extract, critique or GEDCOM"]
    documents --> barrier["Barrier<br/>all documents completed or failed"]
    barrier -->|completed documents only| clusters["Clustering and LLM adjudication<br/>identity map"]
    clusters --> reset["Reset or reuse scratch instance"]
    reset --> register["Register artifacts and derived media"]
    register --> write["Write scratch claims<br/>normal rank, dual provenance"]
    write --> places["Reconcile place containment<br/>LLM + sourced link writes"]
    places --> site["Wait for WDQS, then build private site"]
    site -->|operator runs report and diff| evidence["Assess report and diff<br/>against the baseline run"]
```

Independently read images from PDFs or slide decks can join as documents of their own. Only documents whose required stages completed feed the corpus stages; failed documents remain visible in the run's evidence. Clustering first uses deterministic evidence, then asks the model about eligible ambiguous pairs using batch and transcription views, without accessing the wiki. Development runs apply usable verdicts under the clustering guards. The `places` stage reads the written graph and source records, asks the model to resolve place containers where needed, and writes sourced `part_of` links under a cycle guard. The reset, register, write and site stages access the instance and make no model calls themselves.

Scratch writes have no human approval stop, mark their run items as unratified development output, and omit `depicts` claims. A kept instance refuses this write path. The target is that the write stage uses the unreviewed mode of the assignment writer, the writer of retained data, instead of the map-bound writer ([#862](https://github.com/WillHirsch/yizkr/issues/862), [#883](https://github.com/WillHirsch/yizkr/issues/883)). Resuming unchanged work can reuse the instance or continue a recorded write phase; it does not unconditionally reset on every invocation. The [scratch-run runbook](runbooks/scratch-run.md#the-write-side) details the write side.

Reports and diffs are explicit commands and can also inspect partial runs. The default baseline is the latest completed run on main. Detailed corpus reports and diffs stay local; aggregate summaries supply development evidence. Use whole-corpus comparisons when cross-document risk warrants them, alongside focused evidence selected under [TESTING.md](TESTING.md). Retained readiness is a separate owner decision based on supported workflows, not convergence of extraction outputs. The [monitor](MONITOR.md) reads run events and writes pause/resume/abort requests that the driver observes before dispatch; aborts also reach active work scopes.

Implementation: [scratch driver](../src/yizkr/pipeline/scratch.py), [preflight checks](../src/yizkr/pipeline/preflight.py), [adjudication](../src/yizkr/pipeline/adjudication.py), [write stages](../src/yizkr/pipeline/scratchwrite.py), [write-time registration](../src/yizkr/pipeline/write_registration.py), [runbook](runbooks/scratch-run.md), [reports](RUN_REPORT.md) and [diffs](RUN_DIFF.md).

## Persisted views and model-response reuse

Reuse has two levels: a document's derived views and the responses used to compute them. This diagram shows the normal path for a stage that needs a model call; deterministic adapters need no engine response.

```mermaid
flowchart TD
    inputs["Stage inputs"] --> current{"Reusable persisted view?"}
    current -->|yes| view["Use document view<br/>transcription, batch or critique"]
    current -->|no| key["Build key from call contents"]
    key --> cache{"Usable cached response?"}
    cache -->|yes| response["Model response"]
    cache -->|no| engine["Call configured engine<br/>and cache response"]
    engine --> response
    response --> compute["Parse, validate and merge"]
    compute -->|persist| view
```

For every supported document kind, reuse compares both input content and recorded generation dependencies. The fixed descriptors in [stage_planning.py](../src/yizkr/pipeline/stage_planning.py) declare document stages, roles, artifacts and semantic code/resources; execution, estimation and reports consume that registry. Execution and estimation share view observation and the side-effect-free freshness decision (`reuse`, `recompute` or `blocked`), without creating a client during that decision. Current source eligibility and reading validity remain separate checks. An excerpt depends on the verified parent image reading it adopts, not just the unchanged image bytes. A new scratch run makes fresh document views for every kind.

Processing fingerprints record source identity, relevant declared engine/model/effort/epoch, language/route and chunk settings, semantic code and prompt/resource hashes, and relevant installed library versions. Media reading includes its format preparation and reader dependencies. Supplied-text, correction and excerpt-adoption routes omit unused model settings. GEDCOM records source identity, its declared adapter/schema/resource hashes and the semantic-library versions; unrelated model, effort, language and cache settings are not generation inputs. An older record without processing metadata recomputes once. The caller preserves the existing batch when canonical output is unchanged, including the original process stamps; failed regeneration cannot make a previous stale generation current. Whole-file code hashes conservatively recompute a stage even for an edit that proves neutral. This is distinct from the actual engine configuration, installed provider CLI version and response-cache key, which are checked when a call is prepared. An unspecified model denotes the declared provider default: planning cannot detect a remote default or alias changing. Use a full model identifier for reproducible configuration.

```mermaid
flowchart TD
    inputs["Inputs + declared generation settings"] --> plan{"1. Generation freshness"}
    saved["Saved derivation record"] --> plan
    plan -->|reuse| product["Product used downstream"]
    plan -->|recompute| compute["Run stage<br/>reuse compatible responses"]
    compute --> meaning{"2. Canonical output comparison"}
    meaning -->|same: retain existing batch| product
    meaning -->|changed: invalidate dependents| product
    product --> basis{"3. Review basis comparison"}
    basis -->|unchanged| keep["Keep existing approval"]
    basis -->|changed| review["Requeue affected review"]
```

The driver makes the first two comparisons, generation freshness and canonical output, with canonical hashes. The third, the review basis comparison, belongs to the separate [durable review and application operations](IDENTITY_REVIEW.md), which compare scoped identity and historical-claim decisions against current evidence and accepted assignments. Recomputing the same canonical batch preserves its existing file and original producer provenance, and does not by itself revoke approvals. Changed batch content invalidates its dependent views. A view without required processing metadata is recomputed; its new dependency record then supports reuse. Publication remains caller-owned and is not an atomic multi-file generation commit.

Call keys include prompt and file content hashes, engine/model/effort and configuration, call kind, conversation ancestry where applicable, attempt and role epoch. Input-file paths are replaced by content hashes in the key; sources are identified by media SHA-1 rather than artifact QID, and mtimes do not key calls. This allows reuse across fresh document directories and wiki resets while the engine configuration stays the same.

Persisted views and review state are separate from the response cache; cache removal alone does not invalidate them. Conversation forks bind to the opening answer whose context they assume. Provider restoration and replay belong to the execution-owned session service described below. Response storage retains its exclusive process-lifetime lock.

`--refresh ROLE` rebuilds that role's views and bypasses cached answers once per key in the run. Changing a programmatic role epoch stales the relevant model-backed views through their declared processing dependencies. All supported document kinds participate in freshness checking; deterministic routes exclude unused model/cache settings. The [cache guide](LLM_CACHE.md) covers rejection, retries and resume semantics; implementation lives in [scratch execution](../src/yizkr/pipeline/scratch.py) and [the LLM cache](../src/yizkr/pipeline/llmcache.py).

## Provider conversation ownership

The client factory returns an `ExecutionCache` that composes two services: `EngineCache` stores responses and their rejection history; `SessionPool` owns conversation leases and live replay handoffs. The conversational adapter owns restore/replay policy. `SessionStore` reads and writes the existing checkpoint sidecars under the same cache root. The conversational adapter uses both services, while a one-shot response lookup needs only the response store. Estimation uses an in-memory response overlay and names-only checkpoint listings.

```mermaid
flowchart LR
    owner["Invocation owner"] --> execution["ExecutionCache"]
    execution --> responses["EngineCache<br/>answers, ancestry, rejection history"]
    execution --> sessions["Provider session service<br/>leases, restore, replay, release"]
    caller["Conversational client adapter"] --> responses
    caller --> sessions
    sessions --> checkpoints["SessionStore<br/>compatible checkpoint sidecars"]
    sessions --> provider["Provider client<br/>opaque handles and native operations"]
    owner -->|cancel and close first| provider
    owner -->|close second| execution
```

A cached fork requires no live session. A missing fork restores the checkpoint for its opening answer, or replays the opening and checks exact answer equality before using its context. A changed replay starts new answer ancestry and preserves the displaced response. Closing the session service refuses new provider work and releases its idle leases, including replay handoffs; an active borrower defers its own release until it exits. The provider client owns its subprocesses or SDK operations, and the invocation stops those before closing the session service. Neither close deletes stored responses or releases the process-lifetime cache lock.

Claude checkpoint restoration uses a private temporary copy and resumes its transcript by path with `--fork-session`. Two copied caches therefore do not publish or release the same restored transcript UUID in the CLI's shared project directory. Checkpoints that cannot be restored safely fall back to replay with the same answer-equality guard. This does not enable concurrent writers to one cache: the exclusive lock remains because response publication, refresh state and checkpoint replacement have no validated cross-process transaction protocol.

Implementation: [response storage](../src/yizkr/pipeline/llmcache.py), [session ownership](../src/yizkr/pipeline/provider_sessions.py), [provider clients and factory](../src/yizkr/pipeline/llm.py). The [cache guide](LLM_CACHE.md#conversations-and-forks) describes compatible persistence and fallback details.

## Human-confirmed face links

Face detection and matching produce face-region proposals. Both are local, using the optional face engine and a gallery of identities enrolled by a curator. No route confirms and writes a face-region proposal until faces work resumes ([#160](https://github.com/WillHirsch/yizkr/issues/160)).

```mermaid
flowchart TD
    photo["Registered photograph"] --> detect["Local face detection"]
    detect --> saved["Saved faces and embeddings"]
    saved --> enroll["Curator enrolls an identity"]
    enroll --> gallery["Enrolled identity gallery"]
    saved --> match["Match or re-match embeddings"]
    gallery --> match
    match --> batch["Depicts proposal batch"]
    batch -.-> pending["Confirmation and write<br/>wait for faces work"]
```

Unmatched faces remain in the detections file without a claim. Matching can rerun against saved embeddings after enrollment. A `depicts` association needs affirmative confirmation of that exact association, including when it came from text extraction; general approval cannot supply it. The map-bound writer writes a `depicts` claim only with a per-row approval bound to the claim and the manifest records it names, checked before it accesses the instance; nothing records that approval, so it refuses every `depicts` claim. Claim decisions require explicit `depicts_confirmed`, rechecked at application, but claim review does not take a face batch, which names the photograph by QID, names an enrolled person by QID where the gallery has one (otherwise by a local ref), and locates its evidence by image region, with no excerpt. Scratch runs exclude face detection and never write `depicts`.

Implementation: [face detection and matching](../src/yizkr/pipeline/faces.py), [depicts gate](../src/yizkr/pipeline/review.py) and [writer](../src/yizkr/pipeline/writer.py). The [pipeline guide](../src/yizkr/pipeline/README.md) gives the face commands; [ADR-0005](adr/0005-faces-strategy.md) distinguishes this implementation from later media-service integrations.

## Queries and private exploration

Query templates use manifest keys, resolved against each instance's vocabulary. Publishing query pages and building the static site are independent consumers of those templates.

```mermaid
flowchart LR
    templates["SPARQL templates"] --> render["Resolve vocabulary keys<br/>and instance prefixes"]
    mapping["Instance model mapping"] --> render
    render --> pages["Publish wiki query links"]
    pages --> ui["Query service UI"]
    ui -->|SPARQL| endpoint["WDQS endpoint"]
    render --> builder["Static site builder"]
    endpoint -->|query results| builder
    endpoint -->|statements, death inputs and containment| compare["Python disagreement comparison"]
    endpoint -->|death, union and source-date evidence| bounds["Derive died-by bounds<br/>and union endings"]
    bounds --> compare
    bounds --> builder
    compare --> builder
    alerts["A named run's anomaly alerts"] --> builder
    builder --> site["Private exploration site"]
```

The site presents people, artifacts, timelines, galleries, places, source disagreements and identity origins: each person page lists the identity origins the graph records for that person, with each origin's method and any human confirmation beside it, and one identity page lists those of every other entity by kind ([identity provenance](IDENTITY_REVIEW.md#migrate-an-existing-map-and-expose-its-provenance)). Every page's header states that each value is one interpretation of one source at one point in time. On a person page, each value shows its rank where that is preferred or deprecated, and lists each `stated in` block of its statement with its artifact, the place in it and the excerpt, as the artifact's page shows a block, though a block whose only locator is a source-part locator reads as a part of the artifact, which the artifact page reads as the artifact as a whole. Apart from its sources, each value lists each run item its process blocks cite, described from that item's own statements ([recorded facts](RUN_PROVENANCE.md#recorded-facts)): its scratch run or unratified mark, or a reviewed claim application's approval in review, otherwise what its record says of being unratified, its models and the day each stage started. No source is paired with a run, because the graph records no such pairing. A value whose statement cites no run item reads "curator", unless it is an identity link. Artifact pages show both what an artifact asserts and what sources say about it. Shared Python derivation computes "died by" bounds and union endings at read time, labels them as derived in the site, and stores no new graph statements.

Disagreement comparison accounts for date precision and ranges, derived bounds, source-stated parent sets, place containment and redirects; it does not choose a winning source. Containment follows sourced edges that have not been deprecated. The query library also provides provenance checks, the under-witnessed reappraisal queue and an unclassified-entity view for vocabulary development. The complementary `yizkr gaps rollup` command collects relation gaps from a run into a curator's CSV.

The site's queue pages show a reviewer where to look, each row linked to its entity's page on the site, or to the entity in the wiki where the site builds none. They list the library's under-witnessed statements as its query gives them, under each process item a statement's run references name (a statement that names two is listed under each), the unreferenced statements, and the unclassified entities by type hint, each hint linked to the query's example entity. The under-witnessed query counts the artifacts a statement is stated in, a page fragment as the artifact it is part of, not models or runs, so a second machine reading of the same source, by any model or run, adds no witness (R2). It leaves out a statement a curator has ranked preferred or deprecated, and one whose value a curator's statement on the same subject and property states, a time at the same precision; a curator's statement of another value leaves it listed. A further page lists the new singletons: each identity origin the identity map made for a mention with no candidate pair (the method `singleton`) that no person has confirmed and, where the graph names scratch runs, whose original run is one of them, read from the identity-provenance rows the site already reads. A queue whose query the query service does not answer says so on its page and leaves the rest of the site to be built. The anomaly page shows a run's anomaly alerts, which live in its run directory and not in the graph ([anomaly alerts](ANOMALIES.md#an-alert)): a scratch run's site stage shows its own run's, and `yizkr publish-site --run RUN` those of the run it names, as the scratch commands name one; with no run named, the page says so. Each finding (a document or the run, a stage and a check) is counted once, new when any of its alerts was new, as the [run report](RUN_REPORT.md#what-it-shows) counts it, and the page names the run, which can differ from the scratch run the header names when the run kept an earlier run's writes. Flags and report-a-problem links are not on these pages.

The current site reads the live graph and includes possibly-living people, with runtime badges. Those badges do not filter the site; this build is for private/LAN use. Its media links point back to the wiki. [Runtime privacy](PRIVACY.md) describes the shared eligibility check and the export-only exclusions; the [query guide](../src/yizkr/queries/README.md#disagreement-comparison-adr-0033) defines the comparison scope and limits.

Implementation: [query library](../src/yizkr/queries/README.md), [query publisher](../src/yizkr/queries/publish.py), [static site builder](../src/yizkr/staticsite.py) and [disagreement comparison](../src/yizkr/disagreement.py), with shared [death and union derivation](../src/yizkr/died_by.py).

## Package layering

Packages import in one direction. The lower layer is `yizkr.core`, `yizkr.model` and every module they reach through imports outside the pipeline and the CLI, such as the claim schema, the query publisher and the static site builder; it imports neither `yizkr.pipeline` nor `yizkr.cli`. The pipeline builds on the lower layer and does not import the CLI, which may import any package. This keeps shared configuration and the Wikibase client independent of the ingestion pipeline. Top-level modules the lower layer does not reach, such as `reset.py`, `backup.py` and `smoke.py`, have no layering rule, and neither do imports within one package.

```mermaid
flowchart LR
    cli["yizkr.cli"] -->|imports| pipeline["yizkr.pipeline"]
    cli -->|imports| lower["Lower layer<br/>yizkr.core, yizkr.model<br/>and the modules they reach"]
    pipeline -->|imports| lower
```

The offline [import-boundary test](../tests/unit/test_import_boundary.py) enforces the layering. It parses every module under `src/yizkr` and counts every import, at module scope, inside a function or under `TYPE_CHECKING`, absolute or relative, and literal `importlib.import_module` and `__import__` calls; importing a module also reaches the packages that hold it. Its allow-list holds the current exceptions, imports of pipeline modules from the lower layer. The test also fails when an allowed import no longer occurs, so a change that removes one deletes its entry and the list only shrinks.
