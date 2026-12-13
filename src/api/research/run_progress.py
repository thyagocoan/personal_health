"""The daily run's live counters and stages (RESEARCH-LIVE), shared by the job and the page.

Counts only, by construction: every value is a non-negative integer under a fixed key, every
stage a fixed code. The job (`job.py`) reports them through the platform's progress hook
(`research.daily` `progress_keys`, `api.platform.research_jobs` keeps a pinned copy) and writes
them into its open `research.fetch_run` row as ``counts["live"]``, at most once a second, so the
dashboard (`ui_store.library`) can show a run as it goes on any install, with or without the
platform worker. The closed run keeps the final values as ``counts["progress"]``.

This module imports nothing from the research package, so the dashboard reads it without the
job's modules.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The platform's `research.daily` count keys (CONTAINER_PLATFORM §4.6). The first eleven are
# CONT-08's, unchanged; the rest were added by RESEARCH-LIVE.
#   requests                  requests sent to the public literature hosts
#   fetched                   records downloaded and stored or matched (new, changed, known)
#   new_items                 records not in the library before (matched a topic)
#   changed_items             records already in the library whose stored version changed
#   retracted                 texts of retracted or withdrawn items removed this run
#   chunks_indexed            = vectors_upserted (CONT-08's name, kept for the System page)
#   summaries_written         AI summaries that passed the checks
#   summaries_rejected        AI summaries the checks refused (no text kept)
#   sources_ok, sources_failed  source and topic windows that finished or failed
#   spend_microusd            summaries and interval readings of this command
#   known_items               records seen again with nothing new (duplicates)
#   retractions_flagged       stored items newly marked retracted or withdrawn this run
#   chunks_written            text chunks written for new or changed items
#   vectors_queue             chunks waiting for vectors when the index step started
#   vectors_upserted          vectors written to Qdrant this run
#   summaries_queue           papers waiting for an AI summary when the summary step started
#   summaries_skipped_no_key  papers not summarised because no OpenRouter key is set up
#   failures                  distinct error codes recorded so far
# RESEARCH-BATCH (per-run caps and per-document timing):
#   capped                    1 when a per-run cap stopped part of the work, else 0
#   new_items_cap             this run's cap on new papers (0: no cap)
#   vectorise_cap             this run's cap on chunks vectorised (0: no cap)
#   sources_skipped_cap       source windows not fetched because a cap was reached (download
#                             bytes or requests, or new papers); never in sources_failed
#   windows_done              source windows fetched (finished or failed)
#   windows_total             source windows the sources step planned
#   download_bytes            bytes downloaded from the literature hosts this run
#   download_cap_bytes        the run's download cap (research.json run.max_download_mb)
#   stage_seconds_sources, stage_seconds_chunks, stage_seconds_vectors, stage_seconds_summaries
#                             whole seconds spent in each step so far
#   ms_per_new_item, ms_per_vector, ms_per_summary
#                             milliseconds per new paper (sources step), per chunk vectorised
#                             and per summary attempted; absent until one was done
# RESEARCH-BATCH-2 (enrichment: Europe PMC, OpenAlex, Crossref updates, CT.gov refresh):
#   enrich_done, enrich_total papers (or trials) checked so far / selected so far this run;
#                             the total grows as each enricher picks its slice
#   enrich_cap                the per-enricher limit used this run (0: the built-in maximum)
# RESEARCH-LIBRARY-DETAILS (migration 0009):
#   details_backfilled        papers stored earlier whose authors or trial sponsor were read
#                             this run (the backfill; new downloads are not counted)
# RESEARCH-TIMEBOX (the run's time budget, research.json run.max_minutes):
#   sources_time_budget, chunks_time_budget, vectors_time_budget, summaries_time_budget
#                             1 when the time budget stopped that step with work left (the
#                             rest waits for the next run; a cap, not a failure), else 0
RUN_PROGRESS_KEYS = (
    "requests", "fetched", "new_items", "changed_items", "retracted", "chunks_indexed",
    "summaries_written", "summaries_rejected", "sources_ok", "sources_failed", "spend_microusd",
    "known_items", "retractions_flagged", "chunks_written", "vectors_queue", "vectors_upserted",
    "summaries_queue", "summaries_skipped_no_key", "failures",
    "capped", "new_items_cap", "vectorise_cap", "sources_skipped_cap", "windows_done",
    "windows_total", "download_bytes", "download_cap_bytes", "stage_seconds_sources",
    "stage_seconds_chunks", "stage_seconds_vectors", "stage_seconds_summaries",
    "ms_per_new_item", "ms_per_vector", "ms_per_summary",
    "enrich_done", "enrich_total", "enrich_cap", "details_backfilled",
    "sources_time_budget", "chunks_time_budget", "vectors_time_budget",
    "summaries_time_budget",
)  # fmt: skip

# Progress codes the job reports at most once a second, within a step.
BATCH_PROGRESS_CODES = (
    "sources.batch", "sources.enrich", "sources.details", "chunks.batch", "index.batch",
    "summaries.item",
)  # fmt: skip
# A progress write (hook and run row) for a batch code waits this long after the last one.
MIN_INTERVAL_SECONDS = 1.0

# The step a run is in after each progress code, in the order the job runs them.
STAGES = (
    "starting", "sources", "enrich", "details", "chunks", "vectors", "summaries", "intervals",
    "finishing",
)  # fmt: skip
_STAGE_OF = {
    "run.start": "sources",
    "sources.batch": "sources",
    "sources.enrich": "enrich",
    "sources.details": "details",
    "run.sources": "chunks",
    "chunks.batch": "chunks",
    "index.batch": "vectors",
    "run.index": "summaries",
    "summaries.item": "summaries",
    "run.summaries": "intervals",
    "run.done": "finishing",
}

MAX_COUNT = 2**53 - 1


def stage_of(code: str) -> str | None:
    """The stage after progress code `code`, or None for a code of another command."""
    if code.startswith("intervals."):
        return "intervals"
    return _STAGE_OF.get(code)


def clean_counts(raw: Any) -> dict[str, int] | None:
    """The known keys of `raw` whose values are integers in range; None when `raw` is not a
    mapping. Anything else stored in a run row is dropped, never echoed."""
    if not isinstance(raw, Mapping):
        return None
    return {
        key: raw[key]
        for key in RUN_PROGRESS_KEYS
        if type(raw.get(key)) is int and 0 <= raw[key] <= MAX_COUNT
    }


def clean_stage(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and raw in STAGES else None
