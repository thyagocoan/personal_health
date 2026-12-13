"""Host allowlists of the two egress-proxy listeners (CONTAINER_PLATFORM.md 3.3, 3.4; CONT-25).

Hosts are constants in code. Nothing here reads configuration, files or the environment, so a
tampered volume cannot widen what the proxy lets out.

Listener ``research`` (port 3128, network ``proxy-research``, used by ``research-worker``):
  - the six ADR-016 literature hosts, as in ``api.research.egress.HOSTS``;
  - ``openrouter.ai`` (the seventh ADR-016 host; research summaries and embeddings);
  - ``huggingface.co`` and the one wildcard ``*.hf.co`` (model files and their CDN);
  - ``auth.docker.io``, ``registry-1.docker.io``, ``api.osv.dev``, ``api.github.com`` for the
    weekly update check only (section 10.3, risk RC14).

Listener ``dashboard`` (port 3129, network ``proxy-dashboard``): ``openrouter.ai`` only.

A unit test keeps the research list in step with the research egress module and the OpenRouter
clients. Matching is exact on the lower-cased name. The wildcard matches any name that ends in
``.hf.co`` and has at least one label before it; it does not match ``hf.co`` itself.
"""

from __future__ import annotations

from dataclasses import dataclass

# ADR-016 RD1 literature hosts (src/api/research/egress.py HOSTS).
LITERATURE_HOSTS: frozenset[str] = frozenset(
    {
        "eutils.ncbi.nlm.nih.gov",
        "www.ebi.ac.uk",
        "clinicaltrials.gov",
        "api.biorxiv.org",
        "api.crossref.org",
        "api.openalex.org",
    }
)
OPENROUTER_HOST = "openrouter.ai"
MODEL_HOSTS: frozenset[str] = frozenset({"huggingface.co"})
# Suffixes of the listed wildcards, written without the leading "*.".
MODEL_WILDCARD_SUFFIXES: tuple[str, ...] = ("hf.co",)
UPDATE_CHECK_HOSTS: frozenset[str] = frozenset(
    {"auth.docker.io", "registry-1.docker.io", "api.osv.dev", "api.github.com"}
)


@dataclass(frozen=True)
class Allowlist:
    """Exact host names plus wildcard suffixes (``"hf.co"`` stands for ``*.hf.co``)."""

    name: str
    hosts: frozenset[str]
    wildcard_suffixes: tuple[str, ...] = ()

    def allows(self, host: str) -> bool:
        host = host.lower()
        if host in self.hosts:
            return True
        return any(
            host.endswith("." + suffix) and len(host) > len(suffix) + 1
            for suffix in self.wildcard_suffixes
        )


RESEARCH = Allowlist(
    "research",
    LITERATURE_HOSTS | {OPENROUTER_HOST} | MODEL_HOSTS | UPDATE_CHECK_HOSTS,
    MODEL_WILDCARD_SUFFIXES,
)
DASHBOARD = Allowlist("dashboard", frozenset({OPENROUTER_HOST}))

RESEARCH_PORT = 3128
DASHBOARD_PORT = 3129
