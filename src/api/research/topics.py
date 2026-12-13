"""The constant topic set and source register for the daily research job (RESEARCH_LAYER §2, §4).

`topic_queries.json` is a repository constant (RESEARCH-02). Every outbound query of the job is
built from it, a fixed scope and a date window, never from owner data (§2.2 rule 1). This module
reads and checks the file once per run and turns it into `research.topic` rows; it also holds
the `research.source` register (hosts, terms pages and attributions, reviewed 11 December 2026
in `docs/research/research-sources.md`).

The owner may switch off whole groups (`topics.disabled_groups` in research.json); a disabled
group is not queried at all, so coverage stays uniform inside every enabled group (§2.2 rule 2).
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .normalise import TOPIC_KEY
from .sources import SourceError, biorxiv, crossref, ctgov, europepmc, openalex, pubmed

TOPIC_FILE = Path(__file__).with_name("topic_queries.json")
MAX_TOPIC_FILE_BYTES = 1024 * 1024
MAX_TOPICS = 1_000
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,31}")
_GROUP = re.compile(r"[a-z0-9_]{1,64}")
_ORIGINS = {"exam": "catalogue", "activity": "vocabulary", "goal": "vocabulary"}
SERVERS = ("medrxiv", "biorxiv")


class TopicFileError(ValueError):
    """The topic file cannot be used; carries a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Topic:
    key: str
    label: str
    group: str
    query: Mapping[str, Any]

    @property
    def origin(self) -> str:
        return _ORIGINS[self.key.split(":", 1)[0]]


@dataclass(frozen=True)
class TopicSet:
    version: str
    scope: Mapping[str, Any]
    topics: Mapping[str, Topic] = field(default_factory=dict)

    def groups(self) -> list[str]:
        return sorted({topic.group for topic in self.topics.values()})

    def enabled(self, disabled_groups: Iterable[str] = ()) -> dict[str, Topic]:
        """Enabled topics in key order (the request order is fixed for a given file)."""
        off = set(disabled_groups)
        return {
            key: self.topics[key]
            for key in sorted(self.topics)
            if self.topics[key].group not in off
        }

    def queries(self, disabled_groups: Iterable[str] = ()) -> dict[str, Mapping[str, Any]]:
        """Topic key -> the file's entry, as the source modules expect it."""
        return {key: topic.query for key, topic in self.enabled(disabled_groups).items()}

    def servers(self) -> tuple[str, ...]:
        listed = self.scope.get("preprint_servers")
        return tuple(server for server in SERVERS if server in listed) if listed else ()

    def rows(self, disabled_groups: Iterable[str] = ()) -> list[dict[str, Any]]:
        """`research.topic` rows; topics of a disabled group are stored with enabled = false."""
        off = set(disabled_groups)
        return [
            {
                "topic_key": key,
                "label": topic.label,
                "group_key": topic.group,
                "origin": topic.origin,
                "enabled": topic.group not in off,
                "query_version": self.version,
            }
            for key, topic in sorted(self.topics.items())
        ]


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise TopicFileError("topic-file-invalid")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise TopicFileError("topic-file-invalid")
    return value


def parse_topics(data: Any) -> TopicSet:
    """Check the decoded file: keys, labels, groups and the three query parts of every topic."""
    if not isinstance(data, Mapping) or set(data) != {"version", "scope", "topics"}:
        raise TopicFileError("topic-file-invalid")
    version = data["version"]
    if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
        raise TopicFileError("topic-file-version-invalid")
    scope = data["scope"]
    topics = data["topics"]
    if not isinstance(scope, Mapping) or not isinstance(topics, Mapping) or not topics:
        raise TopicFileError("topic-file-invalid")
    if len(topics) > MAX_TOPICS:
        raise TopicFileError("topic-file-too-large")
    servers = scope.get("preprint_servers", [])
    if not isinstance(servers, list) or not set(servers) <= set(SERVERS):
        raise TopicFileError("topic-file-invalid")
    parsed: dict[str, Topic] = {}
    for key, entry in topics.items():
        if not isinstance(key, str) or TOPIC_KEY.fullmatch(key) is None:
            raise TopicFileError("topic-key-invalid")
        if key.split(":", 1)[0] not in _ORIGINS:
            # Custom topics are deferred (RD2); none may come from the repository file.
            raise TopicFileError("topic-key-invalid")
        if not isinstance(entry, Mapping):
            raise TopicFileError("topic-file-invalid")
        group = entry.get("group")
        if not isinstance(group, str) or _GROUP.fullmatch(group) is None:
            raise TopicFileError("topic-group-invalid")
        label = _text(entry.get("label"), 120)
        try:
            pubmed.build_term(entry, scope)
            ctgov.topic_params(entry)
        except SourceError:
            raise TopicFileError("topic-query-invalid") from None
        parsed[key] = Topic(key, label, group, MappingProxyType(dict(entry)))
    try:
        biorxiv.TopicMatcher({key: topic.query for key, topic in parsed.items()})
    except SourceError:
        raise TopicFileError("topic-match-invalid") from None
    return TopicSet(version, MappingProxyType(dict(scope)), MappingProxyType(parsed))


def load_topics(path: Path = TOPIC_FILE) -> TopicSet:
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_TOPIC_FILE_BYTES + 1)
    except OSError:
        raise TopicFileError("topic-file-unreadable") from None
    if len(raw) > MAX_TOPIC_FILE_BYTES:
        raise TopicFileError("topic-file-too-large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TopicFileError("topic-file-invalid") from None
    return parse_topics(data)


# ---------------------------------------------------------------------- source register

RIGHTS_REVIEWED_ON = date(2026, 12, 11)


@dataclass(frozen=True)
class Source:
    source_id: str
    host: str
    terms_url: str
    attribution: str

    def row(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "host": self.host,
            "terms_url": self.terms_url,
            "attribution": self.attribution,
            "rights_reviewed_on": RIGHTS_REVIEWED_ON,
        }


# Terms pages and attributions as recorded in docs/research/research-sources.md (RESEARCH-02).
SOURCES: tuple[Source, ...] = (
    Source(
        pubmed.SOURCE_ID,
        pubmed.HOST,
        "https://www.nlm.nih.gov/databases/download/terms_and_conditions.html",
        pubmed.ATTRIBUTION,
    ),
    Source(
        europepmc.SOURCE_ID,
        europepmc.HOST,
        "https://www.ebi.ac.uk/about/terms-of-use/",
        europepmc.ATTRIBUTION,
    ),
    Source(
        ctgov.SOURCE_ID,
        ctgov.HOST,
        "https://clinicaltrials.gov/about-site/terms-conditions",
        f"Source: {ctgov.ATTRIBUTION}",
    ),
    Source(
        biorxiv.SOURCE_ID,
        biorxiv.HOST,
        "https://www.medrxiv.org/about/FAQ",
        "medRxiv and bioRxiv",
    ),
    Source(
        crossref.SOURCE_ID,
        crossref.HOST,
        "https://www.crossref.org/documentation/retrieve-metadata/rest-api/",
        crossref.ATTRIBUTION,
    ),
    Source(
        openalex.SOURCE_ID,
        openalex.HOST,
        "https://help.openalex.org/how-to-use-the-api/rate-limits-and-authentication",
        openalex.ATTRIBUTION,
    ),
    Source(
        "openrouter",
        "openrouter.ai",
        "https://openrouter.ai/terms",
        "OpenRouter",
    ),
)
