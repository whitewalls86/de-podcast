import pytest

from pipeline.article_fetch import ArticleExtractionError, extract_markdown

_URL = "https://example.com/writing/a-post/"


def _page(body: str, title: str = "A Post | Example Site") -> str:
    return f"<html><head><title>{title}</title></head><body>{body}</body></html>"


def _long(text: str, times: int = 90) -> str:
    return "".join(f"<p>{text} sentence number {n}.</p>" for n in range(times))


def test_converts_headings_paragraphs_and_links():
    markup = _page(
        f"<article><h2>Why now</h2>{_long('Some prose')}"
        '<p>See <a href="https://ref.example">the reference</a>.</p></article>'
    )
    _title, document = extract_markdown(markup, _URL)
    assert "## Why now" in document
    assert "[the reference](https://ref.example)" in document
    assert "Some prose sentence number 0." in document


def test_drops_navigation_and_scripts():
    markup = _page(
        "<article>"
        "<nav><p>Home Archive About</p></nav>"
        "<script>var tracking = 'noise';</script>"
        "<footer><p>Copyright notice</p></footer>"
        f"{_long('Real body')}"
        "</article>"
    )
    _title, document = extract_markdown(markup, _URL)
    assert "Real body" in document
    assert "Home Archive About" not in document
    assert "tracking" not in document
    assert "Copyright notice" not in document


def test_title_taken_from_page_and_site_suffix_stripped():
    title, _document = extract_markdown(_page(f"<article>{_long('Body')}</article>"), _URL)
    assert title == "A Post"


def test_explicit_title_overrides_page_title():
    title, document = extract_markdown(
        _page(f"<article>{_long('Body')}</article>"), _URL, title="My Own Title"
    )
    assert title == "My Own Title"
    assert document.startswith("# My Own Title")


def test_source_url_recorded_in_document():
    _title, document = extract_markdown(_page(f"<article>{_long('Body')}</article>"), _URL)
    assert f"Source: {_URL}" in document


def test_smart_punctuation_normalized():
    markup = _page(f"<article><p>It’s a “quote” — really.</p>{_long('Body')}</article>")
    _title, document = extract_markdown(markup, _URL)
    assert 'It\'s a "quote" -- really.' in document
    for char in ("’", "“", "”", "—"):
        assert char not in document


def test_javascript_shell_is_rejected():
    markup = _page("<article><div id='root'></div><script>renderApp();</script></article>")
    with pytest.raises(ArticleExtractionError, match="JavaScript-rendered"):
        extract_markdown(markup, _URL)


def test_headings_alone_do_not_satisfy_minimum():
    # A page of nothing but headings has no prose worth generating audio from.
    markup = _page(
        "<article>" + "".join(f"<h2>Heading {n}</h2>" for n in range(200)) + "</article>"
    )
    with pytest.raises(ArticleExtractionError):
        extract_markdown(markup, _URL)


def test_minimum_is_configurable():
    markup = _page("<article><p>Short but acceptable here.</p></article>")
    _title, document = extract_markdown(markup, _URL, min_chars=10)
    assert "Short but acceptable here." in document


def test_falls_back_to_body_when_no_article_element():
    markup = _page(f"<div class='content'>{_long('Bare body')}</div>")
    _title, document = extract_markdown(markup, _URL)
    assert "Bare body sentence number 1." in document


def test_list_items_and_blockquotes_converted():
    markup = _page(
        f"<article><ul><li>First point</li></ul>"
        f"<blockquote>A quoted claim</blockquote>{_long('Body')}</article>"
    )
    _title, document = extract_markdown(markup, _URL)
    assert "- First point" in document
    assert "> A quoted claim" in document


def test_code_blocks_preserved():
    markup = _page(f"<article><pre><code>SELECT 1;</code></pre>{_long('Body')}</article>")
    _title, document = extract_markdown(markup, _URL)
    assert "```\nSELECT 1;\n```" in document
