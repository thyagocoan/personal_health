"""Ask me page in a real browser (ASKME-12; ASK_ME.md sections 6.4, 6.5, 8 and the 12 browser row).

Opt-in, like the other browser tests: ``PHI_TEST_BROWSER=1 uv run --locked pytest -q
tests/integration/test_askme_browser.py``. It needs Node and the Playwright package under
``src/web/node_modules`` with its Chromium (``PLAYWRIGHT_BROWSER_CHANNEL`` may name a channel).
``PHI_TEST_BROWSER_LOG`` may name a folder for screenshots and the raw observations.

The harness:

- A throwaway profile from ``create_profile`` and the real owner app from
  ``create_app(home, config, owner=True)``, served by uvicorn on an ephemeral loopback port with
  ``api.local_sync.LOCAL_PORT`` patched, so the page gets the real CSP and Origin middleware.
- Ask me needs PostgreSQL, which this test does not start. ``local_sync._askme`` is replaced by
  the real ``create_askme_router`` over the in-memory ``AskMeStore`` stand-in and the real
  ``TurnEngine`` of ``tests/unit/askme/test_turn.py`` (``make_rig``): the real routes, prepare,
  preview binding, pre-send scans, sharing gate, receipts and texts, with a fake OpenRouter
  transport, synthetic owner records (``tests/fixtures/askme``) and a research stand-in. The
  owner index is absent, so journal notes and document text are "not read on this PC". The
  switches are the real ``SwitchFile`` over a temporary ``research-ui.json``, and the stop latch
  is a private ``StopLatch`` (never the process's ``share_switch.LATCH``).
- The router is given a transport that refuses and records any call, so nothing it builds can
  reach the network. Every request to another host is aborted and recorded. Nothing contacts
  ports 3110, 8743 or 8745, and no ``.env``, profile or service of the owner is touched.

Fidelity limits (reported by QA): the store is the unit-test stand-in, not ``AskMeStore`` on
PostgreSQL (that path is ``tests/integration/askme``), and the research half is a stand-in.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Request

CHECKOUT = Path(__file__).resolve().parents[2]
UNIT_ASKME = CHECKOUT / "tests" / "unit" / "askme"
if str(UNIT_ASKME) not in sys.path:
    sys.path.insert(0, str(UNIT_ASKME))

import test_context as tc
import test_turn as tt

from api.askme import routes as askme_routes
from api.askme import settings as askme_settings
from api.askme import texts

WEB_PACKAGE = CHECKOUT / "src" / "web" / "package.json"
PLAYWRIGHT = CHECKOUT / "src" / "web" / "node_modules" / "playwright"
OPT_IN = "PHI_TEST_BROWSER"
LOG_DIR = "PHI_TEST_BROWSER_LOG"

needs_browser = pytest.mark.skipif(
    os.environ.get(OPT_IN) != "1" or shutil.which("node") is None or not PLAYWRIGHT.is_dir(),
    reason=f"browser tests run only with {OPT_IN}=1, Node and Playwright in src/web",
)

Q_ON = tt.ON_QUESTION
Q_OFF = tt.OFF_QUESTION
Q_NO_PAPER = "What does research say about iron in rowers?"
NO_PAPERS_TEXT = texts.nothing_sent_text(texts.PAPERS_BELOW_FLOOR)
NOTES_UNREAD = "Could not be searched on this PC right now, so none were sent."
SHARING_STOPPED = "Sharing is stopped on this PC."
STOP_NOT_SAVED = (
    "The stop could not be saved, so it ends when the dashboard restarts. To keep Ask me from "
    "using your health data after that, also switch off Allow Ask me to use your health data on "
    "the System page."
)
OWN_DATA_ON_NOTE = (
    "On: each question in this conversation is sent to OpenRouter with the parts of your records "
    "that match it."
)
RECEIPT_NOTHING = "Nothing was sent off this PC for this question."
VIEWS = (320, 1280)


# --------------------------------------------------------------------------- the Ask me backend


class _Runtime:
    """The research runtime as the Ask me router uses it: configuration (the key file),
    readiness, the shared spend guard and the stop latch. No database and no Qdrant."""

    medicine_terms = None

    def __init__(self, backend: AskMeBackend):
        self._backend = backend
        self.share_switch = SimpleNamespace(latch=backend.rig.latch)

    def config(self):
        return SimpleNamespace(
            askme_key_file=self._backend.key_file,
            ask_key_file=None,
            container=False,
            ai=SimpleNamespace(models={}),
        )

    def ready(self):
        return "cfg"

    def _guard(self, cfg):
        return self._backend.rig.guard

    def failure_reason(self, error):
        return "store-unavailable"

    def connect(self):
        raise OSError("no database in this harness")


class AskMeBackend:
    """The real Ask me router over the unit-test store and engine (see the module doc)."""

    def __init__(self, work: Path):
        self.rig = tt.make_rig()
        rig = self.rig
        # Every answer step of the fake OpenRouter: the records variant when records were sent.
        rig.transport.replies.extend([self._reply] * 400)
        # Owner records from the synthetic fixture; no owner index (notes are not read).
        rig.engine.sources = lambda: dataclasses.replace(
            tc.make_sources(index=False), askme=rig.store
        )
        self.profile = work / "askme-profile"
        (self.profile / "storage").mkdir(parents=True, exist_ok=True)
        self.switches = askme_settings.SwitchFile(
            self.profile, checkout=work / "checkout", environ={}
        )
        rig.engine.switches = self.switches
        self.key_file = work / "askme-key"
        self.key_file.write_text(tt.KEY + "\n", encoding="utf-8")
        self.revision = 0
        self.refused: list[str] = []
        self.runtime = _Runtime(self)
        self.lock = threading.Lock()
        self.write_switches(owner_data=False)

    def _reply(self, request):
        payload = tt.user_payload(request)
        return tt.model_reply(tt.own_answer() if payload["records"] else tt.research_answer())

    def _refuse(self, request):
        self.refused.append(getattr(request, "path", "?"))
        raise RuntimeError("the harness allows no hosted call from the router")

    def write_switches(self, *, owner_data: bool) -> None:
        self.revision += 1
        document = {
            "version": 1,
            "data_class": "test",
            "postgres": {"host": "127.0.0.1", "port": 55432, "database": "phi_test_research"},
            "chat": {"enabled": True},
            "askme": {"enabled": True, "owner_data_enabled": owner_data,
                      "revision": self.revision},
        }  # fmt: skip
        path = self.profile / "storage" / "research-ui.json"
        path.write_text(json.dumps(document), encoding="utf-8")

    def router(self, owner_check):
        rig = self.rig
        return askme_routes.create_askme_router(
            self.profile,
            owner_check=owner_check,
            store=rig.store,
            runtime=self.runtime,
            latch=rig.latch,
            switches=self.switches,
            engine=rig.engine,
            transport=self._refuse,
            key_status=lambda selection: {"source": selection.source, "state": "ok",
                                          "no_limit": False},
        )  # fmt: skip

    # ---- test control

    def control(self, body: dict) -> dict:
        rig, store = self.rig, self.rig.store
        with self.lock:
            if body.get("reset"):
                store.sharing_fails = False
                if rig.latch.stopped:
                    rig.latch.resume()
                store.sharing = {"stopped": False, "changed_at": tt.NOW.isoformat(),
                                 "revision": store.sharing["revision"] + 1}  # fmt: skip
                for name in ("rows", "turns", "completions"):
                    getattr(store, name).clear()
                for name in ("share_rows", "consents", "deleted"):
                    getattr(store, name).clear()
                rig.transport.requests.clear()
                rig.ledger.records.clear()
                rig.research.items = list(tt.ITEMS)
                rig.engine.previews.clear()
                rig.clock.now += 7200
                self.refused.clear()
                self.write_switches(owner_data=False)
            if body.get("tick"):
                rig.clock.now += 100
            if "papers" in body:
                rig.research.items = list(tt.ITEMS) if body["papers"] else []
            if body.get("stop"):
                store.sharing_fails = bool(body.get("fail"))
                askme_settings.stop_sharing(rig.latch, store)
            if body.get("fail_only"):
                # The store cannot save the sharing state (a stop then holds in memory only).
                store.sharing_fails = True
            if body.get("unfail"):
                store.sharing_fails = False
        return self.state()

    def state(self) -> dict:
        rig, store = self.rig, self.rig.store
        records = []
        if rig.transport.requests:
            records = [r["line"] for r in tt.user_payload(rig.transport.requests[-1])["records"]]
        return {
            "transport": len(rig.transport.requests),
            "sent_records": "\n".join(records),
            "ledger": len(rig.ledger.records),
            "rows": list(store.rows),
            "turns": {cid: [t["state"] for t in turns] for cid, turns in store.turns.items()},
            "deleted": list(store.deleted),
            "share_rows": len(store.share_rows),
            "consents": [list(entry) for entry in store.consents],
            "latch": rig.latch.stopped,
            "stored_stop": store.sharing["stopped"],
            "switches": self.switches.read().as_dict(),
            "refused": list(self.refused),
        }


# --------------------------------------------------------------------------- harness


def serve_owner_app(work: Path, backend: AskMeBackend, *, peer_rule=None, patches=()):
    """Start the owner app with the Ask me backend; yields ``(base, app)``. A generator for
    module fixtures: the caller drives it with ``yield from``."""
    import uvicorn
    from fastapi.responses import JSONResponse

    from api import local_sync, openrouter_client
    from api.local_sync import create_app, create_profile

    env_file = work / "empty.env"
    env_file.write_text("", encoding="utf-8")
    home = work / "profile"
    config = create_profile(home, "127.0.0.1/32", 8743)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    assert port not in {3110, 8743, 8745}

    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.startswith("OPENROUTER_")]:
            patch.delenv(name)
        patch.delenv("PHI_RUNTIME", raising=False)
        patch.setattr(openrouter_client, "DEFAULT_ENV_FILE", env_file)
        patch.setattr(local_sync, "LOCAL_PORT", port)
        patch.setattr(
            local_sync,
            "_askme",
            lambda home, storage, runtime, terms: (
                backend.router(local_sync.owner_only),
                None,
                backend.rig.store,
            ),
        )
        patch.setattr(local_sync, "_sharing_latch", lambda runtime: backend.rig.latch)
        for target, name, value in patches:
            patch.setattr(target, name, value(port) if callable(value) else value)
        rule = peer_rule(port) if peer_rule else None
        app = create_app(home, config, owner=True, peer_rule=rule)

        def state():
            return JSONResponse(backend.state())

        # `Request` is imported at module level: FastAPI resolves the annotation there.
        async def control(request: Request):
            body = await request.json()
            return JSONResponse(backend.control(body))

        app.add_api_route("/__test/state", state, methods=["GET"], include_in_schema=False)
        app.add_api_route("/__test/control", control, methods=["POST"], include_in_schema=False)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn did not start"
        try:
            yield f"http://127.0.0.1:{port}", app
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()


def run_node(work: Path, driver: str, config: dict, name: str, timeout: int = 400) -> dict:
    script = work / f"{name}-driver.mjs"
    script.write_text(driver, encoding="utf-8")
    path = work / f"{name}-config-{time.monotonic_ns()}.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    # A fixed program and a temporary file argument; nothing comes from the network.
    completed = subprocess.run(
        ["node", str(script), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    assert completed.returncode == 0 and lines, (completed.returncode, completed.stderr[-4000:])
    result = json.loads(lines[-1])
    log_dir = os.environ.get(LOG_DIR)
    if log_dir:
        (Path(log_dir) / f"{name}.json").write_text(json.dumps(result, indent=1), "utf-8")
    assert "error" not in result, (result["error"], result.get("step"), result.get("console"))
    return result


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    work = tmp_path_factory.mktemp("askme-browser")
    backend = AskMeBackend(work)
    for base, _app in serve_owner_app(work, backend):
        yield {"base": base, "work": work, "backend": backend}


def run_driver(harness: dict, width: int) -> dict:
    log_dir = os.environ.get(LOG_DIR)
    config = {
        "base": harness["base"],
        "packageJson": str(WEB_PACKAGE),
        "width": width,
        "screenshots": str(Path(log_dir).resolve()) if log_dir else None,
        "q": {"on": Q_ON, "off": Q_OFF, "noPaper": Q_NO_PAPER},
        "texts": {"ownDataOnNote": OWN_DATA_ON_NOTE},
    }
    return run_node(harness["work"], DRIVER, config, f"askme-{width}")


# --------------------------------------------------------------------------- browser tests


@needs_browser
@pytest.mark.parametrize("width", VIEWS, ids=[f"{w}px" for w in VIEWS])
def test_askme_consent_turns_receipts_sharing_stop_and_delete(harness, width):
    r = run_driver(harness, width)

    # A quiet page: no console error, no page error, no failed API call, nothing off-origin,
    # no hosted call from the router itself, and no horizontal overflow at any step.
    assert r["console"] == [], r["console"]
    assert r["pageErrors"] == [] and r["external"] == [] and r["statuses"] == [], r
    assert r["final"]["refused"] == []
    assert {step: px for step, px in r["overflow"].items() if px > 0} == {}

    # Loaded: sending is possible, but the health-data switch is off on this PC.
    loaded = r["loaded"]
    assert loaded["banners"] == ""
    assert loaded["allowVisible"] and loaded["ownDisabled"] == "true"
    assert loaded["note"] == "Using your health data is switched off on this PC."
    assert loaded["send"] == "Send" and loaded["sendBlock"] == ""

    # Consent flow. The global dialog: cancel changes nothing, Allow writes the switch and
    # the consent row with this build's version.
    dialog = r["globalDialog"]
    assert dialog["title"] == "Allow Ask me to use your health data?"
    assert dialog["body"].startswith("This makes the Use my health data switch available")
    assert "zero-data-retention policy" in dialog["body"]
    assert dialog["confirm"] == "Allow"
    assert r["afterGlobalCancel"]["switches"]["owner_data_enabled"] is False
    assert r["afterGlobalCancel"]["consents"] == []
    allowed = r["afterAllow"]
    assert allowed["state"]["switches"]["owner_data_enabled"] is True
    assert allowed["state"]["consents"] == [["consent_global_on", texts.GLOBAL_CONSENT_VERSION]]
    assert allowed["allowHidden"] and allowed["ownDisabled"] is None
    assert allowed["note"].startswith("Off: questions in this conversation are sent")
    # The conversation dialog: cancel creates nothing; Turn on saves the conversation first,
    # then turns own data on with its consent.
    conv = r["conversationDialog"]
    assert conv["title"] == "Use your health data in this conversation?"
    assert "Blood results" in conv["body"] and conv["confirm"] == "Turn on"
    assert r["afterConversationCancel"]["rows"] == []
    on = r["ownOn"]
    assert on["pressed"] == "true" and on["stateText"] == "On" and on["note"] == OWN_DATA_ON_NOTE
    assert on["banner"].startswith("This conversation uses your health data:")
    assert on["send"] == "Check what will be sent"
    assert len(on["state"]["rows"]) == 1
    assert on["state"]["consents"][-1] == ["consent_conversation_on", None]

    # Preview: nothing is sent while it shows; notes are "not read on this PC".
    preview = r["preview"]
    assert preview["title"] == "This will be sent to OpenRouter"
    assert preview["transport"] == 0
    facts = preview["facts"]
    assert facts["Your question"].startswith(Q_ON)
    assert "Blood results" in facts["Your health data"]
    assert facts["Not read on this PC"] == (
        f"journal notes: {NOTES_UNREAD} | document text: {NOTES_UNREAD}"
    )
    assert "OpenRouter" in facts["Sent to"] and facts["Most it can cost"].startswith("Up to $")
    assert preview["block"].startswith("R1 | blood result | Ferritin")
    assert preview["buttons"] == ["Send", "Send without my data", "Cancel"]

    # The own-data turn: one hosted call carrying exactly the previewed block; AI-labelled;
    # its receipt lists what went and what was not read.
    own = r["ownTurn"]
    assert own["transport"] == 1 and own["state"]["share_rows"] == 1
    assert own["state"]["sent_records"] == preview["block"]
    assert own["turn"]["state"] == "answered" and own["turn"]["aiTag"] == "AI-written"
    assert own["turn"]["marker"] == "Used your health data"
    assert tt.RECORD_SENTENCE in own["turn"]["sentences"]
    assert tt.RESEARCH_SENTENCE in own["turn"]["sentences"]
    assert own["turn"]["label"].startswith("AI-written answer from your records")
    assert own["turn"]["label"].endswith("Not checked by a person. Not advice.")
    assert (
        "AI-written summary of the records listed below. Check it against them."
        in (own["turn"]["aiLabels"])
    )
    receipt = own["turn"]["receipt"]
    assert receipt["Model"] == tt.MODEL and receipt["Served by"] == "amazon-bedrock"
    assert receipt["Attempts"] == "1" and receipt["Cost"].startswith("$")
    assert "Blood results" in receipt["Your health data"]
    assert receipt["Not read on this PC"] == facts["Not read on this PC"]
    assert receipt["Your question"] == f"{len(Q_ON)} characters"

    # Own data off: a sent research turn, AI-labelled, with a receipt that says no data used.
    off = r["offTurn"]
    assert off["transport"] == 1
    assert off["turn"]["state"] == "answered" and off["turn"]["aiTag"] == "AI-written"
    assert off["turn"]["marker"] is None
    assert off["turn"]["label"].startswith("AI-drafted answer from")
    assert off["turn"]["label"].endswith("Not checked by a person. Not advice.")
    assert off["turn"]["receipt"]["Your health data"] == "Not used"
    assert off["turn"]["receipt"]["Public papers sent"] == "2 papers"
    assert off["turn"]["receipt"]["Model"] == tt.MODEL

    # No paper passes and own data is off: answered on this PC, nothing sent, no spend.
    local = r["noPapers"]
    assert local["transport"] == 0 and local["ledger"] == 0
    assert local["turn"]["state"] == "refused" and local["turn"]["aiTag"] is None
    assert local["turn"]["heading"] == "Not answered"
    assert local["turn"]["texts"][0] == NO_PAPERS_TEXT
    assert local["turn"]["texts"][0].startswith("Nothing was sent. ")
    assert local["turn"]["receiptText"] == "Sent with this question" + RECEIPT_NOTHING
    assert local["sendStatus"] == "Question 2 finished: Not answered."

    # Sharing stopped (saved): the conversation with own data on cannot send, and says why.
    stopped = r["stopped"]
    assert stopped["note"] == SHARING_STOPPED
    assert stopped["resumeVisible"] and not stopped["allowVisible"]
    assert stopped["sendDisabled"] == "true"
    assert "sharing is stopped on this PC" in stopped["sendBlock"]
    assert stopped["state"]["latch"] and stopped["state"]["stored_stop"]
    # Resume needs the typed words; wrong words change nothing.
    resume = r["resumeDialog"]
    assert resume["title"] == "Resume sharing?" and resume["typedVisible"]
    assert resume["typedLabel"] == 'To confirm, type "resume sharing"'
    wrong = r["resumeWrong"]
    assert wrong["error"] == 'Type "resume sharing" to confirm. Nothing was changed.'
    assert wrong["open"] and wrong["state"]["latch"]
    resumed = r["resumed"]
    assert resumed["note"] == OWN_DATA_ON_NOTE and not resumed["state"]["latch"]
    assert resumed["state"]["consents"][-1] == ["sharing_resumed", None]
    assert resumed["sendDisabled"] is None
    # A stop that could not be saved says it ends at a restart.
    assert r["notSaved"]["note"] == f"{SHARING_STOPPED} {STOP_NOT_SAVED}"
    assert r["notSaved"]["state"]["latch"] and not r["notSaved"]["state"]["stored_stop"]

    # Delete one conversation: the signed dialog text, then it is gone from the page and store.
    gone = r["deleted"]
    assert gone["dialog"]["title"] == "Delete this conversation?"
    assert gone["dialog"]["body"] == texts.DELETE_DIALOG
    assert gone["dialog"]["confirmClass"] == "danger"
    assert gone["id"] in gone["state"]["deleted"] and gone["id"] not in gone["state"]["rows"]
    assert gone["id"] not in gone["listIds"] and len(gone["listIds"]) == 1
    assert gone["title"] == "New conversation"


DRIVER = r"""
import { createRequire } from "node:module"
import { readFileSync } from "node:fs"
import { join } from "node:path"

const config = JSON.parse(readFileSync(process.argv[2], "utf8"))
const require = createRequire(config.packageJson)
const { chromium } = require("playwright")
const base = new URL(config.base)
const Q = config.q
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)
const out = { console: [], pageErrors: [], external: [], statuses: [], overflow: {} }
let step = "start"

const control = async (body) => {
  const response = await fetch(base.origin + "/__test/control", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error("control failed " + response.status)
  return response.json()
}
const state = async () => (await fetch(base.origin + "/__test/state")).json()

try {
  await control({ reset: true })
  const context = await browser.newContext({
    viewport: { width: config.width, height: 900 }, locale: "en-AU",
    timezoneId: "Australia/Sydney", serviceWorkers: "block",
  })
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== base.origin) {
      out.external.push(url.href)
      return route.abort()
    }
    return route.continue()
  })
  const page = await context.newPage()
  page.on("console", (message) => { if (message.type() === "error") out.console.push(step + ": " + message.text()) })
  page.on("pageerror", (error) => out.pageErrors.push(step + ": " + String(error)))
  page.on("response", (response) => {
    const url = new URL(response.url())
    if (url.pathname.startsWith("/v1/") && response.status() >= 400) out.statuses.push(step + ": " + response.status() + " " + response.request().method() + " " + url.pathname)
  })
  page.on("dialog", (dialog) => dialog.dismiss())

  const overflow = async (name) => {
    out.overflow[name] = await page.evaluate(() => {
      const doc = document.documentElement.scrollWidth - window.innerWidth
      const dialog = document.querySelector("#dialog")
      let box = 0
      if (dialog?.open) {
        const rect = dialog.getBoundingClientRect()
        box = Math.max(Math.ceil(rect.right - window.innerWidth), Math.ceil(-rect.left), dialog.scrollWidth - dialog.clientWidth)
      }
      return Math.max(doc, box)
    })
    if (config.screenshots) await page.screenshot({ path: join(config.screenshots, `askme-${config.width}-${name}.png`), fullPage: true, style: ".health-skip-link{display:none!important}" })
  }
  const textOf = (selector) => page.evaluate((s) => document.querySelector(s)?.textContent ?? null, selector)
  const attr = (selector, name) => page.getAttribute(selector, name)
  const hidden = (selector) => page.evaluate((s) => document.querySelector(s).hidden, selector)
  const dialogOpen = () => page.evaluate(() => document.querySelector("#dialog").open)
  const waitDialog = (open) => page.waitForFunction((o) => document.querySelector("#dialog").open === o, open)
  const dialogInfo = () => page.evaluate(() => ({
    title: document.querySelector("#dialog-title").textContent,
    body: [...document.querySelectorAll("#dialog-body p")].map((p) => p.textContent).join(" "),
    confirm: document.querySelector("#dialog-confirm").textContent,
    confirmClass: document.querySelector("#dialog-confirm").className,
    typedVisible: !document.querySelector("#dialog-typed-field").hidden,
    typedLabel: document.querySelector("#dialog-typed-label").textContent,
  }))
  const facts = (selector) => page.evaluate((s) => Object.fromEntries([...document.querySelectorAll(s)].map((row) => {
    const dd = row.querySelector("dd")
    const items = [...dd.querySelectorAll("li")]
    return [row.querySelector("dt").textContent, items.length ? items.map((li) => li.textContent).join(" | ") : dd.textContent]
  })), selector)
  const turnCount = () => page.evaluate(() => document.querySelectorAll("#turn-log > li").length)
  const turnInfo = async (n) => {
    await page.evaluate((i) => { for (const d of document.querySelectorAll(`#turn-log > li:nth-child(${i}) details.receipt`)) d.open = true }, n)
    const info = await page.evaluate((i) => {
      const li = document.querySelector(`#turn-log > li:nth-child(${i})`)
      return {
        state: li.dataset.state,
        heading: li.querySelector(".turn-answer-title").childNodes[0].textContent,
        aiTag: li.querySelector(".turn-answer-title .tag.ai")?.textContent ?? null,
        marker: li.querySelector(".own-marker")?.textContent ?? null,
        label: li.querySelector(".turn-label")?.textContent ?? null,
        aiLabels: [...li.querySelectorAll(".ai-label")].map((p) => p.textContent),
        sentences: [...li.querySelectorAll(".answer-sentence")].map((p) => p.childNodes[0].textContent),
        texts: [...li.querySelectorAll(".turn-text")].map((p) => p.textContent),
        receiptText: li.querySelector("details.receipt").textContent,
      }
    }, n)
    info.receipt = await facts(`#turn-log > li:nth-child(${n}) details.receipt > dl.facts > div`)
    return info
  }
  const load = async () => {
    await page.goto("about:blank")
    await page.goto(base.origin + "/askme")
    await page.waitForSelector("#layout:not([hidden])")
    await page.waitForFunction(() => document.querySelector("#list-status").textContent === "" && document.querySelector("#page-status").textContent === "")
  }
  const openList = async () => {
    const closed = await page.evaluate(() => document.querySelector("#list-toggle").offsetParent !== null && document.querySelector("#layout").dataset.list !== "open")
    if (closed) await page.click("#list-toggle")
  }
  const openConversation = async (ownData, turns) => {
    await openList()
    await page.click(ownData ? "#conversation-list button:has(.own-marker)" : "#conversation-list button:not(:has(.own-marker))")
    await page.waitForFunction((n) => document.querySelectorAll("#turn-log > li").length === n && document.querySelector("#conversation-status").textContent === "", turns)
  }
  const settings = async () => ({
    note: await textOf("#own-data-note"),
    pressed: await attr("#own-data", "aria-pressed"),
    stateText: await textOf("#own-data-state"),
    ownDisabled: await attr("#own-data", "aria-disabled"),
    allowVisible: !(await hidden("#allow-owner-data")) && !(await hidden("#owner-data-actions")),
    allowHidden: await hidden("#allow-owner-data"),
    resumeVisible: !(await hidden("#resume-sharing")) && !(await hidden("#owner-data-actions")),
    banner: await textOf("#own-data-banner-text"),
    send: await textOf("#send"),
    sendBlock: await textOf("#send-block"),
    sendDisabled: await attr("#send", "aria-disabled"),
  })

  // 1. Loaded.
  step = "loaded"
  await load()
  out.loaded = { ...(await settings()), banners: await textOf("#banners") }
  await overflow("loaded")

  // 2. Consent flow: the global switch, then this conversation.
  step = "global-consent"
  await page.click("#allow-owner-data")
  await waitDialog(true)
  out.globalDialog = await dialogInfo()
  await overflow("global-dialog")
  await page.click("#dialog-cancel")
  await waitDialog(false)
  out.afterGlobalCancel = await state()
  await page.click("#allow-owner-data")
  await waitDialog(true)
  await page.click("#dialog-confirm")
  await waitDialog(false)
  await page.waitForFunction(() => document.querySelector("#own-data").getAttribute("aria-disabled") !== "true")
  out.afterAllow = { ...(await settings()), state: await state() }

  step = "conversation-consent"
  await page.click("#own-data")
  await waitDialog(true)
  out.conversationDialog = await dialogInfo()
  await overflow("conversation-dialog")
  await page.click("#dialog-cancel")
  await waitDialog(false)
  out.afterConversationCancel = await state()
  await page.click("#own-data")
  await waitDialog(true)
  await page.click("#dialog-confirm")
  await waitDialog(false)
  await page.waitForFunction(() => document.querySelector("#own-data").getAttribute("aria-pressed") === "true")
  out.ownOn = { ...(await settings()), state: await state() }
  await overflow("own-data-on")

  // 3. Preview, then the own-data turn.
  step = "preview"
  await control({ tick: true })
  let before = await state()
  await page.fill("#question", Q.on)
  await page.click("#send")
  await page.waitForSelector("#preview:not([hidden])")
  out.preview = {
    title: await textOf("#preview-title"),
    facts: await facts("#preview-body > dl.facts > div"),
    block: await textOf("#preview-body pre.exact-block"),
    buttons: await page.evaluate(() => [...document.querySelectorAll("#preview .actions button")].filter((b) => !b.hidden).map((b) => b.textContent)),
    transport: (await state()).transport - before.transport,
  }
  await overflow("preview")

  step = "own-turn"
  await page.click("#preview-send")
  await page.waitForFunction(() => document.querySelectorAll("#turn-log > li").length === 1 && document.querySelector("#send-status").textContent.includes("finished"))
  let after = await state()
  out.ownTurn = { turn: await turnInfo(1), transport: after.transport - before.transport, state: after }
  await overflow("own-turn")

  // 4. A new conversation with own data off: a sent research turn.
  step = "off-turn"
  await openList()
  await page.click("#new-conversation")
  await page.waitForFunction(() => document.querySelectorAll("#turn-log > li").length === 0)
  await control({ tick: true })
  before = await state()
  await page.fill("#question", Q.off)
  await page.click("#send")
  await page.waitForFunction(() => document.querySelectorAll("#turn-log > li").length === 1 && document.querySelector("#send-status").textContent.includes("finished"))
  after = await state()
  out.offTurn = { turn: await turnInfo(1), transport: after.transport - before.transport }
  await overflow("off-turn")

  // 5. No paper passes: a local answer, nothing sent.
  step = "no-papers"
  await control({ tick: true, papers: false })
  before = await state()
  await page.fill("#question", Q.noPaper)
  await page.click("#send")
  await page.waitForFunction(() => document.querySelectorAll("#turn-log > li").length === 2 && document.querySelector("#send-status").textContent.includes("Question 2 finished"))
  after = await state()
  out.noPapers = {
    turn: await turnInfo(2),
    transport: after.transport - before.transport,
    ledger: after.ledger - before.ledger,
    sendStatus: await textOf("#send-status"),
  }
  await control({ papers: true })
  await overflow("no-papers")

  // 6. Sharing stopped (the System page's stop path), resumed with the typed words, then a
  // stop that could not be saved.
  step = "sharing-stopped"
  await control({ stop: true })
  await load()
  await openConversation(true, 1)
  out.stopped = { ...(await settings()), state: await state() }
  await overflow("sharing-stopped")

  step = "resume"
  await page.click("#resume-sharing")
  await waitDialog(true)
  out.resumeDialog = await dialogInfo()
  await overflow("resume-dialog")
  await page.fill("#dialog-typed", "resume")
  await page.click("#dialog-confirm")
  await page.waitForFunction(() => document.querySelector("#dialog-typed-error").textContent !== "")
  out.resumeWrong = { error: await textOf("#dialog-typed-error"), open: await dialogOpen(), state: await state() }
  await page.fill("#dialog-typed", "resume sharing")
  await page.click("#dialog-confirm")
  await waitDialog(false)
  await page.waitForFunction((note) => document.querySelector("#own-data-note").textContent === note, config.texts.ownDataOnNote)
  out.resumed = { ...(await settings()), state: await state() }

  step = "stop-not-saved"
  await control({ stop: true, fail: true })
  await load()
  await openConversation(true, 1)
  out.notSaved = { ...(await settings()), state: await state() }
  await overflow("stop-not-saved")
  await control({ unfail: true })

  // 7. Delete the conversation with own data off.
  step = "delete"
  await openConversation(false, 2)
  const id = await page.evaluate(() => document.querySelector("#conversation-list button[aria-current='true']").dataset.id)
  await page.click("#delete-one")
  await waitDialog(true)
  const deleteDialog = await dialogInfo()
  await overflow("delete-dialog")
  await page.click("#dialog-confirm")
  await waitDialog(false)
  await page.waitForFunction((gone) => ![...document.querySelectorAll("#conversation-list button")].some((b) => b.dataset.id === gone), id)
  out.deleted = {
    id,
    dialog: deleteDialog,
    title: await textOf("#conversation-title"),
    listIds: await page.evaluate(() => [...document.querySelectorAll("#conversation-list button")].map((b) => b.dataset.id)),
    state: await state(),
  }
  await overflow("deleted")
  step = "done"
  out.final = await state()
} catch (error) {
  out.error = String(error?.stack ?? error)
  out.step = step
} finally {
  await browser.close()
}
console.log(JSON.stringify(out))
"""
