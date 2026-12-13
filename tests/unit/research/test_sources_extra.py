"""RESEARCH-06 sources: medRxiv/bioRxiv, Crossref, OpenAlex, and the ClinicalTrials.gov
processing date, over a fake transport with synthetic fixtures."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from urllib.parse import parse_qsl, urlsplit

import pytest

from api.research import egress
from api.research.egress import (
    EgressClient,
    EgressError,
    EgressRequest,
    EgressResponse,
    MalformedResponse,
)
from api.research.normalise import Item, Link
from api.research.sources import SourceError, Window, biorxiv, crossref, ctgov, openalex

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests" / "fixtures" / "research" / "extra"
JSON = MappingProxyType({"content-type": "application/json"})
WINDOW = Window(date(2026, 12, 8), date(2026, 12, 10))
TOPICS = {
    "exam:ferritin": {"local_match": ["ferritin", "ferritina"]},
    "exam:hba1c": {"local_match": ["hba1c", "glycated haemoglobin", "glycated hemoglobin"]},
    "exam:igf_1": {"local_match": ["igf-1", "igf-i"]},
    "exam:lipoprotein_a": {"local_match": ["lp(a)", "lipoprotein(a)"]},
}
FORBIDDEN_HEADERS = {"cookie", "referer", "from", "authorization"}


def fixture(*parts: str) -> bytes:
    return FIXTURES.joinpath(*parts).read_bytes()


class FakeTransport:
    """Routes by host and path to queued replies; records every request."""

    def __init__(self, routes: dict[tuple[str, str], list[EgressResponse]]):
        self.routes = {key: list(value) for key, value in routes.items()}
        self.sent: list[EgressRequest] = []

    def __call__(self, request: EgressRequest) -> EgressResponse:
        self.sent.append(request)
        queue = self.routes[(request.host, request.target.partition("?")[0])]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def params(self, index: int) -> list[tuple[str, str]]:
        return parse_qsl(urlsplit(self.sent[index].target).query, keep_blank_values=True)

    def paths(self) -> list[str]:
        return [sent.target.partition("?")[0] for sent in self.sent]


def client_for(transport: FakeTransport) -> EgressClient:
    return EgressClient(
        transport=transport,
        clock=lambda: 0.0,
        sleep=lambda _: None,
        now=lambda: datetime(2026, 12, 11, tzinfo=UTC),
    )


def reply(body: bytes | dict, headers: dict[str, str] | None = None) -> EgressResponse:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return EgressResponse(200, MappingProxyType({**JSON, **(headers or {})}), data)


def assert_anonymous(transport: FakeTransport) -> None:
    """RT2 and RD9: no identifying header, parameter or value on any request."""
    for sent in transport.sent:
        assert sent.headers["User-Agent"] == egress.USER_AGENT
        assert not {name.lower() for name in sent.headers} & FORBIDDEN_HEADERS
        names = {name.lower() for name, _ in parse_qsl(urlsplit(sent.target).query)}
        assert not names & egress.FORBIDDEN_PARAMS
        assert "@" not in sent.target


# ---------------------------------------------------------------------------------------------
# Local topic matching


def test_matcher_uses_whole_words_folded_accents_and_dashes():
    matcher = biorxiv.TopicMatcher(TOPICS)
    assert matcher.match("Serum FERRITIN levels") == {"exam:ferritin"}
    assert matcher.match("Ferritina sérica") == {"exam:ferritin"}
    assert matcher.match("Ferritinaemia, an invented word") == frozenset()
    assert matcher.match("IGF-1R signalling") == frozenset()
    assert matcher.match("IGF‑1 and IGF–1 with odd dashes") == {"exam:igf_1"}
    assert matcher.match("Plasma Lp(a) was high") == {"exam:lipoprotein_a"}
    assert matcher.match("Glycated\n  haemoglobin", None, "ferritin") == {
        "exam:hba1c",
        "exam:ferritin",
    }
    assert matcher.match(None) == frozenset()


def test_matcher_builds_from_the_repository_topic_file():
    data = json.loads((ROOT / "src" / "api" / "research" / "topic_queries.json").read_text("utf-8"))
    matcher = biorxiv.TopicMatcher(data["topics"])
    assert "exam:ferritin" in matcher.match("A study of serum ferritin")


def test_matcher_refuses_an_invalid_topic_key():
    with pytest.raises(SourceError) as raised:
        biorxiv.TopicMatcher({"Ferritin": {"local_match": ["ferritin"]}})
    assert raised.value.code == "topic-invalid"


@pytest.mark.parametrize(
    "topics",
    [
        {},
        {"exam:ferritin": {"local_match": []}},
        {"exam:ferritin": {"local_match": ["Ferritin"]}},
        {"exam:ferritin": {"local_match": ["ferritina  serica"]}},
        {"exam:ferritin": {"local_match": ["x" * 81]}},
        {"exam:ferritin": {"local_match": "ferritin"}},
        {"exam:ferritin": "ferritin"},
    ],
)
def test_matcher_refuses_invalid_topic_vocabulary(topics):
    with pytest.raises(SourceError) as raised:
        biorxiv.TopicMatcher(topics)
    assert raised.value.code == "query-invalid"


# ---------------------------------------------------------------------------------------------
# medRxiv and bioRxiv


def feed_transport() -> FakeTransport:
    return FakeTransport(
        {
            (biorxiv.HOST, "/details/medrxiv/2026-12-08/2026-12-10/0"): [
                reply(fixture("biorxiv", "details_medrxiv_page1.json"))
            ],
            (biorxiv.HOST, "/details/medrxiv/2026-12-08/2026-12-10/3"): [
                reply(fixture("biorxiv", "details_medrxiv_page2.json"))
            ],
        }
    )


def test_feed_pages_through_the_whole_window_and_keeps_only_tagged_records():
    transport = feed_transport()
    result = biorxiv.collect(client_for(transport), "medrxiv", WINDOW, biorxiv.TopicMatcher(TOPICS))

    assert transport.paths() == [
        "/details/medrxiv/2026-12-08/2026-12-10/0",
        "/details/medrxiv/2026-12-08/2026-12-10/3",
    ]
    # The feed carries no query string at all, so nothing about topics leaves the PC.
    assert all("?" not in sent.target for sent in transport.sent)
    assert_anonymous(transport)
    assert result.scanned == 7
    assert [item.canonical_key for item in result.items] == [
        "ppr:medrxiv:10.5555/2026.12.01.99000101",
        "ppr:medrxiv:10.5555/2026.12.03.99000104",
        "ppr:medrxiv:10.5555/2026.12.04.99000105",
    ]
    assert result.withdrawn == ["ppr:medrxiv:10.5555/2026.11.20.99000103"]
    assert result.rejected == [("ppr:medrxiv:10.5555/2026.12.05.99000106", "server-mismatch")]

    revised = result.items[0]
    assert revised.kind == "preprint"
    assert revised.source_id == "biorxiv"
    assert revised.preprint_server == "medrxiv"
    assert revised.preprint_version == 2
    assert revised.record_revision == "v2"
    assert revised.title.endswith("serum ferritin and HbA1c in a simulated adult cohort")
    assert revised.texts[0].part == "abstract"
    assert (
        revised.texts[0].body == "Synthetic abstract, revised. Glycated haemoglobin was simulated."
    )
    assert revised.topics == {"exam:ferritin", "exam:hba1c"}
    assert revised.study_type == ("preprint",)
    assert revised.licence == "cc by-nc-nd"
    assert revised.rights_class == "preprint_licence"
    assert revised.published_date == date(2026, 12, 9)
    assert revised.status == "active"
    assert revised.links == ()

    portuguese = result.items[1]
    assert portuguese.topics == {"exam:ferritin"}  # "IGF-1R" is not "igf-1"
    assert portuguese.licence == "cc0 ng"

    published = result.items[2]
    assert published.topics == {"exam:lipoprotein_a"}
    assert published.published_version_key == "doi:10.5555/journal.99000105"
    assert published.links == (Link("published_as", "doi:10.5555/journal.99000105"),)
    assert published.licence == "cc by-nd"


def test_feed_requests_are_identical_whatever_the_topics():
    def paths(topics: dict) -> list[str]:
        transport = feed_transport()
        biorxiv.collect(client_for(transport), "medrxiv", WINDOW, biorxiv.TopicMatcher(topics))
        return [
            f"{sent.host}{sent.target}{sorted(sent.headers.items())}" for sent in transport.sent
        ]

    assert paths(TOPICS) == paths({"exam:psa": {"local_match": ["prostate-specific antigen"]}})


def test_withdrawn_tagged_record_keeps_its_topics_and_withdrawn_status():
    page = json.loads(fixture("biorxiv", "details_medrxiv_page2.json"))
    page["messages"][0].update(cursor=0, total="4")
    page["collection"][0]["title"] = "Synthetic fixture: ferritin, withdrawn"
    transport = FakeTransport(
        {(biorxiv.HOST, "/details/medrxiv/2026-12-08/2026-12-10/0"): [reply(page)]}
    )
    result = biorxiv.collect(client_for(transport), "medrxiv", WINDOW, biorxiv.TopicMatcher(TOPICS))
    withdrawn = result.items[0]
    assert withdrawn.status == "withdrawn"
    assert withdrawn.status_sources == ("biorxiv",)
    assert withdrawn.topics == {"exam:ferritin"}


def test_an_empty_window_is_one_request():
    transport = FakeTransport(
        {
            (biorxiv.HOST, "/details/biorxiv/2026-12-08/2026-12-10/0"): [
                reply(fixture("biorxiv", "no_posts.json"))
            ]
        }
    )
    result = biorxiv.collect(client_for(transport), "biorxiv", WINDOW, biorxiv.TopicMatcher(TOPICS))
    assert result == biorxiv.FeedResult([], [], [], 0)
    assert len(transport.sent) == 1


@pytest.mark.parametrize(
    ("server", "window", "code"),
    [
        ("arxiv", WINDOW, "server-invalid"),
        ("medrxiv", Window(date(2026, 11, 1), date(2026, 12, 2)), "window-too-long"),
        ("medrxiv", Window(WINDOW.end, WINDOW.start), "window-invalid"),
    ],
)
def test_feed_validates_its_inputs_before_sending(server, window, code):
    transport = FakeTransport({})
    with pytest.raises(SourceError) as raised:
        biorxiv.collect(client_for(transport), server, window, biorxiv.TopicMatcher(TOPICS))
    assert raised.value.code == code
    assert transport.sent == []


def test_feed_paging_stops_at_the_page_limit(monkeypatch):
    monkeypatch.setattr(biorxiv, "MAX_PAGES", 2)
    page = json.loads(fixture("biorxiv", "details_medrxiv_page1.json"))
    page["messages"][0]["total"] = "9999"
    second = json.loads(json.dumps(page))
    second["messages"][0]["cursor"] = 3
    transport = FakeTransport(
        {
            (biorxiv.HOST, "/details/medrxiv/2026-12-08/2026-12-10/0"): [reply(page)],
            (biorxiv.HOST, "/details/medrxiv/2026-12-08/2026-12-10/3"): [reply(second)],
        }
    )
    with pytest.raises(SourceError) as raised:
        biorxiv.collect(client_for(transport), "medrxiv", WINDOW, biorxiv.TopicMatcher(TOPICS))
    assert raised.value.code == "too-many-pages"
    assert len(transport.sent) == 2


def _page(**message) -> bytes:
    base = {"status": "ok", "cursor": 0, "count": 0, "total": "0"}
    return json.dumps({"messages": [{**base, **message}], "collection": []}).encode()


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (_page(cursor=30), "biorxiv-malformed"),
        (_page(count=1), "biorxiv-malformed"),
        (_page(total="x"), "biorxiv-malformed"),
        (_page(status="error"), "biorxiv-error"),
        (b'{"messages": [], "collection": []}', "biorxiv-malformed"),
        (b'{"messages": [{"status": "ok"}], "collection": {}}', "biorxiv-malformed"),
        (
            json.dumps(
                {"messages": [{"status": "no posts found"}], "collection": [{"doi": "x"}]}
            ).encode(),
            "biorxiv-malformed",
        ),
    ],
)
def test_malformed_feed_pages_are_refused(body, code):
    with pytest.raises(SourceError) as raised:
        biorxiv.parse_details(body, "medrxiv", 0)
    assert raised.value.code == code


def test_oversized_feed_page_and_non_json_are_refused():
    page = json.loads(fixture("biorxiv", "details_medrxiv_page1.json"))
    page["collection"] = page["collection"] * 11
    page["messages"][0]["count"] = len(page["collection"])
    with pytest.raises(SourceError):
        biorxiv.parse_details(json.dumps(page).encode(), "medrxiv", 0)
    with pytest.raises(MalformedResponse):
        biorxiv.parse_details(b"<html>busy</html>", "medrxiv", 0)


def test_bad_records_are_listed_not_raised():
    records = [
        {"doi": "not a doi", "server": "medRxiv", "version": "1", "title": "x"},
        {"doi": "10.5555/a.1", "server": "medRxiv", "version": "one", "title": "x"},
        {"doi": "10.5555/a.2", "server": "medRxiv", "version": "1", "title": " "},
        {"doi": "10.5555/a.3", "server": "medRxiv", "version": 1, "title": "x", "type": "<b>"},
        "not a record",
    ]
    body = json.dumps(
        {
            "messages": [{"status": "ok", "cursor": 0, "count": 5, "total": "5"}],
            "collection": records,
        }
    ).encode()
    result, page = biorxiv.parse_details(body, "medrxiv", 0)
    assert result.items == []
    assert result.rejected == [
        (None, "missing-identifier"),
        ("ppr:medrxiv:10.5555/a.1", "revision-invalid"),
        ("ppr:medrxiv:10.5555/a.2", "missing-title"),
        ("ppr:medrxiv:10.5555/a.3", "type-invalid"),
        (None, "record-invalid"),
    ]
    assert page.total == 5


def test_journal_versions_come_from_the_pubs_feed():
    transport = FakeTransport(
        {
            (biorxiv.HOST, "/pubs/medrxiv/2026-12-08/2026-12-10/0"): [
                reply(fixture("biorxiv", "pubs_medrxiv.json"))
            ]
        }
    )
    links, rejected = biorxiv.publications(client_for(transport), "medrxiv", WINDOW)
    assert links == [
        biorxiv.VersionLink(
            "ppr:medrxiv:10.5555/2026.10.01.99000107",
            "doi:10.5555/journal.99000107",
            "Synthetic Journal of Fixtures",
            date(2026, 12, 9),
        )
    ]
    assert rejected == [
        ("ppr:medrxiv:10.5555/2026.10.01.99000108", "server-mismatch"),
        ("ppr:medrxiv:10.5555/2026.10.01.99000109", "missing-identifier"),
    ]
    assert_anonymous(transport)

    preprint = Item(
        kind="preprint",
        source_id="biorxiv",
        title="Synthetic fixture preprint.",
        record_revision="v1",
        doi="10.5555/2026.10.01.99000107",
        preprint_server="medrxiv",
        preprint_version=1,
    )
    linked = biorxiv.apply_published(preprint, links[0])
    assert linked.published_version_key == "doi:10.5555/journal.99000107"
    assert linked.links == (Link("published_as", "doi:10.5555/journal.99000107"),)
    assert linked.canonical_key == preprint.canonical_key
    with pytest.raises(SourceError):
        biorxiv.apply_published(preprint, links[0]._replace(preprint_key="ppr:medrxiv:10.5555/x"))


def test_biorxiv_paths_are_inside_the_egress_policy():
    policy = egress.HOSTS[biorxiv.HOST]
    for path in (
        biorxiv.details_path("medrxiv", WINDOW, 0),
        biorxiv.pubs_path("biorxiv", WINDOW, 1230),
    ):
        assert policy.paths.fullmatch(path)
    assert policy.params == frozenset()


# ---------------------------------------------------------------------------------------------
# Crossref


def test_crossref_notice_feed_sends_only_a_date_window():
    transport = FakeTransport(
        {(crossref.HOST, crossref.PATH): [reply(fixture("crossref", "notices_page.json"))]}
    )
    result = crossref.notices(client_for(transport), WINDOW)

    assert transport.params(0) == [
        (
            "filter",
            (
                "update-type:retraction,update-type:withdrawal,update-type:removal,"
                "update-type:expression_of_concern,update-type:correction,update-type:erratum,"
                "update-type:corrigendum,from-created-date:2026-12-08,until-created-date:2026-12-10"
            ),
        ),
        ("rows", "1000"),
        ("select", "DOI,type,created,update-to"),
        ("cursor", "*"),
    ]
    assert_anonymous(transport)
    assert len(transport.sent) == 1  # fewer than `rows` items: no second page
    assert [
        (notice.target_doi, notice.notice_doi, notice.relation, notice.status)
        for notice in result.notices
    ] == [
        ("10.5555/synthetic.0001", "10.5555/notice.correction.0003", "erratum_in", "corrected"),
        ("10.5555/synthetic.0001", "10.5555/notice.retraction.0001", "retraction_in", "retracted"),
        ("10.5555/synthetic.0002", "10.5555/notice.concern.0002", "concern_in", "concern"),
    ]
    assert result.notices[1].origin == "publisher"
    assert result.notices[1].updated == date(2026, 12, 8)
    assert result.rejected == [("doi:10.5555/notice.orphan.0005", "no-target")]


def test_crossref_notice_feed_follows_the_cursor(monkeypatch):
    monkeypatch.setattr(crossref, "ROWS", 5)
    last = json.loads(fixture("crossref", "notices_page.json"))
    last["message"]["items"] = last["message"]["items"][:1]
    transport = FakeTransport(
        {
            (crossref.HOST, crossref.PATH): [
                reply(fixture("crossref", "notices_page.json")),
                reply(last),
            ]
        }
    )
    crossref.notices(client_for(transport), WINDOW)
    assert dict(transport.params(1))["cursor"] == "U1lOVEhFVElDLWN1cnNvci0x"
    assert dict(transport.params(1))["rows"] == "5"
    assert len(transport.sent) == 2


def test_crossref_notice_feed_refuses_long_windows_and_bad_cursors(monkeypatch):
    transport = FakeTransport({})
    with pytest.raises(SourceError) as raised:
        crossref.notices(client_for(transport), Window(date(2026, 10, 1), date(2026, 12, 1)))
    assert raised.value.code == "window-too-long"
    assert transport.sent == []

    page = json.loads(fixture("crossref", "notices_page.json"))
    page["message"]["next-cursor"] = "../etc?x=1"
    with pytest.raises(SourceError) as raised:
        crossref.parse_notices(json.dumps(page).encode())
    assert raised.value.code == "crossref-malformed"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            b'{"status": "failed", "message-type": "validation-failure", "message": []}',
            "crossref-error",
        ),
        (
            b'{"status": "ok", "message-type": "work", "message": {"items": []}}',
            "crossref-malformed",
        ),
        (
            b'{"status": "ok", "message-type": "work-list", "message": {"items": {}}}',
            "crossref-malformed",
        ),
        (b"[]", "crossref-error"),
    ],
)
def test_crossref_malformed_replies_are_refused(body, code):
    with pytest.raises(SourceError) as raised:
        crossref.parse_notices(body)
    assert raised.value.code == code


def test_crossref_updates_for_known_dois_include_retraction_watch_records():
    transport = FakeTransport(
        {(crossref.HOST, crossref.PATH): [reply(fixture("crossref", "works_updated_by.json"))]}
    )
    result = crossref.updates_for(
        client_for(transport),
        ["https://doi.org/10.5555/SYNTHETIC.0004", "10.5555/synthetic.0001", "10.5555/a,b"],
    )
    assert transport.params(0) == [
        ("filter", "doi:10.5555/synthetic.0001,doi:10.5555/synthetic.0004"),
        ("rows", "2"),
        ("select", "DOI,updated-by"),
    ]
    assert_anonymous(transport)
    assert [(n.notice_doi, n.update_type, n.origin) for n in result.notices] == [
        ("10.5555/notice.correction.0003", "correction", "publisher"),
        ("10.5555/notice.rw.0006", "retraction", "retraction-watch"),
    ]
    assert result.rejected == [("doi:10.5555/a,b", "unsupported-doi")]


def test_crossref_updates_are_batched_in_ascending_order():
    empty = reply({"status": "ok", "message-type": "work-list", "message": {"items": []}})
    transport = FakeTransport({(crossref.HOST, crossref.PATH): [empty]})
    dois = [f"10.5555/synthetic.{number:04d}" for number in range(100, 0, -1)]
    result = crossref.updates_for(client_for(transport), dois)
    batches = [dict(transport.params(i))["filter"].split(",") for i in range(len(transport.sent))]
    assert [len(batch) for batch in batches] == [40, 40, 20]
    assert batches[0][0] == "doi:10.5555/synthetic.0001"
    assert all(len(sent.target) < egress.MAX_URL_LENGTH for sent in transport.sent)
    assert len(result.rejected) == 100
    assert {entry.code for entry in result.rejected} == {"not-returned"}


def test_crossref_batches_respect_the_parameter_limit():
    long_dois = [f"10.5555/{'x' * 200}.{number}" for number in range(30)]
    batches = crossref._batches(sorted(long_dois))
    assert sum(len(batch) for batch in batches) == 30
    for batch in batches:
        assert len(crossref.work_params(batch)[0][1]) <= egress.MAX_PARAM_CHARS


def article(**changes) -> Item:
    values = {
        "kind": "article",
        "source_id": "pubmed",
        "title": "Synthetic fixture article.",
        "record_revision": "v1",
        "pmid": 99000001,
        "doi": "10.5555/synthetic.0001",
    }
    values.update(changes)
    return Item(**values)


def test_crossref_notices_set_the_most_severe_status_and_link_the_notices():
    result = crossref.parse_works(
        fixture("crossref", "works_updated_by.json"), ["10.5555/synthetic.0001"]
    )
    item = crossref.apply(article(), result.notices)
    assert item.status == "retracted"
    assert item.status_sources == ("crossref",)
    assert set(item.links) == {
        Link("retraction_in", "doi:10.5555/notice.rw.0006"),
        Link("erratum_in", "doi:10.5555/notice.correction.0003"),
    }
    assert crossref.apply(article(doi="10.5555/other"), result.notices) == article(
        doi="10.5555/other"
    )
    # A correction cannot lower an earlier retraction.
    retracted = article(status="retracted", status_sources=("pubmed",))
    corrected = crossref.apply(retracted, [n for n in result.notices if n.status == "corrected"])
    assert corrected.status == "retracted"
    assert corrected.status_sources == ("crossref", "pubmed")
    grouped = crossref.by_target(result.notices)
    assert list(grouped) == ["10.5555/synthetic.0001"]


def test_crossref_pace_is_one_request_a_second_one_at_a_time():
    policy = egress.HOSTS[crossref.HOST]
    assert policy.min_interval >= 1.0
    for name, _ in crossref.notice_params(WINDOW) + crossref.work_params(["10.5555/x"]):
        assert name in policy.params


# ---------------------------------------------------------------------------------------------
# OpenAlex


BUDGET_HEADERS = {
    "x-ratelimit-cost-usd": "0.0001",
    "x-ratelimit-limit-usd": "0.1",
    "x-ratelimit-remaining-usd": "0.0988",
    "x-ratelimit-reset": "75595",
}


def test_openalex_lookup_sends_one_page_of_dois_without_cursor_or_key():
    transport = FakeTransport(
        {(openalex.HOST, openalex.PATH): [reply(fixture("openalex", "works.json"), BUDGET_HEADERS)]}
    )
    budget = openalex.Budget()
    result = openalex.lookup(
        client_for(transport),
        ["10.5555/synthetic.0002", "doi:10.5555/synthetic.0001", "10.5555/missing", "10.5555/a|b"],
        budget,
    )
    assert transport.params(0) == [
        ("filter", "doi:10.5555/missing|10.5555/synthetic.0001|10.5555/synthetic.0002"),
        ("per_page", "100"),
        ("select", "id,doi,is_retracted,open_access,primary_location,best_oa_location"),
    ]
    assert_anonymous(transport)
    assert sorted(result.works) == ["10.5555/synthetic.0001", "10.5555/synthetic.0002"]
    assert result.works["10.5555/synthetic.0001"] == openalex.Work(
        "10.5555/synthetic.0001", True, False, None, ("suspected_hijacked",)
    )
    # Two OpenAlex works share this DOI; their facts are combined.
    assert result.works["10.5555/synthetic.0002"] == openalex.Work(
        "10.5555/synthetic.0002", False, True, "cc by-nc", ("in_doaj",)
    )
    assert result.rejected == [
        ("doi:10.5555/a|b", "unsupported-doi"),
        ("doi:10.5555/missing", "not-returned"),
    ]
    assert result.stopped is None
    assert budget.snapshot() == {
        "requests": 1,
        "spent_usd": "0.0001",
        "run_cap_usd": "0.08",
        "remaining_usd": "0.0988",
        "limit_usd": "0.1",
        "reset_seconds": 75595,
    }


def test_openalex_batches_fifty_dois_and_never_pages():
    empty = reply({"meta": {"count": 0}, "results": []})
    transport = FakeTransport({(openalex.HOST, openalex.PATH): [empty]})
    dois = [f"10.5555/synthetic.{number:04d}" for number in range(120, 0, -1)]
    openalex.lookup(client_for(transport), dois)
    filters = [dict(transport.params(i))["filter"] for i in range(len(transport.sent))]
    assert [len(value.removeprefix("doi:").split("|")) for value in filters] == [50, 50, 20]
    assert filters[0].startswith("doi:10.5555/synthetic.0001|")
    for index in range(len(transport.sent)):
        names = {name for name, _ in transport.params(index)}
        assert names == {"filter", "per_page", "select"}


@pytest.mark.parametrize("name", ["cursor", "page", "api_key", "mailto"])
def test_egress_refuses_openalex_paging_and_identity_parameters(name):
    transport = FakeTransport({})
    with pytest.raises(EgressError) as raised:
        client_for(transport).get(
            openalex.HOST, openalex.PATH, [("filter", "doi:10.5555/x"), (name, "1")], kind="json"
        )
    assert raised.value.code in {"parameter-not-allowed", "parameter-forbidden"}
    assert transport.sent == []


def test_openalex_reports_a_truncated_page():
    data = json.loads(fixture("openalex", "works.json"))
    data["meta"]["count"] = 150
    result = openalex.parse_works(json.dumps(data).encode(), ["10.5555/synthetic.0001"])
    assert (None, "page-truncated") in result.rejected


@pytest.mark.parametrize("body", [b"{}", b'{"meta": {}, "results": {}}', b'{"results": []}', b"[]"])
def test_openalex_malformed_replies_are_refused(body):
    with pytest.raises(SourceError) as raised:
        openalex.parse_works(body, ["10.5555/x"])
    assert raised.value.code == "openalex-malformed"


def test_openalex_stops_at_the_run_cap_and_returns_what_it_found():
    page = reply(fixture("openalex", "works.json"), BUDGET_HEADERS)
    transport = FakeTransport({(openalex.HOST, openalex.PATH): [page]})
    budget = openalex.Budget(run_cap_usd=Decimal("0.0001"))
    dois = ["10.5555/synthetic.0001"] + [f"10.5555/z.{number:03d}" for number in range(60)]
    result = openalex.lookup(client_for(transport), dois, budget)
    assert len(transport.sent) == 1
    assert result.stopped == "openalex-run-budget"
    assert "10.5555/synthetic.0001" in result.works
    unsent = [entry for entry in result.rejected if entry.code == "openalex-run-budget"]
    assert len(unsent) == 11


def test_openalex_stops_when_the_shared_budget_is_spent():
    spent = {**BUDGET_HEADERS, "x-ratelimit-remaining-usd": "0.00005"}
    page = reply({"meta": {"count": 0}, "results": []}, spent)
    transport = FakeTransport({(openalex.HOST, openalex.PATH): [page]})
    budget = openalex.Budget()
    dois = [f"10.5555/z.{number:03d}" for number in range(60)]
    result = openalex.lookup(client_for(transport), dois, budget)
    assert len(transport.sent) == 1
    assert result.stopped == "openalex-budget-exhausted"
    assert budget.remaining_usd == Decimal("0.00005")


def test_openalex_budget_ignores_unreadable_headers_and_counts_the_list_cost():
    budget = openalex.Budget()
    budget.update({"x-ratelimit-cost-usd": "lots", "x-ratelimit-remaining-usd": "-1"})
    assert budget.spent_usd == openalex.LIST_COST_USD
    assert budget.remaining_usd is None
    budget.check()


def test_openalex_apply_raises_status_fills_gaps_and_flags_the_journal():
    works = openalex.parse_works(
        fixture("openalex", "works.json"), ["10.5555/synthetic.0001", "10.5555/synthetic.0002"]
    ).works
    hijacked = openalex.apply(article(), works["10.5555/synthetic.0001"])
    assert hijacked.status == "retracted"
    assert hijacked.status_sources == ("openalex",)
    assert hijacked.journal_flags == ("suspected_hijacked",)
    assert hijacked.is_open_access is False

    open_item = openalex.apply(
        article(doi="10.5555/synthetic.0002"), works["10.5555/synthetic.0002"]
    )
    assert open_item.licence == "cc by-nc"
    assert open_item.rights_class == "open_cc"
    assert open_item.status == "active"
    assert open_item.journal_flags == ("in_doaj",)

    # Europe PMC's licence stays; is_retracted false never lowers a retraction.
    kept = openalex.apply(
        article(doi="10.5555/synthetic.0002", licence="cc0", status="retracted"),
        works["10.5555/synthetic.0002"],
    )
    assert kept.licence == "cc0"
    assert kept.status == "retracted"

    preprint = Item(
        kind="preprint",
        source_id="biorxiv",
        title="Synthetic fixture preprint.",
        record_revision="v1",
        doi="10.5555/synthetic.0002",
        preprint_server="medrxiv",
    )
    assert openalex.apply(preprint, works["10.5555/synthetic.0002"]).licence is None
    with pytest.raises(SourceError):
        openalex.apply(article(doi="10.5555/other"), works["10.5555/synthetic.0001"])


def test_openalex_licence_ids_are_written_like_europe_pmc():
    assert openalex._licence("cc-by") == "cc by"
    assert openalex._licence("cc-by-nc-nd") == "cc by-nc-nd"
    assert openalex._licence("public-domain") == "public domain"
    assert openalex._licence("other-oa") == "other-oa"
    assert openalex._licence(None) is None


# ---------------------------------------------------------------------------------------------
# ClinicalTrials.gov processing date


def test_ctgov_reads_the_processing_date_before_the_studies():
    transport = FakeTransport(
        {
            (ctgov.HOST, ctgov.VERSION_PATH): [reply(fixture("ctgov", "version.json"))],
            (ctgov.HOST, ctgov.PATH): [reply({"studies": []})],
        }
    )
    result = ctgov.new_registrations(
        client_for(transport), "exam:ferritin", {"ctgov": {"query.term": "ferritin"}}, WINDOW
    )
    assert result.data_timestamp == datetime(2026, 12, 10, 10, 0, 5)
    assert result.data_timestamp.tzinfo is None
    assert transport.sent[0].target == ctgov.VERSION_PATH  # no parameters at all
    assert transport.paths() == [ctgov.VERSION_PATH, ctgov.PATH]

    stamp = datetime(2026, 12, 9, 10, 0, 0)
    by_ids = ctgov.by_ids(client_for(transport), ["NCT99000001"], processed_at=stamp)
    assert by_ids.data_timestamp == stamp


def test_ctgov_by_ids_with_nothing_to_fetch_sends_nothing():
    transport = FakeTransport({})
    assert ctgov.by_ids(client_for(transport), ["bad"]) == ctgov.TrialResult([], [], None)
    assert transport.sent == []


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"dataTimestamp": "2026-12-10"}',
        b'{"dataTimestamp": "2026-13-10T10:00:05"}',
        b'{"dataTimestamp": 5}',
    ],
)
def test_ctgov_malformed_version_replies_are_refused(body):
    with pytest.raises(SourceError) as raised:
        ctgov.parse_version(body)
    assert raised.value.code == "ctgov-malformed"


def test_ctgov_refuses_a_processing_date_that_is_not_a_datetime():
    transport = FakeTransport({})
    with pytest.raises(SourceError) as raised:
        ctgov.by_ids(client_for(transport), ["NCT99000001"], processed_at="2026-12-10")
    assert raised.value.code == "timestamp-invalid"
    assert transport.sent == []


# ---------------------------------------------------------------------------------------------
# Determinism


def test_identical_inputs_produce_identical_traffic_for_the_extra_sources():
    def run() -> list[str]:
        transport = FakeTransport(
            {
                **feed_transport().routes,
                (crossref.HOST, crossref.PATH): [reply(fixture("crossref", "notices_page.json"))],
                (openalex.HOST, openalex.PATH): [reply(fixture("openalex", "works.json"))],
            }
        )
        client = client_for(transport)
        biorxiv.collect(client, "medrxiv", WINDOW, biorxiv.TopicMatcher(TOPICS))
        crossref.notices(client, WINDOW)
        openalex.lookup(client, ["10.5555/synthetic.0002", "10.5555/synthetic.0001"])
        return [
            f"{sent.host}{sent.target}{sorted(sent.headers.items())}" for sent in transport.sent
        ]

    assert run() == run()
