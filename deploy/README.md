# Wikibase Suite deployment runbook

Runs the project's system of record (ADR-0001) on a home server with Docker Compose: MediaWiki + Wikibase, the WDQS SPARQL query service with its updater and frontend, Elasticsearch, QuickStatements, MariaDB, and a traefik reverse proxy.

See the [service diagram](../docs/ARCHITECTURE.md#deployed-storage-and-query-services) for the storage, request and query-update paths.

Adapted from [Wikibase Suite Deploy] 7.0.0. Differences: LAN/HTTP-first (no TLS by default — this archive is privacy-first and nothing is public by default), and the anonymous usage-metadata callback to Wikimedia Deutschland is off by default.

[Wikibase Suite Deploy]: https://github.com/wmde/wikibase-release-pipeline/tree/main/deploy

## Prerequisites

- Docker Engine with Compose v2 on a 64-bit Linux host.
- ~4 GB free RAM for the stack (Elasticsearch and Blazegraph are the hungry ones) and a few GB of disk to start; artifact media grows over time.
- Two hostnames that resolve to the server, one for the wiki and one for the query service — traefik routes by `Host` header, so an IP address alone is not enough. On a LAN, add entries to your router's DNS/Pi-hole, or to each client's `/etc/hosts`:

  ```
  192.168.1.50  wikibase.lan query.wikibase.lan
  ```

## First boot

```sh
cd deploy
cp .env.example .env
$EDITOR .env      # set hosts, admin account, DB_PASS — see comments
docker compose up -d
```

The first boot installs MediaWiki and takes a few minutes. Follow along with `docker compose ps` (wait for `wikibase` to be `healthy`) or `docker compose logs -f wikibase`.

Once healthy:

- Wiki: `http://WIKIBASE_PUBLIC_HOST/` (log in as `MW_ADMIN_NAME`)
- Query service UI: `http://WDQS_PUBLIC_HOST/`
- SPARQL endpoint: `http://WDQS_PUBLIC_HOST/sparql`
- QuickStatements: `http://WIKIBASE_PUBLIC_HOST/tools/quickstatements/`

> **Warning:** `.env` values are _initial setup_ values. After first boot, changing hosts, scheme, admin or DB credentials requires a reset (below). Pick hostnames you can keep.

## Run on a single host without editing /etc/hosts

The two hostnames exist so traefik can tell the wiki and query service apart (it routes by `Host` header) — they do not require two machines, and they do not require touching your system's `/etc/hosts`. The overlay `docker-compose.localhost.yml` makes traefik answer to both names _inside_ the Docker network (via network aliases) and adds a containerised `yizkr` CLI that runs there, so every command run through it that talks to the stack resolves the names with no host configuration.

Set the two hostnames and `PUBLIC_SCHEME=http` in `.env` as usual (any names work; if you are restoring a backup, reuse the names it was created under so the baked concept URIs match — see Restore). Then:

```sh
make up-local                 # stack up; hostnames resolve in-network
make cli ARGS="smoke-test"     # then bootstrap, publish-site, ...
make cli ARGS="bootstrap"
```

`make cli` runs the `yizkr` image built from the repo's `Dockerfile` (base package + the `llm` extra). Without make, the same one-off container runs as:

```sh
cd deploy && docker compose -f docker-compose.yml -f docker-compose.localhost.yml \
    --profile cli run --rm --user "$(id -u):$(id -g)" \
    yizkr smoke-test
```

`--user "$(id -u):$(id -g)"` makes the outputs the CLI writes into `../var` land with your ownership rather than root's. `make cli` / `make up-local` supply this automatically (via the `user:` line in the overlay); pass it explicitly on raw `docker compose run` invocations. (`--llm claude-code` needs that CLI, which is not in the image — run a single-file step that uses it from the host.)

**A whole-corpus run is `yizkr scratch run`, started from the host, not through `make cli`.** It has no `--llm` option: it uses the claude-code engine, whose CLI is not in the image (`Dockerfile`). Its corpus folder is `--corpus`, by default `$YIZKR_CORPUS_DIR`, and it refuses to start unless `$YIZKR_EXCLUDE_FILE` names a never-ingest list (see [The corpus and the never-ingest list](#the-corpus-and-the-never-ingest-list)). The [scratch-run runbook](../docs/runbooks/scratch-run.md) says how to run it and what it needs.

With `YIZKR_CORPUS_DIR` and `YIZKR_EXCLUDE_FILE` set in `.env`, the overlay mounts both read-only into the one-off container, at `/corpus` and `/corpus-exclude.txt`. They are there for the single-file steps, `ingest register`, `transcribe` and the others listed below: a step refuses a file the list names, and with the corpus folder set it opens the folder's decks to follow the list's globs to the images they name. `scratch estimate` and `scratch import-transcriptions` read the same two settings, but each starts the claude-code engine's client once it has a call to key, so they run from the host, as the run does.

The DB/media restore steps (below) use `docker compose exec mysql|wikibase` and run _inside_ containers, so they never needed host DNS in the first place; the overlay is about the `yizkr` HTTP client.

**The browser stays outside Docker's DNS, and so does a command run from the host, a whole-corpus run among them.** To view the live wiki / query UIs without host config: browse the static site instead (`make cli ARGS="publish-site"`, then serve `var/site` on a plain port — no hostnames at all); or use `*.localhost` names, which browsers resolve to loopback automatically (but that is a different concept URI than a `.lan` backup, so only for a fresh instance); or add the two `/etc/hosts` lines just for the browser.

## The corpus and the never-ingest list

The source documents are records about real, partly living people. They live in a private local folder **outside the repository**, never under the working tree, and a local never-ingest list names documents that must never enter the pipeline at all (contact data about living people, for instance). Two settings, in `.env` or the environment, name them:

- `YIZKR_CORPUS_DIR`: the corpus folder, the default for `--corpus` in `yizkr scratch run`, `scratch estimate` and `scratch import-transcriptions`.
- `YIZKR_EXCLUDE_FILE`: the never-ingest list.

Use absolute paths, and keep both private (`chmod 700` the folder, `chmod 600` the list):

```sh
YIZKR_CORPUS_DIR=/home/you/private/corpus
YIZKR_EXCLUDE_FILE=/home/you/private/corpus-exclude.txt
```

The list is a UTF-8 text file, one entry per line:

```text
# A line starting with # is a comment; blank lines are ignored.
# A 40-digit SHA-1 excludes those bytes under any file name. Anything
# after the hash is ignored, so `sha1sum FILE` output pastes in as is:
3f786850e387550fdab836ed7e6dc881de23001b  contacts.docx
# Any other line is a glob matched against the file name (not its
# folder), ignoring case:
*contacts*
```

An image a document embeds is matched too: a deck's image by its SHA-1 and by its names in the archive (`image2.png`), a PDF's placed image by its SHA-1 alone, since its names are its places in the PDF, not files. A glob that names a deck's image follows its bytes: before any document's images are read, a run gathers the SHA-1s of the images the globs name in the corpus's decks, and leaves those bytes out of what it reads from every deck and PDF that holds them, under whatever name or place, and out of the run as a file of their own. Only identical bytes are followed. A PDF keeps an image as it is only when it holds a JPEG file: with `image2.jpeg` listed, a booklet that places that same JPEG is read without it. An image a PDF holds as pixels (a PNG, say) has other bytes there and is not matched: to keep it out of that PDF, list the PDF. A deck the list excludes is opened too, in memory, to hash its members, and nothing of it is kept, so listing a deck never frees what a glob names in it. A deck that cannot be read as an archive stops the run before anything is read, while the list holds a glob, since what its globs would name cannot be known: repair it, or take it out of the corpus folder (PowerPoint's `~$` lock file beside an open deck is one). A glob does not reach a file's bytes otherwise: to keep a file's content out under any name, list its SHA-1.

**It fails closed.**

- `yizkr scratch run` refuses to start unless `YIZKR_EXCLUDE_FILE` is set, and so do `scratch estimate` and `scratch import-transcriptions`. An empty file is an explicit, allowed list; no setting is not.
- A configured list that is missing or unreadable is an error, never an empty list. So is a line that would silently match nothing: a hash that is not a SHA-1 (a pasted SHA-256), or a glob followed by an inline comment.
- A listed document is dropped before any step reads it: no artifact, no transcription, no state in a run's directory. An image a glob names in a deck is never read as a source or extracted, and never registered or uploaded as a file of its own, wherever its bytes are (above). A deck or PDF that holds it is still uploaded unchanged when it is registered, since leaving an image out does not redact its container (see [ARTIFACTS](../docs/ARTIFACTS.md#eligibility-and-supported-compatibility)): to keep the image's bytes off the wiki, list each deck and PDF that holds them too. The deck's container inventory (`container-inventory.json`, see [ARTIFACTS](../docs/ARTIFACTS.md#preparation-and-reading-products)) keeps the image's SHA-1, marked excluded, without its bytes. Preparation removes no file an earlier run kept, so the image's bytes or a reading of it kept before it was listed stay on disk, unused.
- The single-file steps (`ingest register`, `transcribe`, `extract`, `gedcom`, `detect-faces`) are debugging tools and run without a list, but once one is configured they refuse a listed file. For `extract`, that is the media its transcription names: by its SHA-1, and by name and hash through `--media`, the media file, which must be the one the transcription names. A transcription keeps no file name, so with a list that names files by pattern, `extract` refuses to run without `--media`. A glob follows a deck's image into the single-file steps too, as in a run: with `YIZKR_CORPUS_DIR` set, they open the corpus folder's decks in memory to hash the members its globs name, and refuse a file that is those bytes, under whatever name and wherever it lies. A deck there that cannot be read as an archive, or a corpus folder that cannot be listed, refuses the step. With no corpus folder set, a step cannot find the decks: it says so on stderr and goes on, so a file whose bytes a glob names only inside a deck is not refused. Set `YIZKR_CORPUS_DIR`, or list the file's SHA-1, to keep such a file out. `ingest transcribe --engine llm` sends its file to the vision engine whole, so it refuses a deck (`.pptx`), and any ZIP archive whatever it is called (a renamed deck), whether or not a list is set, before it reads anything else of the file: a run (`yizkr scratch run`) reads a deck slide by slide and leaves out each image the list names. A run fails a renamed deck it would read whole rather than send it. `scratch import-transcriptions` takes the corpus folder it is given and follows the globs into its decks before it reads the archive.

In the containerised CLI (`docker-compose.localhost.yml`), a set path that does not exist stops the container from starting; nothing is created in its place. Neither the corpus nor the list belongs in the repository; back them up with the other private data.

## Fictional integration lane

`make test-integration` from the repository root builds and removes a separate fictional Wikibase/WDQS deployment. It uses `fictional-integration/compose.yml`, without this deployment's settings, credentials, ports, volumes or mounts. CI runs it in parallel lane jobs, each for its share of the groups, and its `fictional-integration` job verifies their evidence together. See [TESTING](../docs/TESTING.md#live-integration-and-the-transition) for setup, evidence, limitations and recovery after interruption.

## Smoke test

Verifies item creation via the API and the SPARQL round-trip through the wdqs-updater. Idempotent — re-runs reuse the marker item it creates. It reads `deploy/.env` for hosts and admin credentials.

From the repo root (see the root README for uv setup):

```sh
make smoke            # = uv run yizkr smoke-test
```

Expected output ends with `SMOKE TEST PASSED`. The WDQS round-trip normally completes in well under a minute; the test waits up to 5 minutes (`--timeout` to change).

## HTTPS / public exposure (optional, off by default)

Nothing in this archive is public by default (it is privacy-first) — only do this deliberately. Requirements: public DNS for both hosts pointing at this machine, ports 80/443 reachable from the internet.

1. In `.env`, set `PUBLIC_SCHEME=https` **before first boot** (the scheme is baked into WDQS entity URIs; changing it later needs a WDQS reset).
2. Start with the overlay:

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.https.yml up -d
   ```

Certificates come from Let's Encrypt via traefik (HTTP-01 challenge). Test against the staging CA first by uncommenting the `caserver` line in `docker-compose.https.yml` to avoid rate limits.

## Operations

- **Status / logs:** `docker compose ps`, `docker compose logs -f <service>`
- **Stop / start:** `docker compose down` / `docker compose up -d` (data lives in named volumes and survives `down`)
- **Upgrades:** images are pinned to major versions (`wikibase:7`, `wdqs:2`, ...). Before upgrading majors, read the upstream release notes — MediaWiki upgrades can require `update.php` runs. From the kept-state stage on, take a backup first (`yizkr backup`, below). In the development stage, take none: a scratch graph is never backed up (ADR-0025 §1), and the next scratch run regenerates it.
- **Generated config:** first boot writes `config/LocalSettings.php`, `config/wdqs-frontend-config.json`, and `config/wikibase-php.ini` (all gitignored). Local settings tweaks go in `config/Extensions.php` / `LocalSettings.d` overrides, not upstream files.

### Backups and the non-privileged export

`yizkr backup` (run from the repo root, stack up) writes a timestamped directory under `var/backups/`, named by the UTC second the run starts. When that name would not sort after every run already there (a second run within one second, or a clock set back), the run takes the second after the latest one instead, so `--keep N` never prunes the run just made. The directory holds:

- `database.sql.gz` — mariadb dump. **The authoritative backup**: items, statements, full edit history, users.
- `media.tar.gz` — uploaded artifact files.
- `full.nt.gz` — complete RDF dump. Portable export; also what a full WDQS reload imports (WDQS state itself is derived and not backed up).
- `nonprivileged.nt.gz` + `nonprivileged-exclusions.json` — the non-privileged export, which leaves out every possibly-living person (R7, ADR-0020). "Possibly living" is a runtime determination from the absence of death evidence, not a stored flag. Conservative by construction: a person is included only on positive evidence they are not living (any death evidence — a date, place, or cause of death, a burial place, or a death event — or births that all lie beyond the cutoff, `--cutoff-years` (by default `DEFAULT_CUTOFF_YEARS` in `yizkr.core.privacy`), each read at the latest year it allows: docs/MODELING.md, "Living persons and privacy"); _unknown means excluded_. Every triple that mentions an excluded person is dropped — including other people's claims about them and orphaned provenance nodes — and a statement whose value or a qualifier's value is an item left out goes whole, with its dates, qualifiers and references, even on an item kept (a reference a kept statement cites too stays with it, its excerpt included). Who counts as a person fails closed as well: every item with person evidence in the dump, at any rank (a `human` type, a birth, kinship, a part in a death...), is dropped unless the check released it, and so is every item that states no type, no `instance of` at normal or preferred rank that names an item (the vocabulary and the classes items are typed with aside), every family, whose people may include a living person, every event that any of these took part in (named as a participant, or in a participant statement's qualifier) or that any statement of it names (unless that item is left out only as untyped, or, in an event of no person kind (a subclass a curator makes of one counts as one), as a family or other group with recorded members all released, read through its member groups (and through the people named a `member of`, whose own standing counts too), each of which names a member and, if it has person evidence, was released; one that names no member, or a participant of unknown value, takes it too; a union, or an item typed human and not a family, is no event for this), every person event that names no participant, every event that has participant statements, all of an unknown value or none, and the events that start and end a union it leaves out. Everything else leaves as it is, text included: whatever is recorded about a released person (their labels, descriptions, names, and the source excerpts of their statements) and about the other items it keeps (places, organizations, artifacts, the vocabulary, and events whose participants it all keeps). Only the extractor's judgement notes are dropped. So a text about a released person, or a document's title, can name a possibly living relative: the export is a non-privileged view, not a public copy (the owner, 2026-09-29). A dump that holds a sitelink or a property of a type the model does not use (a URL, a media file) makes the export refuse: `yizkr backup` keeps the other dumps, records the refusal in `manifest.json`, prints it on one line and exits non-zero. Nothing here publishes anything. `nonprivileged.nt.gz` is the only file of a backup that may be shared, and only with those a non-privileged view is for. `nonprivileged-exclusions.json` is for curator review: it stays with the backup and is never shared, as it gives every item left out by QID, with why, a birth year and the events it took part in among the reasons.

  The check runs on the query service, so the export first waits (up to three minutes) for the query service to hold the dump's revision of every item and property, and **refuses to run** while it does not, or when the graph changes during the check: `yizkr backup` then keeps the other dumps, records the refusal in `manifest.json`, prints it on one line and exits non-zero. Run it again once the graph is at rest. The refusal names the entities whose revisions differ: one whose revision never reaches the query service keeps every export refusing until that entity is edited again, and a query service that lacks entities for good (after a restore, or a reset of the query service alone, below) needs a full reload from `full.nt.gz`. Pruning counts a refused run too: with `--keep N`, N refused nights in a row leave no non-privileged export among the backups kept.

  Every refusal, a lag, a graph that changed, a sitelink or a property of an unreviewed type, is recorded in `manifest.json` under `nonprivileged_export_refused`, printed after the dumps kept as one stderr line, `non-privileged export refused: <reason>`, with no traceback, and makes `yizkr backup` exit 1. Any other failure (a dump command failing, a full disk) is no refusal: it ends `yizkr backup` with its error. `--no-nonprivileged-export` skips the export.

  The export writes each file under its name plus `.partial` (`nonprivileged.nt.gz.partial`, `nonprivileged-exclusions.json.partial`) and moves it onto its name once whole, the exclusions first: a `nonprivileged.nt.gz` is always complete and has its exclusions beside it. It first removes any `.partial` file an earlier run left, before it reads or refuses anything, so a stale one can never reach the dump. A failure part way removes what it wrote; once the exclusions were moved onto their name it removes them and any dump under its name, so a run that fails leaves no export, cut short or whole.

  Renamed (#412, 2026-10-02): the export was named "public" though it is a non-privileged view, not a public copy. Backups made since write `nonprivileged.nt.gz` and `nonprivileged-exclusions.json`, record the export under `components.nonprivileged_export` and a refusal under `nonprivileged_export_refused` in `manifest.json`; an off-machine script that read `public.nt.gz` or the `public_export` keys must read the new names (the manifest's component entry names its file). Backups made earlier keep their `public.nt.gz` and `public-exclusions.json`, and pruning removes them as before. `--no-public-export` still works, as an alias of `--no-nonprivileged-export`, until the keeper run (#159), and says so on one stderr line each time it is used.

When to take backups is set by the project's stage; each move to a later stage is an owner decision:

- _Development stage_ (whole-corpus scratch runs, ADR-0025): no routine backups. The graph and run state are regenerated rather than restored; take a one-off backup only where a decision asks for one (as the archive-and-reset decision did at the first stack recovery, #16, docs/runbooks/stack-recovery.md), and never of a scratch graph (ADR-0025 §1).
- _Kept-state stage_ (from the keeper run, #159): a backup at each milestone close.
- _Production-curation stage_ (a production instance used for bulk human curation): nightly backups plus an off-machine copy (#172).

Only the last stage schedules it. There, cron on the host does it, e.g. nightly at 03:15 keeping two weeks:

```cron
15 3 * * * cd /path/to/yizkr && uv run yizkr backup --keep 14 >> var/backups/backup.log 2>&1
```

The static site (frontend ladder rung 2) regenerates on a schedule too, e.g. nightly after the backup:

```cron
45 3 * * * cd /path/to/yizkr && uv run yizkr publish-site --clean >> var/site.log 2>&1
```

`var/site` is built from the LIVE graph and therefore includes living people: serve it on the LAN only (any static server works, e.g. `python -m http.server -d var/site 8080`). An internet-facing variant needs a public copy, which `nonprivileged.nt.gz` is not: its texts can name a possibly living relative of a released person (#163).

From that stage on, copy `var/backups/` off-machine (rsync, restic, a NAS — anything); a backup that lives only on the server it backs up is not a backup.

**Restore** (new or broken instance):

```sh
docker compose up -d                     # fresh stack, healthy
gunzip -c database.sql.gz | docker compose exec -T mysql \
  mariadb -u"$DB_USER" -p"$DB_PASS" "$DB_NAME"
docker compose exec -T wikibase tar -C /var/www/html -xzf - < media.tar.gz
docker compose exec wikibase php maintenance/run.php update --quick
# rebuild the search index (derived state; wbsearchentities and every
# label lookup are empty until this runs):
docker compose exec wikibase php maintenance/run.php \
  /var/www/html/extensions/CirrusSearch/maintenance/ForceSearchIndex.php
# rebuild the query service from the restored wiki:
docker compose stop wdqs wdqs-updater
docker compose rm -f wdqs wdqs-updater   # stopped containers pin the volume
docker volume rm yizkr-wikibase_wdqs-data
docker compose up -d
```

(the WDQS updater replays recent changes only, so the rebuilt query service can lack entities the recent changes no longer list, and the non-privileged export refuses to run until it holds them all: import `full.nt.gz` via loadData.sh for a full reload — see the wdqs image docs.)

### Resetting

In the development stage, reset the instance with `yizkr scratch reset` (docs/runbooks/scratch-run.md, Reset the instance), the only sanctioned way: it refuses on a kept instance, removes the graph volumes and nothing else, sets `LocalSettings.php` aside rather than deleting it, clears the recorded instance-contents key, and repopulates the instance. The commands below do none of that. They read no kept-state marker, so they would destroy a kept instance too, and `down --volumes` also deletes QuickStatements' volume (and, run with the HTTPS overlay, traefik's certificates).

Destroys all wiki content and rebuilds from `.env`. Only for a broken first install or a deliberate start-over — **this deletes the graph**.

```sh
docker compose down --volumes
rm -f config/LocalSettings.php
docker compose up -d
```

To reset only the query service (e.g. after changing the concept URI — re-indexes from the wiki's RecentChanges, so only recent edits are replayed; a full reload needs an RDF dump import):

```sh
docker compose stop wdqs wdqs-updater
docker compose rm -f wdqs wdqs-updater   # stopped containers pin the volume
docker volume rm yizkr-wikibase_wdqs-data
docker compose up -d
```

## Troubleshooting

- **`wikibase` never becomes healthy:** `docker compose logs wikibase`. Most commonly a missing required `.env` value (empty `MW_ADMIN_PASS`, `DB_PASS`) or a password shorter than MediaWiki's 10-character minimum.
- **Elasticsearch restarts / exits 78:** the host may need `sysctl -w vm.max_map_count=262144` (persist in `/etc/sysctl.d/99-elasticsearch.conf`).
- **Blazegraph aborts with "unable to allocate file descriptor table":** the compose file already raises `nofile` ulimits; check your Docker daemon doesn't override them lower.
- **Items never appear in SPARQL:** `docker compose logs wdqs-updater`. The updater must be able to reach the `wikibase` service and its `WIKIBASE_CONCEPT_URI` must match `MW_WG_SERVER` (both are derived from the same `.env` values here, so drift means `.env` was changed after first boot).
- **404s or wrong site answered:** the `Host` header didn't match either configured hostname — check DNS/hosts entries point at the server and match `.env` exactly.

## Protected identity additions

The Compose Wikibase service mounts `config/MutationGuard.php` before the other local settings and keeps its durable state in `/config/yizkr-mutation-guard`, shared with its job runner. The guard is required by the bounded cohort application API. Ordinary browsing and ingestion otherwise retain their current behavior; an active protected operation temporarily refuses competing mutations, browser routes and maintenance processes. A narrow set of read/authentication API actions and strictly read-only entity RDF requests remains available for authoritative reads, WDQS synchronization and owner recovery. If an intervening write leaves the query index behind, capture refuses and releases the guard so it can catch up before retry.

```mermaid
flowchart LR
    clients["Application, curator and raw API clients"] --> gate["Early PHP admission gate"]
    jobs["Bounded maintenance/job runner"] --> gate
    owner["Authenticated owner capability"] --> gate
    gate --> db["Wikibase database"]
    control["Authenticated begin/end"] --> drain["Drain PHP and outstanding SQL"]
    drain --> state["Durable owner and epoch"]
    state --> gate
```

This enforcement boundary supports the supplied single-host deployment: every Wikibase PHP process mounts the same gate and lock volume, and the wiki uses a dedicated MariaDB 10.11 account. Admission holds a shared process lock through shutdown; begin/end take the exclusive lock and drain other database sessions for that account before changing ownership. The database drain covers a killed PHP worker whose already-sent SQL outlives the process. It terminates outstanding sessions and waits for their cleanup; failure refuses the transition. External SQL/XA writers, alternate PHP entrypoints without the gate, privileged database/host changes and distributed lock filesystems are outside this guarantee. Do not run those operations concurrently with protected additions.

The owner capability is nonexpiring. It is saved locally with mode `0600` before acquisition and sent only to the configured API; records retain only nonsecret protocol/operation/epoch evidence. Handled exits release the guard after draining pending work. A killed client or uncertain release retains recovery state; retry with the same capability path and operation ID. A restarted container preserves ownership and starts the configured server without a schema update, allowing recovery. Job-runner invocations are bounded rather than waiting indefinitely while holding the process lock.

Deploy the configuration and rerun the normal model bootstrap before using cohort additions, to install the reviewed-assignment and reviewed-creation vocabulary. The application account needs the `yizkr-mutation-guard` right, granted to `sysop` by this configuration. Keep the server guard state with coherent database backups and protect local capability files. Never delete an active guard or impose a timeout to admit another owner. If its capability is lost, stop all application/PHP/DB work and investigate or restore a coherent backup under administrator control; the application deliberately offers no automatic lease stealing. Ordinary application use cannot authorize a keeper transition or a destructive reset.
