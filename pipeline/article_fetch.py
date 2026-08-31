"""Fetch an article URL and convert its readable content to Markdown.

Some publishers disallow NotebookLM's fetcher in robots.txt (`Google-Extended`),
so `sources.add_url` is refused with RPC code 9 even though the page is public.
Handing NotebookLM the extracted text as a file sidesteps the fetch entirely.
"""

import html
import logging
import re
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = 30
_MIN_TEXT_CHARS = 2000
_USER_AGENT = "de-podcast-pipeline (personal podcast pipeline; single-user)"

_DROP_TAGS = ("script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg")
_BLOCK_RE = re.compile(r"(?is)<(h[1-6]|p|li|blockquote|pre)\b[^>]*>(.*?)</\1>")
_PUNCTUATION = {
    "’": "'",
    "‘": "'",
    "“": '"',
    "”": '"',
    "—": "--",
    "–": "-",
    " ": " ",
    "…": "...",
}


class ArticleExtractionError(ValueError):
    """The page could not be turned into usable article text."""


def _strip_containers(markup: str) -> str:
    for tag in _DROP_TAGS:
        markup = re.sub(rf"(?is)<{tag}\b[^>]*>.*?</{tag}>", " ", markup)
    return re.sub(r"(?is)<!--.*?-->", " ", markup)


def _plain(markup: str) -> str:
    return re.sub(r"<[^>]+>", "", markup).strip()


def _inline(markup: str) -> str:
    markup = re.sub(
        r'(?is)<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        lambda m: f"[{_plain(m.group(2))}]({m.group(1)})",
        markup,
    )
    markup = re.sub(
        r"(?is)<(strong|b)\b[^>]*>(.*?)</\1>",
        lambda m: f"**{_plain(m.group(2))}**",
        markup,
    )
    markup = re.sub(
        r"(?is)<(em|i)\b[^>]*>(.*?)</\1>",
        lambda m: f"*{_plain(m.group(2))}*",
        markup,
    )
    markup = re.sub(
        r"(?is)<code\b[^>]*>(.*?)</code>",
        lambda m: f"`{_plain(m.group(1))}`",
        markup,
    )
    markup = re.sub(r"(?is)<br\s*/?>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]+>", "", markup))
    for bad, good in _PUNCTUATION.items():
        text = text.replace(bad, good)
    return re.sub(r"[ \t]+", " ", text).strip()


def _article_body(markup: str) -> str:
    for tag in ("article", "main"):
        found = re.search(rf"(?is)<{tag}\b[^>]*>(.*?)</{tag}>", markup)
        if found:
            return found.group(1)
    return markup


def _page_title(markup: str) -> str:
    found = re.search(r"(?is)<title[^>]*>(.*?)</title>", markup)
    if not found:
        return ""
    title = _inline(found.group(1))
    # "Article Name | Site Name" -> "Article Name"
    return title.split("|")[0].split(" - ")[0].strip()


def _to_markdown(body: str) -> str:
    blocks: list[str] = []
    for tag, inner in _BLOCK_RE.findall(body):
        tag = tag.lower()
        if tag == "pre":
            code = html.unescape(_plain(re.sub(r"(?is)</?code[^>]*>", "", inner)))
            blocks.append(f"```\n{code}\n```")
            continue
        text = _inline(inner)
        if not text:
            continue
        if tag.startswith("h"):
            blocks.append("#" * int(tag[1]) + f" {text}")
        elif tag == "li":
            blocks.append(f"- {text}")
        elif tag == "blockquote":
            blocks.append("> " + text.replace("\n", "\n> "))
        else:
            blocks.append(text)
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(blocks)).strip()


def extract_markdown(
    markup: str,
    url: str,
    *,
    title: str | None = None,
    min_chars: int = _MIN_TEXT_CHARS,
) -> tuple[str, str]:
    """Convert page HTML to (title, Markdown), attributed back to `url`.

    Raises ArticleExtractionError when too little text survives extraction —
    usually a JavaScript-rendered page, where a plain fetch yields an empty
    shell and would otherwise pin a near-empty file.
    """
    body = _to_markdown(_strip_containers(_article_body(markup)))
    prose = re.sub(r"^#+ .*$", "", body, flags=re.MULTILINE).strip()
    if len(prose) < min_chars:
        raise ArticleExtractionError(
            f"Only {len(prose)} characters of article text extracted from {url} "
            f"(minimum {min_chars}); the page is likely JavaScript-rendered."
        )

    resolved = (title or _page_title(markup) or urlparse(url).path.strip("/") or url).strip()
    # The article's own H1 usually repeats the title we put in the header.
    body = re.sub(rf"^#\s*{re.escape(resolved)}\s*\n+", "", body, flags=re.IGNORECASE)
    document = f"# {resolved}\n\nSource: {url}\n\n{body}\n"
    return resolved, document


async def fetch_article_markdown(
    url: str,
    *,
    title: str | None = None,
    min_chars: int = _MIN_TEXT_CHARS,
) -> tuple[str, str]:
    """Fetch `url` and return (title, Markdown) for its article text."""
    async with httpx.AsyncClient(
        timeout=_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": _USER_AGENT},
    ) as client:
        response = await client.get(url)
        response.raise_for_status()
        markup = response.text

    resolved, document = extract_markdown(markup, url, title=title, min_chars=min_chars)
    logger.info("Extracted %d chars of Markdown from %s", len(document), url)
    return resolved, document
