# Episode Sources — Implementation Spec

**Problem:** Once an episode is generated, there is no way to see which article URLs
actually went into it. `consumed_urls` (the subset of a batch's URLs NotebookLM
successfully ingested) is computed in `generate_episode()` but only used transiently —
to mark URLs "seen" and compute topic tags — then discarded. Nothing persists it, and
no log line records the full list against an episode.

**Goal:** Persist `consumed_urls` per episode, durably, and surface it in the admin UI.

Decisions locked in:

- The durable home for sources is **the feed service's `episodes.json`**, not
  `data/last_run.json`. `last_run.json` is overwritten every run and only reflects the
  most recent batch; `episodes.json` already holds episode history (up to
  `MAX_EPISODES=30`) and is the right place for "which sources fed episode X" to survive
  across runs.
- The feed service needs a new **authenticated GET** endpoint to list episodes (none
  exists today — `feed/main.py` can only serve a single `.mp3` by filename). The admin
  dashboard calls this endpoint the same way `_post_to_feed` already calls `/episodes`
  (via `FEED_URL`/`FEED_TOKEN`), rather than mounting the episodes directory into the
  pipeline container.
- `sources` is added as a new field on the episode dict/JSON schema, validated as
  `list[str]` on write (Step A). Older entries in `episodes.json` written before this
  change won't have it, and any pre-validation entry could in principle have malformed
  data — the read path (Step C) treats missing/`null`/non-list as `[]`, not an error.

---

## 1. Thread `consumed_urls` through the pipeline

### `pipeline/pipeline.py`

In the batch loop (`run_pipeline`, lines 202–217), `consumed_urls` is already returned
by `generate_fn` but never kept. Pass it to `_post_to_feed` and store it on the batch
dict:

```python
mp3_path, consumed_urls = await generate_fn(batch_key, batch["title"], batch["urls"], topic)
episode_id = f"{_slugify(batch['title'])}-{today_utc}"
batch_tags = sorted({t for url in consumed_urls for t in url_tags.get(url, [])})
await _post_to_feed(
    mp3_path=mp3_path,
    title=batch["title"],
    episode_id=episode_id,
    topic_tags=batch_tags,
    sources=consumed_urls,
)
batches.append({
    "title": batch["title"],
    "mp3": mp3_path,
    "episode_id": episode_id,
    "sources": consumed_urls,
})
```

`_post_to_feed` gains a `sources: list[str]` param, sent as a new form field:

```python
async def _post_to_feed(
    *,
    mp3_path: str,
    title: str,
    episode_id: str,
    topic_tags: list[str],
    sources: list[str],
) -> None:
    ...
    data = {
        "title": title,
        "pub_date": pub_date,
        "episode_id": episode_id,
        "tags": ",".join(topic_tags),
        "description": "",
        "sources": json.dumps(sources),
    }
```

JSON-encode rather than comma-join (unlike `tags`) because URLs can contain commas.

### `_write_last_run`

Leave `last_run.json`'s schema alone (`batches: [b["title"] ...]`) — it's a status
summary, not the source of truth for sources, so no change needed there.

### Logging (secondary win, cheap to add alongside)

Add one line so a fresh run is greppable even before the admin page ships:

```python
logger.info("Episode %s consumed %d/%d urls: %s", episode_id, len(consumed_urls), len(batch["urls"]), consumed_urls)
```

Placed right after the `generate_fn` call, before `_post_to_feed`.

---

## 2. Feed service — store and expose sources

### `feed/main.py` — `add_episode` (`/episodes` POST, lines 97–164)

- New form field: `sources: str = Form("")` — JSON-encoded list, parsed with
  `json.loads(sources) if sources else []`. Validate the parsed value is
  `list[str]` (`isinstance(parsed, list) and all(isinstance(x, str) for x in parsed)`);
  raise `422` on invalid JSON **or** on a value that parses but isn't `list[str]`
  (e.g. `'{"x": 1}'`, `'123'`, `'["ok", 7]'` must all be rejected, not silently stored).
- Add `"sources": parsed_sources` to the `entry` dict (line 134–141).
- No change to `regenerate_feed` — sources aren't part of the public RSS feed.

### New endpoint — list episodes

```python
@app.get("/episodes", dependencies=[Depends(verify_token)])
def list_episodes() -> list[dict]:
    return load_episodes()
```

Token-protected like the POST route (same `FEED_TOKEN`), since episode titles/sources
aren't meant to be public the way `feed.xml` is. Returns entries as-is, so older
episodes without a `sources` key simply omit it — the caller treats missing as `[]`.

**Auth status codes** (existing `HTTPBearer()` behavior, already exercised for POST in
`tests/test_feed.py:45-47`): missing `Authorization` header → **403**; present but wrong
token → **401** (raised explicitly in `verify_token`). The new GET route inherits the
same `Depends(verify_token)`, so it has the same split — don't assume a uniform 401.

---

## 3. Admin UI — "Episodes" page

### `pipeline/admin/router.py`

`router.py` currently imports neither `os` nor `httpx` (unlike `pipeline.py`, which
already uses both for `_post_to_feed`) — Step C must add both imports for this snippet
to work as-is:

```python
import os
import httpx
```

New route that calls the feed service:

```python
@router.get("/episodes", response_class=HTMLResponse)
async def episodes_page(request: Request):
    feed_url = os.environ.get("FEED_URL")
    episodes: list[dict] = []
    error = None
    if not feed_url:
        error = "FEED_URL is not configured — cannot reach the feed service."
    else:
        feed_token = os.environ.get("FEED_TOKEN", "")
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{feed_url}/episodes",
                    headers={"Authorization": f"Bearer {feed_token}"},
                )
                resp.raise_for_status()
                episodes = resp.json()
        except httpx.HTTPError as exc:
            error = f"Could not reach feed service: {exc}"
    return templates.TemplateResponse(
        request, "episodes.html", {"episodes": list(reversed(episodes)), "error": error}
    )
```

Unset `FEED_URL` is treated the same as an unreachable feed service — an explicit
`error`, not a silently empty table. Without this, "no episodes yet" and "can't talk to
the feed service" render identically, which is misleading.

Newest-first (`reversed`), matching how `episodes.json` is appended.

Nav link added to `base.html` (`<a href="/admin/episodes">Episodes</a>`).

### `pipeline/templates/episodes.html`

Table: title, pub_date, and an expandable/inline list of source URLs. Since GET
`/episodes` returns raw stored JSON, treat a missing, `null`, or non-list `sources`
value as `[]` before rendering — normalize this in the route (not just `.get`), e.g.:

```python
for ep in episodes:
    src = ep.get("sources")
    ep["sources"] = src if isinstance(src, list) else []
```

This guards against pre-change entries (no `sources` key) and any malformed data that
predates the POST-side validation in Step A. If `error`, show it instead of a table
(mirrors how other admin pages degrade when a dependency is unavailable — see
`dashboard.html`'s handling of missing `last_run`).

---

## 4. Tests

- `tests/test_pipeline.py`: assert `batches[i]["sources"] == consumed_urls` for a mock
  `generate_fn`; assert `_post_to_feed` is called with the right `sources` list (via a
  fake `httpx` transport, same pattern as existing feed-post tests).
- `tests/test_feed.py`: POST with a `sources` field round-trips into `episodes.json`;
  POST with malformed `sources` JSON → 422; POST with valid JSON that isn't `list[str]`
  (`'{"x": 1}'`, `'123'`, `'["ok", 7]'`) → 422; GET `/episodes` with no auth header → 403,
  wrong token → 401 (matching existing POST behavior at `tests/test_feed.py:45-47`),
  correct token → returns stored entries; an episode written before this change (no
  `sources` key) doesn't break the GET route.
- `tests/test_admin.py`: `/admin/episodes` renders sources when `FEED_URL` is reachable;
  renders a distinct `error` when `FEED_URL` is unset vs. when the feed call fails
  (both are errors, but the message should say which); an episode with missing/`null`/
  non-list `sources` renders as if it had none, rather than erroring.

---

## Build order (PR-sized steps)

- **Step A** — `feed/main.py`: accept/store `sources` on POST `/episodes`, add GET
  `/episodes` list endpoint, tests.
- **Step B** — `pipeline/pipeline.py`: thread `consumed_urls` into `_post_to_feed` and
  the `batches` list, add the log line, tests.
- **Step C** — admin `/admin/episodes` route + `episodes.html` template + nav link,
  tests.
