import json
import re
from pathlib import Path
from urllib.parse import urlparse

_DEFAULT_PINNED = Path("data/pinned_urls.json")
MAX_MARKDOWN_BYTES = 5 * 1024 * 1024
MARKDOWN_SCHEME = "markdown"


def _slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    seen_ids: set[str] = set()
    for entry in data:
        if "id" not in entry:
            base = _slugify(entry["title"])
            eid = base
            n = 1
            while eid in seen_ids:
                eid = f"{base}-{n}"
                n += 1
            entry["id"] = eid
        seen_ids.add(entry["id"])
    return data


def _save(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2))


def _validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc.strip():
        raise ValueError(f"Invalid URL {url!r}: must be http/https with a non-empty host")


def _next_id(title: str, entries: list[dict]) -> str:
    base = _slugify(title) or "pinned"
    existing_ids = {e["id"] for e in entries}
    eid = base
    n = 1
    while eid in existing_ids:
        eid = f"{base}-{n}"
        n += 1
    return eid


def _markdown_dir(path: Path) -> Path:
    return path.parent / "pinned_files"


def _delete_markdown_file(entry: dict, path: Path) -> None:
    if entry.get("source_type") != "markdown":
        return
    filename = entry.get("filename", "")
    if not filename or Path(filename).name != filename or Path(filename).suffix.lower() != ".md":
        raise ValueError("Pinned Markdown entry has an invalid filename")
    (_markdown_dir(path) / filename).unlink(missing_ok=True)


def load_pinned(path: Path = _DEFAULT_PINNED) -> list[dict]:
    return _load(path)


def add_pinned(url: str, title: str, *, path: Path = _DEFAULT_PINNED) -> dict:
    url = url.strip()
    title = title.strip()
    if not title:
        raise ValueError("Pinned title must not be empty")
    _validate_url(url)

    entries = _load(path)
    for e in entries:
        if e["url"] == url:
            return e

    eid = _next_id(title, entries)

    entry = {"id": eid, "url": url, "title": title, "source_type": "url"}
    entries.append(entry)
    _save(path, entries)
    return entry


def add_pinned_markdown(
    filename: str,
    title: str,
    content: bytes,
    *,
    path: Path = _DEFAULT_PINNED,
) -> dict:
    title = title.strip()
    if not title:
        raise ValueError("Pinned title must not be empty")
    if not filename or Path(filename).suffix.lower() != ".md":
        raise ValueError("Pinned file must have a .md extension")
    if not content:
        raise ValueError("Pinned Markdown file must not be empty")
    if len(content) > MAX_MARKDOWN_BYTES:
        raise ValueError(f"Pinned Markdown file must be at most {MAX_MARKDOWN_BYTES} bytes")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Pinned Markdown file must be UTF-8 encoded") from exc

    entries = _load(path)
    eid = _next_id(title, entries)
    stored_filename = f"{eid}.md"
    source_ref = f"{MARKDOWN_SCHEME}://{eid}"
    entry = {
        "id": eid,
        "url": source_ref,
        "title": title,
        "source_type": "markdown",
        "filename": stored_filename,
        "original_filename": Path(filename).name,
    }

    markdown_dir = _markdown_dir(path)
    markdown_dir.mkdir(parents=True, exist_ok=True)
    stored_path = markdown_dir / stored_filename
    stored_path.write_bytes(content)
    try:
        entries.append(entry)
        _save(path, entries)
    except Exception:
        stored_path.unlink(missing_ok=True)
        raise
    return entry


def remove_pinned(id: str, *, path: Path = _DEFAULT_PINNED) -> None:
    entries = _load(path)
    removed = next((e for e in entries if e["id"] == id), None)
    if removed is None:
        raise KeyError(id)
    filtered = [e for e in entries if e["id"] != id]
    _save(path, filtered)
    _delete_markdown_file(removed, path)


def clear_consumed(urls: set[str], *, path: Path = _DEFAULT_PINNED) -> None:
    entries = _load(path)
    consumed = [e for e in entries if e["url"] in urls]
    remaining = [e for e in entries if e["url"] not in urls]
    if len(remaining) != len(entries):
        _save(path, remaining)
        for entry in consumed:
            _delete_markdown_file(entry, path)
