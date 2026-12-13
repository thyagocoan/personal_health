"""RESEARCH-05 core sources: PubMed, Europe PMC and ClinicalTrials.gov over a fake transport."""

import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import MappingProxyType
from urllib.parse import parse_qsl, urlsplit

import pytest

from api.research.egress import EgressClient, EgressRequest, EgressResponse, MalformedResponse
from api.research.normalise import Link
from api.research.sources import SourceError, Window, ctgov, europepmc, pubmed

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "research" / "core"
JSON = MappingProxyType({"content-type": "application/json; charset=UTF-8"})
XML = MappingProxyType({"content-type": "text/xml; charset=UTF-8"})
WINDOW = Window(date(2026, 12, 1), date(2026, 12, 11))
# A ClinicalTrials.gov processing date the caller already read (`ctgov.data_timestamp`).
PROCESSED = datetime(2026, 12, 10, 10, 0, 5)
TOPIC = {
    "label": "Ferritin",
    "group": "iron",
    "pubmed": "ferritins[mh] OR ferritin[tiab]",
    "ctgov": {"query.term": "ferritin"},
    "local_match": ["ferritin", "ferritina"],
}
SCOPE = {
    "pubmed_filter": "systematic review[pt] OR meta-analysis[pt]",
    "languages": ["eng", "por", "spa"],
    "preprint_servers": ["medrxiv", "biorxiv"],
}


def fixture(*parts: str) -> bytes:
    return FIXTURES.joinpath(*parts).read_bytes()


class FakeTransport:
    """Routes by host and path to queued bodies; records every request."""

    def __init__(self, routes: dict[tuple[str, str], list[EgressResponse]]):
        self.routes = {key: list(value) for key, value in routes.items()}
        self.sent: list[EgressRequest] = []

    def __call__(self, request: EgressRequest) -> EgressResponse:
        self.sent.append(request)
        queue = self.routes[(request.host, request.target.partition("?")[0])]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def params(self, index: int) -> list[tuple[str, str]]:
        return parse_qsl(urlsplit(self.sent[index].target).query, keep_blank_values=True)


def client_for(transport: FakeTransport) -> EgressClient:
    return EgressClient(
        transport=transport,
        clock=lambda: 0.0,
        sleep=lambda _: None,
        now=lambda: datetime(2026, 12, 11, tzinfo=UTC),
    )


def json_reply(body: bytes | dict) -> EgressResponse:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return EgressResponse(200, JSON, data)


# ---------------------------------------------------------------------------------------------
# PubMed


def test_pubmed_term_is_built_only_from_topic_and_scope_constants():
    assert pubmed.build_term(TOPIC, SCOPE) == (
        "(ferritins[mh] OR ferritin[tiab]) AND (systematic review[pt] OR meta-analysis[pt])"
        " AND (eng[la] OR por[la] OR spa[la])"
    )
    assert pubmed.build_term({"pubmed": "x[tiab]"}, {}) == "(x[tiab])"
    for topic, scope in (
        ({}, SCOPE),
        ({"pubmed": ""}, SCOPE),
        ({"pubmed": "a\nb"}, SCOPE),
        ({"pubmed": "x" * 2001}, SCOPE),
        (TOPIC, {"languages": ["english"]}),
        (TOPIC, {"languages": []}),
        ("not a mapping", SCOPE),
    ):
        with pytest.raises(SourceError) as raised:
            pubmed.build_term(topic, scope)
        assert raised.value.code == "query-invalid"


def test_pubmed_search_sends_a_fixed_request_with_no_email_or_key():
    transport = FakeTransport(
        {(pubmed.HOST, pubmed.ESEARCH): [json_reply(fixture("pubmed", "esearch.json"))]}
    )
    pmids = pubmed.search(client_for(transport), "exam:ferritin", TOPIC, SCOPE, WINDOW)
    assert pmids == [99000001, 99000002, 99000003]
    assert transport.params(0) == [
        ("db", "pubmed"),
        ("term", pubmed.build_term(TOPIC, SCOPE)),
        ("datetype", "edat"),
        ("mindate", "2026/12/01"),
        ("maxdate", "2026/12/11"),
        ("retstart", "0"),
        ("retmax", "10000"),
        ("retmode", "json"),
        ("tool", "phi-research"),
    ]
    assert transport.sent[0].headers["User-Agent"] == "python-http.client"


def test_pubmed_search_splits_windows_beyond_the_esearch_cap(monkeypatch):
    monkeypatch.setattr(pubmed, "ESEARCH_RETMAX", 2)
    replies = [
        json_reply({"esearchresult": {"count": "3", "idlist": ["1", "2"]}}),
        json_reply({"esearchresult": {"count": "2", "idlist": ["1", "2"]}}),
        json_reply({"esearchresult": {"count": "1", "idlist": ["3"]}}),
    ]
    transport = FakeTransport({(pubmed.HOST, pubmed.ESEARCH): replies})
    pmids = pubmed.search(client_for(transport), "exam:ferritin", TOPIC, SCOPE, WINDOW)
    assert pmids == [1, 2, 3]
    windows = [
        (dict(transport.params(i))["mindate"], dict(transport.params(i))["maxdate"])
        for i in range(3)
    ]
    assert windows == [
        ("2026/12/01", "2026/12/11"),
        ("2026/12/01", "2026/12/06"),
        ("2026/12/07", "2026/12/11"),
    ]


def test_pubmed_search_fails_when_a_single_day_exceeds_the_cap(monkeypatch):
    monkeypatch.setattr(pubmed, "ESEARCH_RETMAX", 2)
    reply = json_reply({"esearchresult": {"count": "3", "idlist": ["1", "2"]}})
    transport = FakeTransport({(pubmed.HOST, pubmed.ESEARCH): [reply]})
    day = Window(date(2026, 12, 1), date(2026, 12, 1))
    with pytest.raises(SourceError) as raised:
        pubmed.search(client_for(transport), "exam:ferritin", TOPIC, SCOPE, day)
    assert raised.value.code == "window-too-large"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (fixture("pubmed", "esearch_error.json"), "pubmed-error"),
        (b'{"esearchresult": {"count": "x", "idlist": []}}', "pubmed-malformed"),
        (b'{"esearchresult": {"count": "1", "idlist": ["1", "2"]}}', "pubmed-malformed"),
        (b'{"esearchresult": {"count": "1", "idlist": ["abc"]}}', "pubmed-malformed"),
        (b"[]", "pubmed-malformed"),
    ],
)
def test_pubmed_esearch_errors(body, code):
    with pytest.raises(SourceError) as raised:
        pubmed.parse_esearch(body)
    assert raised.value.code == code


def test_pubmed_search_validates_its_inputs():
    transport = FakeTransport({})
    client = client_for(transport)
    with pytest.raises(SourceError):
        pubmed.search(client, "Ferritin", TOPIC, SCOPE, WINDOW)
    with pytest.raises(SourceError):
        pubmed.search(client, "exam:ferritin", TOPIC, SCOPE, Window(WINDOW.end, WINDOW.start))
    with pytest.raises(SourceError):
        pubmed.search(client, "exam:ferritin", TOPIC, SCOPE, Window(date(2010, 1, 1), WINDOW.end))
    assert transport.sent == []


def test_pubmed_efetch_parses_articles_corrections_preprints_and_rejections():
    requested = [99000001, 99000002, 99000003, 99000004, 99000005, 99000006, 99000007]
    result = pubmed.parse_efetch(fixture("pubmed", "efetch.xml"), requested, ["exam:ferritin"])
    items = {item.pmid: item for item in result.items}
    assert sorted(items) == [99000001, 99000002, 99000003]
    assert sorted(result.rejected) == sorted(
        [
            ("pmid:99000004", "unsupported-record"),
            ("pmid:99000005", "missing-title"),
            ("pmid:99000007", "deleted"),
            ("pmid:99000006", "not-returned"),
        ]
    )

    review = items[99000001]
    assert review.canonical_key == "pmid:99000001"
    assert review.kind == "article"
    assert (
        review.title
        == "Synthetic fixture: ferritin measurement in adult cohorts, a systematic review."
    )
    assert review.doi == "10.5555/synthetic.0001"
    assert review.pmcid == "PMC99000001"
    assert review.journal == "Synthetic Journal of Fixtures"
    assert review.language == "eng"
    assert review.published_date == date(2026, 9, 18)
    assert review.entry_date == date(2026, 12, 9)
    assert review.record_revision == "v1:2026-12-10"
    assert review.study_type == ("journal_article", "meta_analysis", "systematic_review")
    assert review.population_tag == "human"
    assert review.status == "active"
    assert review.rights_class == "abstract_only"
    assert [(t.ordinal, t.part, t.section_label, t.body) for t in review.texts] == [
        (0, "abstract", "BACKGROUND", "Synthetic background text about ferritin."),
        (1, "abstract", "METHODS", "Synthetic methods text with H2O and 12 studies."),
        (2, "abstract", "REGISTRATION", "Synthetic registration ClinicalTrials.gov NCT99000001."),
    ]
    assert review.links == (Link("trial_of", "nct:NCT99000001"),)
    assert review.topics == {"exam:ferritin"}

    retracted = items[99000002]
    assert retracted.status == "retracted"
    assert retracted.status_sources == ("pubmed",)
    assert retracted.population_tag == "animal"
    assert retracted.published_date is None  # month-only PubDate is not padded
    assert retracted.doi == "10.5555/synthetic.0002"
    assert retracted.texts == ()
    assert retracted.record_revision == "v2:2026-11-30"
    assert set(retracted.links) == {
        Link("retraction_in", "pmid:99000010"),
        Link("erratum_in", "pmid:99000011"),
    }

    preprint = items[99000003]
    assert preprint.kind == "preprint"
    assert preprint.preprint_server == "medrxiv"
    assert preprint.canonical_key == "ppr:medrxiv:10.1101/2026.11.01.99000003"
    assert preprint.rights_class == "preprint_licence"
    assert preprint.population_tag == "human_and_animal"
    assert preprint.links == (Link("trial_of", "nct:NCT99000002"),)


def test_pubmed_efetch_ignores_reference_list_identifiers():
    result = pubmed.parse_efetch(fixture("pubmed", "efetch.xml"))
    review = next(item for item in result.items if item.pmid == 99000001)
    assert review.doi != "10.5555/synthetic.cited"


def test_pubmed_efetch_rejects_unrequested_records():
    result = pubmed.parse_efetch(fixture("pubmed", "efetch.xml"), [99000001])
    assert [item.pmid for item in result.items] == [99000001]
    assert ("pmid:99000002", "unrequested") in result.rejected


@pytest.mark.parametrize("name", ["efetch_entity_expansion.xml", "efetch_external_entity.xml"])
def test_pubmed_efetch_refuses_entity_declarations(name):
    with pytest.raises(MalformedResponse) as raised:
        pubmed.parse_efetch(fixture("pubmed", name))
    assert raised.value.code == "xml-declaration-refused"


def test_pubmed_efetch_refuses_unknown_top_level_records():
    with pytest.raises(SourceError) as raised:
        pubmed.parse_efetch(b"<PubmedArticleSet><Surprise/></PubmedArticleSet>")
    assert raised.value.code == "pubmed-malformed"


def test_pubmed_fetch_batches_two_hundred_ids_in_ascending_order():
    empty = EgressResponse(200, XML, b"<PubmedArticleSet></PubmedArticleSet>")
    transport = FakeTransport({(pubmed.HOST, pubmed.EFETCH): [empty]})
    pmids = list(range(99000450, 99000000, -1))
    result = pubmed.fetch(client_for(transport), pmids + [0, -5])
    assert len(transport.sent) == 3
    batches = [dict(transport.params(i))["id"].split(",") for i in range(3)]
    assert [len(batch) for batch in batches] == [200, 200, 50]
    assert batches[0][0] == "99000001"
    assert dict(transport.params(0))["retmode"] == "xml"
    assert transport.sent[0].headers["Accept"] == "application/xml, text/xml"
    assert len(result.rejected) == 450
    assert all(entry.code == "not-returned" for entry in result.rejected)


def test_pubmed_collect_tags_items_with_the_topic():
    transport = FakeTransport(
        {
            (pubmed.HOST, pubmed.ESEARCH): [json_reply(fixture("pubmed", "esearch.json"))],
            (pubmed.HOST, pubmed.EFETCH): [
                EgressResponse(200, XML, fixture("pubmed", "efetch.xml"))
            ],
        }
    )
    result = pubmed.collect(client_for(transport), "exam:ferritin", TOPIC, SCOPE, WINDOW)
    assert [item.pmid for item in result.items] == [99000001, 99000002, 99000003]
    assert all(item.topics == {"exam:ferritin"} for item in result.items)
    assert dict(transport.params(1))["id"] == "99000001,99000002,99000003"


def test_identical_inputs_produce_identical_traffic():
    def run() -> list[str]:
        transport = FakeTransport(
            {
                (pubmed.HOST, pubmed.ESEARCH): [json_reply(fixture("pubmed", "esearch.json"))],
                (pubmed.HOST, pubmed.EFETCH): [
                    EgressResponse(200, XML, fixture("pubmed", "efetch.xml"))
                ],
                (ctgov.HOST, ctgov.PATH): [json_reply(fixture("ctgov", "studies_page2.json"))],
                (ctgov.HOST, ctgov.VERSION_PATH): [
                    json_reply({"apiVersion": "2.0.5", "dataTimestamp": "2026-12-10T10:00:05"})
                ],
            }
        )
        client = client_for(transport)
        pubmed.collect(client, "exam:ferritin", TOPIC, SCOPE, WINDOW)
        ctgov.new_registrations(client, "exam:ferritin", TOPIC, WINDOW)
        return [
            f"{sent.host}{sent.target}{sorted(sent.headers.items())}" for sent in transport.sent
        ]

    assert run() == run()


# ---------------------------------------------------------------------------------------------
# Europe PMC


def test_europepmc_requests_core_results_for_returned_pmids_only():
    transport = FakeTransport(
        {(europepmc.HOST, europepmc.PATH): [json_reply(fixture("europepmc", "search_core.json"))]}
    )
    found = europepmc.enrich(client_for(transport), [99000002, 99000001, 99000001])
    assert transport.params(0) == [
        ("query", "(EXT_ID:99000001 OR EXT_ID:99000002) AND SRC:MED"),
        ("resultType", "core"),
        ("format", "json"),
        ("pageSize", "100"),
    ]
    assert sorted(found) == [99000001, 99000002]
    assert found[99000001] == europepmc.Enrichment(
        99000001, "PMC99000001", "10.5555/synthetic.0001", "cc by", True
    )
    assert found[99000002].licence is None
    assert found[99000002].is_open_access is False


def test_europepmc_ignores_unrequested_and_non_medline_results():
    found = europepmc.parse_search(fixture("europepmc", "search_core.json"), [99000001, 12345])
    assert found[12345].licence == "cc0"
    # The PPR record repeats PMID 99000001 with another licence; the MED record wins.
    assert found[99000001].licence == "cc by"
    assert 99000002 not in found


def test_europepmc_batches_one_hundred_ids():
    empty = json_reply({"resultList": {"result": []}})
    transport = FakeTransport({(europepmc.HOST, europepmc.PATH): [empty]})
    europepmc.enrich(client_for(transport), range(1, 251))
    assert len(transport.sent) == 3
    assert all(len(sent.target) < 4096 for sent in transport.sent)


def test_europepmc_malformed_responses_are_refused():
    for body in (b"{}", b'{"resultList": {"result": {}}}', b"<html>error</html>"):
        with pytest.raises((SourceError, MalformedResponse)):
            europepmc.parse_search(body, [1])


def test_europepmc_enrichment_sets_licence_and_rights_class():
    item = pubmed.parse_efetch(fixture("pubmed", "efetch.xml"), [99000001]).items[0]
    found = europepmc.parse_search(fixture("europepmc", "search_core.json"), [99000001])
    enriched = europepmc.apply(item, found[99000001])
    assert enriched.licence == "cc by"
    assert enriched.rights_class == "open_cc"
    assert enriched.is_open_access is True
    assert enriched.canonical_key == item.canonical_key
    with pytest.raises(SourceError):
        europepmc.apply(item, found[99000001]._replace(pmid=99000002))


# ---------------------------------------------------------------------------------------------
# ClinicalTrials.gov


def test_ctgov_new_registrations_page_through_with_fixed_parameters():
    transport = FakeTransport(
        {
            (ctgov.HOST, ctgov.PATH): [
                json_reply(fixture("ctgov", "studies_page1.json")),
                json_reply(fixture("ctgov", "studies_page2.json")),
            ]
        }
    )
    result = ctgov.new_registrations(
        client_for(transport), "exam:ferritin", TOPIC, WINDOW, processed_at=PROCESSED
    )

    assert result.data_timestamp == PROCESSED
    assert transport.params(0) == [
        ("query.term", "ferritin"),
        ("filter.advanced", "AREA[StudyFirstPostDate]RANGE[2026-12-01,2026-12-11]"),
        ("fields", ctgov.FIELDS),
        ("format", "json"),
        ("pageSize", "100"),
    ]
    assert transport.params(1)[-1] == ("pageToken", "SYNTHETICtoken_page2-0001")
    assert [item.nct_id for item in result.items] == ["NCT99000001", "NCT99000002", "NCT99000003"]
    assert result.rejected == [(None, "missing-identifier")]

    trial = result.items[0]
    assert trial.canonical_key == "nct:NCT99000001"
    assert trial.kind == "trial"
    assert trial.rights_class == "registry"
    assert trial.title == "Synthetic Fixture Trial of Ferritin Monitoring"
    assert trial.trial_status == "recruiting"
    assert trial.trial_phase == "phase2|phase3"
    assert trial.study_type == ("interventional", "trial_registration")
    assert trial.published_date == date(2026, 11, 19)
    assert trial.record_revision == "2026-11-20"
    assert trial.links == (Link("publication_of", "pmid:99000001"),)
    assert trial.texts[0].part == "trial_summary"
    assert trial.texts[0].body == (
        "Synthetic summary, first paragraph.\n\nSecond paragraph:\n\n* one item\n* another item"
    )
    assert trial.topics == {"exam:ferritin"}

    observational = result.items[1]
    assert observational.trial_phase is None
    assert observational.texts == ()
    assert observational.record_revision == "2026-12-01"

    withdrawn = result.items[2]
    assert withdrawn.trial_status == "withdrawn"
    assert withdrawn.status == "active"  # a withdrawn registration is not a retracted paper
    assert withdrawn.published_date is None
    assert withdrawn.record_revision == "unknown"


@pytest.mark.parametrize(
    "query",
    [
        {},
        {"filter.advanced": "AREA[Phase]PHASE3"},
        {"query.term": ""},
        {"query.term": "x", "pageSize": "1000"},
        "ferritin",
    ],
)
def test_ctgov_topic_queries_may_only_set_query_keys(query):
    transport = FakeTransport({})
    with pytest.raises(SourceError) as raised:
        ctgov.new_registrations(client_for(transport), "exam:ferritin", {"ctgov": query}, WINDOW)
    assert raised.value.code == "query-invalid"
    assert transport.sent == []


def test_ctgov_by_ids_batches_known_trials_and_reports_missing_ones():
    page = json_reply(fixture("ctgov", "studies_page1.json"))
    last = json_reply({"studies": []})
    transport = FakeTransport({(ctgov.HOST, ctgov.PATH): [page, last]})
    ids = [f"NCT99{number:06d}" for number in range(1, 151)]
    result = ctgov.by_ids(
        client_for(transport), ids + ["bad", "NCT99000001"], processed_at=PROCESSED
    )

    first = dict(transport.params(0))
    assert first["filter.ids"].split(",") == ids[:100]
    assert "query.term" not in first and "filter.advanced" not in first
    assert dict(transport.params(1))["pageToken"] == "SYNTHETICtoken_page2-0001"
    assert dict(transport.params(2))["filter.ids"].split(",") == ids[100:]
    assert [item.nct_id for item in result.items] == ["NCT99000001", "NCT99000002"]
    assert all(item.topics == frozenset() for item in result.items)
    missing = {entry.identifier for entry in result.rejected if entry.code == "not-returned"}
    assert len(missing) == 148


def test_ctgov_by_ids_rejects_studies_it_did_not_ask_for():
    page = json_reply(fixture("ctgov", "studies_page2.json"))
    transport = FakeTransport({(ctgov.HOST, ctgov.PATH): [page]})
    result = ctgov.by_ids(client_for(transport), ["NCT99000001"], processed_at=PROCESSED)
    assert result.items == []
    assert ("nct:NCT99000003", "unrequested") in result.rejected


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"studies": {}}',
        b'{"studies": [], "nextPageToken": "../../etc"}',
        b'{"studies": [], "nextPageToken": 5}',
    ],
)
def test_ctgov_malformed_pages_are_refused(body):
    with pytest.raises(SourceError) as raised:
        ctgov.parse_studies(body)
    assert raised.value.code == "ctgov-malformed"


def test_ctgov_paging_stops_at_the_page_limit(monkeypatch):
    monkeypatch.setattr(ctgov, "MAX_PAGES", 3)
    looping = json_reply({"studies": [], "nextPageToken": "again"})
    transport = FakeTransport({(ctgov.HOST, ctgov.PATH): [looping]})
    with pytest.raises(SourceError) as raised:
        ctgov.new_registrations(
            client_for(transport), "exam:ferritin", TOPIC, WINDOW, processed_at=PROCESSED
        )
    assert raised.value.code == "too-many-pages"
    assert len(transport.sent) == 3
