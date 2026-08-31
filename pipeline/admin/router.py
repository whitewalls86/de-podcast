import json
import os
from collections import Counter
from pathlib import Path

import httpx
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from pipeline.article_fetch import ArticleExtractionError, fetch_article_markdown
from pipeline.auth import get_auth_status
from pipeline.blocked import normalized_domain
from pipeline.feedback import load_feedback
from pipeline.pinned import (
    MAX_MARKDOWN_BYTES,
    add_pinned,
    add_pinned_markdown,
    load_pinned,
    remove_pinned,
)
from pipeline.sources import add_source, list_sources, remove_source, toggle_source
from pipeline.topic import load_topic, save_topic

router = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _read_last_run(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text())


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    last_run = _read_last_run(request.app.state.last_run_path)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"last_run": last_run, "auth": get_auth_status()},
    )


@router.get("/sources", response_class=HTMLResponse)
async def sources_page(request: Request):
    sources = list_sources(request.app.state.sources_path)
    pinned = load_pinned(request.app.state.pinned_path)
    return templates.TemplateResponse(
        request, "sources.html", {"sources": sources, "pinned": pinned}
    )


@router.post("/sources")
async def add_source_route(
    request: Request,
    name: str = Form(...),
    url: str = Form(...),
    type: str = Form(...),
):
    try:
        add_source(name, url, type, path=request.app.state.sources_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return RedirectResponse(url="/admin/sources", status_code=303)


@router.delete("/sources/{id}", status_code=204)
async def delete_source_route(id: str, request: Request):
    try:
        remove_source(id, path=request.app.state.sources_path)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Source {id!r} not found")


@router.patch("/sources/{id}")
async def toggle_source_route(id: str, request: Request):
    try:
        source = toggle_source(id, path=request.app.state.sources_path)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Source {id!r} not found")
    return JSONResponse(source)


@router.post("/pinned")
async def add_pinned_route(
    request: Request,
    url: str = Form(...),
    title: str = Form(...),
):
    try:
        add_pinned(url, title, path=request.app.state.pinned_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return RedirectResponse(url="/admin/sources", status_code=303)


@router.post("/pinned/markdown")
async def add_pinned_markdown_route(
    request: Request,
    title: str = Form(...),
    file: UploadFile = File(...),
):
    try:
        content = await file.read(MAX_MARKDOWN_BYTES + 1)
        add_pinned_markdown(
            file.filename or "",
            title,
            content,
            path=request.app.state.pinned_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    finally:
        await file.close()
    return RedirectResponse(url="/admin/sources", status_code=303)


@router.post("/pinned/from-url")
async def add_pinned_from_url_route(
    request: Request,
    url: str = Form(...),
    title: str = Form(""),
):
    """Fetch an article, convert it to Markdown, and pin the result.

    For sources NotebookLM refuses to fetch itself (robots.txt disallows its
    crawler), so the text has to be handed over as a file.
    """
    try:
        resolved_title, document = await fetch_article_markdown(url, title=title.strip() or None)
    except ArticleExtractionError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Could not fetch {url}: {exc}")

    try:
        add_pinned_markdown(
            f"{normalized_domain(url) or 'article'}.md",
            resolved_title,
            document.encode("utf-8"),
            path=request.app.state.pinned_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return RedirectResponse(url="/admin/sources", status_code=303)


@router.delete("/pinned/{id}", status_code=204)
async def delete_pinned_route(id: str, request: Request):
    try:
        remove_pinned(id, path=request.app.state.pinned_path)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Pinned entry {id!r} not found")


@router.delete("/seen-urls", status_code=204)
async def clear_seen_urls(request: Request):
    path = request.app.state.seen_urls_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]")


@router.get("/topic", response_class=HTMLResponse)
async def topic_page(request: Request):
    topic = load_topic(request.app.state.topic_path)
    return templates.TemplateResponse(request, "topic.html", {"topic": topic, "error": None})


@router.post("/topic")
async def save_topic_route(
    request: Request,
    name: str = Form(...),
    short_name: str = Form(...),
    feed_title: str = Form(...),
    hn_query: str = Form(...),
    ranking_criteria: str = Form(...),
    generation_instructions: str = Form(...),
):
    criteria = [c.strip() for c in ranking_criteria.splitlines() if c.strip()]
    data = {
        "name": name,
        "short_name": short_name,
        "feed_title": feed_title,
        "hn_query": hn_query,
        "ranking_criteria": criteria,
        "generation_instructions": generation_instructions,
    }
    try:
        save_topic(data, path=request.app.state.topic_path)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "topic.html",
            {"topic": data, "error": str(exc)},
            status_code=422,
        )
    return RedirectResponse(url="/admin/topic", status_code=303)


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

    for ep in episodes:
        src = ep.get("sources")
        ep["sources"] = src if isinstance(src, list) else []

    return templates.TemplateResponse(
        request, "episodes.html", {"episodes": list(reversed(episodes)), "error": error}
    )


@router.get("/feedback", response_class=HTMLResponse)
async def feedback_page(request: Request):
    entries = load_feedback(path=request.app.state.feedback_path)
    up = [e for e in entries if e.get("vote") == "up"]
    down = [e for e in entries if e.get("vote") == "down"]
    liked_tags = Counter(t for e in up for t in (e.get("topic_tags") or []))
    disliked_tags = Counter(t for e in down for t in (e.get("topic_tags") or []))
    return templates.TemplateResponse(
        request,
        "feedback.html",
        {
            "entries": entries[:50],
            "up_count": len(up),
            "down_count": len(down),
            "liked_tags": liked_tags.most_common(5),
            "disliked_tags": disliked_tags.most_common(5),
        },
    )
