"""Domains NotebookLM has deterministically refused to ingest.

Recorded by the generation step, then consulted before a URL is offered to
NotebookLM again. `discovery.py` keeps its own copy of this filtering for the
articles it finds; this module serves the pinned path and the generation step.
"""

import json
import logging
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_BLOCKED = Path("data/blocked_domains.json")


def normalized_domain(url: str) -> str | None:
    hostname = urlparse(url).hostname
    if not hostname:
        return None
    domain = hostname.lower()
    if domain.startswith("www."):
        domain = domain[4:]
    return domain or None


def load_blocked_domains(path: Path = DEFAULT_BLOCKED) -> set[str]:
    if not path.exists():
        return set()
    try:
        return set(json.loads(path.read_text()))
    except (json.JSONDecodeError, ValueError):
        logger.warning("blocked_domains.json is malformed; treating as empty")
        return set()


def is_blocked(url: str, blocked: set[str]) -> bool:
    if not blocked:
        return False
    domain = normalized_domain(url)
    if not domain:
        return False
    return any(domain == b or domain.endswith(f".{b}") for b in blocked)


def record_blocked_domain(url: str, path: Path = DEFAULT_BLOCKED) -> None:
    try:
        domain = normalized_domain(url)
        if not domain:
            return
        if path.exists():
            try:
                existing: list[str] = json.loads(path.read_text())
            except (json.JSONDecodeError, ValueError):
                logger.warning("blocked_domains.json is malformed; skipping domain recording")
                return
        else:
            existing = []
        if domain not in existing:
            existing.append(domain)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(existing))
    except Exception:  # noqa: BLE001
        pass
