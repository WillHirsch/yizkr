# Source reading

A reading preserves what a source says, its location and uncertainty, before [extraction](EXTRACTION.md) proposes historical assertions. It does not translate, resolve identity or use graph facts to complete missing text. The [ingestion contract](INGESTION_CONTRACT.md#source-identity-and-attribution) defines source ownership; [container architecture](ARCHITECTURE.md#container-inventory) defines PDF/PPTX preparation, exclusions and representation boundaries. This guide describes the reading product and its checks.

## Reading products and routes

`Transcription` identifies the original media by its SHA-1 and holds text, a document-level language and producer information. Located pages, document class, source context and a validation flag are present when the route supplies them. The reading remains a document product independently of the [response cache](LLM_CACHE.md); its text is not written wholesale to the graph. Extracted claims carry supporting excerpts and locators.

| Route | Process and product |
| --- | --- |
| Vision | A model returns a structured `TranscriptionRecord`; code validates it and builds the located transcription. |
| Supplied text or curator correction | Deterministic text reading produces a transcription without a vision record. Separate supplied text does not replace the source media's identity. |
| Paged PDF/PPTX | A format reader assembles located page/slide text and provenance, with independent image readings and vision page readings where supported. The assembled container has no whole-document vision class. |
| Adopted image reading | Verified existing reading products supply the independent image's transcription without another vision call. |

These are shared [stage operations](ARCHITECTURE.md#shared-document-stage-operations), used by the [reviewed one-source workflow](SOURCE_INGESTION.md) and the [whole-corpus workflow](SCRATCH_WORKFLOW.md). Direct callers and the whole-corpus driver can select [PPTX slides for vision](#pptx-selected-slide-vision) with constrained native-block ordering for supported mixed slides. Native XML remains the default; an opt-in [layout policy](#pptx-layout-routing) selects supported spatial text layouts automatically. The HTR adapter is a stub, not another supported reading engine.

### Structured vision record (ADR-0037)

The complete answer must be one JSON object, optionally inside a single unlabelled, `json` or `text` fence. Prose surrounding that object fails parsing. For Claude Code, answer assembly uses assistant text after the last tool result, excluding earlier narration; consecutive text turns without another tool result are joined.

| Field | Meaning |
| --- | --- |
| `document_class` | A manifest artifact class, or `unclassified`. |
| `pages[].page` | Strict integer physical index, consecutively numbered from 1. |
| `printed_page` | Printed/written identifier exactly as read, such as `iv` or `3a`, or null. |
| `status` | `transcribed`, `blank`, `illegible` or `not-a-document-page`. |
| `text` | Source text, with `[illegible]`, `[?]` and `[redacted]` editorial marks as needed. A `transcribed` page requires nonblank text. |
| `languages` | Language codes, dominant language first. |
| `notes` | Reader observations about the page, separated from source text. These are not PPTX speaker notes, which are source content. |

Unknown fields, classes or statuses and invalid page sequences fail. Limited normalization accepts finite numeric printed-page values as strings, null text/notes/languages as empty, and upper-case language codes as lower-case. It does not infer missing statuses or repair arbitrary malformed answers.

The prompt preserves prose reading order and line breaks. Tables, columnar lists and form grids use one line per row with `|` between cells, including empty cells; wrapped cell text stays on its row. Multi-column running prose is read column by column, not converted into table rows. These layout instructions are model instructions, not independently verified table structure.

## Pages, media and source ownership

A physical page is a position in the input media, not a new witness. Whole-PDF vision must return exactly one record page per PDF page; a scanned spread stays within that page. A standalone image may contain several document pages. When such an image supplies one page of a paged PDF, its record pages are merged into that physical position, preserving their text and joining printed-page identifiers.

Vision text uses `[Page N]` markers; PPTX assembly uses `[Slide N]`. `TranscribedPage` stores text offsets, original-image references, record fields and reading-method provenance. Native text/XML pages have no inferred printed numbers, languages or reader notes. Vision page fields remain available even when the assembled container has no document class.

Extraction prompts display a known printed identifier beside its physical marker without adding lines. Claims cite the physical page; code supplies any corresponding printed-page locator from the reading, rather than trusting a model-generated value. Blank/unknown printed identifiers and non-single-page locators do not gain a guessed number. Printed numbers describe the cited physical page, including a spread whose only visible number belongs to one half.

Every original embedded image is an independent source, including full-page PDF scans and PPTX background assignments. Its reading and printed numbers belong to that image, while placement records locate it within the container. Native shapes remain container content. A generated page render is a representation of its constituent sources; it does not turn several owners into one witness. Located `source_context` separates body, speaker-note and image support. Unsupported or ambiguous attribution remains explicit; see [artifact ownership](ARTIFACTS.md#container-sources-adr-0008) and [shared source consumers](ARCHITECTURE.md#shared-source-consumers).

### PDF reading limits

A page proved to show only one readable original image uses `image-source`: that image is read independently once, and the container keeps a marker without duplicate claims. Other pages use usable visible native text, no reading for an empty page, or vision for text annotations, detected occlusion, scan-like overlays and unusable/garbled text. Size and coverage help select a reading route; they never determine source ownership. [The PDF route description](LLM_CACHE.md) explains the paged/whole-document choice and reuse; [textlayer.py](../src/yizkr/pipeline/textlayer.py) defines the detectors.

The native-text detector misses some hidden text: thick stroked overpaint, clipping, text matching its background color and zero fill opacity. It can therefore read such text as if visible. Nontext annotations on native-text pages can be counted without being read. A successful parse does not establish complete visual coverage or resolve mixed-source attribution. With configured exclusions, an unsafe or uninspectable representation refuses rather than bypassing the [model-input boundary](LLM_CACHE.md#pdf-model-input-exclusions).

### PPTX render preparation

[`prepare_slide_renders(source, directory, *, excluded, settings)`](../src/yizkr/pipeline/slide_renders.py) prepares reusable slide PNGs through a direct Python API. Callers supply the original PPTX, a dedicated local workspace and the current exclusion predicate `(sha1, names) -> bool`. This operation is separate from ingestion stage routing: it calls no model, produces no transcription and writes no graph data.

```mermaid
flowchart LR
    original["Original PPTX"] --> inventory["Inventory + verified image owners"]
    original --> admission["Conservative admission"]
    inventory --> admission
    policy["Current exclusions"] --> admission
    admission --> conversion["LibreOffice: slides → PDF"]
    conversion --> raster["PDFium: pages → PNGs"]
    raster --> product["Checksummed render product"]
    inventory --> product
```

| Step | Inputs and process | Product |
| --- | --- | --- |
| Inventory and admission | Deterministic package inspection, existing source bindings and current exclusions; verify every supported visual image contribution. | Ordered slide/body IDs, image-part and placement IDs, and digests of consulted package XML. Speaker notes remain separate. |
| Rendering | Local LibreOffice Impress exports a temporary PDF; PDFium rasterizes every slide in presentation order, including hidden slides and excluding notes pages. | PNG bytes, pixel dimensions and renderer/environment identity. Defaults: 1,600-pixel long edge and 120-second rendering deadline. |
| Publication and reuse | Recheck source bytes and admission; verify recorded outputs before reuse. | `slide-renders.json`, content-addressed PNGs under `slide-renders/`, and representations attached to existing slide-body parts in `container-inventory.json`. |

The optional renderer needs a local LibreOffice executable, Fontconfig (`fc-list` and `fc-conflist`) and the package's pinned PDFium dependency. `SlideRenderSettings` selects the executable, output size and timeout. Each conversion uses a temporary profile and directory; subprocesses use the existing execution cancellation and process cleanup. No global LibreOffice configuration is changed. The export options are defined in [LibreOffice's PDF parameters](https://help.libreoffice.org/latest/en-US/text/shared/guide/pdf_params.html).

LibreOffice imports the intact package, so admission checks external relationships, DTD/entity declarations and linked image formats throughout it, including notes and metadata. These checks do not make nonvisual content a contributor to the slide PNG.

Admission supports native text/vector shapes, directly placed raster pictures and resolved picture backgrounds inherited through layout, master and theme. All original images retain their independent owners, including background assignments. A plain opaque sRGB background can suppress an ancestor picture; ambiguous overrides, including background `noFill`, transparency modifiers and overlapping picture-background definitions, refuse. LibreOffice can retain an inherited picture under `noFill`, so treating that form as an empty background would bypass exclusions. Inherited visible shapes or text without represented placements, external relationships, opaque media, charts, extensions and other unsupported drawing constructs also refuse. Empty inherited placeholders used for formatting are supported. Admission is conservative and all-or-nothing for the presentation; successful rendering does not establish correct attribution for a future composite reading.

The product records original-input digests, ordered contribution proofs, renderer/version/configuration, font and Fontconfig digests, and output hashes. An aggregate basis also binds the source-owner identities and processing-code hashes; owner bindings remain in the accompanying inventory. Changes to these inputs invalidate reuse. Current exclusions apply even to a previously rendered product, including its PNG hash and filename. Missing or damaged PNGs are regenerated; unavailable canonical owner bytes or an unreadable prior inventory block instead of allocating a replacement owner. A render record whose inventory is missing also refuses. Publication writes files before its completion record, and reuse verifies the record, inventory and bytes together after interruption. The workspace lock coordinates this API's callers; use a dedicated directory rather than sharing it with an active ingestion run. These checks support reproducible reuse in the recorded environment, not identical pixels across different LibreOffice or font installations.

### PPTX selected-slide vision

The shared `read_media` operation accepts an explicit `SlideVisionRequest` on its `paged` route:

```python
from yizkr.pipeline.media_stages import MediaReadRequest, read_media
from yizkr.pipeline.slide_reading import SlideVisionRequest

with read_media(
    MediaReadRequest(
        source,
        route="paged",
        excluded=current_exclusions,
        slide_vision=SlideVisionRequest(
            positions=(1, 3), directory=render_workspace
        ),
    ),
    client_factory,
) as result:
    transcription = result.transcription
```

Positions are unique, positive physical slide numbers in presentation order. A current exclusion predicate and a dedicated caller-owned render workspace are required. The entire presentation must pass render admission. A selected slide with painted original-image contributors uses the constrained native-layout reading below; unsupported native text structures refuse before a model call. Supplied prepared source bindings remain authoritative; rendering does not replace an established image owner.

Selected PNGs without original-image contributors pass through the existing vision transcriber, structured-record validation and response-cache interface. Their records are assembled under the original `[Slide N]` positions with `vision` provenance. The presentation remains the owner of this native text/vector content; PNGs remain representations. Unselected slides retain native XML reading, and independent images retain their existing per-owner readings. The assembled presentation has no inferred whole-document class.

Speaker notes are appended from their native source part after the visual body, with separate source-context spans. When present, `TranscribedPage.body_end` records that boundary; vision status, record fields and validation apply to the body alone. A blank visual body stays blank even when the slide has speaker notes. Missing or inconsistent boundaries leave attribution unsupported. A model's page observations remain reader notes.

Reading dependencies include the selected positions, renderer settings and verified render-product digest alongside the ordinary source, language and model dependencies. Selected-page provenance records the actual PNG and render-product digest. The workspace keeps render products; callers own persistence of the returned transcription, as with other shared media operations. Compatible model responses can be reused independently of those document products, after current admission and exclusion checks.

The whole-corpus driver accepts the same explicit choice through `ScratchDriver(slide_vision={source_sha1: SlideVisionSelection(positions=(1, 3))})`; `SlideVisionSelection` is defined in `slide_reading`. The driver's [`SlideVision`](../src/yizkr/pipeline/slide_vision.py) component holds the selection and takes the render workspace as an argument, a `RenderWorkspace`: a run renders in a `slide-render-workspace/` directory beside the document's transcription, and the estimate gives a temporary workspace of its own. For the CLI, `--slide-vision FILE` reads a JSON object keyed by each original PPTX's full lowercase SHA-1. Replace the template key below with that identity; `settings` is optional and these are its defaults:

```json
{
  "<full-source-sha1>": {
    "positions": [1, 3],
    "settings": {
      "executable": "libreoffice",
      "long_edge": 1600,
      "timeout": 120
    }
  }
}
```

Pass the file to `yizkr scratch estimate --slide-vision FILE` and `yizkr scratch run --slide-vision FILE`. Resume with the same normalized selections and settings; changing them requires a new run. Unknown, excluded or non-PPTX source selections refuse. A current curator correction takes precedence over slide vision: the plan reports that choice, keeps the selection in the run's configuration and reads the correction without a slide renderer. Sources without a selection keep their existing route.

Saved selected readings are checked against current source bindings, admission, renderer inputs, rendered bytes, physical positions and body/notes boundaries before reuse. Mixed-slide readings also reassemble their exact native text from the current source and recorded block arrangement. Their render products and transcriptions survive independently of the model-response cache. Estimation uses the same selection and cache keys, inspecting saved products without modifying them; when PNGs must be prepared, it renders in a temporary workspace: a copy of the saved one, or an empty one for a document whose directory the run would set aside. It makes no provider call but can require local rendering work.

### Mixed-slide native layout

A composed slide can show native captions or table cells beside an independently owned image. For admitted mixed slides, vision answers only with an ordering and grouping of supplied native text-block IDs. Code verifies that every known block appears exactly once, then assembles its exact XML text: rows are separated by newlines and cells by `|`. Multi-paragraph blocks remain intact on their own row. The model cannot add image OCR, new words, labels or reader notes to this body. Original images, including backgrounds and repeated placements, keep their separately read source owners; the slide render creates no additional image source or image claim batch.

`PageProvenance.native_layout` records the native part and byte identity, block-basis digest and accepted rows. Attribution reconstructs the blocks from the verified original slide XML and checks that the recorded arrangement produces exactly the saved body. A missing, changed or inconsistent proof leaves mixed-body attribution unsupported. Native speaker notes remain a separate source span. These checks establish where the emitted wording came from; they do not prove that the model interpreted a table or reading order correctly.

This route supports ordinary native text boxes under the same bounded layout rules as automatic routing. It cannot recover words that exist only inside an image, arbitrary arrow meanings, or relationships between a photograph and a caption. Image-only content remains in its independent reading. Unsupported geometry or ambiguous native block correspondence is refused or recorded as a native-route limitation, according to the requested route.

### PPTX layout routing

To select slides by the bounded `layout-v2` policy, use `{"mode": "layout"}` in place of `{"positions": [1, 3]}` for a source in the same `--slide-vision FILE` JSON map. Optional `settings` have the same format and defaults. The mode remains fixed run configuration, and curator corrections retain precedence. Sources with no entry continue through their existing native route.

The deterministic planner checks native text-box geometry and package admission without rendering or calling a model. It selects vision for supported side-by-side text boxes or vertically separated boxes whose XML order reverses their spatial order. These are specific routing triggers, not a proof that every other slide is visually complete. Slides without a trigger retain XML reading.

```mermaid
flowchart TD
    source[("Prepared PPTX<br/>and source bindings")] --> plan{"Inspect layout and admission<br/>deterministic"}
    plan -->|native or limited visual coverage| native["Read slide body<br/>native XML"]
    plan -->|supported native text layout| vision["Render selected body<br/>then checked vision / block ordering"]
    source --> notes["Read speaker notes<br/>native XML"]
    native --> reading[("Located transcription<br/>body and notes remain distinct")]
    vision --> reading
    notes --> reading
    plan --> reasons[("Routing reasons<br/>and visual limitations")]
    reasons --> saved["Save process provenance<br/>and expose run-report decisions"]
    reading --> saved
```

Overlapping text, grouped shapes, drawings, unsupported geometry or text flow, and hidden shapes retain native reading with explicit visual limitations. Painted independent images do not by themselves prevent layout selection: supported mixed slides use the constrained native-block route above, while the images retain their own readings and owners. Rendering admission covers the presentation as a whole: an unsupported rendering construct can leave every slide on the native route. Exclusions, malformed packages and unresolved ownership still refuse; they are not converted into a fallback decision.

When the plan selects no slide, the reading operation needs no slide renderer or slide-vision call. Independent-image reading and the scratch driver's existing model preflight are separate. Every layout decision records its physical position, source part, actual route, fixed reason and limitations in `transcription.provenance.metadata.dependencies.slide_routing`. Limitations also produce stage attention that survives reuse. [Run reports](RUN_REPORT.md) show local slide detail and aggregate counts; these decisions are process metadata, not new witnesses or evidence quotations. Estimates and execution use the same plan, and saved native readings are checked against current routing dependencies.

## Validation: failure and attention

The transcription check rejects structurally or operationally unusable readings:

- Reported input-tool failure, output-limit termination or empty output.
- A vision answer without a valid record, including an older recordless vision view.
- Fewer record pages than the known media count, or extra pages for whole-PDF vision.
- Implausibly little readable text for known multi-page media: fewer than three letters/digits per transcribed page. Blank, illegible and non-document pages do not require text; editorial marks do not count.
- For recordless text only, failure-tier signatures such as tool output or an answer consisting of engine narration.

With a valid record, wording signatures in source text or reader notes only flag the reading. This prevents correspondence sharing an engine's vocabulary from being rejected as a refusal. Flagged readings continue downstream with attention available through [anomalies](ANOMALIES.md); a flag is not proof of correct reading. Signatures are English-only, so a refusal placed inside valid record fields in another language can pass unflagged. A refusal outside the required record fails structurally regardless of language. Unknown media page counts cannot support completeness or multi-page length checks. Yield anomalies compare classified readings within their record's document class; unclassified readings are grouped by document kind.

Reused views from checked reading routes and cached model answers undergo current validation, with flags recomputed rather than trusted from storage. Curator corrections are exempt from model-answer quality checks; source identity and exclusion admission still apply. A rejected cached response can be replaced by one fresh call in the same attempt; a newly failed answer is not retried indefinitely. Record content, including class, statuses, printed numbers, languages and notes, affects downstream freshness. Producer metadata and check flags are excluded from the transcription's semantic content hash. [Persisted-view rules](ARCHITECTURE.md#persisted-views-and-model-response-reuse) describe regeneration and review preservation.

## Language selection (ADR-0015)

The run and CLI default to `--language auto`, with `--fallback-language en`. An explicit language forces the document-level code; it does not ask transcription to translate.

- Whole-vision readings use the record: each page's letters/digits outside editorial marks weight its first language, grouping regional variants by primary subtag. A tie follows first occurrence; the returned code retains the first spelling. A record naming no language uses the fallback.
- Recordless readings and assembled paged containers use offline `py3langid` over the source text outside editorial marks. Fewer than 12 remaining characters, unavailable detection or confidence below 0.5 uses the fallback.

Resolution is recorded as `override`, `record`, `detected` or `fallback`, with confidence where applicable. This is one document-level hint; extraction can give each supporting excerpt its own language. Low-level transcriber constructors default to explicit `en`, so direct callers wanting detection must request `auto`.

## Inference configuration (ADR-0016)

Model and effort are caller configuration, not properties of a source. The scratch CLI applies these defaults:

| Role | Model | Effort |
| --- | --- | --- |
| `transcribe` | `YIZKR_LLM_MODEL` | `--extract-effort`, default `low` |
| `extract` | `--extract-model`, default `claude-sonnet-5` | `--extract-effort`, default `low` |
| `critique` | `YIZKR_LLM_MODEL` | `--review-effort`, default `high` |

Judgment operations using the critique role, including identity adjudication, inherit that role's settings. `--extract-model inherit` selects the main model. The Python `ScratchDriver` instead defaults `extract_model=None`, also inheriting the main model: direct API calls do not acquire CLI defaults implicitly. Shared stage operations borrow their caller's client.

At `make_client`, an explicit model overrides `YIZKR_LLM_MODEL`; an explicit effort overrides `YIZKR_LLM_EFFORT` for Claude Code. Standalone commands constructing a client without overrides use those environment settings. The Anthropic adapter takes the model override but does not apply the effort setting. Scratch preflight requires configured model IDs and rejects aliases; resume also checks recorded settings and actual client configuration. Use the [run manifest](RUN_MANIFEST.md#one-run-several-invocations) and [cache guide](LLM_CACHE.md) for pinning, refresh and configuration changes, rather than assuming these defaults prove model quality.

## Archived readings and compatibility

`yizkr scratch import-transcriptions` is a guarded cache-adoption command, not a general document-product migration. It reads archived `state.json`, `transcription.json` and available event timestamps, applies mandatory exclusions before reading transcription content, matches corpus media bytes and retains the original producer provenance. It skips differing readings of the same media and never replaces another answer merely to achieve a cache hit. Deterministically read text and corrections have no model response to adopt.

Its current prompt gate is restrictive: current-format transcription views lack the prompt identity the importer requires and are skipped as `prompt unknown`. Legacy `artifact_qid` views are eligible only when their known prompt hash equals the current transcription prompt; it currently differs, so those are skipped as `another prompt`. Imported text would also have to pass current structured-record validation. Thus neither format currently supplies an adoption through this command; do not treat arbitrary archives as usable cache seeds or rewrite their provenance to bypass the gate. Existing valid document products and response-cache entries have their separate reuse contracts.

Implementation: [record schema](../src/yizkr/pipeline/transcription_record.py), [transcribers](../src/yizkr/pipeline/transcribe.py), [validation](../src/yizkr/pipeline/transcription_check.py), [language selection](../src/yizkr/pipeline/language.py), [archive importer](../src/yizkr/pipeline/import_transcriptions.py).
