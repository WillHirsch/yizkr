"""What a lane stack keeps of value shapes and text forms as the writer and
the registrar send them, read back through fresh API reads, and a repeat of
those writes that sends nothing. Other lane cases write unknown values, no
values and dates of century precision only straight through
WikibaseIntegrator, in the production-query and static-site fixtures.

docs/MODELING.md ("Text storage and refusal boundaries") and
src/yizkr/pipeline/text_storage.py give the forms and limits the writer and
the registrar send text in. These cases write each shape to the instance
and read what it keeps:

* an unknown value, a `somevalue` snak, written once beside a dated death
  and beside a curator's "no value", which it never matches; a GEDCOM
  export's `1 DEAT Y`, a death with no date, is one too;
* a quantity kept as `+2`, and a quantity qualifier kept as `+0` beside a
  kinship's class and type;
* a date of century precision, stored as the century's first year, which
  Wikibase's own formatter (`wbformatvalue`) shows as the century;
* the excerpts of a GEDCOM export that states no language, kept under
  `und`, and every code the adapter maps a GEDCOM language to, found among
  the instance's monolingual languages; the export's birth between two
  years keeps its bounds as qualifiers at year precision;
* text sent decomposed (NFD), a monolingual value, a string qualifier, an
  external id, a page number and its excerpt, kept in NFC, each place a
  source gives a value its own reference block; the entity's RDF, served
  from the stored revision, shows the form the monolingual text is stored
  in;
* page numbers and excerpts holding control characters, line breaks, tabs
  and whitespace at either end, kept cleaned up and on one line, and those
  over the 400 characters a text value holds kept cut, each with the digest
  that keeps it apart from another; a value and a page of exactly 400
  characters in NFC, more in the decomposed form they are sent in, kept
  whole; and each claim whose own value the instance would refuse or
  change left out whole, so the rest of the batch is written;
* terms, sent through registration and the place stage's run item: titles,
  descriptions and aliases trimmed, cleaned up and in NFC; a title of
  exactly the 250 characters a term holds kept whole and a description
  over it cut; a run item's label sent decomposed kept in NFC and found
  again, and one over the limit cut with its digest;
* a character the writer's Unicode tables do not know, U+1E08F, which the
  instance keeps in another order than Python's NFC, so the registrar
  tags a title that holds it and the writer refuses a value that holds it.

Statement values are written through the map-bound writer (`write_mapped`
over `BatchWriter`), and each case asserts what the graph holds, never the
writer's counts or refusals; the fixtures take the items the writer made,
and its run item, from its result. Terms are sent through registration
(`Registrar.register_artifact`) and the place stage's run item
(`places.ensure_places_run_item`). The last case repeats every
registration, run item and batch write through a fresh client that
counts what its session sends: it sends no write and no request the count
does not classify, and the wiki gains no revision. The two items written
past the writer, through WikibaseIntegrator, are not written again, since
each such write makes a new item. The claims sent decomposed, given again
in NFC by a later run, then add one entity, the later run's own item, and
change neither the source's item nor any of the statement batch's.

The outcome for U+1E08F rests on the interpreter's Unicode tables (14.0.0
on the locked Python 3.11) and on those of the wikibase/wikibase:7 image
(Unicode 15.0); the case fails, naming the character, on an interpreter
whose tables assign it. The cases share their stack with other required
cases, so every title, label and file of theirs is this module's own, and
they write after the cases that compare snapshots of the whole stack
(scripts/fictional_integration.py). The people and places are the example
universe's (docs/EXAMPLES.md); no model is called.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pytest
import requests
from wikibaseintegrator.datatypes import Item, String, Time
from wikibaseintegrator.models import Reference, References
from wikibaseintegrator.wbi_enums import WikibaseSnakType

from tests.fixtures.fake_wikibase import RequestLog, account, request_parts
from tests.fixtures.identity import mapped, write_mapped
from yizkr.claims import ArtifactRef, ClaimBatch
from yizkr.core.config import USER_AGENT
from yizkr.core.instance import watermark
from yizkr.core.wiki import WikiClient
from yizkr.pipeline.clustering import IdentityMap
from yizkr.pipeline.gedcom import GEDCOM_LANGUAGES, UNDETERMINED, adapt_gedcom
from yizkr.pipeline.places import ensure_places_run_item
from yizkr.pipeline.registrar import Registrar
from yizkr.pipeline.text_storage import CUT_MARK
from yizkr.pipeline.writer import BatchWriter

pytestmark = pytest.mark.live

# the most characters the instance holds in a text value, and in a term
# once it has trimmed it
TEXT_LIMIT, TERM_LIMIT = 400, 250
# what this module's labels, titles and files begin with, so that nothing
# another case on the stack writes meets them
PREFIX = "Stored shapes: "
REPLACEMENT = "\N{REPLACEMENT CHARACTER}"
DESCRIPTION = "fictional lane fixture: stored value shapes"
RUN = {
    "model_identifier": "fictional stored-shapes fixture",
    "pipeline_version": "0.0.0",
    "started_at": "2026-11-29T09:00:00Z",
}
# a later run that reads the same source again
LATER = dict(RUN, started_at="2026-11-29T10:00:00Z")


def nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def in_form(value, form: str):
    """`value`, a JSON document, with every string in it in the Unicode
    normalization form `form`."""
    if isinstance(value, str):
        return unicodedata.normalize(form, value)
    if isinstance(value, dict):
        return {key: in_form(item, form) for key, item in value.items()}
    if isinstance(value, list):
        return [in_form(item, form) for item in value]
    return value


def said_over(phrase: str, length: int) -> str:
    """`phrase` said over and over, `length` characters long in NFC, the
    last of them a full stop."""
    text = (phrase * (length // len(phrase) + 1))[: length - 1] + "."
    assert len(nfc(text)) == length
    return text


def digest_mark(text: str) -> str:
    """What a text over its limit is cut with: CUT_MARK, then "sha1" and
    the first 12 hex digits of the SHA-1 of the whole text in NFC."""
    whole = nfc(text).encode()
    return f"{CUT_MARK} sha1 {hashlib.sha1(whole).hexdigest()[:12]}"


def cut(text: str, limit: int) -> str:
    """`text` in NFC, over `limit`, as the instance keeps it once cut: up to
    the last space before the word the room for the mark ends inside, the
    mark after it."""
    text = nfc(text)
    room = limit - len(digest_mark(""))
    start = text.rindex(" ", 0, room + 1)
    assert len(text) > limit and text[start + 1 : room + 1].isalnum()
    return text[:start].rstrip() + digest_mark(text)


def leaves(first: int, count: int) -> str:
    """(here) the leaves of the register's index that point to Eugen's
    entry, as an extraction gives them for its page number."""
    return " ; ".join(
        f"Blatt {leaf}, Flörburg" for leaf in range(first, first + count)
    )


def person(key: str, name: str, kind: str = "human") -> dict:
    return {
        "kind": "local",
        "local_id": key,
        "label": f"{PREFIX}{name}",
        "instance_of": kind,
    }


def monolingual(text: str, language: str = "de") -> dict:
    return {
        "type": "monolingual",
        "value": {"text": text, "language": language},
    }


def string(text: str) -> dict:
    return {"type": "string", "value": text}


def item(ref: dict) -> dict:
    return {"type": "item", "value": ref}


PEOPLE = {
    key: person(key, name)
    for key, name in (
        ("eugen", "Eugen Löbig"),
        ("caecilie", "Cäcilie Löbig"),
        ("felix", "Felix Löbig"),
        ("ida", "Ida Löbig"),
        ("hildegard", "Hildegard Löbig"),
        ("klara", "Klara Löbig"),
        ("nicholas", "Nicholas Lobig"),
    )
}
PEOPLE["town"] = person("town", "Flörburg", "place")
UNKNOWN = {"type": "unknown"}

# Eugen's birth as the source gives it twice, at century precision: on its
# first page, and on its back, whose page number and words are decomposed
BACK = nfd("Rückseite")
BORN = {
    "1": "geboren im 19. Jahrhundert zu Flörburg",
    BACK: nfd("geb. im 19. Jh. in Flörburg"),
}
# Eugen's death, at each place the source gives it, as each page number and
# excerpt is sent and as the instance keeps it: with control characters,
# made U+FFFD; over several lines, kept on one, each line break a visible
# " | "; quoted at length twice, the two agreeing well past the cut, and
# on a page over the limit and on one that agrees with it past the cut
DIED = "Gestorben: 16. März 1909 in Flörburg."
CONTROL = ("Blatt\x0812, Flörburg", "Gestorben:\x1f16. März 1909.")
CONTROL_KEPT = (
    f"Blatt{REPLACEMENT}12, Flörburg",
    f"Gestorben:{REPLACEMENT}16. März 1909.",
)
LINES = (
    "\r\n Blatt 12,\r\nFlörburg \t",
    "\tGestorben:\r16. März\t1909\nin Flörburg.\n",
)
LINES_KEPT = (
    "Blatt 12, | Flörburg",
    "Gestorben: | 16. März 1909 | in Flörburg.",
)
LONG_EXCERPTS = tuple(
    said_over("Gestorben: 16. März 1909 in Flörburg, Brunnenring 35; ", 420)
    + f" Blatt {leaf}"
    for leaf in (12, 13)
)
PAGE_OVER = leaves(5, 40)
PAGE_ON = leaves(5, 41)
assert PAGE_ON.startswith(PAGE_OVER)
assert cut(PAGE_OVER, TEXT_LIMIT) != cut(PAGE_ON, TEXT_LIMIT)
# his cause of death in exactly the 400 characters a value holds in NFC,
# on a page of exactly 400 in NFC, both sent decomposed, longer then
CAUSE = "Wassersucht nach langer Krankheit, Herzschwäche; "
CAUSE_AT = said_over(CAUSE, TEXT_LIMIT)
CAUSE_EXCERPT = "Todesursache: Wassersucht."
PAGE_AT = leaves(85, 40)[:TEXT_LIMIT]
assert PAGE_AT.endswith("Blatt 103, Flörburg")
assert min(len(nfd(CAUSE_AT)), len(nfd(PAGE_AT))) > TEXT_LIMIT
# claims of his whose value the instance would refuse or change: over the
# limit, over two lines, with a tab, ending in a no-break space, with a
# control character
REFUSED = (
    ("cause_of_death", monolingual(said_over(CAUSE, TEXT_LIMIT + 1))),
    ("cause_of_death", monolingual("Wassersucht,\nHerzschwäche")),
    ("age_at_death", string("73\tJahre")),
    ("nickname", monolingual("Muckel\xa0")),
    ("nickname", monolingual("Mu\x01ckel")),
)
# text sent decomposed: Ida's birth name, Hildegard's kinship to her, and
# (here) a gazetteer's key for Flörburg
BIRTH_NAME = "Ida Sörne"
KINSHIP = "Schwägerin"
IDENTIFIER = "flörburg"


def batch_content(source: str, agnes: str) -> dict:
    """The batch of statement values, citing the media whose SHA-1 is
    `source`, and naming Agnes by her curator's item `agnes`."""

    def claim(
        subject, key, value, excerpt, page="1", language="de", qualifiers=()
    ):
        return {
            "subject": subject,
            "property": key,
            "value": value,
            "qualifiers": list(qualifiers),
            "source": {
                "artifact": {"kind": "artifact", "sha1": source},
                "page_number": page,
                "transcription_excerpt": {
                    "text": excerpt,
                    "language": language,
                },
            },
        }

    eugen, ida = PEOPLE["eugen"], PEOPLE["ida"]
    death = {"type": "time", "year": 1909, "month": 3, "day": 16}
    century = {"type": "time", "year": 1801, "precision": "century"}
    return {
        "extraction_run": RUN,
        "claims": [
            *(
                claim(eugen, "date_of_birth", century, excerpt, page)
                for page, excerpt in BORN.items()
            ),
            claim(eugen, "date_of_death", death, CONTROL[1], CONTROL[0]),
            claim(eugen, "date_of_death", death, LINES[1], LINES[0]),
            *(
                claim(eugen, "date_of_death", death, excerpt, "12")
                for excerpt in LONG_EXCERPTS
            ),
            claim(eugen, "date_of_death", death, DIED, nfd(PAGE_OVER)),
            claim(eugen, "date_of_death", death, DIED, PAGE_ON),
            claim(
                eugen,
                "cause_of_death",
                monolingual(nfd(CAUSE_AT)),
                CAUSE_EXCERPT,
                nfd(PAGE_AT),
            ),
            *(
                claim(eugen, key, value, CAUSE_EXCERPT)
                for key, value in REFUSED
            ),
            claim(
                PEOPLE["caecilie"],
                "date_of_death",
                UNKNOWN,
                "dessen verstorbener Ehefrau Cäcilie",
            ),
            claim(
                PEOPLE["caecilie"],
                "date_of_death",
                {"type": "time", "year": 1902, "month": 12, "day": 13},
                "Ehefrau des Hutmachermeisters Eugen Löbig",
            ),
            claim(
                PEOPLE["felix"], "date_of_death", UNKNOWN, "der selige Felix"
            ),
            claim(
                {"kind": "qid", "qid": agnes},
                "date_of_death",
                UNKNOWN,
                "die verstorbene Agnes Löbig",
            ),
            claim(
                ida,
                "number_of_children",
                {"type": "quantity", "amount": 2},
                "Children: 2",
                language="en",
            ),
            claim(
                ida,
                "birth_name",
                monolingual(nfd(BIRTH_NAME)),
                nfd("LÖBIG, Ida, née SÖRNE"),
                language="en",
            ),
            *(
                claim(
                    PEOPLE["hildegard"],
                    "relative",
                    item(ida),
                    "Hildegard Löbig, Schwägerin der Verstorbenen",
                    page,
                    qualifiers=[
                        {"property": "kinship_type", "value": string(kinship)}
                    ],
                )
                # the second ends in a line separator, which the instance
                # refuses; on a page of its own, so that a copy of it
                # written trimmed would add a reference block to the first
                for page, kinship in (
                    ("1", nfd(KINSHIP)),
                    ("2", f"{KINSHIP}\N{LINE SEPARATOR}"),
                )
            ),
            claim(
                PEOPLE["klara"],
                "relative",
                item(PEOPLE["nicholas"]),
                "Aunt Pünktchen",
                language="en",
                qualifiers=[
                    {"property": "kinship_type", "value": string("aunt")},
                    {
                        "property": "kinship_class",
                        "value": item(
                            {"kind": "vocab", "key": "kin_aunt_or_uncle"}
                        ),
                    },
                    {
                        "property": "degree",
                        "value": {"type": "quantity", "amount": 0},
                    },
                ],
            ),
            claim(
                PEOPLE["town"],
                "whg_place_id",
                {"type": "external-id", "value": nfd(IDENTIFIER)},
                "Flörburg",
            ),
        ],
    }


# A GEDCOM export that states no language, as (here) Klara's tree gives
# Rahel, under this module's prefix: born in 1871, and between 1870 and
# 1872, whose bounds are year-precision qualifiers; her death stated with
# no date
GEDCOM = f"""\
0 HEAD
1 CHAR UTF-8
0 @S1@ SOUR
1 TITL Friedhof Flörburg, Grabregister
0 @I1@ INDI
1 NAME {PREFIX}Rahel /Löbig/
1 BIRT
2 DATE 1871
2 SOUR @S1@
3 PAGE Blatt 3
1 BIRT
2 DATE BET 1870 AND 1872
2 SOUR @S1@
3 PAGE Blatt 4
1 DEAT Y
2 SOUR @S1@
3 PAGE Blatt 12
0 TRLR
"""

# Terms, as a caller gives them and as the instance keeps them. The death
# register's title and description, trimmed, a tab and a line break inside
# each made a space, U+FFFF made U+FFFD, in NFC; and the same bytes under
# another title, which becomes an alias
REGISTER_TITLE = nfd(
    f"  {PREFIX}Sterberegister Flörburg 1902,\tCäcilie Löbig\uffff\u3000"
)
REGISTER_TITLE_KEPT = (
    f"{PREFIX}Sterberegister Flörburg 1902, Cäcilie Löbig{REPLACEMENT}"
)
REGISTER_DESCRIPTION = nfd(
    " Sterberegister der Stadt Flörburg:\nCäcilie Löbig geb. Tarle\uffff "
)
REGISTER_DESCRIPTION_KEPT = (
    f"Sterberegister der Stadt Flörburg: Cäcilie Löbig geb. Tarle{REPLACEMENT}"
)
REGISTER_ALIAS = nfd(f"\n{PREFIX}Cäcilie Löbig, Sterberegister 1902 ")
REGISTER_ALIAS_KEPT = f"{PREFIX}Cäcilie Löbig, Sterberegister 1902"
# the directory's title in exactly the characters a term holds in NFC,
# more in NFD, and its description over them, cut with "…" at its end
DIRECTORY_TITLE = PREFIX + said_over(
    "Adressbuch der Stadt Flörburg, 1912; ", TERM_LIMIT - len(PREFIX)
)
assert len(nfd(DIRECTORY_TITLE)) > TERM_LIMIT
DIRECTORY_DESCRIPTION = said_over(
    "Hutmacherei zum Blauen Hut, Brunnenring 35, gegründet 1863; ", 300
)
DIRECTORY_DESCRIPTION_CUT = (
    DIRECTORY_DESCRIPTION[: TERM_LIMIT - 1].rstrip() + "…"
)
# the place stage's run items: one under a model identifier sent
# decomposed, one whose label is longer than a term holds
FINGERPRINTS = ("5f0d2c9a71", "a83e46b1c2")
MODEL = "Kurrent reader for the Löbig letters"
LONG_MODEL = said_over(
    "Kurrent reader for the Löbig family letters from Flörburg, ", 240
)
RUN_LABELS = (
    f"place-hierarchy run {MODEL} {FINGERPRINTS[0]}",
    cut(f"place-hierarchy run {LONG_MODEL} {FINGERPRINTS[1]}", TERM_LIMIT),
)
assert nfd(MODEL) != MODEL

# U+1E08F, the combining Cyrillic letter Byelorussian-Ukrainian i, which
# Unicode assigned after Python 3.11's tables: on a Cyrillic a with a dot
# below after it, the instance's NFC puts the dot first. Nina's surname as
# a transcriber of her 1958 letter wrote it, and as the instance keeps it
MARK = "\U0001e08f"
DOT_BELOW = "\u0323"
MARKED = f"Са{MARK}{DOT_BELOW}ртина"
MARKED_KEPT = f"Са{DOT_BELOW}{MARK}ртина"
LETTER = f"{PREFIX}letter of Нина {MARKED}"


def nina_content(source: str) -> dict:
    """Nina's married name, and her kinship to Rudolf, whose kinship_type
    holds the mark, citing the media whose SHA-1 is `source`."""
    nina = person("nina", "Нина Лёбиг")
    rudolf = person("rudolf", "Лёбиг Рудольф Феликсович")

    def cites(excerpt: str) -> dict:
        return {
            "artifact": {"kind": "artifact", "sha1": source},
            "page_number": "1",
            "transcription_excerpt": {"text": excerpt, "language": "ru"},
        }

    return {
        "extraction_run": RUN,
        "claims": [
            {
                "subject": nina,
                "property": "married_name",
                "value": monolingual("Лёбиг", "ru"),
                "source": cites("по мужу Лёбиг"),
            },
            {
                "subject": nina,
                "property": "relative",
                "value": item(rudolf),
                "qualifiers": [
                    {
                        "property": "kinship_type",
                        "value": string(f"вдова {MARKED}"),
                    }
                ],
                "source": cites("вдова Вашего покойного брата Рудольфа"),
            },
        ],
    }


class CountingClient(WikiClient):
    """A fresh client that counts each request its session sends by kind,
    where the client sends its edits, uploads and guard requests, and each
    write by what it writes (tests/fixtures/fake_wikibase.py, `account`).
    The count knows the edits, item writes and uploads as writes; a request
    of an action it does not classify is one it may not see writing."""

    def __init__(self, config) -> None:
        super().__init__(config)
        self.log = RequestLog()
        self.login.get_session().hooks["response"].append(self._sent)

    def _sent(self, response, *args, **kwargs) -> None:
        _, params, _, _ = request_parts(response.request)
        account(self.log, params)

    def writes(self) -> Counter:
        """What the requests sent so far asked the wiki to write."""
        return self.log.totals()[1]

    def unclassified(self) -> list[str]:
        """The kinds of the requests sent so far whose action the count
        does not classify (wbsetlabel or wbmergeitems, say)."""
        return sorted(
            kind for kind in self.log.totals()[0] if kind.startswith("other:")
        )


def put(folder: Path, name: str, data: bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def statements(client, qid: str, key: str) -> list[dict]:
    """The item's statements on `key`, as the API gives them."""
    properties, _ = client.vocabulary()
    return client.fetch_claims([qid])[qid].get(properties[key], [])


def shown(value):
    """A datavalue as these cases compare it: an item's QID, a monolingual
    text's text, a string as it is."""
    if isinstance(value, dict):
        return value.get("id") or value["text"]
    return value


def blocks(client, statement: dict) -> list[dict]:
    """Each reference block's values by manifest key, in the statement's
    order."""
    properties, _ = client.vocabulary()
    key_of = {pid: key for key, pid in properties.items()}
    return [
        {
            key_of[pid]: [shown(snak["datavalue"]["value"]) for snak in snaks]
            for pid, snaks in block["snaks"].items()
        }
        for block in statement.get("references", [])
    ]


def qualifier_values(client, statement: dict, key: str) -> list:
    properties, _ = client.vocabulary()
    return [
        snak["datavalue"]["value"]
        for snak in statement.get("qualifiers", {}).get(properties[key], [])
    ]


def terms(client, qid: str) -> dict:
    """The item's English label, description and aliases, as the API
    gives them."""
    entity = client.api_get(
        {
            "action": "wbgetentities",
            "ids": qid,
            "props": "labels|descriptions|aliases",
            "languages": "en",
        }
    )["entities"][qid]
    return {
        "label": entity.get("labels", {}).get("en", {}).get("value"),
        "description": entity.get("descriptions", {})
        .get("en", {})
        .get("value"),
        "aliases": [
            alias["value"] for alias in entity.get("aliases", {}).get("en", [])
        ],
    }


@dataclass(frozen=True)
class Registration:
    """A registration as these cases make it, and the artifact it made."""

    path: Path
    kind: str
    title: str
    description: str
    qid: str

    @property
    def sha1(self) -> str:
        return ArtifactRef.from_path(self.path).sha1


def register(registrar, path, kind, title, description=DESCRIPTION):
    made = registrar.register_artifact(path, kind, title, description)
    return Registration(path, kind, title, description, made.artifact_qid)


@pytest.fixture(scope="module")
def folder(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("stored-shapes")


@pytest.fixture(scope="module")
def registrar(fictional_client) -> Registrar:
    return Registrar(fictional_client)


@pytest.fixture(scope="module")
def source(registrar, folder) -> Registration:
    """The source the statement batches cite."""
    text = (
        "Fictional lane fixture: the Flörburg registers, Ida's registration "
        "card, Klara's interview and Nina's 1958 letter, as the stored-shapes "
        "cases cite them.\n"
    )
    path = put(folder / "source", "stored-shapes-sources.txt", text.encode())
    return register(
        registrar,
        path,
        "certificate",
        f"{PREFIX}Flörburg registers and letters",
    )


def curator_no_value(client, source: str) -> str:
    """Agnes as a curator made her: her kind and a date of death that has
    no value, each stated in `source`. No writer makes a "no value", so it
    is written here through WikibaseIntegrator."""
    properties, items = client.vocabulary()

    def cited() -> References:
        reference = Reference()
        reference.add(Item(prop_nr=properties["stated_in"], value=source))
        reference.add(String(prop_nr=properties["page_number"], value="1"))
        references = References()
        references.add(reference)
        return references

    entity = client.wbi.item.new()
    entity.labels.set("en", f"{PREFIX}Agnes Löbig")
    entity.descriptions.set("en", f"{DESCRIPTION}: a curator's item")
    entity.claims.add(
        Item(
            prop_nr=properties["instance_of"],
            value=items["human"],
            references=cited(),
        )
    )
    entity.claims.add(
        Time(
            prop_nr=properties["date_of_death"],
            snaktype=WikibaseSnakType.NO_VALUE,
            references=cited(),
        )
    )
    return entity.write(summary=f"{DESCRIPTION}: a curator's no value").id


@dataclass(frozen=True)
class Written:
    """A batch, the map it is written with, its entities' items by local
    id (and Agnes's) and its run item."""

    batch: ClaimBatch
    identity: IdentityMap
    items: dict[str, str]
    run: str


def write(client, folder, batch, cited: Registration, identity=None):
    """Write `batch` with the map `identity`, or its own, through the
    map-bound writer, given the source it cites as just registered."""
    return write_mapped(
        BatchWriter(
            client,
            artifact_qids={cited.sha1: cited.qid},
            record_dir=folder / "records",
        ),
        batch,
        identity=identity,
    )


@pytest.fixture(scope="module")
def written(fictional_client, source, folder) -> Written:
    """The batch of statement values, written once."""
    agnes = curator_no_value(fictional_client, source.qid)
    batch = ClaimBatch.model_validate(batch_content(source.sha1, agnes))
    identity = mapped(batch)
    result = write(fictional_client, folder, batch, source, identity)
    items = {**result.created_items, "agnes": agnes}
    return Written(batch, identity, items, result.run_qid)


@dataclass(frozen=True)
class Gedcom:
    export: Registration
    batch: ClaimBatch
    rahel: str


@pytest.fixture(scope="module")
def gedcom(fictional_client, registrar, folder) -> Gedcom:
    """The GEDCOM export, registered, adapted and written once."""
    path = put(folder / "export", "stored-shapes-tree.ged", GEDCOM.encode())
    export = register(
        registrar,
        path,
        "genealogical_report",
        f"{PREFIX}Klara's tree of the Löbigs",
    )
    batch = adapt_gedcom(GEDCOM, artifact=ArtifactRef.from_path(path)).batch
    result = write(fictional_client, folder, batch, export)
    return Gedcom(export, batch, result.created_items["i1"])


@dataclass(frozen=True)
class Terms:
    registrations: tuple[Registration, ...]
    runs: tuple[str, str]


@pytest.fixture(scope="module")
def terms_sent(fictional_client, registrar, folder) -> Terms:
    """The registrations and run items whose terms the cases read."""
    register_bytes = (
        "Fictional lane fixture: Cäcilie's death entry.\n".encode()
    )
    first = put(
        folder / "register", "stored-shapes-register.txt", register_bytes
    )
    copy = put(
        folder / "copy", "stored-shapes-register-copy.txt", register_bytes
    )
    at_limit = put(
        folder / "directory",
        "stored-shapes-directory.txt",
        b"Fictional lane fixture: the 1912 directory, stored shapes.\n",
    )
    registrations = (
        register(
            registrar,
            first,
            "certificate",
            REGISTER_TITLE,
            REGISTER_DESCRIPTION,
        ),
        register(
            registrar,
            copy,
            "certificate",
            REGISTER_ALIAS,
            REGISTER_DESCRIPTION,
        ),
        register(
            registrar,
            at_limit,
            "artifact",
            nfd(DIRECTORY_TITLE),
            nfd(DIRECTORY_DESCRIPTION),
        ),
    )
    records = folder / "records"
    decomposed = ensure_places_run_item(
        fictional_client, FINGERPRINTS[0], nfd(MODEL), record_dir=records
    )
    # found again under the identifier in either form
    assert (
        ensure_places_run_item(
            fictional_client, FINGERPRINTS[0], MODEL, record_dir=records
        )
        == decomposed
    )
    long = ensure_places_run_item(
        fictional_client, FINGERPRINTS[1], LONG_MODEL, record_dir=records
    )
    return Terms(registrations, (decomposed, long))


@dataclass(frozen=True)
class Marked:
    direct: str
    letters: tuple[Registration, ...]
    made: frozenset[str]
    nina: Written


@pytest.fixture(scope="module")
def marked(fictional_client, registrar, source, folder) -> Marked:
    """What holds the mark: an alias written past the writer, two copies of
    Nina's letter registered under one marked title, and Nina's batch."""
    if unicodedata.category(MARK) != "Cn":
        pytest.fail(
            f"This interpreter's Unicode {unicodedata.unidata_version} tables "
            "assign U+1E08F, so it is no character they do not know, and the "
            "cases that rest on it cannot show what the instance keeps.",
            pytrace=False,
        )
    client = fictional_client
    # an item of its own, made with the marked alias in the same write and
    # never edited again
    entity = client.wbi.item.new()
    entity.labels.set("en", f"{PREFIX}Нина Сартина, written past the writer")
    entity.descriptions.set("en", f"{DESCRIPTION}: an alias past the writer")
    entity.aliases.set("en", [f"Нина {MARKED}"])
    direct = entity.write(summary=f"{DESCRIPTION}: a marked alias").id
    # two copies of the letter's scan, other bytes under one file name in
    # two folders, under one title that holds the mark
    before = set(client.list_entity_ids())
    letters = tuple(
        register(
            registrar,
            put(
                folder / name,
                "stored-shapes-letter.txt",
                f"Fictional lane fixture: Nina's letter, {copy}.\n".encode(),
            ),
            "letter",
            LETTER,
        )
        for name, copy in (
            ("letter-original", "the original"),
            ("letter-copy", "a copy"),
        )
    )
    made = frozenset(set(client.list_entity_ids()) - before)
    batch = ClaimBatch.model_validate(nina_content(source.sha1))
    identity = mapped(batch)
    result = write(client, folder, batch, source, identity)
    nina = Written(batch, identity, dict(result.created_items), result.run_qid)
    return Marked(direct, letters, made, nina)


def test_unknown_values_are_written_once_apart_from_a_curators_no_value(
    fictional_client, source, written
):
    client = fictional_client
    items = written.items

    def deaths(key: str) -> list[dict]:
        return statements(client, items[key], "date_of_death")

    (felix,) = deaths("felix")
    assert felix["mainsnak"]["snaktype"] == "somevalue"
    assert "datavalue" not in felix["mainsnak"]
    assert felix["rank"] == "normal"
    assert blocks(client, felix) == [
        {
            "stated_in": [source.qid],
            "page_number": ["1"],
            "transcription_excerpt": ["der selige Felix"],
        },
        {"inferred_from_extraction_run": [written.run]},
    ]
    # Cäcilie's two deaths, the unknown and the dated, coexist
    assert sorted(
        each["mainsnak"]["snaktype"] for each in deaths("caecilie")
    ) == [
        "somevalue",
        "value",
    ]
    # the writer's unknown value is a statement of its own beside the
    # curator's no value, which cites the source alone
    by_type = {each["mainsnak"]["snaktype"]: each for each in deaths("agnes")}
    assert sorted(by_type) == ["novalue", "somevalue"]
    assert len(deaths("agnes")) == 2
    assert blocks(client, by_type["novalue"]) == [
        {"stated_in": [source.qid], "page_number": ["1"]}
    ]
    assert {"inferred_from_extraction_run": [written.run]} in blocks(
        client, by_type["somevalue"]
    )


def test_quantities_and_a_century_are_kept_as_wikibase_counts_them(
    fictional_client, written
):
    client = fictional_client
    _, vocabulary = client.vocabulary()
    items = written.items
    (children,) = statements(client, items["ida"], "number_of_children")
    assert children["mainsnak"]["datavalue"]["value"]["amount"] == "+2"
    (relative,) = statements(client, items["klara"], "relative")
    assert (
        relative["mainsnak"]["datavalue"]["value"]["id"] == items["nicholas"]
    )
    assert [
        value["amount"]
        for value in qualifier_values(client, relative, "degree")
    ] == ["+0"]
    assert [
        value["id"]
        for value in qualifier_values(client, relative, "kinship_class")
    ] == [vocabulary["kin_aunt_or_uncle"]]
    assert qualifier_values(client, relative, "kinship_type") == ["aunt"]
    # the 19th century, given by its first year, as Wikibase counts it
    (born,) = statements(client, items["eugen"], "date_of_birth")
    value = born["mainsnak"]["datavalue"]["value"]
    assert (value["time"], value["precision"]) == ("+1801-00-00T00:00:00Z", 7)
    # as Wikibase's own formatter shows the value on the item's page
    formatted = client.api_get(
        {
            "action": "wbformatvalue",
            "generate": "text/plain",
            "datatype": "time",
            "datavalue": json.dumps({"type": "time", "value": value}),
            "options": json.dumps({"lang": "en"}),
        }
    )
    assert formatted["result"] == "19. century"


def test_a_gedcom_export_without_a_language_is_kept_undetermined(
    fictional_client, gedcom
):
    client = fictional_client
    # every excerpt of the export's statements lands under `und`
    found = [
        statement
        for key in ("date_of_birth", "date_of_death")
        for statement in statements(client, gedcom.rahel, key)
    ]
    properties, _ = client.vocabulary()
    languages = [
        snak["datavalue"]["value"]["language"]
        for statement in found
        for block in statement.get("references", [])
        for snak in block["snaks"].get(properties["transcription_excerpt"], [])
    ]
    assert len(languages) == 3
    assert set(languages) == {UNDETERMINED}
    # the birth between two years: the first of them, its bounds kept as
    # qualifiers at year precision
    births = sorted(
        (
            born["mainsnak"]["datavalue"]["value"]["time"],
            [
                (key, value["time"], value["precision"])
                for key in ("earliest_date", "latest_date")
                for value in qualifier_values(client, born, key)
            ],
        )
        for born in statements(client, gedcom.rahel, "date_of_birth")
    )
    assert births == [
        (
            "+1870-00-00T00:00:00Z",
            [
                ("earliest_date", "+1870-00-00T00:00:00Z", 9),
                ("latest_date", "+1872-00-00T00:00:00Z", 9),
            ],
        ),
        ("+1871-00-00T00:00:00Z", []),
    ]
    # and so does every code the adapter maps a GEDCOM language to
    accepted = client.api_get(
        {
            "action": "query",
            "meta": "wbcontentlanguages",
            "wbclcontext": "monolingualtext",
        }
    )["query"]["wbcontentlanguages"]
    assert (
        sorted({*GEDCOM_LANGUAGES.values(), UNDETERMINED} - set(accepted))
        == []
    )
    # `1 DEAT Y`: a date of death of unknown value, at normal rank, cited
    # to the export at the citation's page
    (death,) = statements(client, gedcom.rahel, "date_of_death")
    assert death["mainsnak"]["snaktype"] == "somevalue"
    assert "datavalue" not in death["mainsnak"]
    assert death["rank"] == "normal"
    assert not death.get("qualifiers")
    sourced = [
        block for block in blocks(client, death) if "stated_in" in block
    ]
    assert [
        (block["stated_in"], block["page_number"]) for block in sourced
    ] == [([gedcom.export.qid], ["Blatt 12"])]


def test_text_sent_decomposed_is_kept_in_nfc_each_page_its_own_block(
    fictional_client, source, written
):
    client = fictional_client
    items = written.items
    for text in (BIRTH_NAME, KINSHIP, IDENTIFIER, BORN[BACK], BACK):
        assert nfd(text) != nfc(text)
    (name,) = statements(client, items["ida"], "birth_name")
    assert name["mainsnak"]["datavalue"]["value"] == {
        "text": nfc(BIRTH_NAME),
        "language": "de",
    }
    (relative,) = statements(client, items["hildegard"], "relative")
    assert relative["mainsnak"]["datavalue"]["value"]["id"] == items["ida"]
    assert qualifier_values(client, relative, "kinship_type") == [nfc(KINSHIP)]
    # and the kinship_type ending in U+2028, cited to page 2, left
    # nothing: the statement holds no block of that page
    assert blocks(client, relative) == [
        {
            "stated_in": [source.qid],
            "page_number": ["1"],
            "transcription_excerpt": [
                "Hildegard Löbig, Schwägerin der Verstorbenen"
            ],
        },
        {"inferred_from_extraction_run": [written.run]},
    ]
    (identifier,) = statements(client, items["town"], "whg_place_id")
    assert identifier["mainsnak"]["datavalue"]["value"] == nfc(IDENTIFIER)
    # The API gives every text back in NFC, so only the entity's RDF, served
    # from its stored revision as it is, shows the form the monolingual
    # birth name is stored in, the form the writer sent it in
    response = requests.get(
        f"{client.config.wikibase_url}/wiki/Special:EntityData/{items['ida']}.ttl",
        params={"flavor": "dump", "nocache": "1"},
        headers={"User-Agent": USER_AGENT},
        timeout=60,
    )
    response.raise_for_status()
    rdf = response.content.decode("utf-8")
    assert f'"{nfc(BIRTH_NAME)}"@de' in rdf
    assert f'"{nfd(BIRTH_NAME)}"@de' not in rdf
    # one statement of Eugen's birth, a reference block for each page the
    # source gives it on, the back's page and words in NFC, and the run's
    # block once
    (born,) = statements(client, items["eugen"], "date_of_birth")
    assert blocks(client, born) == [
        {
            "stated_in": [source.qid],
            "page_number": ["1"],
            "transcription_excerpt": [BORN["1"]],
        },
        {"inferred_from_extraction_run": [written.run]},
        {
            "stated_in": [source.qid],
            "page_number": [nfc(BACK)],
            "transcription_excerpt": [nfc(BORN[BACK])],
        },
    ]


def test_locators_are_kept_on_one_line_cleaned_up_and_within_the_limit(
    fictional_client, source, written
):
    client = fictional_client
    eugen = written.items["eugen"]
    (died,) = statements(client, eugen, "date_of_death")
    assert (
        died["mainsnak"]["datavalue"]["value"]["time"]
        == "+1909-03-16T00:00:00Z"
    )

    def place(page: str, excerpt: str) -> dict:
        return {
            "stated_in": [source.qid],
            "page_number": [page],
            "transcription_excerpt": [excerpt],
        }

    kept = blocks(client, died)
    assert kept == [
        place(*CONTROL_KEPT),
        {"inferred_from_extraction_run": [written.run]},
        place(*LINES_KEPT),
        *(place("12", cut(excerpt, TEXT_LIMIT)) for excerpt in LONG_EXCERPTS),
        place(cut(PAGE_OVER, TEXT_LIMIT), DIED),
        place(cut(PAGE_ON, TEXT_LIMIT), DIED),
    ]
    assert all(
        len(text) <= TEXT_LIMIT
        for block in kept
        for values in block.values()
        for text in values
    )
    # the cause of death at the limit, whole, on its page at the limit,
    # whole: the writer's limit is the instance's, counted in NFC
    (cause,) = statements(client, eugen, "cause_of_death")
    assert cause["mainsnak"]["datavalue"]["value"] == {
        "text": nfc(CAUSE_AT),
        "language": "de",
    }
    assert blocks(client, cause) == [
        place(nfc(PAGE_AT), CAUSE_EXCERPT),
        {"inferred_from_extraction_run": [written.run]},
    ]
    # nothing of the claims whose value the instance would refuse or
    # change is on it, and the rest of the batch is written
    for key in ("age_at_death", "nickname"):
        assert statements(client, eugen, key) == []


def test_terms_are_kept_trimmed_cleaned_up_in_nfc_and_within_the_limit(
    fictional_client, terms_sent
):
    client = fictional_client
    register, copy, at_limit = terms_sent.registrations
    # the same bytes under another title: the one item, which takes it as
    # an alias
    assert copy.qid == register.qid
    assert terms(client, register.qid) == {
        "label": REGISTER_TITLE_KEPT,
        "description": REGISTER_DESCRIPTION_KEPT,
        "aliases": [REGISTER_ALIAS_KEPT],
    }
    assert len(nfc(DIRECTORY_TITLE)) == TERM_LIMIT
    assert terms(client, at_limit.qid) == {
        "label": nfc(DIRECTORY_TITLE),
        "description": DIRECTORY_DESCRIPTION_CUT,
        "aliases": [],
    }
    assert len(DIRECTORY_DESCRIPTION_CUT) == TERM_LIMIT
    # a run item's label sent decomposed, kept in NFC, and one longer than
    # a term holds, cut with the digest of the whole label
    for qid, label in zip(terms_sent.runs, RUN_LABELS, strict=True):
        assert terms(client, qid)["label"] == label
    assert len(RUN_LABELS[1]) <= TERM_LIMIT


def test_a_character_python_does_not_know_is_kept_in_the_instances_order(
    fictional_client, source, marked
):
    client = fictional_client
    sent = f"Нина {MARKED}"
    assert nfc(sent) == sent
    # the dot below now comes before the i: the instance's NFC, by Unicode
    # 15.0's tables, is not Python's, by its own
    (kept,) = terms(client, marked.direct)["aliases"]
    assert kept == f"Нина {MARKED_KEPT}"
    assert kept != nfc(sent)
    # so the registrar cannot tell whether the marked title is free, and
    # gives each copy's label its content tag: both register, and their
    # writes make no item but the two artifacts
    qids = [letter.qid for letter in marked.letters]
    assert len(set(qids)) == 2
    assert marked.made == set(qids)
    for letter in marked.letters:
        tag = hashlib.sha1(letter.path.read_bytes()).hexdigest()[:8]
        assert terms(client, letter.qid)["label"] == (
            f"{PREFIX}letter of Нина {MARKED_KEPT} [{tag}]"
        )
    # and the writer refuses the kinship whose qualifier holds the mark,
    # and writes Nina's married name with its two references
    nina = marked.nina.items["nina"]
    assert statements(client, nina, "relative") == []
    (married,) = statements(client, nina, "married_name")
    assert married["mainsnak"]["datavalue"]["value"] == {
        "text": "Лёбиг",
        "language": "ru",
    }
    assert blocks(client, married) == [
        {
            "stated_in": [source.qid],
            "page_number": ["1"],
            "transcription_excerpt": ["по мужу Лёбиг"],
        },
        {"inferred_from_extraction_run": [marked.nina.run]},
    ]


def test_a_repeated_write_through_a_fresh_client_sends_no_edit(
    fictional_client, folder, source, written, gedcom, terms_sent, marked
):
    client = CountingClient(fictional_client.config)
    before = watermark(client)
    records = folder / "records"
    registrar = Registrar(client)
    for registration in (
        source,
        gedcom.export,
        *terms_sent.registrations,
        *marked.letters,
    ):
        again = registrar.register_artifact(
            registration.path,
            registration.kind,
            registration.title,
            registration.description,
        )
        assert (again.artifact_qid, again.created) == (registration.qid, False)
    for fingerprint, model, qid in (
        (FINGERPRINTS[0], nfd(MODEL), terms_sent.runs[0]),
        (FINGERPRINTS[0], MODEL, terms_sent.runs[0]),
        (FINGERPRINTS[1], LONG_MODEL, terms_sent.runs[1]),
    ):
        assert (
            ensure_places_run_item(
                client, fingerprint, model, record_dir=records
            )
            == qid
        )
    for batch in (written, marked.nina):
        write(client, folder, batch.batch, source, batch.identity)
    # the export adapted again: the same batch but for its run's time
    adapted = adapt_gedcom(
        gedcom.export.path.read_text(encoding="utf-8"),
        artifact=ArtifactRef.from_path(gedcom.export.path),
    ).batch.model_copy(update={"extraction_run": gedcom.batch.extraction_run})
    assert adapted == gedcom.batch
    write(client, folder, adapted, gedcom.export)
    assert client.writes() == Counter()
    assert client.unclassified() == []
    assert watermark(client) == before

    # the claims sent decomposed, given again in NFC by a later run: they
    # find their items and statements and add nothing to them, not even
    # the later run's block; its run is a new item, and the only new
    # entity. Pages other than entities', such as the creation records
    # the run item's mint writes, are not compared.
    entities = set(client.list_entity_ids())
    kept = sorted({source.qid, *written.items.values()})
    revisions = client.entity_revisions(kept)
    claims = [
        claim
        for claim in written.batch.model_dump(mode="json")["claims"]
        if in_form(claim, "NFC") != claim
    ]
    assert len(claims) == 6
    later = ClaimBatch.model_validate(
        in_form({"extraction_run": LATER, "claims": claims}, "NFC")
    )
    run = write(client, folder, later, source, written.identity).run_qid
    assert set(client.list_entity_ids()) - entities == {run}
    assert client.entity_revisions(kept) == revisions
    assert client.writes()["item-create"] == 1
