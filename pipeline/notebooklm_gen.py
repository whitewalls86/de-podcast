import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from pipeline.pinned import MARKDOWN_SCHEME

try:
    from notebooklm import NotebookLMClient
    from notebooklm.exceptions import ArtifactInProgressTimeoutError
except ImportError:  # pragma: no cover - real package only present in the container
    NotebookLMClient = None  # type: ignore[assignment]

    class ArtifactInProgressTimeoutError(Exception):  # type: ignore[no-redef]
        pass


logger = logging.getLogger(__name__)

_TIMEOUT_S = 15 * 60
_MAX_ATTEMPTS = 2
_DEFAULT_BLOCKED = Path("data/blocked_domains.json")


class NoSourcesAddedError(RuntimeError):
    pass


def _normalized_domain(url: str) -> str | None:
    hostname = urlparse(url).hostname
    if not hostname:
        return None
    domain = hostname.lower()
    if domain.startswith("www."):
        domain = domain[4:]
    return domain or None


def _record_blocked_domain(url: str, path: Path) -> None:
    try:
        domain = _normalized_domain(url)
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


def _episodes_dir() -> Path:
    return Path(os.environ.get("EPISODES_DIR", "/app/episodes"))


def _pinned_files_dir() -> Path:
    return Path(os.environ.get("PINNED_FILES_DIR", "data/pinned_files"))


def _markdown_path(source_ref: str) -> Path:
    parsed = urlparse(source_ref)
    source_id = parsed.netloc
    if (
        parsed.scheme != MARKDOWN_SCHEME
        or parsed.path not in {"", "/"}
        or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", source_id)
    ):
        raise ValueError(f"Invalid pinned Markdown reference: {source_ref!r}")

    root = _pinned_files_dir().resolve()
    source_path = (root / f"{source_id}.md").resolve()
    if not source_path.is_relative_to(root):
        raise ValueError(f"Pinned Markdown reference escapes its storage directory: {source_ref!r}")
    if not source_path.is_file():
        raise FileNotFoundError(f"Pinned Markdown file not found: {source_path}")
    return source_path


async def _add_notebook_source(client, notebook_id: str, source_ref: str) -> None:
    if urlparse(source_ref).scheme == MARKDOWN_SCHEME:
        source_path = _markdown_path(source_ref)
        await client.sources.add_file(
            notebook_id,
            source_path,
            mime_type="text/markdown",
            wait=True,
        )
        return
    await client.sources.add_url(notebook_id, source_ref, wait=True)


async def _generate_once(
    title: str,
    urls: list[str],
    dest: Path,
    topic: dict,
    *,
    blocked_domains_path: Path = _DEFAULT_BLOCKED,
) -> tuple[str, list[str]]:
    async with NotebookLMClient.from_storage() as client:
        nb = await client.notebooks.create(f"{topic['short_name']} - {title}")
        try:
            consumed: list[str] = []
            deterministic_failures: list[str] = []
            transient_failures: list[str] = []
            for url in urls:
                try:
                    await _add_notebook_source(client, nb.id, url)
                    consumed.append(url)
                except Exception as url_exc:  # noqa: BLE001
                    logger.warning("Skipping unaddable source %s: %s", url, url_exc)
                    if getattr(url_exc, "rpc_code", None) == 9:
                        deterministic_failures.append(url)
                        if urlparse(url).scheme in {"http", "https"}:
                            _record_blocked_domain(url, blocked_domains_path)
                    else:
                        transient_failures.append(url)
            if not consumed:
                if deterministic_failures and not transient_failures:
                    raise NoSourcesAddedError(
                        "All sources were deterministically rejected by NotebookLM"
                    )
                raise RuntimeError("No sources could be added to the notebook")
            status = await client.artifacts.generate_audio(
                nb.id,
                instructions=f"{topic['generation_instructions']} Topic: {title}",
            )
            await asyncio.wait_for(
                client.artifacts.wait_for_completion(nb.id, status.task_id, timeout=_TIMEOUT_S),
                timeout=_TIMEOUT_S + 30,
            )
            await client.artifacts.download_audio(nb.id, str(dest))
            return str(dest), consumed
        finally:
            await client.notebooks.delete(nb.id)


async def generate_episode(
    batch_key: str,
    title: str,
    urls: list[str],
    topic: dict,
    *,
    blocked_domains_path: Path = _DEFAULT_BLOCKED,
) -> tuple[str, list[str]]:
    """Create an ephemeral NotebookLM notebook, generate the audio overview,
    download it to EPISODES_DIR, and delete the notebook.
    Returns (mp3_path, consumed_urls) where consumed_urls are those NotebookLM
    successfully added — skipped URLs are not marked seen and will be retried."""
    today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
    dest = _episodes_dir() / f"{batch_key}-{today_utc}.mp3"
    dest.parent.mkdir(parents=True, exist_ok=True)

    last_exc: Exception | None = None
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return await _generate_once(
                title, urls, dest, topic, blocked_domains_path=blocked_domains_path
            )
        except (ArtifactInProgressTimeoutError, TimeoutError, NoSourcesAddedError):
            raise  # no-retry: would waste a credit or is guaranteed to fail again
        except Exception as exc:  # noqa: BLE001 - retried below, re-raised after last attempt
            last_exc = exc
            logger.warning(
                "Episode generation attempt %d/%d failed for %s: %s",
                attempt,
                _MAX_ATTEMPTS,
                batch_key,
                exc,
            )

    assert last_exc is not None
    raise last_exc
