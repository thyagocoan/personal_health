"""Request builders and parsers for the public research sources.

Every request is built from repository constants (`topic_queries.json`), a date window and
identifiers the services returned (RESEARCH_LAYER §2.2). Nothing here reads owner data.
"""

import re
from collections.abc import Mapping
from datetime import date
from typing import NamedTuple

from ..egress import FetchError
from ..normalise import TOPIC_KEY, Item

# A five-year backfill plus slack; anything longer is a configuration error.
MAX_WINDOW_DAYS = 6 * 366
MAX_QUERY_CHARS = 2_000
_QUERY_TEXT = re.compile(r"[^\x00-\x1f\x7f]{1,2000}")


class SourceError(FetchError):
    """A source-level failure: a bad request input or a response the source should not send."""


class Window(NamedTuple):
    """An inclusive date window."""

    start: date
    end: date


class Rejected(NamedTuple):
    """A record left out of a parse, with the identifier when one was readable."""

    identifier: str | None
    code: str


class ParseResult(NamedTuple):
    items: list[Item]
    rejected: list[Rejected]


def check_window(window: Window | tuple[date, date]) -> Window:
    start, end = window
    if not isinstance(start, date) or not isinstance(end, date) or start > end:
        raise SourceError("window-invalid")
    if (end - start).days > MAX_WINDOW_DAYS:
        raise SourceError("window-too-long")
    return Window(start, end)


def check_topic_key(topic_key: str) -> str:
    if not isinstance(topic_key, str) or TOPIC_KEY.fullmatch(topic_key) is None:
        raise SourceError("topic-invalid")
    return topic_key


def query_text(value: object) -> str:
    """A constant query string from the topic file, bounded and free of control characters."""
    if not isinstance(value, str) or _QUERY_TEXT.fullmatch(value.strip()) is None:
        raise SourceError("query-invalid")
    return value.strip()


def mapping(value: object) -> Mapping:
    if not isinstance(value, Mapping):
        raise SourceError("query-invalid")
    return value
