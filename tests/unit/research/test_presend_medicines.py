"""EXT-18: the owner's listed medicine names in the server pre-send check, and the medicine notice
(HEALTH_RECORD_EXTENSIONS.md 3.6, 11 EX1/EX2, 12).

Every medicine name here is an invented synthetic canary. Model calls go through the fake
transports of test_ask and test_chat; nothing leaves the process.
"""

from __future__ import annotations

import json

import pytest
from test_ask import FakeSearcher, body, build
from test_chat import Harness
from test_routes import chat_body, chat_profile, client_for, never_connect

from api.medicines import MedicineTerms
from api.research import ask, routes
from api.research.ask import AskError
from api.research.chat import ChatError

CANARY = "Zyntaquorel"
MULTI = "Example Medicine Vexlo"
ACCENTED = "Brâvenmïl Fórte"
LISTED = frozenset({CANARY, MULTI, ACCENTED})
REASON = (
    "This names a medicine on your list next to a number, which can look like your dose. "
    "Remove the number or ask about the medicine in general terms."
)
CODE = "listed-medicine-with-number"
# SF-2: the chat finding when the listed name is in another question of the conversation.
ACROSS = "listed-medicine-across-questions"
ACROSS_REASON = (
    "Together with another question in this conversation, this puts a medicine on your list "
    "next to a number, which can look like your dose. Remove the number or the medicine name "
    "from your new question. If both are in earlier questions, start a new conversation."
)


def codes(q: str, listed=LISTED) -> list[str]:
    return [finding.code for finding in ask.presend_findings(q, listed_terms=listed)]


# --------------------------------------------------------------------------- the rule


@pytest.mark.parametrize(
    "q",
    [
        f"Studies of {CANARY} 500 in adults",
        f"Is 250 {CANARY} studied in trials?",
        f"{CANARY} 500mg and sleep",
        f"{CANARY.upper()} twice daily 20 drops and sleep",
        f"Trials of {CANARY} ten mg in adults",
        f"{CANARY} 2 comprimidos e sono",
        f"{CANARY} 1,5 mg en adultos",
        f"{CANARY} 5% cream trials",
        f"{CANARY} mg per kilogram in trials",
        f"{MULTI} 40 and memory",
        "example medicine vexlo forty and memory",
        "Bravenmil forte 20 gotas e sono",  # accents folded, as the question is
        "BRÂVENMÏL FÓRTE 3 tablets",
    ],
)
def test_a_listed_name_next_to_a_number_or_dose_word_is_blocked(q):
    assert CODE in codes(q)


@pytest.mark.parametrize(
    "q",
    [
        f"{CANARY} and sleep quality in adults",
        f"Trials of {CANARY} since 2020",
        f"{CANARY} phase 3 trials in adults",
        f"{CANARY} and sleep in older adults across five large cohorts",  # too far
        "Otherquorel 500 in adults",  # not on the list
        f"{CANARY}s 500",  # a whole word only
        "Example Medicine 40 and memory",  # only part of a listed multi-word name
    ],
)
def test_other_questions_are_not_blocked_by_the_rule(q):
    assert CODE not in codes(q)


def test_the_rule_is_server_only_and_needs_the_list():
    assert CODE not in codes(f"{CANARY} 500", listed=frozenset())
    assert ask.presend_findings(f"{CANARY} 500") == []


def test_the_reason_is_the_reviewed_text_and_the_span_points_at_the_name_and_number():
    q = "Do trials of Brâvenmïl Fórte 20 gotas report sleep?"
    (finding,) = [f for f in ask.presend_findings(q, listed_terms=LISTED) if f.code == CODE]
    assert finding.to_json()["reason"] == REASON == ask.PRESEND_REASONS[CODE]
    assert q[finding.start : finding.end] == "Brâvenmïl Fórte 20"
    assert CANARY not in json.dumps(finding.to_json())


def test_listed_names_are_folded_to_at_most_four_words_and_short_names_are_dropped():
    phrases = ask.fold_listed_terms(
        frozenset({"Ab", "Ab C", "Zyntäquorel", "One Two Three Four Five", "Vit D", "x"})
    )
    assert phrases == {("zyntaquorel",), ("one", "two", "three", "four"), ("vit", "d")}
    assert ask.fold_listed_terms(None) == frozenset()
    assert ask.fold_listed_terms(frozenset({1, b"bytes"})) == frozenset()


# --------------------------------------------------------------------------- fail closed


@pytest.mark.parametrize(
    "source",
    [lambda: None, lambda: {CANARY}, lambda: frozenset({1}), lambda: 1 / 0],
    ids=["not-loaded", "not-frozen", "not-str", "raises"],
)
def test_an_unloaded_list_refuses_every_ask_question_and_sends_nothing(source):
    service, router, ledger = build()
    service.listed_terms = source
    with pytest.raises(AskError) as caught:
        service.ask(body("Vitamin D and fatigue in adults"))
    assert (caught.value.status, caught.value.payload) == (503, ask.MEDICINE_LIST_UNAVAILABLE)
    assert caught.value.payload == {
        "detail": "Medicines list unavailable",
        "research": "medicine_list_unavailable",
        "sent": False,
    }
    assert router.requests == [] and ledger.records == []


def test_ask_off_is_still_403_before_the_list_is_read():
    service, router, _ = build(enabled=False)
    service.listed_terms = lambda: None
    with pytest.raises(AskError) as caught:
        service.ask(body())
    assert caught.value.status == 403 and router.requests == []


def test_an_unloaded_list_refuses_a_chat_turn_and_sends_nothing():
    harness = Harness()
    harness.service.listed_terms = lambda: None
    with pytest.raises(ChatError) as caught:
        harness.service.chat(harness.body("What do trials report about iron and fatigue?"))
    assert (caught.value.status, caught.value.payload) == (503, ask.MEDICINE_LIST_UNAVAILABLE)
    assert harness.router.requests == []


# --------------------------------------------------------------------------- never sent


def test_ask_blocks_a_listed_name_with_a_number_and_sends_nothing():
    service, router, ledger = build()
    service.listed_terms = lambda: LISTED
    with pytest.raises(AskError) as caught:
        service.ask(body(f"Do trials of {CANARY} 500 report fatigue in adults?"))
    error = caught.value
    assert error.status == 422 and error.payload["research"] == "presend_blocked"
    assert [f["code"] for f in error.payload["findings"]] == [CODE]
    assert CANARY not in json.dumps(error.payload)
    assert router.requests == [] and ledger.records == []


def test_chat_blocks_a_listed_name_with_a_number_in_any_turn_and_sends_nothing():
    harness = Harness()
    harness.ask("What do trials report about vitamin D supplementation and fatigue?")
    sent = len(harness.router.requests)
    harness.service.listed_terms = lambda: LISTED
    # The new question.
    with pytest.raises(ChatError) as caught:
        harness.service.chat(harness.body(f"And {CANARY} 20 drops?"))
    assert caught.value.status == 422
    assert [(c["turn"], c["code"]) for c in caught.value.payload["checks"]] == [(2, CODE)]
    assert caught.value.payload["checks"][0]["message"] == REASON
    assert CANARY not in json.dumps(caught.value.payload)
    # An earlier question, checked again with the list as it is now.
    body_ = harness.body("And in older adults?")
    body_["history"][0]["q"] = f"What about {CANARY} 20 drops?"
    with pytest.raises(ChatError) as caught:
        harness.service.chat(body_)
    assert [(c["turn"], c["code"]) for c in caught.value.payload["checks"]] == [(1, CODE)]
    assert len(harness.router.requests) == sent


def test_the_list_itself_never_reaches_an_outbound_body():
    """EX1: names on the list that the question does not use are never sent."""
    service, router, _ = build()
    service.listed_terms = lambda: LISTED
    service.ask(body("Does vitamin D supplementation reduce fatigue in adults?"))
    harness = Harness()
    harness.service.listed_terms = lambda: LISTED
    harness.ask("What do trials report about vitamin D supplementation and fatigue?")
    bodies = [request.body for request in [*router.requests, *harness.router.requests]]
    assert len(bodies) == 6
    for request_body in bodies:
        for name in (CANARY, "Brâvenmïl", "Bravenmil", "Vexlo", "vexlo", "zyntaquorel"):
            assert name.encode() not in request_body


# --------------------------------------------------------------------------- notices


def test_the_notice_text_is_the_reviewed_one():
    assert ask.MEDICINE_NOTICE_TEXT == (
        "This question mentions a medicine or supplement. Any change to it is for you and your "
        "clinician to decide."
    )


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ("Does vitamin D supplementation reduce fatigue in adults?", ["medicine"]),  # word
        ("Do statins change muscle strength in older adults?", ["medicine"]),  # word
        ("What do trials report about atorvastatin and sleep?", ["medicine"]),  # suffix
        (f"What do trials report about {CANARY} and sleep?", ["medicine"]),  # listed
        ("What do trials report about Brâvenmïl Fórte and sleep?", ["medicine"]),  # listed
        ("Does walking reduce fatigue in adults?", []),
        ("What do trials report about Otherquorel and sleep?", []),
    ],
)
def test_medicine_notices(q, expected):
    assert ask.medicine_notices(q, listed_terms=LISTED) == expected


def test_a_listed_name_needs_the_list_for_its_notice():
    q = f"What do trials report about {CANARY} and sleep?"
    assert ask.medicine_notices(q) == []


def test_ask_answers_carry_the_notice_and_refusals_do_not():
    service, router, _ = build()
    service.listed_terms = lambda: LISTED
    answered = service.ask(body("Does vitamin D supplementation reduce fatigue in adults?"))
    assert answered["outcome"] == "answered" and answered["notices"] == ["medicine"]
    plain = service.ask(body("Does walking reduce fatigue in adults?"))
    assert plain["notices"] == []
    listed = service.ask(body(f"What do trials report about {CANARY} and fatigue in adults?"))
    assert listed["notices"] == ["medicine"]
    # Refused locally: no notice, whatever the question names.
    personal = service.ask(body("Should I take vitamin D for fatigue?"))
    assert personal["outcome"] == "refused" and personal["notices"] == []
    decision = service.ask(body("What dose of vitamin D is best for adults?"))
    assert decision["outcome"] == "refused" and decision["notices"] == []
    # The model is never told about the notice. (A listed name without a number is a general
    # question and is sent as typed: 3.6 blocks it only next to a number or a dose word.)
    for request in router.requests:
        assert b"notice" not in request.body
        assert ask.MEDICINE_NOTICE_TEXT.encode() not in request.body
    assert sum(CANARY.encode() in request.body for request in router.requests) == 3


def test_a_cached_answer_follows_the_list_as_it_is_now():
    service, _, _ = build()
    q = f"What do trials report about {CANARY} and fatigue in adults?"
    service.listed_terms = lambda: frozenset()
    first = service.ask(body(q))
    assert first["notices"] == []
    service.listed_terms = lambda: LISTED
    again = service.ask(body(q))
    assert again["cached"] is True and again["notices"] == ["medicine"]


def test_chat_turns_carry_the_notice_and_refusals_do_not():
    harness = Harness()
    harness.service.listed_terms = lambda: LISTED
    first = harness.ask("What do trials report about vitamin D supplementation and fatigue?")
    assert first["state"] == "answered" and first["notices"] == ["medicine"]
    second = harness.ask("And in older adults?")  # only this turn's question counts
    assert second["notices"] == []
    third = harness.ask(f"And {CANARY}?")
    assert third["notices"] == ["medicine"]
    refused = harness.service.chat(harness.body("Should I take vitamin D for fatigue?"))
    assert refused["state"] == "personal_question" and refused["notices"] == []
    for request in harness.router.requests:
        assert ask.MEDICINE_NOTICE_TEXT.encode() not in request.body


# --------------------------------------------------------------------------- the routes


def wired(tmp_path, monkeypatch, terms):
    """The research routes with the list wired in; no database, no key (`key-missing`)."""
    runtime = routes.ResearchRuntime(chat_profile(tmp_path), connect=never_connect)
    monkeypatch.setattr(runtime, "ready", runtime.config)
    monkeypatch.setattr(runtime, "searcher", lambda: FakeSearcher())
    monkeypatch.setattr(runtime, "model_client", lambda cfg: None)
    return runtime, client_for(runtime, medicine_terms=terms)


def test_the_router_hands_the_list_to_ask_and_chat(tmp_path, monkeypatch):
    snapshot: list = [None]
    runtime, client = wired(tmp_path, monkeypatch, lambda: snapshot[0])
    with client:
        ask_url, chat_url = "/v1/research/ask", "/v1/research/chat"
        question = {"q": "Vitamin D and fatigue in adults", "consent": True}
        for url, payload in ((ask_url, question), (chat_url, chat_body())):
            response = client.post(url, json=payload)
            assert (response.status_code, response.json()) == (503, ask.MEDICINE_LIST_UNAVAILABLE)
        snapshot[0] = LISTED
        blocked = client.post(ask_url, json={"q": f"{CANARY} 500 and fatigue", "consent": True})
        assert blocked.status_code == 422 and CANARY not in blocked.text
        assert [f["code"] for f in blocked.json()["findings"]] == [CODE]
        blocked = client.post(chat_url, json=chat_body(q=f"{CANARY} 500 and fatigue?"))
        assert blocked.status_code == 422 and CANARY not in blocked.text
        # Past the check, the next refusal is the missing key: nothing was sent.
        passed = client.post(ask_url, json=question)
        assert passed.status_code == 503 and passed.json()["code"] == "key-missing"
    assert runtime.medicine_terms() is LISTED
    assert runtime.ask_service().listed_terms is runtime.medicine_terms
    assert runtime.chat_service().listed_terms is runtime.medicine_terms


def test_without_a_list_the_router_checks_as_before(tmp_path, monkeypatch):
    runtime, client = wired(tmp_path, monkeypatch, None)
    with client:
        response = client.post("/v1/research/ask", json={"q": f"{CANARY} 500", "consent": True})
    assert response.status_code == 503 and response.json()["code"] == "key-missing"
    assert runtime.medicine_terms is None


# --------------------------------------------------------------------------- across turns (M-1)

AMOUNT = "4817"  # a distinctive synthetic number, so the outbound canary can look for it


def blocked_checks(harness, q, history_q=None):
    body_ = harness.body(q)
    if history_q is not None:
        body_["history"][0]["q"] = history_q
    with pytest.raises(ChatError) as caught:
        harness.service.chat(body_)
    assert caught.value.status == 422 and caught.value.payload["research"] == "presend_blocked"
    assert CANARY not in json.dumps(caught.value.payload)
    return caught.value.payload["checks"]


@pytest.mark.parametrize(
    "q",
    [f"And in trials with {AMOUNT} participants?", "And at 500 mg?", "And as tablets?",
     "And 500mg?", "And at twenty?"],
)  # fmt: skip
def test_sec_fix_1_m1_a_name_then_an_amount_in_a_later_turn_is_blocked(q):
    harness = Harness()
    harness.service.listed_terms = lambda: LISTED
    first = harness.ask(f"What do trials report about {CANARY} and sleep?")
    assert first["state"] == "answered"
    sent = len(harness.router.requests)
    checks = blocked_checks(harness, q)
    assert CODE not in {check["code"] for check in checks}
    listed = [check for check in checks if check["code"] == ACROSS]
    assert [(check["turn"], check["message"]) for check in listed] == [(2, ACROSS_REASON)]
    # Reported on the turn that holds the amount, pointing at the amount; never rewritten.
    assert q[listed[0]["start"] : listed[0]["end"]] in {AMOUNT, "500", "tablets", "500mg", "twenty"}
    assert len(harness.router.requests) == sent


def test_sec_fix_1_m1_an_amount_then_a_name_in_a_later_turn_is_blocked():
    harness = Harness()
    harness.service.listed_terms = lambda: LISTED
    q1 = f"Do trials with {AMOUNT} participants report dropouts?"
    assert harness.ask(q1)["state"] == "answered"  # no listed name yet: it passes
    sent = len(harness.router.requests)
    checks = blocked_checks(harness, f"What about {CANARY}?")
    assert [(c["turn"], c["code"], c["message"]) for c in checks] == [(1, ACROSS, ACROSS_REASON)]
    assert q1[checks[0]["start"] : checks[0]["end"]] == AMOUNT
    assert len(harness.router.requests) == sent


def test_sec_fix_1_m1_the_name_in_history_and_the_amount_in_history_are_blocked_too():
    harness = Harness()
    harness.service.listed_terms = lambda: LISTED
    harness.ask("What do trials report about vitamin D and fatigue?")
    harness.ask("And in older adults?")
    body_ = harness.body("And in younger adults?")
    body_["history"][0]["q"] = f"What about {CANARY}?"
    body_["history"][1]["q"] = f"And with {AMOUNT} participants?"
    with pytest.raises(ChatError) as caught:
        harness.service.chat(body_)
    checks = caught.value.payload["checks"]
    assert [(c["turn"], c["code"]) for c in checks] == [(2, ACROSS)]


def test_sec_fix_1_m1_routes_answer_422_in_both_orders(tmp_path, monkeypatch):
    _, client = wired(tmp_path, monkeypatch, lambda: LISTED)
    with client:
        for earlier, new in (
            (f"What about {CANARY}?", f"And with {AMOUNT} participants?"),
            (f"And with {AMOUNT} participants?", f"What about {CANARY}?"),
        ):
            payload = chat_body(turn=2, q=new)
            payload["history"][0]["q"] = earlier
            response = client.post("/v1/research/chat", json=payload)
            assert response.status_code == 422, response.text
            assert response.json()["research"] == "presend_blocked"
            assert [c["code"] for c in response.json()["checks"]] == [ACROSS]
            assert CANARY not in response.text


def test_sec_fix_1_m1_outbound_canary_a_name_and_an_amount_never_share_a_request_body():
    name_first, amount_first = Harness(), Harness()
    for harness in (name_first, amount_first):
        harness.service.listed_terms = lambda: LISTED
    name_first.ask(f"What do trials report about {CANARY} and sleep?")
    with pytest.raises(ChatError):
        name_first.service.chat(name_first.body(f"And with {AMOUNT} participants?"))
    amount_first.ask(f"Do trials with {AMOUNT} participants report dropouts?")
    with pytest.raises(ChatError):
        amount_first.service.chat(amount_first.body(f"What about {CANARY}?"))
    bodies = [r.body for h in (name_first, amount_first) for r in h.router.requests]
    # The canary is live: each half did reach the transport.
    assert any(CANARY.encode() in b for b in bodies)
    assert any(AMOUNT.encode() in b for b in bodies)
    for request_body in bodies:
        assert not (CANARY.encode() in request_body and AMOUNT.encode() in request_body)


@pytest.mark.parametrize(
    "turns",
    [
        ("What do trials report about iron and fatigue?", f"And with {AMOUNT} participants?"),
        (f"Do trials with {AMOUNT} participants report dropouts?", "And in older adults?"),
        (f"What do trials report about {CANARY} and sleep?", "And since 2020?"),
        (f"What about {CANARY}?", "And in phase 3 trials?"),
    ],
)
def test_sec_fix_1_m1_numbers_without_a_listed_name_or_that_are_not_amounts_still_pass(turns):
    harness = Harness()
    harness.service.listed_terms = lambda: LISTED
    for q in turns:
        assert harness.ask(q)["state"] == "answered"


def test_sec_fix_1_m1_conversation_findings():
    questions = [f"What about {CANARY}?", "Since 2020 in phase 3 trials?", "And 20 drops?"]
    found = ask.conversation_listed_findings(questions, listed_terms=LISTED)
    assert found[0] is None and found[1] is None
    assert found[2] is not None and found[2].code == ACROSS
    assert questions[2][found[2].start : found[2].end] == "20"
    assert ask.conversation_listed_findings(questions, listed_terms=frozenset()) == [None] * 3
    no_name = ["And 20 drops?", "Trials with 4817 participants?"]
    assert ask.conversation_listed_findings(no_name, listed_terms=LISTED) == [None, None]
    # SF-2: a name only in the question itself, beyond the single-question window, keeps the
    # single-question code: its text does not speak of another question.
    alone = [f"{CANARY} and sleep in older adults across five large cohorts and 20 drops"]
    (finding,) = ask.conversation_listed_findings(alone, listed_terms=LISTED)
    assert finding is not None and finding.code == CODE
    # The single-question Ask rule is unchanged: the window still applies there.
    assert ask.presend_findings(f"{CANARY} and sleep in older adults across five large cohorts",
                                listed_terms=LISTED) == []  # fmt: skip


def test_sf2_the_cross_question_code_is_in_the_closed_set_with_its_exact_text():
    codes_ = list(ask.PRESEND_REASONS)
    assert ask.PRESEND_REASONS[ACROSS] == ACROSS_REASON
    assert ask.PRESEND_REASONS[CODE] == REASON
    assert codes_.index(ACROSS) == codes_.index(CODE) + 1
    # Ask's single-question check never emits it.
    assert ACROSS not in codes(f"{CANARY} 500 mg and sleep")


def test_sf2_a_turn_with_the_single_question_finding_gets_no_cross_question_finding():
    harness = Harness()
    harness.service.listed_terms = lambda: LISTED
    q1 = f"What do trials report about {CANARY} and sleep?"
    assert harness.ask(q1)["state"] == "answered"
    q2 = f"And {CANARY} 500 mg?"
    checks = blocked_checks(harness, q2)
    listed = [c for c in checks if c["code"] in {CODE, ACROSS}]
    assert [(c["turn"], c["code"], c["message"]) for c in listed] == [(2, CODE, REASON)]


# --------------------------------------------------------------------------- recovery (L-2)


def test_sec_fix_1_l2_a_chat_recovers_after_a_failed_start_up_load_without_the_medicines_page():
    class Flaky:
        fail, calls = True, 0

        def terms(self):
            self.calls += 1
            if self.fail:
                raise RuntimeError("synthetic: database not ready")
            return frozenset({CANARY})

    clock = [5000.0]
    store = Flaky()
    snapshot = MedicineTerms(store, clock=lambda: clock[0])
    assert snapshot.reload() is False  # start-up, against a database that is not ready
    harness = Harness()
    harness.service.listed_terms = snapshot
    store.fail = False
    q = "What do trials report about iron and fatigue?"
    clock[0] += 10
    with pytest.raises(ChatError) as caught:
        harness.service.chat(harness.body(q))
    assert (caught.value.status, caught.value.payload) == (503, ask.MEDICINE_LIST_UNAVAILABLE)
    assert store.calls == 1 and harness.router.requests == []  # rate limited: no retry yet
    clock[0] += 20
    assert harness.ask(q)["state"] == "answered"  # retried once, without /v1/medicines
    assert store.calls == 2 and snapshot() == frozenset({CANARY})
    # The recovered list is enforced.
    checks = blocked_checks(harness, f"And {CANARY} 20 drops?")
    assert [(c["turn"], c["code"]) for c in checks] == [(2, CODE)]
    assert store.calls == 2


def test_sec_fix_1_l2_ask_still_fails_closed_when_the_retry_fails():
    class Down:
        calls = 0

        def terms(self):
            self.calls += 1
            raise RuntimeError("synthetic: database down")

    clock = [0.0]
    store = Down()
    snapshot = MedicineTerms(store, clock=lambda: clock[0])
    snapshot.reload()
    service, router, ledger = build()
    service.listed_terms = snapshot
    for step in (31, 1, 30):
        clock[0] += step
        with pytest.raises(AskError) as caught:
            service.ask(body("Vitamin D and fatigue in adults"))
        assert (caught.value.status, caught.value.payload) == (503, ask.MEDICINE_LIST_UNAVAILABLE)
    assert store.calls == 3 and router.requests == [] and ledger.records == []
