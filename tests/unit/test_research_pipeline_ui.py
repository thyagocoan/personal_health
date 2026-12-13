"""PIPELINE-VIEW: the research pipeline picture, checked without a browser.

The same block builds the picture in system_ui.js and research_ui.js (there is no shared script
route for both pages), so the two copies must stay equal. The picture is decorative and text-only
DOM, its stages follow ``api.research.run_progress`` and ``research_jobs.DAILY_STEP``, and its
styles have a still state for reduced motion. The block's pure helpers run under Node.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from api.platform import research_jobs
from api.research import run_progress

API = Path(__file__).resolve().parents[2] / "src" / "api"
START = "// ----- Research pipeline picture (PIPELINE-VIEW) -----"
END = "// ----- End of the research pipeline picture -----\n"
CSS = (API / "health_ui.css").read_text(encoding="utf-8")


def _block(name: str) -> str:
    source = (API / name).read_text(encoding="utf-8")
    assert source.count(START) == 1 and source.count(END) == 1, name
    return source[source.index(START) : source.index(END) + len(END)]


BLOCK = _block("system_ui.js")


def test_both_pages_carry_the_same_block():
    assert _block("research_ui.js") == BLOCK


def test_the_block_builds_text_only_dom_and_is_decorative():
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                   "localStorage", "sessionStorage", "indexedDB", "document.cookie", "fetch(",
                   "setAttribute(\"style\"", "http://", "https://"):  # fmt: skip
        if banned == "http://":
            # The SVG namespace is the one URL allowed; nothing is fetched from it.
            assert re.findall(r"https?://[^\"]+", BLOCK) == ["http://www.w3.org/2000/svg"]
            continue
        assert banned not in BLOCK, banned
    assert 'root.setAttribute("aria-hidden", "true")' in BLOCK
    # Nothing in the picture takes focus.
    for focusable in ('"a"', '"button"', '"input"', "tabIndex", "tabindex"):
        assert focusable not in BLOCK, focusable
    # Inner helpers are prefixed so they never shadow a page function of the same name.
    names = re.findall(r"\n  function (\w+)\(", BLOCK)
    assert all(name.startswith("rp") or name in ("pick", "stageOf", "build", "summary")
               for name in names), names  # fmt: skip
    for page in ("system_ui.js", "research_ui.js"):
        rest = (API / page).read_text(encoding="utf-8").replace(BLOCK, "")
        for name in ("pick", "stageOf", "build", "summary"):
            assert f"function {name}(" not in rest, (page, name)


def test_stages_and_counts_follow_the_job():
    steps = re.search(r"const stageSteps = (\{[^}]+\})", BLOCK).group(1)
    assert re.findall(r"(\w+):", steps) == list(run_progress.STAGES)
    phases = json.loads(re.search(r"const phaseStages = (\{[^}]+\})", BLOCK).group(1))
    assert phases == run_progress._STAGE_OF
    assert set(phases) == set(research_jobs.DAILY_STEP)
    keys = json.loads(re.search(r"const countKeys = (\[[^\]]+\])", BLOCK).group(1))
    assert set(keys) <= set(run_progress.RUN_PROGRESS_KEYS)
    sources = re.findall(r'\["(\w+)", "([^"]+)"\]', BLOCK[BLOCK.index("const sources = [") :
                                                         BLOCK.index("const steps = [")])  # fmt: skip
    assert [name for _, name in sources] == ["PubMed", "Europe PMC", "ClinicalTrials.gov",
                                             "medRxiv and bioRxiv", "Crossref", "OpenAlex"]  # fmt: skip
    glyphs = BLOCK[BLOCK.index("const glyphs = {") : BLOCK.index("const sources = [")]
    for key in [key for key, _ in sources] + ["download", "chunks", "vectors", "summaries",
                                               "ready", "check"]:  # fmt: skip
        assert f"\n    {key}: [" in glyphs, key


CSS_START = "/* ----- Research pipeline picture (PIPELINE-VIEW)"
CSS_END = "/* ----- End of the research pipeline picture ----- */\n"
# Feature blocks whose static tests read from their marker to the end of the file
# (test_vitals_browser.py, test_plan_comparison_browser.py): the picture sits before them.
APPENDED_BLOCKS = ("/* Apple Health vitals on Overview (EXT-09",
                   "/* Planned and recorded training, by week (EXT-22")  # fmt: skip


def test_the_styles_are_one_closed_block_before_the_appended_feature_blocks():
    assert CSS.count(CSS_START) == 1 and CSS.count(CSS_END) == 1
    end = CSS.index(CSS_END)
    assert CSS.index(CSS_START) < end
    for marker in APPENDED_BLOCKS:
        assert end < CSS.index(marker), marker
    # Every pipeline rule is inside the block.
    outside = CSS[: CSS.index(CSS_START)] + CSS[end:]
    assert not re.search(r"\.rp[-\s{\[:]", outside)


def test_the_styles_have_a_still_state_and_animate_only_transform_and_opacity():
    css = CSS[CSS.index(CSS_START) : CSS.index(CSS_END)]
    reduced = css[css.index("@media (prefers-reduced-motion: reduce)") :]
    assert ".rp *, .rp *::before, .rp *::after { animation: none !important;" in reduced
    assert ".rp-packet { display: none; }" in reduced
    assert ":root[data-rp-paused] .rp *" in css and "animation-play-state: paused" in css
    for frames in re.findall(r"@keyframes rp-[\w-]+ \{(.*?)\n?\}\n", css, re.DOTALL):
        properties = set(re.findall(r"([a-z-]+):", frames))
        assert properties <= {"transform", "opacity"}, properties
    assert "container: rp / inline-size" in css and "@container rp (max-width: 52rem)" in css
    assert ':root[data-theme="dark"] .rp {' in css


NODE_CASES = """
const document = { addEventListener() {}, documentElement: { toggleAttribute() {} } }
%s
const out = {
  stages: [["sources.batch"], ["run.sources"], ["index.batch"], ["intervals.item_batch"], ["run.done"],
           ["selftest.tick", 2], [null, 0], [null, 9], [null, null], ["nope", null]]
    .map(([phase, finished]) => researchPipeline.stageOf(phase, finished)),
  pick: researchPipeline.pick({ new_items: 3, chunks_written: 0, vectors_upserted: -1, fetched: 1.5,
                                windows_done: "4", ms_per_vector: 80, title: "x" }),
  none: researchPipeline.pick(null),
  summary: researchPipeline.summary({ counts: { new_items: 1, chunks_written: 0 } }),
}
console.log(JSON.stringify(out))
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_stage_and_count_helpers_under_node():
    done = subprocess.run(["node", "-e", NODE_CASES % BLOCK], capture_output=True,
                          encoding="utf-8", timeout=30, check=True)  # fmt: skip
    r = json.loads(done.stdout)
    assert r["stages"] == ["sources", "chunks", "vectors", "intervals", "finishing", "summaries",
                           "sources", "finishing", None, None]  # fmt: skip
    # Whole non-negative numbers only; zero is kept, anything else is left out.
    assert r["pick"] == {"new_items": 3, "chunks_written": 0, "ms_per_vector": 80}
    assert r["none"] == {}
    assert r["summary"] == ("Download: 1 new paper. Split into chunks: 0 chunks. "
                            "Vectorise: not recorded. AI summaries: not recorded.")  # fmt: skip
