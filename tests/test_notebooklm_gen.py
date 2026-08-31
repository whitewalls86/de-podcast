import json
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pipeline.article_fetch import ArticleExtractionError
from pipeline.notebooklm_gen import (
    ArtifactInProgressTimeoutError,
    NoSourcesAddedError,
    _markdown_path,
    _rpc_code,
    generate_episode,
)

_URLS = ["http://example.com/a", "http://example.com/b"]
_TOPIC = {
    "short_name": "DE Daily",
    "generation_instructions": "Practical data engineering techniques.",
}


def _make_client():
    """Build a mocked NotebookLMClient and notebook returned by notebooks.create."""
    nb = MagicMock()
    nb.id = "nb-123"

    audio_status = MagicMock()
    audio_status.task_id = "task-123"

    client = MagicMock()
    client.notebooks.create = AsyncMock(return_value=nb)
    client.notebooks.delete = AsyncMock()
    client.sources.add_file = AsyncMock()
    client.sources.add_url = AsyncMock()
    client.artifacts.generate_audio = AsyncMock(return_value=audio_status)
    client.artifacts.wait_for_completion = AsyncMock()
    client.artifacts.download_audio = AsyncMock()
    return client, nb


async def _raise_timeout_after_closing(coro, *args, **kwargs):
    coro.close()
    raise TimeoutError()


@contextmanager
def _patch_client(client):
    cm = AsyncMock()
    cm.__aenter__.return_value = client
    cm.__aexit__.return_value = False
    with patch("pipeline.notebooklm_gen.NotebookLMClient") as MockClient:
        MockClient.from_storage.return_value = cm
        yield MockClient


@pytest.fixture
def episodes_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("EPISODES_DIR", str(tmp_path))
    return tmp_path


async def test_creates_notebook_with_correct_name(episodes_dir):
    client, _ = _make_client()
    with _patch_client(client):
        await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    client.notebooks.create.assert_awaited_once_with("DE Daily - Streaming")


async def test_sources_added_for_each_url(episodes_dir):
    client, nb = _make_client()
    with _patch_client(client):
        await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    assert client.sources.add_url.await_count == len(_URLS)
    added = [c.args[1] for c in client.sources.add_url.await_args_list]
    assert added == _URLS
    for call in client.sources.add_url.await_args_list:
        assert call.kwargs.get("wait") is True


async def test_markdown_source_is_uploaded_as_file(episodes_dir, tmp_path, monkeypatch):
    pinned_files = tmp_path / "pinned_files"
    pinned_files.mkdir()
    markdown = pinned_files / "local-research.md"
    markdown.write_text("# Local research")
    monkeypatch.setenv("PINNED_FILES_DIR", str(pinned_files))
    client, nb = _make_client()

    with _patch_client(client):
        _, consumed = await generate_episode(
            "batch_a", "Streaming", ["markdown://local-research"], _TOPIC
        )

    client.sources.add_file.assert_awaited_once_with(
        nb.id,
        markdown,
        mime_type="text/markdown",
        wait=True,
    )
    client.sources.add_url.assert_not_awaited()
    assert consumed == ["markdown://local-research"]


@pytest.mark.parametrize(
    "source_ref",
    ["markdown://../../etc/passwd", "markdown://bad/path", "markdown://UPPER"],
)
def test_markdown_source_rejects_invalid_internal_reference(tmp_path, monkeypatch, source_ref):
    monkeypatch.setenv("PINNED_FILES_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="Invalid pinned Markdown reference"):
        _markdown_path(source_ref)


async def test_audio_requested_with_correct_focus(episodes_dir):
    client, nb = _make_client()
    with _patch_client(client):
        await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    client.artifacts.generate_audio.assert_awaited_once_with(
        nb.id,
        instructions="Practical data engineering techniques. Topic: Streaming",
    )


async def test_notebook_deleted_after_success(episodes_dir):
    client, nb = _make_client()
    with _patch_client(client):
        await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    client.notebooks.delete.assert_awaited_once_with(nb.id)


async def test_notebook_deleted_when_download_raises(episodes_dir):
    client, nb = _make_client()
    client.artifacts.download_audio = AsyncMock(side_effect=RuntimeError("download boom"))
    with _patch_client(client):
        with pytest.raises(RuntimeError, match="download boom"):
            await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    client.notebooks.delete.assert_awaited()


async def test_timeout_raises_timeout_error(episodes_dir):
    client, _ = _make_client()
    with _patch_client(client):
        with patch(
            "pipeline.notebooklm_gen.asyncio.wait_for",
            side_effect=_raise_timeout_after_closing,
        ):
            with pytest.raises(TimeoutError):
                await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)


async def test_artifact_timeout_is_not_retried(episodes_dir):
    # ArtifactInProgressTimeoutError means generation started but timed out —
    # retrying would burn another daily credit, so it should propagate immediately.
    client, _ = _make_client()
    client.artifacts.generate_audio = AsyncMock(side_effect=ArtifactInProgressTimeoutError())
    with _patch_client(client):
        with pytest.raises(ArtifactInProgressTimeoutError):
            await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    assert client.notebooks.create.await_count == 1  # no retry


async def test_asyncio_timeout_is_not_retried(episodes_dir):
    # asyncio.TimeoutError from the outer wait_for watchdog should also not retry.
    client, _ = _make_client()
    with _patch_client(client):
        with patch(
            "pipeline.notebooklm_gen.asyncio.wait_for",
            side_effect=_raise_timeout_after_closing,
        ):
            with pytest.raises(TimeoutError):
                await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    assert client.notebooks.create.await_count == 1  # no retry


async def test_retry_first_attempt_fails_second_succeeds(episodes_dir):
    client, nb = _make_client()
    second_status = MagicMock()
    second_status.task_id = "task-ok"
    client.artifacts.generate_audio = AsyncMock(
        side_effect=[RuntimeError("transient"), second_status]
    )
    with _patch_client(client):
        mp3_path, consumed = await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    assert mp3_path.endswith(f"batch_a-{today}.mp3")
    assert client.notebooks.create.await_count == 2


async def test_episodes_dir_is_configurable(tmp_path, monkeypatch):
    monkeypatch.setenv("EPISODES_DIR", str(tmp_path))
    client, _ = _make_client()
    with _patch_client(client):
        mp3_path, consumed = await generate_episode("batch_a", "Streaming", _URLS, _TOPIC)
    assert mp3_path.startswith(str(tmp_path))


async def test_returned_path_includes_batch_key_and_date(episodes_dir):
    client, _ = _make_client()
    with _patch_client(client):
        mp3_path, consumed = await generate_episode("batch_xyz", "Streaming", _URLS, _TOPIC)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    assert mp3_path.endswith(f"batch_xyz-{today}.mp3")


def _rpc9_exc() -> Exception:
    """Mirror the library's real shape: SourceAddError carrying RPCError on `.cause`.

    The code lives on the *inner* exception as `.code`; nothing anywhere sets
    `.rpc_code`, which is what the classification check used to look for.
    """
    inner = Exception("RPC ADD_SOURCE failed")
    inner.code = 9  # type: ignore[attr-defined]
    exc = Exception("Failed to add source")
    exc.cause = inner  # type: ignore[attr-defined]
    return exc


@pytest.fixture(autouse=True)
def failing_markdown_fallback():
    """Make the URL->Markdown fallback fail unless a test opts into it.

    Also stops any test from making a real HTTP request through the fallback.
    """
    with patch(
        "pipeline.notebooklm_gen.fetch_article_markdown",
        new=AsyncMock(side_effect=ArticleExtractionError("no article text")),
    ) as mock:
        yield mock


async def test_all_rpc9_raises_no_sources_no_retry(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=_rpc9_exc())
    blocked_path = tmp_path / "blocked_domains.json"
    with _patch_client(client):
        with pytest.raises(NoSourcesAddedError):
            await generate_episode(
                "batch_a", "Streaming", _URLS, _TOPIC, blocked_domains_path=blocked_path
            )
    assert client.notebooks.create.await_count == 1  # no retry
    domains = json.loads(blocked_path.read_text())
    assert "example.com" in domains


async def test_all_transient_raises_runtime_and_retries(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=RuntimeError("network error"))
    blocked_path = tmp_path / "blocked_domains.json"
    with _patch_client(client):
        with pytest.raises(RuntimeError) as exc_info:
            await generate_episode(
                "batch_a", "Streaming", _URLS, _TOPIC, blocked_domains_path=blocked_path
            )
    assert not isinstance(exc_info.value, NoSourcesAddedError)
    assert client.notebooks.create.await_count == 2  # retried
    assert not blocked_path.exists()


async def test_mixed_rpc9_and_transient_raises_runtime_and_retries(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=[_rpc9_exc(), RuntimeError("transient")])
    blocked_path = tmp_path / "blocked_domains.json"
    with _patch_client(client):
        with pytest.raises(RuntimeError) as exc_info:
            await generate_episode(
                "batch_a",
                "Streaming",
                ["http://medium.com/a", "http://example.com/b"],
                _TOPIC,
                blocked_domains_path=blocked_path,
            )
    assert not isinstance(exc_info.value, NoSourcesAddedError)
    assert client.notebooks.create.await_count == 2  # retried


async def test_rpc9_creates_parent_directory_if_missing(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=_rpc9_exc())
    # nested path whose parents don't exist yet
    blocked_path = tmp_path / "nested" / "data" / "blocked_domains.json"
    with _patch_client(client):
        with pytest.raises(NoSourcesAddedError):
            await generate_episode(
                "batch_a", "Streaming", _URLS, _TOPIC, blocked_domains_path=blocked_path
            )
    assert blocked_path.exists()


async def test_rpc9_skips_recording_when_blocked_file_malformed(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=_rpc9_exc())
    blocked_path = tmp_path / "blocked_domains.json"
    blocked_path.write_text("not valid json {{{")
    original_content = blocked_path.read_text()
    with _patch_client(client):
        with pytest.raises(NoSourcesAddedError):
            await generate_episode(
                "batch_a", "Streaming", _URLS, _TOPIC, blocked_domains_path=blocked_path
            )
    assert blocked_path.read_text() == original_content  # file not overwritten


async def test_partial_rpc9_failure_records_domain_but_succeeds(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=[_rpc9_exc(), None])
    blocked_path = tmp_path / "blocked_domains.json"
    urls = ["http://medium.com/article", "http://example.com/good"]
    with _patch_client(client):
        mp3_path, consumed = await generate_episode(
            "batch_a", "Streaming", urls, _TOPIC, blocked_domains_path=blocked_path
        )
    assert consumed == ["http://example.com/good"]
    domains = json.loads(blocked_path.read_text())
    assert "medium.com" in domains


# --- rpc code extraction ---


def test_rpc_code_read_from_wrapped_cause():
    assert _rpc_code(_rpc9_exc()) == 9


def test_rpc_code_read_from_exception_itself():
    exc = Exception("direct")
    exc.code = 9  # type: ignore[attr-defined]
    assert _rpc_code(exc) == 9


def test_rpc_code_read_from_chained_cause():
    inner = Exception("inner")
    inner.code = 9  # type: ignore[attr-defined]
    exc = Exception("outer")
    exc.__cause__ = inner
    assert _rpc_code(exc) == 9


def test_rpc_code_absent_returns_none():
    assert _rpc_code(RuntimeError("network error")) is None


def test_rpc_code_ignores_non_integer_code():
    exc = Exception("weird")
    exc.code = "FAILED_PRECONDITION"  # type: ignore[attr-defined]
    assert _rpc_code(exc) is None


# --- URL -> Markdown fallback on deterministic rejection ---


async def test_rpc9_falls_back_to_extracted_markdown(episodes_dir, tmp_path):
    client, nb = _make_client()
    client.sources.add_url = AsyncMock(side_effect=_rpc9_exc())
    blocked_path = tmp_path / "blocked_domains.json"

    with _patch_client(client):
        with patch(
            "pipeline.notebooklm_gen.fetch_article_markdown",
            new=AsyncMock(return_value=("Standing on S3", "# Standing on S3\n\nbody text")),
        ):
            _mp3, consumed = await generate_episode(
                "batch_a",
                "Streaming",
                ["http://blocked.example/a"],
                _TOPIC,
                blocked_domains_path=blocked_path,
            )

    assert consumed == ["http://blocked.example/a"]
    client.sources.add_file.assert_awaited_once()
    assert client.sources.add_file.await_args.kwargs["mime_type"] == "text/markdown"
    # a working fallback means the domain is not a dead end
    assert not blocked_path.exists()


async def test_fallback_temp_file_is_cleaned_up(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=_rpc9_exc())

    with _patch_client(client):
        with patch(
            "pipeline.notebooklm_gen.fetch_article_markdown",
            new=AsyncMock(return_value=("T", "# T\n\nbody")),
        ):
            await generate_episode(
                "batch_a",
                "Streaming",
                ["http://blocked.example/a"],
                _TOPIC,
                blocked_domains_path=tmp_path / "blocked.json",
            )

    uploaded = client.sources.add_file.await_args.args[1]
    assert not uploaded.exists()


async def test_blocked_recorded_only_when_fallback_also_fails(episodes_dir, tmp_path):
    client, _ = _make_client()
    client.sources.add_url = AsyncMock(side_effect=_rpc9_exc())
    blocked_path = tmp_path / "blocked_domains.json"

    # autouse fixture makes the fallback raise ArticleExtractionError
    with _patch_client(client):
        with pytest.raises(NoSourcesAddedError):
            await generate_episode(
                "batch_a",
                "Streaming",
                ["http://blocked.example/a"],
                _TOPIC,
                blocked_domains_path=blocked_path,
            )

    assert "blocked.example" in json.loads(blocked_path.read_text())


async def test_markdown_pin_never_attempts_url_fallback(episodes_dir, tmp_path, monkeypatch):
    pinned_files = tmp_path / "pinned_files"
    pinned_files.mkdir()
    (pinned_files / "local.md").write_text("# Local")
    monkeypatch.setenv("PINNED_FILES_DIR", str(pinned_files))
    client, _ = _make_client()

    with (
        _patch_client(client) as _mock,
        patch("pipeline.notebooklm_gen.fetch_article_markdown", new=AsyncMock()) as fallback,
    ):
        await generate_episode("batch_a", "Streaming", ["markdown://local"], _TOPIC)

    fallback.assert_not_awaited()
