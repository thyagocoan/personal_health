"""EXAMS-08: the research job's interval step (PANEL_EXAM_PLANNING §5.1, §5.2, §5.5, §5.10, §12).

Run with ``--postgres``: a disposable PostgreSQL with every research migration. The papers are
the synthetic golden and trap fixtures of EXAMS-07 (tests/fixtures/research/intervals/), the
OpenRouter router is a fake transport and the key is a canary, so nothing leaves the PC. The
topic set is the repository's own file, so the job's catalogue is the one EXAMS-07 tested.
"""

from __future__ import annotations

import json
import signal
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from api.research import config, interval_extract, job, model_client, normalise, spend, store
from api.research import topics as topic_file
from api.research.normalise import TextPart

pytestmark = pytest.mark.postgres

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "tests" / "fixtures" / "research" / "intervals"
JOB_ROLE = "phi_research_job"
UI_ROLE = "phi_research_ui"
NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
CANARY = "sk-or-v1-CANARY0123456789abcdefCANARY0123456789abcdef"
MODEL = spend.DEFAULT_MODELS["interval_extract"]
SUMMARY = spend.DEFAULT_MODELS["summary"]
EMBED = spend.DEFAULT_MODELS["embed_bulk"]
ALT = "google/gemini-3-flash-preview"
PRICE = MappingProxyType({"prompt": "0.0000001", "completion": "0.0000005"})
EMBED_PRICE = MappingProxyType({"prompt": "0.00000001", "completion": "0"})
CALL_COST = "0.0005"
TOPIC_SET = topic_file.load_topics()


def fixture(name: str) -> dict:
    kind = "traps" if name.startswith(("neg-", "er", "interval-")) else "golden"
    path = next((FIXTURES / kind).glob(f"{name}*.json"))
    return json.loads(path.read_text("utf-8"))


EN01 = fixture("en-01")  # cue; two HbA1c mentions
PT02 = fixture("pt-02")  # cue; one mention
EN15 = fixture("en-15")  # vague wording: not sent (no-cue)
TRAP = fixture("neg-en-never")  # cue; the model's answer fails the B2 check
BY_TITLE = {
    data["item"]["title"]: (data["model_output"] if "model_output" in data else data["expected"])
    for data in (EN01, PT02, EN15, TRAP)
}


def paper_item(data: dict, pmid: int, **changes) -> normalise.Item:
    item = data["item"]
    values = {
        "kind": "article",
        "source_id": "pubmed",
        "title": item["title"],
        "record_revision": "v1",
        "pmid": pmid,
        "journal": item["journal"],
        "language": item["language"],
        "published_date": date(item["year"], 6, 1),
        "study_type": tuple(item["indexed_study_types"]),
        "texts": tuple(
            TextPart(n, "abstract", s["section"], s["text"]) for n, s in enumerate(item["abstract"])
        ),
        "topics": frozenset(t["topic_key"] for t in item["exam_topics"]),
    }
    values.update(changes)
    return normalise.Item(**values)


def corpus() -> dict[str, normalise.Item]:
    """Newest last: the queue reads newest first."""
    return {
        "untagged": paper_item(EN01, 99300009, topics=frozenset({"activity:walk"})),
        "trial": normalise.Item(
            kind="trial",
            source_id="ctgov",
            title="Synthetic ferritin monitoring trial",
            record_revision="v1",
            nct_id="NCT99300018",
            texts=(TextPart(0, "trial_summary", None, "Ferritin every 3 months, synthetic."),),
            topics=frozenset({"exam:ferritin"}),
        ),
        "animal": paper_item(EN01, 99300007, population_tag="animal"),
        "retracted": paper_item(EN01, 99300006, status="retracted", status_sources=("pubmed",)),
        "en15": paper_item(EN15, 99300015),
        "trap": paper_item(TRAP, 99300005),
        "pt02": paper_item(PT02, 99300002),
        "en01": paper_item(EN01, 99300001),
    }


# --------------------------------------------------------------------------- fake router


def http(data: dict, status: int = 200) -> model_client.HttpResponse:
    return model_client.HttpResponse(
        status, json.dumps(data).encode(), {"Content-Type": "application/json"}
    )


class Router:
    """OpenRouter stand-in: public lists and chat answers chosen by the paper's title."""

    def __init__(self):
        self.requests: list[model_client.HttpRequest] = []
        self.chat_status = 200
        self.on_chat = None  # called before answering a chat, e.g. to raise SIGINT

    def __call__(self, request: model_client.HttpRequest) -> model_client.HttpResponse:
        self.requests.append(request)
        if request.path == model_client.MODELS_PATH:
            return http(
                {"data": [{"id": m, "canonical_slug": f"{m}-1", "pricing": dict(PRICE)}
                          for m in (MODEL, ALT)]}
            )  # fmt: skip
        if request.path == model_client.EMBEDDING_MODELS_PATH:
            return http(
                {"data": [{"id": EMBED, "canonical_slug": f"{EMBED}-1",
                           "pricing": dict(EMBED_PRICE)}]}
            )  # fmt: skip
        if request.path == model_client.ZDR_PATH:
            endpoints = [
                {"model_id": m, "provider_name": "Google", "tag": "google-vertex/global",
                 "pricing": dict(PRICE), "safety_retention": False,
                 "supported_parameters": ["max_tokens", "reasoning", "response_format"]}
                for m in (MODEL, ALT)
            ]  # fmt: skip
            endpoints.append(
                {"model_id": EMBED, "provider_name": "DeepInfra", "tag": "deepinfra/fp32",
                 "pricing": dict(EMBED_PRICE), "supported_parameters": [],
                 "safety_retention": False}
            )  # fmt: skip
            return http({"data": endpoints})
        assert request.path == model_client.CHAT_PATH, request
        if self.on_chat is not None:
            self.on_chat()
        if self.chat_status != 200:
            return http({"error": {"code": self.chat_status}}, self.chat_status)
        payload = json.loads(request.body)
        title = data_block(payload)["title"]
        return http(
            {
                "id": "gen-interval-test",
                "model": f"{payload['model']}-1",
                "provider": "Google",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(BY_TITLE[title])},
                    }
                ],
                "usage": {"prompt_tokens": 2200, "completion_tokens": 600, "cost": CALL_COST},
            }
        )

    def chats(self) -> list[model_client.HttpRequest]:
        return [r for r in self.requests if r.path == model_client.CHAT_PATH]


def data_block(payload: dict) -> dict:
    """The paper object between the user message's two marker lines."""
    user = payload["messages"][1]["content"]
    return json.loads(user.split(" BEGIN\n", 1)[1].rsplit("\n", 1)[0])


# --------------------------------------------------------------------------- harness


def enabled(**caps) -> config.AiSettings:
    return config.AiSettings(
        concurrency=1,
        caps=spend.Caps(**caps),
        intervals=interval_extract.IntervalSettings(enabled=True),
    )


@dataclass
class Harness:
    db: object
    home: Path
    router: Router = field(default_factory=Router)
    now: datetime = NOW
    ai: config.AiSettings = field(default_factory=enabled)
    progress: list[tuple[str, dict]] = field(default_factory=list)
    ids: dict[str, uuid.UUID] = field(default_factory=dict)

    def cfg(self) -> config.JobConfig:
        database = config.Database("127.0.0.1", 5432, "phi_test_job", JOB_ROLE, self.home / "pw")
        return config.JobConfig(home=self.home, database=database, ai=self.ai, expect_class="test")

    def deps(self) -> job.Deps:
        return job.Deps(
            connect=lambda autocommit: self.db.connect(JOB_ROLE, autocommit=autocommit),
            model_transport=self.router,
            lab_key=lambda: (SimpleNamespace(key=CANARY), None),
            topic_set=TOPIC_SET,
            now=lambda: self.now,
            clock=lambda: 0.0,
            sleep=lambda _: None,
            storage_wait_seconds=0,
            progress=lambda code, counts: self.progress.append((code, dict(counts))),
        )

    def intervals(self, mode: str | None = None, **kwargs) -> job.Report:
        return job.Job(self.cfg(), self.deps()).intervals(mode=mode, **kwargs)

    def seed(self, items: dict[str, normalise.Item], at: datetime | None = None) -> None:
        at = at or self.now - timedelta(days=1)
        with self.db.connect(JOB_ROLE) as conn:
            target = store.Store(conn)
            target.sync_sources([source.row() for source in topic_file.SOURCES])
            target.sync_topics(TOPIC_SET.rows(()))
            run_id = target.open_run(at)
            for offset, (name, item) in enumerate(items.items()):
                result = target.upsert(item, run_id, at + timedelta(seconds=offset))
                assert result.item_id is not None, (name, result.state)
                self.ids[name] = result.item_id

    def query(self, statement: str, params=None) -> list[tuple]:
        with self.db.connect() as conn:
            return conn.execute(statement, params).fetchall()

    def readings(self) -> dict[str, tuple]:
        names = {item_id: name for name, item_id in self.ids.items()}
        rows = self.query(
            "SELECT item_id, state, model, extractor, rejection_codes, cost_usd"
            " FROM research.interval_extraction"
        )
        found: dict[str, tuple] = {}
        for item_id, *rest in rows:
            assert names[item_id] not in found, "one reading per item"
            found[names[item_id]] = tuple(rest)
        return found

    def mentions(self, name: str) -> list[tuple]:
        return self.query(
            "SELECT mention_id, topic_key, ordinal, part, part_ordinal, quote_offset, quote,"
            " interval_as_printed FROM research.interval_mention WHERE item_id = %s"
            " ORDER BY ordinal",
            (self.ids[name],),
        )

    def requests_recorded(self) -> int:
        return self.query(
            "SELECT count(*) FROM research.model_request WHERE feature = 'interval_extract'"
        )[0][0]

    def ui_store(self, conn) -> store.Store:
        return store.Store(conn)


@pytest.fixture
def harness(research_db, tmp_path) -> Harness:
    home = tmp_path / "research-home"
    home.mkdir()
    return Harness(research_db, home)


def assert_progress(progress: list[tuple[str, dict]]) -> None:
    assert progress[0][0] == "intervals.start" and progress[-1][0] == "intervals.done"
    for code, counts in progress:
        assert code in {"intervals.start", "intervals.item_batch", "intervals.cap_reached",
                        "intervals.done"}  # fmt: skip
        assert tuple(counts) == job.INTERVAL_PROGRESS_KEYS
        assert all(type(value) is int and value >= 0 for value in counts.values()), counts


# --------------------------------------------------------------------------- tests


def test_off_by_default_and_refused_without_the_switch(harness):
    harness.ai = config.AiSettings()
    assert harness.ai.intervals.enabled is False
    harness.seed(corpus())
    report = harness.intervals("backfill")
    assert report.exit_code == job.EXIT_CONFIG and report.error_codes == ["intervals-disabled"]
    assert harness.router.requests == [] and harness.readings() == {}


def test_dry_run_counts_the_prefilter_and_sends_and_writes_nothing(harness):
    harness.ai = config.AiSettings()  # a dry run works while the feature is off
    harness.seed(corpus())
    report = harness.intervals("dry_run")
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    counts = report.counts["intervals"]
    assert counts["candidates"] == 7  # the untagged item is never queued
    assert counts["prefilter:cue"] == 3
    assert counts["prefilter:no-cue"] == 1
    for code in ("excluded-trial-record", "excluded-animal-or-lab", "excluded-status"):
        assert counts[f"prefilter:{code}"] == 1, code
    assert report.details["sends"] == "nothing (dry run)"
    assert harness.router.requests == [] and harness.readings() == {}
    assert harness.requests_recorded() == 0
    assert report.details["intervals"]["progress"]["excluded"] == 3
    assert_progress(harness.progress)


def test_backfill_reads_sends_only_cued_items_stores_rows_and_reruns_idempotently(harness):
    harness.seed(corpus())
    report = harness.intervals("backfill")
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert CANARY not in job.report_text(report)
    readings = harness.readings()
    assert set(readings) == {"trial", "animal", "retracted", "en15", "trap", "pt02", "en01"}
    # A-7: trial records, animal studies and retracted items are never sent.
    for name in ("trial", "animal", "retracted", "en15"):
        assert readings[name][:3] == ("no_cue", "none", interval_extract.PREFILTER_VERSION)
        assert readings[name][4] == Decimal(0)
    assert readings["en01"][:3] == ("passed", MODEL, interval_extract.PROMPT_VERSION)
    assert readings["pt02"][0] == "passed"
    # The trap is rejected with its code only; no mention, no model text.
    assert readings["trap"][0] == "rejected" and readings["trap"][3] == ["negation-cue"]
    assert harness.mentions("trap") == []
    # M7 locations as the golden fixture records them.
    rows = harness.mentions("en01")
    assert [(r[3], r[4], r[5]) for r in rows] == [
        (loc["part"], loc["part_ordinal"], loc["quote_offset"])
        for loc in EN01["expected_locations"]
    ]
    assert [r[7] for r in rows] == ["every 3 to 6 months", "twice a year"]
    # Three calls, each recorded in model_request once, with no owner flag.
    chats = harness.router.chats()
    assert len(chats) == 3 == harness.requests_recorded()
    assert harness.query(
        "SELECT DISTINCT includes_owner_question, includes_owner_data FROM research.model_request"
        " WHERE feature = 'interval_extract'"
    ) == [(False, False)]
    for request in chats:
        body = json.loads(request.body)
        assert body["provider"]["zdr"] is True and body["provider"]["data_collection"] == "deny"
        assert "models" not in body and body["model"] == MODEL
    progress = report.details["intervals"]["progress"]
    assert progress["sent"] == 3 and progress["passed"] == 2 and progress["rejected"] == 1
    assert progress["queued"] == 0
    assert progress["spend_microusd"] == 3 * spend.to_microusd(CALL_COST)
    assert_progress(harness.progress)
    # Rerun: nothing queued, nothing sent, nothing changed.
    before = harness.query("SELECT * FROM research.interval_mention ORDER BY mention_id")
    again = harness.intervals("backfill")
    assert again.exit_code == job.EXIT_DONE
    assert len(harness.router.chats()) == 3
    assert again.counts["intervals"].get("candidates", 0) == 0
    assert harness.query("SELECT * FROM research.interval_mention ORDER BY mention_id") == before


def test_daily_scope_takes_only_items_seen_in_the_last_30_days(harness):
    old = corpus()
    harness.seed({"en01": old["en01"]}, at=NOW - timedelta(days=45))
    harness.seed({"pt02": old["pt02"]}, at=NOW - timedelta(days=2))
    report = harness.intervals()
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert set(harness.readings()) == {"pt02"}
    assert report.details["intervals"]["scope"] == "new"
    assert harness.intervals("backfill").exit_code == job.EXIT_DONE
    assert set(harness.readings()) == {"pt02", "en01"}


def test_reextract_replaces_older_readings_and_leaves_no_cue_alone(harness):
    harness.seed(corpus())
    harness.intervals("backfill")
    first = {row[0] for row in harness.mentions("en01")}
    no_cue_before = harness.query(
        "SELECT item_id, created_at FROM research.interval_extraction WHERE state = 'no_cue'"
    )
    harness.ai = config.AiSettings(
        concurrency=1,
        models=MappingProxyType({**spend.DEFAULT_MODELS, "interval_extract": ALT}),
        intervals=interval_extract.IntervalSettings(enabled=True),
    )
    harness.router.requests.clear()
    report = harness.intervals("reextract")
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert len(harness.router.chats()) == 3
    readings = harness.readings()  # still one reading per item
    for name in ("en01", "pt02", "trap"):
        assert readings[name][1] == ALT
    second = {row[0] for row in harness.mentions("en01")}
    assert second and not second & first  # the older mentions were replaced
    assert (
        harness.query(
            "SELECT item_id, created_at FROM research.interval_extraction WHERE state = 'no_cue'"
        )
        == no_cue_before
    )


def test_a_retraction_removes_mentions_and_is_recorded_without_a_call(harness):
    harness.seed(corpus())
    harness.intervals("backfill")
    assert harness.mentions("en01")
    retracted = paper_item(EN01, 99300001, status="retracted", status_sources=("pubmed",))
    harness.now = NOW + timedelta(hours=1)
    harness.seed({"en01": retracted}, at=harness.now)
    # The daily run's clean-up removes the reading with the text (§5.5, §5.10) ...
    with harness.db.connect(JOB_ROLE) as conn:
        purged = store.Store(conn).purge_removed()
    assert purged["interval_extractions"] == 1
    assert harness.mentions("en01") == []
    # ... and the step records the new version as no_cue without sending it.
    harness.router.requests.clear()
    report = harness.intervals()
    assert report.exit_code == job.EXIT_DONE
    assert harness.router.chats() == []
    assert harness.readings()["en01"][0] == "no_cue"


def test_an_update_that_keeps_the_text_keeps_the_reading_and_its_mention_ids(harness):
    harness.seed(corpus())
    harness.intervals("backfill")
    before = harness.mentions("en01")
    digest = harness.query(
        "SELECT content_sha256 FROM research.item WHERE item_id = %s", (harness.ids["en01"],)
    )
    harness.now = NOW + timedelta(hours=1)
    harness.seed({"en01": paper_item(EN01, 99300001, is_open_access=True)}, at=harness.now)
    assert (
        harness.query(
            "SELECT content_sha256 FROM research.item WHERE item_id = %s", (harness.ids["en01"],)
        )
        != digest
    )
    harness.router.requests.clear()
    assert harness.intervals().exit_code == job.EXIT_DONE
    assert harness.router.chats() == []
    assert harness.mentions("en01") == before
    assert harness.readings()["en01"][0] == "passed"


def test_hidden_items_are_not_sent_or_listed(harness):
    harness.seed(corpus())
    with harness.db.connect(UI_ROLE) as conn:
        conn.execute(
            "INSERT INTO research.owner_mark (item_id, mark) VALUES (%s, 'hidden')",
            (harness.ids["pt02"],),
        )
    harness.intervals("backfill")
    assert "pt02" not in harness.readings()
    assert len(harness.router.chats()) == 2


def test_the_sub_cap_pauses_the_step_without_failing(harness):
    harness.ai = enabled(intervals_daily_usd=Decimal("0.0001"))
    harness.seed(corpus())
    report = harness.intervals("backfill")
    assert report.exit_code == job.EXIT_DONE, report.as_json()
    assert "Interval extraction paused: intervals-daily-cap" in report.notices
    assert report.details["intervals"]["paused"] == "intervals-daily-cap"
    assert harness.router.chats() == [] and harness.requests_recorded() == 0
    assert "intervals.cap_reached" in [code for code, _ in harness.progress]
    assert report.details["intervals"]["progress"]["queued"] > 0  # stays queued
    assert_progress(harness.progress)


def test_a_provider_failure_leaves_items_queued_and_exits_2(harness):
    harness.router.chat_status = 402
    harness.seed(corpus())
    report = harness.intervals("backfill")
    assert report.exit_code == job.EXIT_PARTIAL
    assert any(code.startswith("intervals:") for code in report.error_codes)
    # The newest item is cued and its call failed: the step stopped there, so nothing was
    # written and every item stays queued for the next run.
    assert harness.readings() == {}
    assert report.details["intervals"]["progress"]["queued"] == 7
    # The refused attempt is in the ledger, at no cost.
    assert harness.requests_recorded() == len(harness.router.chats()) >= 1


def test_sigint_records_the_request_in_flight_then_exits_2(harness):
    harness.seed(corpus())
    harness.router.on_chat = lambda: signal.raise_signal(signal.SIGINT)
    handler = signal.getsignal(signal.SIGINT)
    report = harness.intervals("backfill")
    assert signal.getsignal(signal.SIGINT) is handler  # restored
    assert report.exit_code == job.EXIT_PARTIAL and "interrupted" in report.error_codes
    assert report.details["intervals"]["paused"] == "interrupted"
    # Exactly the request in flight was sent, recorded and stored; nothing after it.
    assert len(harness.router.chats()) == 1 == harness.requests_recorded()
    sent = [name for name, row in harness.readings().items() if row[1] != "none"]
    assert sent == ["en01"]  # the newest cued item
    assert set(harness.readings()) == {"en01"}  # no item after it, not even a no_cue row
    progress = report.details["intervals"]["progress"]
    assert progress["sent"] == 1 and progress["queued"] == 6
    assert progress["spend_microusd"] == spend.to_microusd(CALL_COST)
    assert_progress(harness.progress)


def test_traffic_is_the_same_for_two_owners(
    harness, postgres_server, research_roles, research_template, health_standin, research_kit,
    tmp_path, monkeypatch,
):  # fmt: skip
    """EX-T1: the requests depend only on the public corpus, not on whose PC it is."""
    bodies = []
    second = research_kit.new_research_db(
        postgres_server, research_roles, health_standin, research_template
    )
    try:
        for owner, db in (("A", harness.db), ("B", second)):
            profile = tmp_path / f"profile-{owner}"
            profile.mkdir()
            # Different owners, different plans and results; the job never reads any of it.
            (profile / "exam-plan.json").write_text(
                json.dumps({"exam:a1c": {"every": 3 if owner == "A" else 12},
                            "canary": f"OWNER-{owner}-CANARY"}), "utf-8",
            )  # fmt: skip
            monkeypatch.setattr(config, "DEFAULT_PROFILE", profile)
            run = Harness(db, harness.home / owner)
            run.home.mkdir()
            run.seed(corpus())
            assert run.intervals("backfill").exit_code == job.EXIT_DONE
            bodies.append(sorted(request.body for request in run.router.chats()))
    finally:
        postgres_server.drop_database(second.name)
    assert bodies[0] == bodies[1] and len(bodies[0]) == 3
    for body in bodies[0]:
        assert b"OWNER-" not in body and b"CANARY" not in body


def test_status_lists_counts_and_purge_needs_confirmation(harness):
    harness.seed(corpus())
    harness.intervals("backfill")
    worker = job.Job(harness.cfg(), harness.deps())
    status = worker.status()
    data = status.details["status"]
    intervals = data["intervals"]
    assert intervals["enabled"] is True and intervals["model"] == MODEL
    assert intervals["extractions"] == {"no_cue": 4, "passed": 2, "rejected": 1}
    assert intervals["rejection_codes"] == {"negation-cue": 1}
    assert intervals["interval_unparsed"] == 0 and intervals["mentions"] == 3
    assert intervals["queue"] == {"new": 0, "backfill": 0}
    assert data["ai"]["spend"]["intervals-daily-cap"]["cap_usd"] == "0.500000"
    text = job.report_text(status)
    assert EN01["item"]["title"] not in text and "HbA1c" not in text
    refused = job.Job(harness.cfg(), harness.deps()).purge_intervals(confirm=False)
    assert refused.exit_code == job.EXIT_CONFIG and refused.error_codes == ["confirm-required"]
    assert refused.details["extractions"] == 7 and refused.details["mentions"] == 3
    done = job.Job(harness.cfg(), harness.deps()).purge_intervals(confirm=True)
    assert done.exit_code == job.EXIT_DONE
    assert done.details["deleted"] == {"extractions": 7, "mentions": 3}
    assert harness.readings() == {} and harness.requests_recorded() == 3  # the ledger stays
    assert any("still on" in notice for notice in done.notices)


def test_the_dashboard_reads_located_mentions_and_snapshots(harness):
    from api import personal_clinical

    harness.seed(corpus())
    harness.intervals("backfill")
    with harness.db.connect(UI_ROLE) as conn:
        reader = store.Store(conn)
        listed = reader.interval_mentions("exam:a1c")
        assert [m["interval_as_printed"] for m in listed] == ["every 3 to 6 months", "twice a year"]
        first = listed[0]
        assert first["quote"][first["interval_offset"] :].startswith("every 3 to 6 months")
        assert first["canonical_key"] == "pmid:99300001" and first["status"] == "active"
        assert reader.interval_items_indexed("exam:a1c") >= 1
        snapshot = reader.mention_snapshot(first["mention_id"])
        assert set(snapshot) == personal_clinical.EVIDENCE_FIELDS
        assert snapshot["quote"] == first["quote"] and snapshot["is_preprint"] is False
        assert snapshot["year"] == EN01["item"]["year"]
        assert reader.mention_snapshot(uuid.uuid4()) is None
        assert reader.mention_snapshot("not-a-uuid") is None
        assert reader.interval_mentions("activity:walk") == []
        # A stored text that no longer matches the recorded offsets is left out (M7).
    with harness.db.connect() as admin:
        admin.execute(
            "UPDATE research.item_text SET body = 'Synthetic replacement text for the test.'"
            " WHERE item_id = %s AND ordinal = 1",
            (harness.ids["en01"],),
        )
    with harness.db.connect(UI_ROLE) as conn:
        reader = store.Store(conn)
        assert reader.interval_mentions("exam:a1c") == []
        assert reader.mention_snapshot(first["mention_id"]) is None
