"""Normalised research items, canonical keys, content hashes and de-duplication.

RESEARCH_LAYER §3.2 step 8 and §4 (`research.item`, `item_text`, `item_link`, `item_topic`).

Canonical keys, by kind:

- article: `pmid:<n>`, else `doi:<doi>`;
- preprint: `ppr:<server>:<doi>` when the server and DOI are known, else `pmid:<n>`, else
  `doi:<doi>`;
- trial: `nct:<NCT id>`.

A preprint and its journal version stay separate items, joined by links. Link relations read
"from_item <relation> to_key":

- `retraction_in`, `erratum_in`, `concern_in`: the notice that retracts, corrects or raises a
  concern about from_item;
- `trial_of`: to_key is a registered trial that from_item reports;
- `publication_of`: to_key is a publication of the trial from_item;
- `preprint_of`: to_key is an earlier preprint of from_item;
- `published_as`: from_item, a preprint, was published as to_key.

`content_sha256` covers every stored field except topics and timestamps, so an unchanged hash
means nothing to write. `text_sha256` covers only what is chunked or summarised.
"""

import dataclasses
import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

KINDS = ("article", "preprint", "trial")
STATUSES = ("active", "corrected", "concern", "withdrawn", "retracted")
# Ordered by severity; a merge keeps the most severe status any source reports.
_SEVERITY = {status: rank for rank, status in enumerate(STATUSES)}
STATUS_SOURCES = ("pubmed", "crossref", "openalex", "ctgov", "biorxiv")
RIGHTS_CLASSES = ("public_domain", "open_cc", "abstract_only", "preprint_licence", "registry")
POPULATION_TAGS = ("human", "animal", "human_and_animal", "unknown")
TEXT_PARTS = ("abstract", "trial_summary", "full_text")
RELATIONS = (
    "retraction_in",
    "erratum_in",
    "concern_in",
    "trial_of",
    "publication_of",
    "preprint_of",
    "published_as",
)
PREPRINT_SERVERS = ("medrxiv", "biorxiv")
MAX_BODY = 20_000
MAX_TITLE = 1_000
MAX_JOURNAL = 300
MAX_LABEL = 120
MAX_STUDY_TYPES = 24
MAX_TEXT_PARTS = 40
MAX_LINKS = 200
# RESEARCH-LIBRARY-DETAILS (migration 0009): display names in the source's order, and the
# ClinicalTrials.gov lead sponsor. Display metadata only: not part of `content_sha256`.
MAX_AUTHORS = 25
MAX_AUTHOR = 200
MAX_SPONSOR = 300
DETAIL_FIELDS = frozenset({"authors", "sponsor"})
TOPIC_KEY = re.compile(r"(?:exam|activity|goal|custom):[a-z0-9_]{1,64}")
_DOI = re.compile(r"10\.[0-9]{4,9}/[\x21-\x7e]{1,250}")
_DOI_PREFIX = re.compile(r"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_NCT = re.compile(r"NCT[0-9]{8}")
_PMCID = re.compile(r"PMC[0-9]{1,10}")
_KEY = re.compile(
    r"pmid:[1-9][0-9]{0,9}|doi:10\.[0-9]{4,9}/[\x21-\x7e]{1,250}|nct:NCT[0-9]{8}"
    r"|ppr:(?:medrxiv|biorxiv):10\.[0-9]{4,9}/[\x21-\x7e]{1,250}"
)
_SLUG = re.compile(r"[^a-z0-9]+")
_LANGUAGE = re.compile(r"[a-z]{2,3}")


class InvalidItem(ValueError):
    """A record that cannot become an item; carries a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def clean_text(value: object, limit: int, *, keep_newlines: bool = False) -> str | None:
    """NFC text without control or format characters, whitespace collapsed; None when empty.

    Raises InvalidItem("text-too-long") rather than truncate the source's words.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidItem("text-invalid")
    text = unicodedata.normalize("NFC", value)
    kept = []
    for char in text:
        if char in "\r\n" and keep_newlines:
            kept.append("\n")
        elif char.isspace():
            kept.append(" ")
        elif not unicodedata.category(char).startswith("C"):
            kept.append(char)
    text = "".join(kept)
    if keep_newlines:
        lines = [" ".join(line.split()) for line in text.split("\n")]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    else:
        text = " ".join(text.split())
    if not text:
        return None
    if len(text) > limit:
        raise InvalidItem("text-too-long")
    return text


def slug(value: str, limit: int = 64) -> str | None:
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return _SLUG.sub("_", ascii_text).strip("_")[:limit].strip("_") or None


def normalise_doi(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = _DOI_PREFIX.sub("", value.strip()).strip().rstrip(".").lower()
    return text if _DOI.fullmatch(text) else None


def normalise_pmid(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit() and len(value.strip()) <= 10:
        number = int(value.strip())
    else:
        return None
    return number if 0 < number < 10_000_000_000 else None


def normalise_nct(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    return text if _NCT.fullmatch(text) else None


def normalise_pmcid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    return text if _PMCID.fullmatch(text) else None


def normalise_licence(value: object) -> str | None:
    """A short lower-case licence label, for example `cc by` or `cc by-nc-nd`."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.strip().lower().replace("_", " ").split())
    return text if re.fullmatch(r"[a-z0-9][a-z0-9 .\-]{0,63}", text) else None


def rights_class_for(kind: str, licence: str | None) -> str:
    """RESEARCH_LAYER §1.2 rights classes. Only the licence string decides open classes."""
    if kind == "trial":
        return "registry"
    if kind == "preprint":
        return "preprint_licence"
    if licence is None:
        return "abstract_only"
    if licence in {"public domain", "pd", "us government work"}:
        return "public_domain"
    if licence.startswith(("cc by", "cc-by", "cc0")):
        return "open_cc"
    return "abstract_only"


def canonical_key(
    kind: str,
    *,
    pmid: int | None = None,
    doi: str | None = None,
    nct_id: str | None = None,
    preprint_server: str | None = None,
) -> str:
    if kind == "trial":
        if nct_id is None:
            raise InvalidItem("missing-identifier")
        return f"nct:{nct_id}"
    if kind == "preprint" and preprint_server in PREPRINT_SERVERS and doi is not None:
        return f"ppr:{preprint_server}:{doi}"
    if pmid is not None:
        return f"pmid:{pmid}"
    if doi is not None:
        return f"doi:{doi}"
    raise InvalidItem("missing-identifier")


@dataclass(frozen=True, order=True)
class TextPart:
    ordinal: int
    part: str
    section_label: str | None
    body: str


@dataclass(frozen=True, order=True)
class Link:
    relation: str
    to_key: str


@dataclass(frozen=True, kw_only=True)
class Item:
    """One public record. `canonical_key` and `rights_class` are derived, never passed in."""

    kind: str
    source_id: str
    title: str
    record_revision: str
    pmid: int | None = None
    pmcid: str | None = None
    doi: str | None = None
    nct_id: str | None = None
    preprint_server: str | None = None
    preprint_version: int | None = None
    published_version_key: str | None = None
    journal: str | None = None
    language: str | None = None
    published_date: date | None = None
    entry_date: date | None = None
    study_type: tuple[str, ...] = ()
    population_tag: str = "unknown"
    journal_flags: tuple[str, ...] = ()
    status: str = "active"
    status_sources: tuple[str, ...] = ()
    licence: str | None = None
    is_open_access: bool | None = None
    trial_status: str | None = None
    trial_phase: str | None = None
    authors: tuple[str, ...] = ()
    sponsor: str | None = None
    texts: tuple[TextPart, ...] = ()
    links: tuple[Link, ...] = ()
    topics: frozenset[str] = frozenset()
    canonical_key: str = field(init=False)
    rights_class: str = field(init=False)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise InvalidItem("kind-invalid")
        if self.status not in STATUSES:
            raise InvalidItem("status-invalid")
        if self.population_tag not in POPULATION_TAGS:
            raise InvalidItem("population-invalid")
        if not self.title or len(self.title) > MAX_TITLE:
            raise InvalidItem("title-invalid")
        if self.journal is not None and len(self.journal) > MAX_JOURNAL:
            raise InvalidItem("journal-invalid")
        if not self.record_revision or len(self.record_revision) > 64:
            raise InvalidItem("revision-invalid")
        if self.language is not None and _LANGUAGE.fullmatch(self.language) is None:
            raise InvalidItem("language-invalid")
        if self.pmid is not None and normalise_pmid(self.pmid) != self.pmid:
            raise InvalidItem("pmid-invalid")
        if self.doi is not None and normalise_doi(self.doi) != self.doi:
            raise InvalidItem("doi-invalid")
        if self.nct_id is not None and normalise_nct(self.nct_id) != self.nct_id:
            raise InvalidItem("nct-invalid")
        if self.pmcid is not None and normalise_pmcid(self.pmcid) != self.pmcid:
            raise InvalidItem("pmcid-invalid")
        if self.licence is not None and normalise_licence(self.licence) != self.licence:
            raise InvalidItem("licence-invalid")
        if self.preprint_server is not None and self.preprint_server not in PREPRINT_SERVERS:
            raise InvalidItem("server-invalid")
        if self.published_version_key is not None and not _KEY.fullmatch(
            self.published_version_key
        ):
            raise InvalidItem("key-invalid")
        if len(self.study_type) > MAX_STUDY_TYPES or not all(
            isinstance(value, str) and slug(value) == value for value in self.study_type
        ):
            raise InvalidItem("study-type-invalid")
        if not all(isinstance(value, str) and slug(value) == value for value in self.journal_flags):
            raise InvalidItem("journal-flag-invalid")
        if not set(self.status_sources) <= set(STATUS_SOURCES):
            raise InvalidItem("status-source-invalid")
        if len(self.authors) > MAX_AUTHORS or not all(
            isinstance(name, str) and 0 < len(name) <= MAX_AUTHOR and "\x1f" not in name
            for name in self.authors
        ):
            raise InvalidItem("authors-invalid")
        if self.sponsor is not None and not (
            isinstance(self.sponsor, str) and 0 < len(self.sponsor) <= MAX_SPONSOR
        ):
            raise InvalidItem("sponsor-invalid")
        if not all(isinstance(topic, str) and TOPIC_KEY.fullmatch(topic) for topic in self.topics):
            raise InvalidItem("topic-invalid")
        if len(self.texts) > MAX_TEXT_PARTS or len(self.links) > MAX_LINKS:
            raise InvalidItem("too-many-parts")
        for text in self.texts:
            if (
                text.part not in TEXT_PARTS
                or not text.body
                or len(text.body) > MAX_BODY
                or (text.section_label is not None and len(text.section_label) > MAX_LABEL)
            ):
                raise InvalidItem("text-invalid")
        if [text.ordinal for text in self.texts] != list(range(len(self.texts))):
            raise InvalidItem("text-order-invalid")
        for link in self.links:
            if link.relation not in RELATIONS or not _KEY.fullmatch(link.to_key):
                raise InvalidItem("link-invalid")
        # Sets are stored sorted, so equal content always hashes equally.
        object.__setattr__(self, "study_type", tuple(sorted(set(self.study_type))))
        object.__setattr__(self, "journal_flags", tuple(sorted(set(self.journal_flags))))
        object.__setattr__(self, "status_sources", tuple(sorted(set(self.status_sources))))
        object.__setattr__(self, "links", tuple(sorted(set(self.links))))
        object.__setattr__(self, "topics", frozenset(self.topics))
        object.__setattr__(
            self,
            "canonical_key",
            canonical_key(
                self.kind,
                pmid=self.pmid,
                doi=self.doi,
                nct_id=self.nct_id,
                preprint_server=self.preprint_server,
            ),
        )
        object.__setattr__(self, "rights_class", rights_class_for(self.kind, self.licence))


def clean_authors(names: Iterable[object]) -> tuple[str, ...]:
    """Display names in order: cleaned, empty ones dropped, each cut to MAX_AUTHOR characters
    and at most MAX_AUTHORS kept (the page shows the first and "et al.")."""
    kept: list[str] = []
    for name in names:
        try:
            text = clean_text(name, 10 * MAX_AUTHOR)
        except InvalidItem:
            continue
        if text:
            kept.append(text[:MAX_AUTHOR].rstrip())
        if len(kept) == MAX_AUTHORS:
            break
    return tuple(kept)


def clean_sponsor(value: object) -> str | None:
    try:
        text = clean_text(value, 10 * MAX_SPONSOR)
    except InvalidItem:
        return None
    return text[:MAX_SPONSOR].rstrip() if text else None


def make_texts(parts: Iterable[tuple[str, str | None, str]]) -> tuple[TextPart, ...]:
    """Number (part, label, body) triples in order."""
    return tuple(
        TextPart(ordinal, part, label, body) for ordinal, (part, label, body) in enumerate(parts)
    )


def _stored(item: Item, *, text_only: bool) -> dict:
    texts = [[text.part, text.section_label, text.body] for text in item.texts]
    if text_only:
        return {
            "kind": item.kind,
            "title": item.title,
            "journal": item.journal,
            "year": item.published_date.year if item.published_date else None,
            "study_type": list(item.study_type),
            "texts": texts,
        }
    values = {}
    for spec in dataclasses.fields(item):
        if spec.name in {"topics", "texts", "links"} or spec.name in DETAIL_FIELDS:
            continue
        value = getattr(item, spec.name)
        if isinstance(value, date):
            value = value.isoformat()
        elif isinstance(value, tuple):
            value = list(value)
        values[spec.name] = value
    values["texts"] = texts
    values["links"] = [[link.relation, link.to_key] for link in item.links]
    return values


def _digest(values: dict) -> bytes:
    encoded = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).digest()


def content_sha256(item: Item) -> bytes:
    """Hash of every stored field except topics; compare with `research.item.content_sha256`."""
    return _digest(_stored(item, text_only=False))


def text_sha256(item: Item) -> bytes:
    """Hash of the fields that are chunked or summarised (title, journal, year, type, text)."""
    return _digest(_stored(item, text_only=True))


def identifier_keys(item: Item) -> frozenset[str]:
    """Every key the item is known by, for looking up an existing row before an insert."""
    keys = {item.canonical_key}
    if item.pmid is not None:
        keys.add(f"pmid:{item.pmid}")
    if item.doi is not None and item.kind != "preprint":
        keys.add(f"doi:{item.doi}")
    if item.nct_id is not None and item.kind == "trial":
        keys.add(f"nct:{item.nct_id}")
    return frozenset(keys)


def _more_severe(left: str, right: str) -> str:
    return left if _SEVERITY[left] >= _SEVERITY[right] else right


def merge(existing: Item, incoming: Item) -> Item:
    """Combine two records of the same item.

    The incoming record wins for fields it carries. Fields it lacks (for example the licence
    an enrichment added) keep the existing value. Topics, links and status sources are unions,
    and the most severe status wins, so a later source cannot undo a retraction.
    """
    if existing.kind != incoming.kind or not identifier_keys(existing) & identifier_keys(incoming):
        raise InvalidItem("merge-mismatch")
    values = {}
    for spec in dataclasses.fields(Item):
        if not spec.init:
            continue
        name = spec.name
        old, new = getattr(existing, name), getattr(incoming, name)
        if name == "topics":
            values[name] = old | new
        elif name in {"links", "status_sources", "journal_flags"}:
            values[name] = tuple(set(old) | set(new))
        elif name == "status":
            values[name] = _more_severe(old, new)
        elif isinstance(new, tuple):
            values[name] = new or old
        else:
            values[name] = old if new is None else new
    return Item(**values)


def is_changed(stored_sha256: bytes | None, item: Item) -> bool:
    return stored_sha256 != content_sha256(item)


def deduplicate(items: Iterable[Item]) -> list[Item]:
    """Collapse records that share an identifier and kind, in first-seen order."""
    merged: list[Item | None] = []
    index: dict[tuple[str, str], int] = {}
    for item in items:
        keys = {(item.kind, key) for key in identifier_keys(item)}
        positions = sorted({index[key] for key in keys if key in index})
        if not positions:
            position = len(merged)
            merged.append(item)
            combined = item
        else:
            # The incoming record may bridge groups that share no identifier with each other,
            # so it joins the first group before the others are absorbed.
            position = positions[0]
            first = merged[position]
            combined = item if first is None else merge(first, item)
            for other in positions[1:]:
                absorbed = merged[other]
                if absorbed is not None:
                    combined = merge(absorbed, combined)
                merged[other] = None
                for key, value in index.items():
                    if value == other:
                        index[key] = position
            merged[position] = combined
        for key in identifier_keys(combined):
            index[(combined.kind, key)] = position
    return [item for item in merged if item is not None]


def version_links(preprint: Item, article: Item) -> tuple[Item, Item]:
    """Link a preprint and its journal version both ways; they are never merged."""
    if preprint.kind != "preprint" or article.kind != "article":
        raise InvalidItem("version-link-invalid")
    linked_preprint = dataclasses.replace(
        preprint,
        published_version_key=article.canonical_key,
        links=preprint.links + (Link("published_as", article.canonical_key),),
    )
    linked_article = dataclasses.replace(
        article, links=article.links + (Link("preprint_of", preprint.canonical_key),)
    )
    return linked_preprint, linked_article
