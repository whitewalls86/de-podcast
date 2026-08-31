import asyncio
import logging
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from pipeline.article_fetch import fetch_article_markdown
from pipeline.blocked import DEFAULT_BLOCKED, record_blocked_domain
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
_DEFAULT_BLOCKED = DEFAULT_BLOCKED
_REJECTED_CODE = 9  # gRPC FAILED_PRECONDITION: NotebookLM will not fetch this URL


class NoSourcesAddedError(RuntimeError):
    pass


def _rpc_code(exc: Exception) -> int | None:
    """Dig the gRPC status code out of a source-add failure.

    The library raises SourceAddError, which carries the underlying RPCError on
    `.cause`; the code itself lives on that inner exception as `.code`. Reading
    `.rpc_code` off the outer exception silently never matches.
    """
    for candidate in (exc, getattr(exc, "cause", None), exc.__cause__):
        code = getattr(candidate, "code", None)
        if isinstance(code, int):
            return code
    return None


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


async def _add_url_as_markdown(client, notebook_id: str, url: str) -> None:
    """Hand NotebookLM the article text for a URL it refused to fetch itself."""
    _title, document = await fetch_article_markdown(url)
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as handle:
        handle.write(document)
        tmp_path = Path(handle.name)
    try:
        await client.sources.add_file(
            notebook_id,
            tmp_path,
            mime_type="text/markdown",
            wait=True,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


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
                    is_web_url = urlparse(url).scheme in {"http", "https"}
                    if _rpc_code(url_exc) != _REJECTED_CODE:
                        logger.warning("Skipping unaddable source %s: %s", url, url_exc)
                        transient_failures.append(url)
                        continue
                    # NotebookLM refused to fetch it; offer the article text instead.
                    if is_web_url:
                        try:
                            await _add_url_as_markdown(client, nb.id, url)
                            logger.info("Added %s as extracted Markdown after refusal", url)
                            consumed.append(url)
                            continue
                        except Exception as fallback_exc:  # noqa: BLE001
                            logger.warning("Markdown fallback failed for %s: %s", url, fallback_exc)
                        record_blocked_domain(url, blocked_domains_path)
                    logger.warning("Skipping unaddable source %s: %s", url, url_exc)
                    deterministic_failures.append(url)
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
