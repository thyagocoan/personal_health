"""RESEARCH-11: the daily research job end to end (RESEARCH_LAYER §3, §5, §6.4, §6.6, §8).

Run with ``--postgres --qdrant``: a disposable PostgreSQL with the research migrations, a
disposable Qdrant of the pinned image, and synthetic public sources behind a fake egress
transport. The dense model is a deterministic word-hashing fake, the OpenRouter router is a fake
transport and the key is a canary, so no model is loaded and nothing leaves the PC.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from urllib.parse import parse_qsl
from xml.sax.saxutils import escape

import numpy as np
import pytest

from api.research import (
    ai_eval,
    benchmark,
    config,
    embedding,
    index,
    job,
    model_client,
    spend,
    store,
    topics,
)
from api.research.egress import EgressRequest, EgressResponse
from api.research.sources import biorxiv, crossref, ctgov, europepmc, openalex, pubmed

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant]

JOB_ROLE = "phi_research_job"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
SUMMARY = spend.DEFAULT_MODELS["summary"]
EMBED = spend.DEFAULT_MODELS["embed_bulk"]
ALT_SUMMARY = "google/gemini-3-flash-preview"
PRICE = {"prompt": "0.0000001", "completion": "0.0000005"}
EMBED_PRICE = {"prompt": "0.00000001", "completion": "0"}
JSON_TYPE = MappingProxyType({"content-type": "application/json; charset=UTF-8"})
XML_TYPE = MappingProxyType({"content-type": "text/xml; charset=UTF-8"})
PAPERS = ai_eval.load_papers()
BASES = {case["paper"]: case["output"] for case in ai_eval.canned_cases() if case["patch"] == {}}

TOPIC_DATA = {
    "version": "t-job.1",
    "scope": {
        "pubmed_filter": "randomized controlled trial[pt]",
        "languages": ["eng"],
        "preprint_servers": ["medrxiv"],
    },
    "topics": {
        "exam:vitamin_d": {
            "label": "Vitamin D",
            "group": "vitamins",
            "pubmed": "vitamin d[mh]",
            "ctgov": {"query.term": "vitamin D"},
            "local_match": ["vitamin d"],
        },
        "activity:sleep": {
            "label": "Sleep",
            "group": "sleep",
            "pubmed": "sleep[mh]",
            "ctgov": {"query.term": "sleep"},
            "local_match": ["sleep duration"],
        },
    },
}
TOPIC_SET = topics.parse_topics(TOPIC_DATA)


# --------------------------------------------------------------------------- synthetic world


def hashed(texts: list[str]) -> np.ndarray:
    """Deterministic bag-of-words vectors (the e5 prefixes are ignored)."""
    out = np.zeros((len(texts), embedding.DIMENSION))
    for row, text in enumerate(texts):
        for word in re.findall(r"\w+", index.fold(text)):
            if word in {"query", "passage"}:
                continue
            slot = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big")
            out[row, slot % (embedding.DIMENSION - 1)] += 1.0
        out[row, embedding.DIMENSION - 1] = 0.01
    return out


FAKE_EMBEDDER = embedding.E5Embedder(hashed)


@dataclass
class Article:
    pmid: int
    doi: str
    topic: str
    title: str
    abstract: list[tuple[str | None, str]]
    journal: str = "Synthetic Journal of Fixtures"
    types: tuple[str, ...] = ("Journal Article", "Randomized Controlled Trial")
    entered: date = date(2026, 12, 10)


@dataclass
class Notice:
    pmid: int
    target: int
    ref_type: str
    entered: date


def vitd_article() -> Article:
    paper = PAPERS["rct_vitd"]["paper"]
    return Article(
        99100001,
        "10.5555/job.0001",
        "exam:vitamin_d",
        paper.title,
        [(section.label, section.text) for section in paper.abstract],
        journal=paper.journal,
        types=("Journal Article", "Multicenter Study", "Randomized Controlled Trial"),
    )


def plain_article(pmid: int, doi: str, topic: str, title: str) -> Article:
    return Article(
        pmid,
        doi,
        topic,
        title,
        [("Methods", f"Synthetic fixture abstract for record {pmid} with 40 participants.")],
    )


@dataclass
class World:
    """What the fake public services hold, and every request they received."""

    articles: dict[int, Article] = field(default_factory=dict)
    notices: list[Notice] = field(default_factory=list)
    trials: dict[str, dict] = field(default_factory=dict)
    preprints: list[dict] = field(default_factory=list)
    crossref_notices: list[dict] = field(default_factory=list)
    updated_by: dict[str, list[dict]] = field(default_factory=dict)
    openalex: dict[str, dict] = field(default_factory=dict)
    europepmc: dict[int, dict] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)  # markers: "ctgov:sleep", "all"
    interrupt: set[str] = field(default_factory=set)  # paths that raise KeyboardInterrupt
    sent: list[EgressRequest] = field(default_factory=list)

    # ---- transport

    def __call__(self, request: EgressRequest) -> EgressResponse:
        self.sent.append(request)
        path, _, query = request.target.partition("?")
        params = dict(parse_qsl(query, keep_blank_values=True))
        if path in self.interrupt:
            raise KeyboardInterrupt
        if "all" in self.fail:
            raise ConnectionResetError("synthetic outage")
        if request.host == pubmed.HOST and path == pubmed.ESEARCH:
            return self._esearch(params)
        if request.host == pubmed.HOST and path == pubmed.EFETCH:
            return self._efetch(params)
        if request.host == ctgov.HOST and path == ctgov.VERSION_PATH:
            return reply({"apiVersion": "2.0.5", "dataTimestamp": "2026-12-10T10:00:05"})
        if request.host == ctgov.HOST and path == ctgov.PATH:
            return self._studies(params)
        if request.host == biorxiv.HOST:
            return self._biorxiv(path)
        if request.host == crossref.HOST:
            return self._crossref(params)
        if request.host == openalex.HOST:
            return self._openalex(params)
        if request.host == europepmc.HOST:
            return self._europepmc(params)
        raise AssertionError(f"unexpected request {request!r}")

    def _esearch(self, params: dict) -> EgressResponse:
        start = datetime.strptime(params["mindate"], "%Y/%m/%d").date()
        end = datetime.strptime(params["maxdate"], "%Y/%m/%d").date()
        if params["term"] == job.CORRECTION_TERM:
            found = [n.pmid for n in self.notices if start <= n.entered <= end]
        else:
            topic = next(
                key
                for key, entry in TOPIC_DATA["topics"].items()
                if f"({entry['pubmed']})" in params["term"]
            )
            found = [
                a.pmid
                for a in self.articles.values()
                if a.topic == topic and start <= a.entered <= end
            ]
        ids = [str(pmid) for pmid in sorted(found)]
        return reply({"esearchresult": {"count": str(len(ids)), "idlist": ids}})

    def _efetch(self, params: dict) -> EgressResponse:
        parts = []
        for raw in params["id"].split(","):
            pmid = int(raw)
            if pmid in self.articles:
                parts.append(article_xml(self.articles[pmid]))
            for notice in self.notices:
                if notice.pmid == pmid:
                    parts.append(notice_xml(notice))
        body = "<?xml version='1.0'?><PubmedArticleSet>" + "".join(parts) + "</PubmedArticleSet>"
        return EgressResponse(200, XML_TYPE, body.encode())

    def _studies(self, params: dict) -> EgressResponse:
        if "filter.ids" in params:
            wanted = set(params["filter.ids"].split(","))
            studies = [study for nct, study in sorted(self.trials.items()) if nct in wanted]
            return reply({"studies": studies})
        term = params["query.term"]
        if f"ctgov:{term}" in self.fail:
            return EgressResponse(500, JSON_TYPE, b"{}")
        low, high = re.search(r"RANGE\[([0-9-]+),([0-9-]+)\]", params["filter.advanced"]).groups()
        studies = []
        for _, study in sorted(self.trials.items()):
            module = study["protocolSection"]
            posted = module["statusModule"]["studyFirstPostDateStruct"]["date"]
            if module["conditionsModule"]["keywords"][0] == term and low <= posted <= high:
                studies.append(study)
        return reply({"studies": studies})

    def _biorxiv(self, path: str) -> EgressResponse:
        kind, server, low, high, cursor = path.strip("/").split("/")
        records = [
            record
            for record in self.preprints
            if kind == "details"
            and record["server"].lower() == server
            and low <= record["date"] <= high
        ]
        if not records:
            return reply({"messages": [{"status": "no posts found"}], "collection": []})
        assert cursor == "0"
        message = {"status": "ok", "cursor": 0, "count": len(records), "total": str(len(records))}
        return reply({"messages": [message], "collection": records})

    def _crossref(self, params: dict) -> EgressResponse:
        filters = params["filter"].split(",")
        if any(entry.startswith("update-type:") for entry in filters):
            low = next(f for f in filters if f.startswith("from-created-date:")).split(":")[1]
            high = next(f for f in filters if f.startswith("until-created-date:")).split(":")[1]
            items = [
                notice
                for notice in self.crossref_notices
                if low <= day_of(notice["created"]) <= high
            ]
        else:
            dois = [entry.removeprefix("doi:") for entry in filters]
            items = [
                {"DOI": doi, "type": "journal-article", "updated-by": self.updated_by.get(doi, [])}
                for doi in dois
            ]
        message = {"total-results": len(items), "items-per-page": 1000, "items": items}
        return reply({"status": "ok", "message-type": "work-list", "message": message})

    def _openalex(self, params: dict) -> EgressResponse:
        dois = params["filter"].removeprefix("doi:").split("|")
        results = [self.openalex[doi] for doi in dois if doi in self.openalex]
        meta = {"count": len(results), "per_page": 100, "page": 1, "cost_usd": 0.0001}
        return reply({"meta": meta, "results": results})

    def _europepmc(self, params: dict) -> EgressResponse:
        pmids = [int(value) for value in re.findall(r"EXT_ID:([0-9]+)", params["query"])]
        results = [self.europepmc[pmid] for pmid in pmids if pmid in self.europepmc]
        return reply(
            {"version": "6.9", "hitCount": len(results), "resultList": {"result": results}}
        )


def reply(data: dict) -> EgressResponse:
    return EgressResponse(200, JSON_TYPE, json.dumps(data).encode())


def day_of(created: dict) -> str:
    year, month, day = created["date-parts"][0]
    return date(year, month, day).isoformat()


def _date_xml(tag: str, day: date, attrs: str = "") -> str:
    return (
        f"<{tag}{attrs}><Year>{day.year}</Year><Month>{day.month:02d}</Month>"
        f"<Day>{day.day:02d}</Day></{tag}>"
    )


def article_xml(article: Article) -> str:
    sections = "".join(
        f'<AbstractText Label="{escape(label)}">{escape(text)}</AbstractText>'
        if label
        else f"<AbstractText>{escape(text)}</AbstractText>"
        for label, text in article.abstract
    )
    types = "".join(f"<PublicationType>{escape(kind)}</PublicationType>" for kind in article.types)
    return (
        "<PubmedArticle><MedlineCitation Status='MEDLINE' Owner='NLM'>"
        f"<PMID Version='1'>{article.pmid}</PMID>"
        + _date_xml("DateRevised", article.entered)
        + "<Article PubModel='Electronic'><Journal>"
        f"<Title>{escape(article.journal)}</Title></Journal>"
        f"<ArticleTitle>{escape(article.title)}</ArticleTitle>"
        f"<Abstract>{sections}</Abstract><Language>eng</Language>"
        f"<PublicationTypeList>{types}</PublicationTypeList>"
        + _date_xml("ArticleDate", date(2026, 12, 1), " DateType='Electronic'")
        + "</Article><MeshHeadingList><MeshHeading><DescriptorName>Humans</DescriptorName>"
        "</MeshHeading></MeshHeadingList></MedlineCitation><PubmedData><History>"
        + _date_xml("PubMedPubDate", article.entered, " PubStatus='entrez'")
        + "</History><ArticleIdList>"
        f"<ArticleId IdType='pubmed'>{article.pmid}</ArticleId>"
        f"<ArticleId IdType='doi'>{escape(article.doi)}</ArticleId>"
        "</ArticleIdList></PubmedData></PubmedArticle>"
    )


def notice_xml(notice: Notice) -> str:
    return (
        "<PubmedArticle><MedlineCitation Status='MEDLINE' Owner='NLM'>"
        f"<PMID Version='1'>{notice.pmid}</PMID><Article><ArticleTitle>Synthetic notice"
        "</ArticleTitle><PublicationTypeList><PublicationType>Retraction of Publication"
        "</PublicationType></PublicationTypeList></Article><CommentsCorrectionsList>"
        f"<CommentsCorrections RefType='{notice.ref_type}'><RefSource>Synthetic</RefSource>"
        f"<PMID Version='1'>{notice.target}</PMID></CommentsCorrections>"
        "</CommentsCorrectionsList></MedlineCitation></PubmedArticle>"
    )


def trial(nct: str, term: str, title: str, posted: date) -> dict:
    return {
        "protocolSection": {
            "identificationModule": {"nctId": nct, "briefTitle": title},
            "statusModule": {
                "overallStatus": "RECRUITING",
                "studyFirstPostDateStruct": {"date": posted.isoformat(), "type": "ACTUAL"},
                "lastUpdatePostDateStruct": {"date": posted.isoformat(), "type": "ACTUAL"},
            },
            "descriptionModule": {"briefSummary": f"Synthetic fixture summary for {nct}."},
            "conditionsModule": {"keywords": [term]},
            "designModule": {"studyType": "INTERVENTIONAL"},
        },
        "hasResults": False,
    }


def preprint(doi: str, title: str, abstract: str, posted: date, published: str = "NA") -> dict:
    return {
        "doi": doi,
        "title": title,
        "authors": "Fixture, A.",
        "date": posted.isoformat(),
        "version": "1",
        "type": "PUBLISHAHEADOFPRINT",
        "license": "cc_by",
        "category": "epidemiology",
        "abstract": abstract,
        "published": published,
        "server": "medRxiv",
    }


def crossref_retraction(notice: str, target: str, created: date) -> dict:
    parts = {"date-parts": [[created.year, created.month, created.day]]}
    return {
        "DOI": notice,
        "type": "journal-article",
        "created": parts,
        "update-to": [
            {
                "DOI": target,
                "type": "retraction",
                "label": "Retraction",
                "source": "publisher",
                "updated": parts,
            }
        ],
    }


def openalex_work(doi: str, *, retracted: bool, oa: bool) -> dict:
    return {
        "id": "https://openalex.org/W99" + doi[-4:],
        "doi": f"https://doi.org/{doi}",
        "is_retracted": retracted,
        "open_access": {"is_oa": oa},
        "primary_location": {"source": {"is_in_doaj": False}, "license": None},
        "best_oa_location": None,
    }


def build_world() -> World:
    world = World()
    for article in (
        vitd_article(),
        plain_article(99100002, "10.5555/job.0002", "exam:vitamin_d", "Synthetic vitamin D B"),
        plain_article(99100003, "10.5555/job.0003", "activity:sleep", "Synthetic sleep C"),
        plain_article(99100004, "10.5555/job.0004", "activity:sleep", "Synthetic sleep D"),
    ):
        world.articles[article.pmid] = article
    world.trials["NCT99100001"] = trial(
        "NCT99100001", "vitamin D", "Synthetic vitamin D trial", date(2026, 12, 2)
    )
    sleep = PAPERS["preprint_sleep"]["paper"]
    world.preprints.append(
        preprint(
            "10.5555/2026.12.01.99100201",
            sleep.title,
            " ".join(section.text for section in sleep.abstract),
            date(2026, 12, 5),
        )
    )
    world.preprints.append(
        preprint(
            "10.5555/2026.11.20.99100202",
            "Synthetic preprint: vitamin D supplementation and tiredness",
            "Synthetic preprint abstract with 30 simulated participants.",
            date(2026, 11, 20),
            published="10.5555/job.0001",
        )
    )
    world.europepmc[99100001] = {
        "id": "99100001",
        "source": "MED",
        "pmid": "99100001",
        "doi": "10.5555/job.0001",
        "isOpenAccess": "Y",
        "license": "cc by",
    }
    world.openalex["10.5555/job.0004"] = openalex_work("10.5555/job.0004", retracted=True, oa=False)
    world.openalex["10.5555/job.0002"] = openalex_work("10.5555/job.0002", retracted=False, oa=True)
    return world


# --------------------------------------------------------------------------- fake router


class Router:
    """OpenRouter stand-in: public lists, and chat answers chosen by the paper's title."""

    def __init__(self):
        self.requests: list[model_client.HttpRequest] = []
        self.outcomes: dict[str, str] = {}

    def __call__(self, request: model_client.HttpRequest) -> model_client.HttpResponse:
        self.requests.append(request)
        if request.path == model_client.MODELS_PATH:
            models = [
                {"id": model, "canonical_slug": f"{model}-20261007", "pricing": PRICE}
                for model in (SUMMARY, ALT_SUMMARY)
            ]
            return http({"data": models})
        if request.path == model_client.EMBEDDING_MODELS_PATH:
            return http(
                {"data": [{"id": EMBED, "canonical_slug": f"{EMBED}-1", "pricing": EMBED_PRICE}]}
            )
        if request.path == model_client.ZDR_PATH:
            endpoints = [
                {
                    "model_id": model,
                    "provider_name": "Google",
                    "tag": "google-vertex/global",
                    "pricing": PRICE,
                    "supported_parameters": ["max_tokens", "reasoning", "response_format"],
                    "safety_retention": False,
                }
                for model in (SUMMARY, ALT_SUMMARY)
            ]
            endpoints.append(
                {
                    "model_id": EMBED,
                    "provider_name": "DeepInfra",
                    "tag": "deepinfra/fp32",
                    "pricing": EMBED_PRICE,
                    "supported_parameters": [],
                    "safety_retention": False,
                }
            )
            return http({"data": endpoints})
        if request.path == model_client.KEY_PATH:
            # RESEARCH-11b: the run's key check (GET /api/v1/key), synthetic numbers.
            return http({"data": {"label": "synthetic", "limit": 10, "limit_remaining": 7.5,
                                  "usage_daily": 0.25, "usage_monthly": 2.5,
                                  "limit_reset": "monthly"}})  # fmt: skip
        assert request.path == model_client.CHAT_PATH
        payload = json.loads(request.body)
        text = json.dumps(payload["messages"])
        output = BASES["rct_vitd"]  # wrong for every other paper, so those are rejected
        for paper_id in ("rct_vitd", "preprint_sleep"):
            if json.dumps(PAPERS[paper_id]["paper"].title)[1:-1] in text:
                output = BASES[paper_id]
        return http(
            {
                "id": "gen-job-test",
                "model": f"{payload['model']}-20261007",
                "provider": "Google",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(output)},
                    }
                ],
                "usage": {"prompt_tokens": 1800, "completion_tokens": 300, "cost": 0.00033},
            }
        )

    def chats(self) -> int:
        return sum(1 for request in self.requests if request.path == model_client.CHAT_PATH)


def http(data: dict) -> model_client.HttpResponse:
    return model_client.HttpResponse(
        200, json.dumps(data).encode(), {"Content-Type": "application/json"}
    )


# --------------------------------------------------------------------------- harness


def wipe(client: index.QdrantClient) -> None:
    for entry in client.request("GET", "/aliases")["aliases"]:
        client.request(
            "POST",
            "/collections/aliases",
            {"actions": [{"delete_alias": {"alias_name": entry["alias_name"]}}]},
        )
    for name in index.list_collections(client):
        client.request("DELETE", f"/collections/{name}")


@pytest.fixture
def qdrant(qdrant_server):
    write = index.QdrantClient(qdrant_server.url, index.QdrantKey(qdrant_server.api_key))
    wipe(write)
    yield write
    wipe(write)


@dataclass
class Harness:
    db: object
    qdrant: index.QdrantClient
    home: Path
    world: World = field(default_factory=build_world)
    router: Router = field(default_factory=Router)
    now: datetime = NOW
    ai: config.AiSettings = field(default_factory=lambda: config.AiSettings(concurrency=2))
    expect_class: str = "test"

    def cfg(self) -> config.JobConfig:
        database = config.Database("127.0.0.1", 5432, "phi_test_job", JOB_ROLE, self.home / "pw")
        return config.JobConfig(
            home=self.home,
            database=database,
            qdrant_url="http://127.0.0.1:6333",
            backfill_years=1,
            preprint_backfill_months=1,
            ai=self.ai,
            expect_class=self.expect_class,
        )

    def deps(self) -> job.Deps:
        return job.Deps(
            connect=lambda autocommit: self.db.connect(JOB_ROLE, autocommit=autocommit),
            egress_transport=self.world,
            model_transport=self.router,
            qdrant=self.qdrant,
            embedder=FAKE_EMBEDDER,
            token_counter=benchmark.word_counter,
            verify_model=lambda: None,
            lab_key=lambda: (SimpleNamespace(key=CANARY), None),
            topic_set=TOPIC_SET,
            now=lambda: self.now,
            clock=lambda: 0.0,
            sleep=lambda _: None,
            storage_wait_seconds=0,
        )

    def run(self, **kwargs) -> job.Report:
        return job.Job(self.cfg(), self.deps()).run(**kwargs)

    def query(self, statement: str, params=None) -> list[tuple]:
        with self.db.connect() as conn:
            return conn.execute(statement, params).fetchall()

    def item(self, key: str) -> dict:
        rows = self.query(
            "SELECT item_id, status, kind, status_sources FROM research.item"
            " WHERE canonical_key = %s",
            (key,),
        )
        assert len(rows) == 1, key
        item_id, status, kind, sources = rows[0]
        return {"item_id": item_id, "status": status, "kind": kind, "sources": sources}

    def cursors(self) -> dict[tuple[str, str], date]:
        rows = self.query("SELECT source_id, topic_key, covered_until FROM research.fetch_cursor")
        return {(source, topic): until for source, topic, until in rows}

    def points(self) -> int:
        body = {"exact": True}
        return self.qdrant.request("POST", f"/collections/{index.COLLECTION}/points/count", body)[
            "count"
        ]


@pytest.fixture
def harness(research_db, qdrant, tmp_path) -> Harness:
    home = tmp_path / "research-home"
    home.mkdir()
    return Harness(research_db, qdrant, home)


def text_of(report: job.Report) -> str:
    return job.report_text(report)


# --------------------------------------------------------------------------- tests


def test_first_run_fetches_indexes_and_summarises_then_reruns_idempotently(harness):
    report = harness.run()
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert report.outcome == "done" and report.error_codes == []
    # The lab key fallback is said once; the key itself never appears.
    assert report.notices.count(config.LAB_KEY_NOTICE) == 1
    assert CANARY not in text_of(report)

    a = harness.item("pmid:99100001")
    assert a["status"] == "active" and a["kind"] == "article"
    # OpenAlex retracted D before it was ever chunked or summarised.
    d = harness.item("pmid:99100004")
    assert d["status"] == "retracted" and "openalex" in d["sources"]
    trial_row = harness.item("nct:NCT99100001")
    assert trial_row["kind"] == "trial"
    preprints = harness.query(
        "SELECT canonical_key FROM research.item WHERE kind = 'preprint' ORDER BY 1"
    )
    assert len(preprints) == 2
    # The preprint whose journal version is stored is linked to it both ways.
    links = harness.query(
        "SELECT relation FROM research.item_link WHERE from_item = %s", (a["item_id"],)
    )
    assert ("preprint_of",) in links
    # Europe PMC enriched A.
    assert harness.query(
        "SELECT is_open_access FROM research.item WHERE item_id = %s", (a["item_id"],)
    ) == [(True,)]

    # Cursors: every topic for PubMed and CT.gov, the feed and the two correction feeds.
    cursors = harness.cursors()
    for source in ("pubmed", "ctgov"):
        for key in TOPIC_DATA["topics"]:
            assert cursors[(source, key)] == TODAY
    for source in ("biorxiv", "pubmed", "crossref"):
        assert cursors[(source, "*")] == TODAY

    # Chunks of searchable items only, all indexed; none for the retracted D.
    chunks = harness.query(
        "SELECT count(*), count(*) FILTER (WHERE indexed_build IS NULL) FROM research.chunk"
    )[0]
    assert chunks[0] > 0 and chunks[1] == 0
    assert harness.points() == chunks[0]
    assert harness.query(
        "SELECT count(*) FROM research.chunk WHERE item_id = %s", (d["item_id"],)
    ) == [(0,)]

    # Summaries: the vitamin D trial passes; papers the fake answers wrongly are rejected
    # and keep no model text. Trials are never summarised.
    rows = harness.query(
        "SELECT i.canonical_key, s.state, s.plain_summary, s.main_finding, s.model,"
        " s.prompt_version FROM research.ai_summary s JOIN research.item i USING (item_id)"
    )
    by_key = {row[0]: row for row in rows}
    assert by_key["pmid:99100001"][1] == "passed" and by_key["pmid:99100001"][2]
    assert by_key["pmid:99100001"][4] == SUMMARY
    assert "nct:NCT99100001" not in by_key and "pmid:99100004" not in by_key
    # The preprint is summarised as a preprint (its label comes from item.kind) and passes.
    assert by_key["ppr:medrxiv:10.5555/2026.12.01.99100201"][1] == "passed"
    rejected = [row for row in rows if row[1] == "rejected"]
    assert rejected and all(row[2] is None and row[3] is None for row in rejected)
    assert report.counts["summaries"]["queue_after"] == 0

    # Spend: the price refresh and every summary are in model_request.
    features = dict(
        harness.query("SELECT feature, count(*) FROM research.model_request GROUP BY feature")
    )
    assert features["price_refresh"] == 1 and features["summary"] == harness.router.chats()
    # Outbound requests are recorded without query strings.
    hosts = dict(
        harness.query("SELECT host, count(*) FROM research.outbound_request GROUP BY host")
    )
    assert hosts[pubmed.HOST] > 0 and hosts[ctgov.HOST] > 0 and hosts[biorxiv.HOST] > 0
    assert harness.query(
        "SELECT count(*) FROM research.outbound_request WHERE path LIKE '%%?%%'"
    ) == [(0,)]
    run = harness.query("SELECT outcome, error_codes FROM research.fetch_run")
    assert run == [("done", [])]

    # A rerun the same day changes nothing and sends no further summary request.
    snapshot = harness.query(
        "SELECT canonical_key, content_sha256, status FROM research.item ORDER BY 1"
    )
    chats = harness.router.chats()
    again = harness.run()
    assert again.exit_code == job.EXIT_DONE, again.as_json()
    assert (
        harness.query("SELECT canonical_key, content_sha256, status FROM research.item ORDER BY 1")
        == snapshot
    )
    assert harness.router.chats() == chats
    assert harness.query("SELECT count(*) FROM research.ai_summary")[0][0] == len(rows)
    assert harness.points() == chunks[0]
    assert [row[0] for row in harness.query("SELECT outcome FROM research.fetch_run")] == [
        "done",
        "done",
    ]


def test_retractions_from_pubmed_and_crossref_remove_text_chunks_points_and_summaries(harness):
    assert harness.run().exit_code == job.EXIT_DONE
    b = harness.item("pmid:99100002")
    c = harness.item("pmid:99100003")
    for row in (b, c):
        assert (
            harness.query(
                "SELECT count(*) FROM research.chunk WHERE item_id = %s", (row["item_id"],)
            )[0][0]
            > 0
        )
        assert (
            harness.query(
                "SELECT count(*) FROM research.ai_summary WHERE item_id = %s", (row["item_id"],)
            )[0][0]
            == 1
        )
    points_before = harness.points()

    # The next day: a PubMed retraction notice for B and a Crossref retraction for C.
    harness.now = NOW + timedelta(days=1)
    harness.world.notices.append(Notice(99100901, 99100002, "RetractionOf", TODAY))
    harness.world.crossref_notices.append(
        crossref_retraction("10.5555/notice.job.1", "10.5555/job.0003", TODAY)
    )
    report = harness.run()
    assert report.exit_code == job.EXIT_DONE, report.as_json()

    b, c = harness.item("pmid:99100002"), harness.item("pmid:99100003")
    assert b["status"] == "retracted" and "pubmed" in b["sources"]
    assert c["status"] == "retracted" and "crossref" in c["sources"]
    assert ("retraction_in", "pmid:99100901") in harness.query(
        "SELECT relation, to_key FROM research.item_link WHERE from_item = %s", (b["item_id"],)
    )
    for row in (b, c):
        for table in ("item_text", "chunk", "ai_summary"):
            assert harness.query(
                f"SELECT count(*) FROM research.{table} WHERE item_id = %s",
                (row["item_id"],),
            ) == [(0,)], table
    remaining = harness.query("SELECT count(*) FROM research.chunk")[0][0]
    assert harness.points() == remaining < points_before
    # The items themselves stay, so the owner's marks and the history survive.
    assert harness.query("SELECT count(*) FROM research.item WHERE status = 'retracted'") == [(3,)]


def test_a_failed_pair_keeps_its_cursor_and_the_rerun_completes_it(harness):
    harness.world.fail.add("ctgov:sleep")
    report = harness.run()
    assert report.exit_code == job.EXIT_PARTIAL and report.outcome == "partial"
    assert "ctgov:activity:sleep:server-error" in report.error_codes
    cursors = harness.cursors()
    assert ("ctgov", "activity:sleep") not in cursors
    assert cursors[("ctgov", "exam:vitamin_d")] == TODAY
    assert cursors[("pubmed", "activity:sleep")] == TODAY
    assert harness.query("SELECT outcome FROM research.fetch_run") == [("partial",)]

    harness.world.fail.clear()
    again = harness.run()
    assert again.exit_code == job.EXIT_DONE, again.as_json()
    assert harness.cursors()[("ctgov", "activity:sleep")] == TODAY


def test_an_interrupted_run_is_closed_and_the_rerun_resumes(harness):
    harness.world.interrupt.add(ctgov.VERSION_PATH)
    with pytest.raises(KeyboardInterrupt):
        harness.run()
    runs = harness.query(
        "SELECT outcome, error_codes, finished_at IS NOT NULL FROM research.fetch_run"
    )
    assert runs == [("failed", ["interrupted"], True)]
    cursors = harness.cursors()
    assert cursors[("pubmed", "exam:vitamin_d")] == TODAY
    assert not any(source == "ctgov" for source, _ in cursors)
    # The lock went with the connection.
    with harness.db.connect(JOB_ROLE) as conn:
        assert store.Store(conn).try_lock() is True

    harness.world.interrupt.clear()
    again = harness.run()
    assert again.exit_code == job.EXIT_DONE, again.as_json()
    assert harness.cursors()[("ctgov", "activity:sleep")] == TODAY
    assert harness.query("SELECT count(*) FROM research.item WHERE pmid = 99100001") == [(1,)]


def test_no_network_at_all_exits_4_and_moves_nothing(harness):
    harness.world.fail.add("all")
    report = harness.run()
    assert report.exit_code == job.EXIT_UNAVAILABLE
    assert "network-unavailable" in report.error_codes
    assert harness.cursors() == {}
    assert harness.query("SELECT outcome FROM research.fetch_run") == [("failed",)]


def test_the_daily_cap_pauses_summaries_without_failing_the_run(harness):
    harness.ai = config.AiSettings(caps=spend.Caps(daily_usd=Decimal("0.001")), concurrency=1)
    report = harness.run()
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert "AI summaries paused: daily-cap" in report.notices
    assert harness.router.chats() == 0
    assert report.counts["summaries"]["queue_after"] > 0
    assert harness.query("SELECT count(*) FROM research.ai_summary") == [(0,)]


def test_ai_off_or_no_key_is_not_a_failure_and_stale_prices_are(harness):
    harness.ai = config.AiSettings(enabled=False)
    report = harness.run()
    assert report.exit_code == job.EXIT_DONE
    assert "AI summaries paused: ai-disabled" in report.notices
    assert harness.router.requests == []

    harness.ai = config.AiSettings(concurrency=1)
    deps = harness.deps()
    deps.lab_key = lambda: (None, "key-missing")
    report = job.Job(harness.cfg(), deps).run()
    assert report.exit_code == job.EXIT_DONE
    assert "AI summaries paused: key-missing" in report.notices

    # The router is down and the saved table is two days old: summaries stop, run is partial.
    def down(request):
        raise ConnectionResetError("synthetic outage")

    harness.now = NOW + timedelta(days=2)
    deps = harness.deps()
    deps.model_transport = down
    report = job.Job(harness.cfg(), deps).run()
    assert report.exit_code == job.EXIT_PARTIAL
    assert "summary:prices-stale" in report.error_codes
    assert any(code.startswith("price-refresh:") for code in report.error_codes)


def test_lock_identity_and_dry_run(harness):
    with harness.db.connect(JOB_ROLE) as holder:
        assert store.Store(holder).try_lock()
        report = harness.run()
        assert report.exit_code == job.EXIT_UNAVAILABLE
        assert report.error_codes == ["run-in-progress"]
    assert harness.query("SELECT count(*) FROM research.fetch_run") == [(0,)]

    harness.expect_class = "research"
    report = harness.run()
    assert report.exit_code == job.EXIT_CONFIG
    assert report.error_codes == ["identity-class-mismatch"]
    harness.expect_class = "test"

    report = job.Job(harness.cfg(), harness.deps()).dry_run()
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert harness.world.sent == [] and harness.router.requests == []
    assert harness.query("SELECT count(*) FROM research.fetch_run") == [(0,)]
    plan = report.details["plan"]
    assert plan["pubmed"]["first_run_topics"] == 2 and plan["pubmed"]["windows"] == 2
    assert report.details["ai"]["key_source"] == "lab"
    assert report.details["ai"]["summary_queue"] == report.details["ai"]["resummarise_queue"] == 0
    assert CANARY not in text_of(report)


def test_resummarise_with_another_model_and_status_shows_counts_only(harness):
    assert harness.run().exit_code == job.EXIT_DONE
    first = harness.query("SELECT count(*) FROM research.ai_summary")[0][0]
    models = dict(spend.DEFAULT_MODELS, summary=ALT_SUMMARY)
    harness.ai = config.AiSettings(models=MappingProxyType(models), concurrency=2)
    report = job.Job(harness.cfg(), harness.deps()).resummarise(limit=2)
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    alt = harness.query(
        "SELECT count(*) FROM research.ai_summary WHERE model = %s", (ALT_SUMMARY,)
    )[0][0]
    assert alt == 2
    report = job.Job(harness.cfg(), harness.deps()).resummarise(rejected_only=True)
    assert report.exit_code == job.EXIT_DONE
    total = harness.query("SELECT count(*) FROM research.ai_summary")[0][0]
    assert first + 2 < total <= 2 * first

    status = job.Job(harness.cfg(), harness.deps()).status()
    assert status.exit_code == job.EXIT_DONE
    text = text_of(status)
    data = status.details["status"]
    assert data["items"]["article:active"] >= 1 and data["summaries"]["passed"] >= 1
    assert data["ai"]["key_source"] == "lab" and data["ai"]["price_table_fresh"] is True
    for article in harness.world.articles.values():
        assert article.title not in text and article.doi not in text
        assert str(article.pmid) not in text
    for record in harness.world.preprints:
        assert record["title"] not in text
    assert CANARY not in text and "NCT99100001" not in text


def test_jsonl_ledger_rows_are_imported_once_and_count_towards_the_caps(harness):
    ledger = spend.JsonlLedger(harness.cfg().ledger_file)
    for cost in ("0.0100", "0.0100", "0.0250"):
        ledger.record(
            spend.ModelRequestRecord(
                at=NOW - timedelta(hours=1),
                feature="summary",
                model=SUMMARY,
                outcome="ok",
                includes_owner_question=False,
                cost_usd=Decimal(cost),
                provider="Google",
            )
        )
    first = harness.run()
    assert first.counts["ai"]["ledger_rows_imported"] == 3
    second = harness.run()
    assert second.counts["ai"].get("ledger_rows_imported", 0) == 0
    rows = harness.query(
        "SELECT count(*), sum(cost_usd) FROM research.model_request WHERE at = %s",
        (NOW - timedelta(hours=1),),
    )
    assert rows == [(3, Decimal("0.0450"))]
    status = job.Job(harness.cfg(), harness.deps()).status()
    spent = status.details["status"]["ai"]["spend"]
    assert Decimal(spent["monthly-cap"]["spent_usd"]) >= Decimal("0.045")


def test_the_canary_key_is_nowhere_in_the_database(harness):
    assert harness.run().exit_code == job.EXIT_DONE
    tables = [
        row[0]
        for row in harness.query(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'research'"
        )
    ]
    with harness.db.connect() as conn:
        for table in tables:
            dump = conn.execute(
                f"SELECT coalesce(string_agg(t::text, ''), '') FROM research.{table} t"
            ).fetchone()[0]
            assert CANARY not in dump, table
