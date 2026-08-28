import pytest

from pipeline.pinned import (
    MAX_MARKDOWN_BYTES,
    add_pinned,
    add_pinned_markdown,
    clear_consumed,
    load_pinned,
    remove_pinned,
)


def test_load_pinned_absent_returns_empty(tmp_path):
    assert load_pinned(tmp_path / "pinned.json") == []


def test_add_pinned_creates_entry(tmp_path):
    p = tmp_path / "pinned.json"
    entry = add_pinned("https://example.com/article", "Great Article", path=p)
    assert entry["url"] == "https://example.com/article"
    assert entry["title"] == "Great Article"
    assert "id" in entry


def test_add_pinned_persists(tmp_path):
    p = tmp_path / "pinned.json"
    add_pinned("https://example.com/1", "Article One", path=p)
    entries = load_pinned(p)
    assert len(entries) == 1
    assert entries[0]["url"] == "https://example.com/1"


def test_add_pinned_strips_whitespace(tmp_path):
    p = tmp_path / "pinned.json"
    entry = add_pinned("  https://example.com/1  ", "  My Title  ", path=p)
    assert entry["url"] == "https://example.com/1"
    assert entry["title"] == "My Title"


def test_add_pinned_empty_title_raises(tmp_path):
    p = tmp_path / "pinned.json"
    with pytest.raises(ValueError, match="title"):
        add_pinned("https://example.com/1", "", path=p)


def test_add_pinned_whitespace_title_raises(tmp_path):
    p = tmp_path / "pinned.json"
    with pytest.raises(ValueError, match="title"):
        add_pinned("https://example.com/1", "   ", path=p)


def test_add_pinned_empty_url_raises(tmp_path):
    p = tmp_path / "pinned.json"
    with pytest.raises(ValueError, match="Invalid URL"):
        add_pinned("", "Title", path=p)


def test_add_pinned_ftp_url_raises(tmp_path):
    p = tmp_path / "pinned.json"
    with pytest.raises(ValueError, match="Invalid URL"):
        add_pinned("ftp://example.com/file", "Title", path=p)


def test_add_pinned_no_netloc_raises(tmp_path):
    p = tmp_path / "pinned.json"
    with pytest.raises(ValueError, match="Invalid URL"):
        add_pinned("https://", "Title", path=p)


def test_add_pinned_non_http_scheme_raises(tmp_path):
    p = tmp_path / "pinned.json"
    with pytest.raises(ValueError, match="Invalid URL"):
        add_pinned("file:///etc/passwd", "Title", path=p)


def test_add_pinned_duplicate_url_returns_existing(tmp_path):
    p = tmp_path / "pinned.json"
    first = add_pinned("https://example.com/1", "Article One", path=p)
    second = add_pinned("https://example.com/1", "Different Title", path=p)
    assert second["id"] == first["id"]
    assert load_pinned(p) == [first]


def test_add_pinned_multiple_entries(tmp_path):
    p = tmp_path / "pinned.json"
    add_pinned("https://example.com/1", "Article One", path=p)
    add_pinned("https://example.com/2", "Article Two", path=p)
    entries = load_pinned(p)
    assert len(entries) == 2


def test_add_pinned_markdown_persists_entry_and_file(tmp_path):
    p = tmp_path / "pinned.json"
    entry = add_pinned_markdown("notes.md", "Research Notes", b"# Research\n", path=p)

    assert entry["url"] == "markdown://research-notes"
    assert entry["source_type"] == "markdown"
    assert entry["original_filename"] == "notes.md"
    assert (tmp_path / "pinned_files" / "research-notes.md").read_bytes() == b"# Research\n"
    assert load_pinned(p) == [entry]


def test_add_pinned_markdown_uses_collision_safe_filename(tmp_path):
    p = tmp_path / "pinned.json"
    add_pinned("https://example.com/notes", "Research Notes", path=p)
    entry = add_pinned_markdown("notes.md", "Research Notes", b"content", path=p)

    assert entry["id"] == "research-notes-1"
    assert (tmp_path / "pinned_files" / "research-notes-1.md").exists()


@pytest.mark.parametrize("filename", ["notes.txt", "notes.md.exe", ""])
def test_add_pinned_markdown_rejects_non_markdown_files(tmp_path, filename):
    with pytest.raises(ValueError, match=".md extension"):
        add_pinned_markdown(filename, "Notes", b"content", path=tmp_path / "pinned.json")


def test_add_pinned_markdown_rejects_empty_file(tmp_path):
    with pytest.raises(ValueError, match="must not be empty"):
        add_pinned_markdown("notes.md", "Notes", b"", path=tmp_path / "pinned.json")


def test_add_pinned_markdown_rejects_oversized_file(tmp_path):
    with pytest.raises(ValueError, match="at most"):
        add_pinned_markdown(
            "notes.md",
            "Notes",
            b"x" * (MAX_MARKDOWN_BYTES + 1),
            path=tmp_path / "pinned.json",
        )


def test_add_pinned_markdown_rejects_non_utf8_file(tmp_path):
    with pytest.raises(ValueError, match="UTF-8"):
        add_pinned_markdown("notes.md", "Notes", b"\xff\xfe", path=tmp_path / "pinned.json")


def test_remove_pinned_removes_entry(tmp_path):
    p = tmp_path / "pinned.json"
    entry = add_pinned("https://example.com/1", "Article One", path=p)
    remove_pinned(entry["id"], path=p)
    assert load_pinned(p) == []


def test_remove_pinned_missing_raises_key_error(tmp_path):
    p = tmp_path / "pinned.json"
    with pytest.raises(KeyError):
        remove_pinned("nonexistent", path=p)


def test_remove_pinned_leaves_others_intact(tmp_path):
    p = tmp_path / "pinned.json"
    e1 = add_pinned("https://example.com/1", "Article One", path=p)
    e2 = add_pinned("https://example.com/2", "Article Two", path=p)
    remove_pinned(e1["id"], path=p)
    remaining = load_pinned(p)
    assert len(remaining) == 1
    assert remaining[0]["id"] == e2["id"]


def test_remove_pinned_markdown_deletes_stored_file(tmp_path):
    p = tmp_path / "pinned.json"
    entry = add_pinned_markdown("notes.md", "Notes", b"content", path=p)
    stored = tmp_path / "pinned_files" / entry["filename"]

    remove_pinned(entry["id"], path=p)

    assert not stored.exists()


def test_clear_consumed_drops_matching_urls(tmp_path):
    p = tmp_path / "pinned.json"
    add_pinned("https://example.com/1", "Article One", path=p)
    add_pinned("https://example.com/2", "Article Two", path=p)
    clear_consumed({"https://example.com/1"}, path=p)
    remaining = load_pinned(p)
    assert len(remaining) == 1
    assert remaining[0]["url"] == "https://example.com/2"


def test_clear_consumed_leaves_unmatched_intact(tmp_path):
    p = tmp_path / "pinned.json"
    add_pinned("https://example.com/1", "Article One", path=p)
    clear_consumed({"https://example.com/other"}, path=p)
    assert len(load_pinned(p)) == 1


def test_clear_consumed_empty_set_is_noop(tmp_path):
    p = tmp_path / "pinned.json"
    add_pinned("https://example.com/1", "Article One", path=p)
    clear_consumed(set(), path=p)
    assert len(load_pinned(p)) == 1


def test_clear_consumed_markdown_deletes_stored_file(tmp_path):
    p = tmp_path / "pinned.json"
    entry = add_pinned_markdown("notes.md", "Notes", b"content", path=p)
    stored = tmp_path / "pinned_files" / entry["filename"]

    clear_consumed({entry["url"]}, path=p)

    assert load_pinned(p) == []
    assert not stored.exists()
