"""RESEARCH-TIMEBOX on the pages, checked without a browser: a step the run's time budget
stopped reads "Paused: time budget" in the pipeline picture (System and Research pages, one
shared block), the Research library's "Skipped" fact names the time budget, and System labels
the new counts. The helpers run under Node with a minimal stand-in for the DOM.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from api.research import run_progress

API = Path(__file__).resolve().parents[2] / "src" / "api"
RESEARCH = (API / "research_ui.js").read_text(encoding="utf-8")
SYSTEM = (API / "system_ui.js").read_text(encoding="utf-8")
START = "// ----- Research pipeline picture (PIPELINE-VIEW) -----"
END = "// ----- End of the research pipeline picture -----\n"
BLOCK = SYSTEM[SYSTEM.index(START) : SYSTEM.index(END) + len(END)]
TIME_KEYS = (
    "sources_time_budget",
    "chunks_time_budget",
    "vectors_time_budget",
    "summaries_time_budget",
)
REASON = "this run's time budget reached (continues next run)"
node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def function(source: str, name: str) -> str:
    start = source.index(f"\nfunction {name}(") + 1
    return source[start : source.index("\n}\n", start) + 3]


def test_the_keys_are_job_keys_and_system_names_them():
    assert set(TIME_KEYS) <= set(run_progress.RUN_PROGRESS_KEYS)
    for key in TIME_KEYS:
        assert re.search(rf'\["{key}", "[^"]+ paused: time budget"\]', SYSTEM), key
        assert f'"{key}"' in BLOCK, key
    assert RESEARCH.count(START) == 1 and BLOCK in RESEARCH


FAKE_DOM = """
const made = []
function fakeNode(tag) {
  const node = { tag, children: [], dataset: {}, className: "", textContent: "",
    style: { setProperty() {} }, classList: { add() {} }, setAttribute() {},
    append(...items) { for (const item of items) node.children.push(item) } }
  made.push(node)
  return node
}
const document = { addEventListener() {}, documentElement: { toggleAttribute() {} },
  createElement: fakeNode, createElementNS: (ns, tag) => fakeNode(tag) }
const performance = { now: () => 0 }
function texts(node) {
  if (typeof node === "string") return [node]
  return [node.textContent, ...node.children.flatMap(texts)].filter(Boolean)
}
"""

PIPELINE_CASES = """
const counts = { vectors_upserted: 18368, vectors_queue: 25576, vectors_time_budget: 1,
                 summaries_written: 40, summaries_queue: 40, summaries_time_budget: 0 }
const last = researchPipeline.build({ live: false, outcome: "done", counts })
const steps = made.filter((node) => node.className === "rp-step")
const live = researchPipeline.build({ live: true, stage: "summaries", key: 1,
  counts: { ...counts, chunks_time_budget: 1, summaries_time_budget: 1 } })
const none = researchPipeline.build({ live: false, outcome: "done", counts: { vectors_time_budget: 2 } })
console.log(JSON.stringify({
  vectors: texts(steps.find((node) => node.dataset.step === "vectors")),
  summaries: texts(steps.find((node) => node.dataset.step === "summaries")),
  liveCount: texts(live).filter((text) => text === "Paused: time budget").length,
  noneCount: texts(none).filter((text) => text === "Paused: time budget").length,
  summary: researchPipeline.summary({ counts }),
}))
"""


@node
def test_the_pipeline_says_paused_for_a_step_the_budget_stopped():
    script = FAKE_DOM + BLOCK + PIPELINE_CASES
    done = subprocess.run(["node", "-e", script], capture_output=True, encoding="utf-8",
                          timeout=30, check=True)  # fmt: skip
    r = json.loads(done.stdout)
    assert "Paused: time budget" in r["vectors"]
    assert "18,368 of 25,576 in the queue" in r["vectors"]
    assert "Paused: time budget" not in r["summaries"]
    assert r["liveCount"] == 3  # chunks, vectors and summaries
    assert r["noneCount"] == 0  # only the value 1 means paused
    assert r["summary"] == ("Download: not recorded. Split into chunks: not recorded. "
                            "Vectorise: 18,368 vectors, paused: time budget. "
                            "AI summaries: 40 summaries.")  # fmt: skip


SKIPPED_CASES = """
const numberFormat = new Intl.NumberFormat("en-US")
function count(value) { return Number.isFinite(value) && value >= 0 ? value : null }
function missing(content) { return { missing: content } }
%s
const MB = 1024 * 1024
console.log(JSON.stringify([
  skippedText({ sources_skipped_cap: 0, vectors_time_budget: 1 }),
  skippedText({ sources_skipped_cap: 0, vectors_time_budget: 1, summaries_time_budget: 1 }),
  skippedText({ sources_skipped_cap: 0, chunks_time_budget: 1, vectors_time_budget: 1,
                summaries_time_budget: 1 }),
  skippedText({ sources_skipped_cap: 3, download_bytes: 600 * MB, download_cap_bytes: 512 * MB,
                summaries_time_budget: 1 }),
  skippedText({ sources_skipped_cap: 3, download_bytes: 600 * MB, download_cap_bytes: 512 * MB }),
  skippedText({ sources_skipped_cap: 0, vectors_time_budget: 0 }),
  skippedText({ vectors_time_budget: 1 }),
  skippedText({ sources_skipped_cap: 0, sources_time_budget: 1 }),
  skippedText({}),
]))
"""


@node
def test_the_library_skipped_fact_names_the_time_budget():
    steps = RESEARCH[RESEARCH.index("const timeBudgetSteps = [") :]
    steps = steps[: steps.index("\n]\n") + 3]
    helpers = "\n".join(
        [steps] + [function(RESEARCH, name)
                   for name in ("timeBudgetText", "skippedText", "windowsSkippedText")]
    )  # fmt: skip
    done = subprocess.run(["node", "-e", SKIPPED_CASES % helpers], capture_output=True,
                          encoding="utf-8", timeout=30, check=True)  # fmt: skip
    r = json.loads(done.stdout)
    assert r[0] == "Vectorising: " + REASON
    assert r[1] == "Vectorising and AI summaries: " + REASON
    assert r[2] == "Splitting into chunks, vectorising and AI summaries: " + REASON
    assert r[3] == ("3 windows: this run's download limit reached (continues next run). "
                    "AI summaries: " + REASON)  # fmt: skip
    assert r[4] == "3 windows: this run's download limit reached (continues next run)"
    assert r[5] == "0"
    assert r[6] == "Vectorising: " + REASON  # windows not recorded, the time budget is
    assert r[7] == "Downloading: " + REASON
    assert r[8] == {"missing": "Not recorded"}
