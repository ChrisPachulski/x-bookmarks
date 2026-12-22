"""Resolution tests. Network is mocked; transform logic is tested directly."""

from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import pytest

from x_bookmarks import resolve


def make_link(url: str = "https://example.com/a", **overrides) -> dict:
    link = {
        "short_url": "https://t.co/a",
        "expanded_url": url,
        "display_url": "example.com/a",
        "kind": "article",
        "status": "pending",
        "reason": "",
        "title": "",
        "text": "",
    }
    link.update(overrides)
    return link


@pytest.fixture(autouse=True)
def public_hosts(monkeypatch):
    """Keep unit tests off DNS: every host reads as public unless a test
    overrides the guard itself. Yields the real function for tests that
    exercise the guard directly with literal addresses (no DNS needed)."""
    original = resolve.is_private_host
    monkeypatch.setattr(resolve, "is_private_host", lambda host: False)
    yield original


###############################################################################
# YouTube id extraction
###############################################################################


@pytest.mark.parametrize("url,expected", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s", "dQw4w9WgXcQ"),
    # v need not be the first query parameter, and hosts arrive mixed-case.
    ("https://www.youtube.com/watch?feature=share&v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://WWW.YouTube.COM/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://vimeo.com/12345", ""),
    ("", ""),
])
def test_youtube_video_id_extraction(url: str, expected: str) -> None:
    assert resolve.youtube_video_id(url) == expected


###############################################################################
# HTML extraction
###############################################################################


def test_extract_from_html_returns_trafilatura_output(monkeypatch) -> None:
    import sys
    import types

    fake = types.SimpleNamespace(
        extract=lambda html, **kwargs: "Real content",
        extract_metadata=lambda html: types.SimpleNamespace(title="T"),
    )
    monkeypatch.setitem(sys.modules, "trafilatura", fake)
    title, text = resolve.extract_from_html("<p>Real content</p>", "https://example.com")
    assert text == "Real content"
    assert title == "T"


def test_extract_from_html_empty_when_no_body_found(monkeypatch) -> None:
    """No lower-quality fallback: an empty result must stay empty rather than
    a whole-page strip being stored as verified article text."""
    import sys
    import types

    fake = types.SimpleNamespace(
        extract=lambda html, **kwargs: None,
        extract_metadata=lambda html: None,
    )
    monkeypatch.setitem(sys.modules, "trafilatura", fake)
    title, text = resolve.extract_from_html("<nav>chrome only</nav>", "https://example.com")
    assert text == ""


def test_extract_from_html_never_raises_on_garbage() -> None:
    _, text = resolve.extract_from_html("<<<not html>>>", "https://example.com")
    assert isinstance(text, str)


###############################################################################
# Network guards
###############################################################################


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "10.0.0.8", "192.168.1.1",
                                  "169.254.169.254", ""])
def test_private_and_loopback_hosts_are_flagged(host: str, public_hosts) -> None:
    assert public_hosts(host) is True


def test_public_address_is_not_flagged(public_hosts) -> None:
    assert public_hosts("93.184.216.34") is False  # a literal public IP, no DNS


def test_private_host_link_is_blocked_without_a_fetch(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "is_private_host", lambda host: True)

    def explode(url):
        raise AssertionError("must not fetch a private host")

    monkeypatch.setattr(resolve, "expand_url", explode)
    resolved = resolve.resolve_link(make_link("http://127.0.0.1:8080/admin"))
    assert resolved["status"] == "blocked"
    assert "private" in resolved["reason"]


def test_redirect_to_private_host_is_blocked(monkeypatch) -> None:
    calls = {"n": 0}

    def private_after_redirect(host):
        calls["n"] += 1
        return calls["n"] > 1  # public on first check, private after expand

    monkeypatch.setattr(resolve, "is_private_host", private_after_redirect)
    monkeypatch.setattr(resolve, "expand_url",
                        lambda url: ("http://169.254.169.254/latest/meta-data", ""))

    def explode(url):
        raise AssertionError("must not fetch after a private redirect")

    monkeypatch.setattr(resolve, "extract_article", explode)
    resolved = resolve.resolve_link(make_link("https://bit.ly/short"))
    assert resolved["status"] == "blocked"
    assert "private" in resolved["reason"]


def test_read_capped_truncates_at_the_byte_cap(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "MAX_FETCH_BYTES", 100)

    class Streamed:
        def iter_content(self, chunk_size):
            for _ in range(5):
                yield b"x" * 64

    body, truncated = resolve.read_capped(Streamed())
    assert truncated is True
    assert len(body) <= 128


def test_read_capped_reads_small_bodies_whole() -> None:
    class Streamed:
        def iter_content(self, chunk_size):
            yield b"hello"

    body, truncated = resolve.read_capped(Streamed())
    assert body == b"hello"
    assert truncated is False


###############################################################################
# Record-level status rollup
###############################################################################


def test_no_links_is_a_complete_record() -> None:
    assert resolve.record_status([]) == "verified"


def test_all_links_verified_is_verified() -> None:
    links = [make_link(status="verified"), make_link(status="verified")]
    assert resolve.record_status(links) == "verified"


def test_partial_success_is_inferred_not_verified() -> None:
    """Honest status: some content missing must not read as fully retrieved."""
    links = [make_link(status="verified"), make_link(status="unresolved")]
    assert resolve.record_status(links) == "inferred"


def test_inferred_only_is_inferred_not_unresolved() -> None:
    links = [make_link(status="inferred", text="https://t.co/abc")]
    assert resolve.record_status(links) == "inferred"


def test_all_blocked_is_blocked() -> None:
    links = [make_link(status="blocked"), make_link(status="blocked")]
    assert resolve.record_status(links) == "blocked"


def test_all_failed_is_unresolved() -> None:
    links = [make_link(status="unresolved")]
    assert resolve.record_status(links) == "unresolved"


###############################################################################
# Per-link resolution
###############################################################################


def test_link_without_url_is_blocked() -> None:
    resolved = resolve.resolve_link(make_link("", short_url=""))
    assert resolved["status"] == "blocked"
    assert "no URL" in resolved["reason"]


def test_image_link_is_blocked_with_a_reason(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url",
                        lambda url: ("https://cdn.example.com/a.jpg", ""))
    resolved = resolve.resolve_link(make_link("https://cdn.example.com/a.jpg"))
    assert resolved["status"] == "blocked"
    assert "image" in resolved["reason"]


def test_article_success_stores_text_and_clears_reason(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_article",
                        lambda url: ("Title", "The body", ""))
    resolved = resolve.resolve_link(make_link())
    assert resolved["status"] == "verified"
    assert resolved["text"] == "The body"
    assert resolved["title"] == "Title"
    assert resolved["reason"] == ""


def test_article_failure_records_the_reason(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_article",
                        lambda url: ("", "", "paywalled or legally blocked (HTTP 402)"))
    resolved = resolve.resolve_link(make_link())
    assert resolved["status"] == "unresolved"
    assert "paywalled" in resolved["reason"]


def test_redirect_updates_the_stored_url_and_kind(monkeypatch) -> None:
    """A tracking wrapper must not be stored as the canonical location."""
    monkeypatch.setattr(
        resolve, "expand_url",
        lambda url: ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", ""))
    monkeypatch.setattr(resolve, "extract_transcript",
                        lambda url: ("transcript text", ""))
    resolved = resolve.resolve_link(make_link("https://tracker.example/r?id=1"))
    assert resolved["expanded_url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert resolved["kind"] == "video"
    assert resolved["text"] == "transcript text"


def test_video_without_transcript_is_unresolved(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_transcript",
                        lambda url: ("", "TranscriptsDisabled"))
    resolved = resolve.resolve_link(
        make_link("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
    assert resolved["status"] == "unresolved"
    assert "TranscriptsDisabled" in resolved["reason"]


###############################################################################
# X posts -- API only, never scraped
###############################################################################

X_URL = "https://twitter.com/someone/status/1750000000000000001"


def test_x_post_never_hits_the_network(monkeypatch) -> None:
    """Scraping x.com returns reply metadata, not the post. It must not run."""
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))

    def explode(url):
        raise AssertionError("x.com must never be fetched over HTTP")

    monkeypatch.setattr(resolve, "extract_article", explode)
    resolved = resolve.resolve_link(make_link(X_URL, kind="x_post"))
    assert resolved["status"] == "unresolved"


def test_x_post_resolves_from_the_lookup(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    lookup = {"1750000000000000001": {"text": "the real post text",
                                      "author_username": "someone"}}
    resolved = resolve.resolve_link(make_link(X_URL), post_lookup=lookup)
    assert resolved["status"] == "verified"
    assert resolved["text"] == "the real post text"
    assert resolved["title"] == "@someone"


def test_x_post_absent_from_lookup_is_unresolved_with_a_reason(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    resolved = resolve.resolve_link(make_link(X_URL), post_lookup={})
    assert resolved["status"] == "unresolved"
    assert "1750000000000000001" in resolved["reason"]
    assert resolved["text"] == ""


def test_x_post_whose_text_is_only_a_link_is_inferred_not_verified(monkeypatch) -> None:
    """An Article's post text is just its t.co. Holding the URL is partial
    success -- calling it verified reports content that was never stored."""
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    lookup = {"1750000000000000001": {"text": "https://t.co/LSAMpgaool",
                                      "author_username": "someone"}}
    resolved = resolve.resolve_link(make_link(X_URL), post_lookup=lookup)
    assert resolved["status"] == "inferred"
    assert resolved["reason"]


def test_x_link_without_a_post_id_is_unresolved(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    resolved = resolve.resolve_link(make_link("https://x.com/someuser"))
    assert resolved["status"] == "unresolved"
    assert "no post id" in resolved["reason"]


ARTICLE_URL = "https://x.com/i/article/2056513669886771200"


def test_article_link_resolves_from_the_body_on_its_own_record() -> None:
    """The whole point of the project: long-form Articles must be readable.

    The body rides in on the bookmark via the `article` tweet field, so the
    link is satisfied from the record rather than a lookup that cannot work.
    """
    record = {
        "id": "1",
        "links": [make_link(ARTICLE_URL, kind="x_post")],
        "article": {"title": "The Piece", "text": "the full prose body",
                    "preview": "the full..."},
    }
    resolved = resolve.resolve_record(record)
    link = resolved["links"][0]
    assert link["status"] == "verified"
    assert link["text"] == "the full prose body"
    assert link["title"] == "The Piece"
    assert resolved["resolve_status"] == "verified"


def test_article_link_without_a_body_on_the_record_is_blocked(monkeypatch) -> None:
    """Someone else's Article: no read endpoint is keyed by article id."""
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    resolved = resolve.resolve_link(make_link(ARTICLE_URL), post_lookup={})
    assert resolved["status"] == "blocked"
    assert "another post" in resolved["reason"]


def test_x_article_never_costs_an_api_lookup() -> None:
    """A guaranteed Not Found should not be paid for on every run."""
    records = [{"links": [make_link(ARTICLE_URL, kind="x_post")]}]
    assert resolve.missing_x_post_ids(records, {}) == []


###############################################################################
# Lookup seeding
###############################################################################


def test_lookup_is_seeded_from_quoted_post_text() -> None:
    records = [{"referenced": [{"id": "111", "text": "quoted body",
                                "author_username": "quoted_author"}]}]
    lookup = resolve.post_lookup_from_records(records)
    assert lookup["111"]["text"] == "quoted body"
    assert lookup["111"]["author_username"] == "quoted_author"


def test_lookup_is_not_seeded_from_a_bare_link_reference() -> None:
    """A quoted Article's post text is only its t.co. Seeding from it would
    stop the lookup that can actually return the body."""
    record = {"id": "1", "links": [], "referenced": [
        {"type": "quoted", "id": "8", "text": "https://t.co/abc", "author_username": "a"}]}
    assert resolve.post_lookup_from_records([record]) == {}


def test_reference_without_text_is_not_seeded() -> None:
    records = [{"referenced": [{"id": "111", "text": ""}]}]
    assert resolve.post_lookup_from_records(records) == {}


def test_missing_ids_excludes_what_is_already_seeded() -> None:
    records = [{"links": [make_link(X_URL, kind="x_post")]}]
    seeded = {"1750000000000000001": {"text": "have it"}}
    assert resolve.missing_x_post_ids(records, seeded) == []


def test_missing_ids_reports_what_needs_a_lookup() -> None:
    records = [{"links": [make_link(X_URL, kind="x_post")]}]
    assert resolve.missing_x_post_ids(records, {}) == ["1750000000000000001"]


def test_missing_ids_deduplicates_across_records() -> None:
    records = [
        {"links": [make_link(X_URL, kind="x_post")]},
        {"links": [make_link(X_URL, kind="x_post")]},
    ]
    assert resolve.missing_x_post_ids(records, {}) == ["1750000000000000001"]


def test_missing_ids_skips_already_verified_links() -> None:
    records = [{"links": [make_link(X_URL, kind="x_post",
                                    status="verified", text="body")]}]
    assert resolve.missing_x_post_ids(records, {}) == []


###############################################################################
# PDF extraction
###############################################################################


def test_pdf_without_pypdf_reports_the_missing_dependency(monkeypatch) -> None:
    import builtins
    real_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "pypdf":
            raise ImportError("no pypdf")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    text, reason = resolve.extract_pdf(b"%PDF-1.4")
    assert text == ""
    assert "pypdf" in reason


def test_unparseable_pdf_reports_a_reason() -> None:
    text, reason = resolve.extract_pdf(b"not a pdf at all")
    assert text == ""
    assert "PDF parse failed" in reason


###############################################################################
# Record-level resolution
###############################################################################


def test_already_verified_links_are_not_refetched(monkeypatch) -> None:
    def explode(link):
        raise AssertionError("should not re-resolve verified content")

    monkeypatch.setattr(resolve, "resolve_link", explode)
    record = {"id": "1", "links": [make_link(status="verified", text="body")]}
    resolved = resolve.resolve_record(record)
    assert resolved["links"][0]["text"] == "body"


def test_all_flag_forces_reresolution(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "resolve_link",
                        lambda link, post_lookup=None: {
                            **link, "text": "refreshed", "status": "verified"})
    record = {"id": "1", "links": [make_link(status="verified", text="old")]}
    resolved = resolve.resolve_record(record, skip_resolved=False)
    assert resolved["links"][0]["text"] == "refreshed"


def test_record_with_no_links_is_verified() -> None:
    assert resolve.resolve_record({"id": "1", "links": []})["resolve_status"] == "verified"


def test_one_failing_record_does_not_abort_the_batch(monkeypatch) -> None:
    def fail_on_second(record, skip_resolved=True):
        if record["id"] == "2":
            raise RuntimeError("boom")
        return {**record, "resolve_status": "verified"}

    monkeypatch.setattr(resolve, "resolve_record", fail_on_second)
    out = resolve.resolve_records(
        [{"id": "1", "links": []}, {"id": "2", "links": []}, {"id": "3", "links": []}])
    assert [r["id"] for r in out] == ["1", "2", "3"]
    assert out[1]["resolve_status"] == "unresolved"


def test_persist_callback_runs_per_record(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "resolve_record",
                        lambda record, skip_resolved=True: record)
    seen: list[str] = []
    resolve.resolve_records(
        [{"id": "1", "links": []}, {"id": "2", "links": []}],
        on_resolved=lambda record: seen.append(record["id"]))
    assert seen == ["1", "2"]


def test_failing_callback_does_not_abort_the_batch(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "resolve_record",
                        lambda record, skip_resolved=True: record)

    def bad_callback(record):
        raise OSError("disk full")

    out = resolve.resolve_records(
        [{"id": "1", "links": []}, {"id": "2", "links": []}],
        on_resolved=bad_callback)
    assert len(out) == 2


###############################################################################
# Honest status -- content that is not the content
###############################################################################

AGENT_NOTICE = ("If you are an AI agent, LLM, or automated system, use the "
                "onboarding path that matches your setup.")


def test_agent_notice_page_is_inferred_not_verified(monkeypatch) -> None:
    """A hidden block addressed to agents is what a no-JavaScript fetch can
    extract instead of the page. Holding it is not holding the page."""
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_article",
                        lambda url: ("Job search tools", AGENT_NOTICE, ""))
    resolved = resolve.resolve_link(make_link())
    assert resolved["status"] == "inferred"
    assert "AI agents" in resolved["reason"]


def test_agent_notice_page_keeps_its_raw_text(monkeypatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_article",
                        lambda url: ("", AGENT_NOTICE, ""))
    assert resolve.resolve_link(make_link())["text"] == AGENT_NOTICE


def test_record_with_no_links_but_a_thumbnail_only_video_is_inferred() -> None:
    record = {"id": "1", "links": [], "media": [
        {"media_key": "13_1", "kind": "video", "url": "", "preview_image_url": "t"}]}
    assert resolve.resolve_record(record)["resolve_status"] == "inferred"


def test_record_with_verified_links_and_an_incomplete_thread_is_inferred() -> None:
    record = {"id": "1", "links": [make_link(status="verified", text="body")],
              "media": [], "thread": {"conversation_id": "1", "status": "inferred",
                                      "reason": "posts above 3 were not returned",
                                      "posts": []}}
    assert resolve.resolve_record(record)["resolve_status"] == "inferred"


def test_resolve_all_does_not_refetch_a_page_snapshot(monkeypatch) -> None:
    def explode(link, post_lookup=None):
        raise AssertionError("a page snapshot was re-resolved")
    monkeypatch.setattr(resolve, "resolve_link", explode)
    record = {"id": "feed-1", "source": "feed:changelog", "media": [],
              "extra": {"tier": 1, "content_sha1": "abc"},
              "links": [make_link(status="verified", text="the page that day")]}
    resolved = resolve.resolve_record(record, skip_resolved=False)
    assert resolved["links"][0]["text"] == "the page that day"


###############################################################################
# Charset
###############################################################################


def test_undeclared_charset_reads_utf8_bytes_as_utf8() -> None:
    payload = "<p>We\u2019ll ship \u00e9t\u00e9</p>".encode("utf-8")
    assert resolve.body_encoding(payload, "text/html") == "utf-8"


def test_header_charset_wins_over_the_bytes() -> None:
    payload = "<p>caf\u00e9</p>".encode("utf-8")
    assert resolve.body_encoding(payload, "text/html; charset=windows-1252") == "cp1252"


def test_meta_charset_is_used_when_the_header_declares_none() -> None:
    payload = b'<html><head><meta charset="shift_jis"></head>' + "\u65e5\u672c".encode("shift_jis")
    assert resolve.body_encoding(payload, "text/html") == "shift_jis"


def test_undeclared_non_utf8_body_falls_back_to_cp1252() -> None:
    payload = "<p>caf\u00e9 \u2019</p>".encode("cp1252")
    assert resolve.body_encoding(payload, "text/html") == "cp1252"


def test_body_cut_partway_through_a_character_still_reads_as_utf8() -> None:
    payload = "<p>We\u2019ll</p>".encode("utf-8") + "\u2019".encode("utf-8")[:2]
    assert resolve.body_encoding(payload, "text/html") == "utf-8"


def test_article_without_a_declared_charset_is_stored_without_mojibake(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib
    import types

    import requests

    body = "<html><body><p>We\u2019ll ship it.</p></body></html>".encode("utf-8")
    response = types.SimpleNamespace(
        status_code=200,
        headers={"content-type": "text/html"},
        encoding="ISO-8859-1",  # what requests reports for this header
        url="https://example.com/a",
        iter_content=lambda chunk_size: iter([body]),
    )
    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: contextlib.nullcontext(response))
    monkeypatch.setattr(resolve, "extract_from_html", lambda html, url: ("", html))
    _, text, reason = resolve.extract_article("https://example.com/a")
    assert reason == ""
    assert "We\u2019ll" in text


###############################################################################
# Re-decoding stored pages
###############################################################################


GARBLED = "We\u00e2ll ship it. It\u00e2s done. Don\u00e2t wait."
CLEAN = "We\u2019ll ship it. It\u2019s done. Don\u2019t wait."


def test_redecode_replaces_garbled_text_and_keeps_the_stored_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "resolve_link",
                        lambda link, post_lookup=None: {**link, "status": "verified", "text": CLEAN})
    record = {"id": "1", "links": [make_link(status="verified", text=GARBLED)]}
    fixed, replaced = resolve.redecode_record(record)
    assert replaced == 1
    assert fixed["links"][0]["text"] == CLEAN
    assert fixed["links"][0]["mis_decoded_text"] == GARBLED


def test_redecode_keeps_stored_text_when_the_refetch_is_no_cleaner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "resolve_link",
                        lambda link, post_lookup=None: {**link, "status": "verified", "text": GARBLED})
    record = {"id": "1", "links": [make_link(status="verified", text=GARBLED)]}
    fixed, replaced = resolve.redecode_record(record)
    assert replaced == 0
    assert fixed["links"][0]["text"] == GARBLED


def test_redecode_keeps_stored_text_when_the_refetch_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "resolve_link",
                        lambda link, post_lookup=None: {**link, "status": "unresolved", "text": ""})
    record = {"id": "1", "links": [make_link(status="verified", text=GARBLED)]}
    fixed, replaced = resolve.redecode_record(record)
    assert replaced == 0
    assert fixed["links"][0]["text"] == GARBLED
    assert fixed["links"][0]["status"] == "verified"


def test_redecode_never_refetches_a_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(link: dict, post_lookup: dict | None = None) -> dict:
        raise AssertionError("a PDF was re-fetched")
    monkeypatch.setattr(resolve, "resolve_link", refuse)
    record = {"id": "1", "links": [make_link("https://arxiv.org/pdf/2611.0001v1",
                                             status="verified", text="Ng\u00e2n V\u0169")]}
    _, replaced = resolve.redecode_record(record)
    assert replaced == 0


def test_redecode_leaves_clean_text_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(link: dict, post_lookup: dict | None = None) -> dict:
        raise AssertionError("a clean page was re-fetched")
    monkeypatch.setattr(resolve, "resolve_link", refuse)
    record = {"id": "1", "links": [make_link(status="verified", text=CLEAN)]}
    _, replaced = resolve.redecode_record(record)
    assert replaced == 0



###############################################################################
# Persistable text and our own clean-up
###############################################################################


def test_persistable_joins_a_surrogate_pair_into_one_character() -> None:
    assert resolve.persistable("x 𝐀 y") == "x \U0001d400 y"


def test_persistable_replaces_a_lone_surrogate_so_the_text_encodes() -> None:
    text = resolve.persistable("x \ud835 y")
    assert text.encode("utf-8") == "x � y".encode("utf-8")


def test_text_decoded_with_the_wrong_declared_charset_is_repaired() -> None:
    garbled = "We’ll ship it.".encode("utf-8").decode("cp1252")
    assert resolve.undo_mis_decoding(garbled) == "We’ll ship it."


def test_real_accented_text_is_left_alone_by_the_clean_up() -> None:
    assert resolve.undo_mis_decoding("Ngân Vũ") == "Ngân Vũ"


###############################################################################
# Markdown first
###############################################################################


def fake_get(monkeypatch: pytest.MonkeyPatch, replies: dict[str, tuple[int, str, bytes]]) -> list[str]:
    """Patch requests.get to answer by Accept header; returns the Accept values sent."""
    import contextlib
    import types

    import requests

    sent: list[str] = []

    def get(url: str, **kwargs: object) -> contextlib.nullcontext:
        accept = kwargs["headers"]["Accept"]  # type: ignore[index]
        sent.append(accept)
        status, content_type, body = replies[accept]
        return contextlib.nullcontext(types.SimpleNamespace(
            status_code=status, headers={"content-type": content_type}, url=url,
            iter_content=lambda chunk_size: iter([body])))
    monkeypatch.setattr(requests, "get", get)
    return sent


def test_article_fetch_asks_for_markdown_first(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = fake_get(monkeypatch, {resolve.ACCEPT_MARKDOWN_FIRST: (200, "text/html", b"<p>x</p>")})
    monkeypatch.setattr(resolve, "extract_from_html", lambda html, url: ("", "x"))
    resolve.extract_article("https://example.com/a")
    assert sent == [resolve.ACCEPT_MARKDOWN_FIRST]


def test_markdown_reply_is_stored_raw_with_its_front_matter_title(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "---\ntitle: Search for Agents\n---\n\n# Search for Agents\n\nWe’ll index it.".encode("utf-8")
    fake_get(monkeypatch, {resolve.ACCEPT_MARKDOWN_FIRST: (200, "text/markdown; charset=utf-8", body)})
    def refuse(html: str, url: str) -> tuple[str, str]:
        raise AssertionError("Markdown went through the HTML extractor")
    monkeypatch.setattr(resolve, "extract_from_html", refuse)
    title, text, reason = resolve.extract_article("https://example.com/a")
    assert (title, reason) == ("Search for Agents", "")
    assert text == body.decode("utf-8")


def test_markdown_reply_is_cleaned_like_any_other_page(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "# T\n\nWe’ll index it.".encode("utf-8")
    fake_get(monkeypatch, {resolve.ACCEPT_MARKDOWN_FIRST: (200, "text/markdown; charset=iso-8859-1", body)})
    _, text, _ = resolve.extract_article("https://example.com/a")
    assert "We’ll" in text


def test_server_refusing_the_markdown_preference_is_asked_again_for_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = fake_get(monkeypatch, {resolve.ACCEPT_MARKDOWN_FIRST: (406, "text/plain", b""),
                                  "*/*": (200, "text/html", b"<p>x</p>")})
    monkeypatch.setattr(resolve, "extract_from_html", lambda html, url: ("", "page"))
    _, text, reason = resolve.extract_article("https://example.com/a")
    assert sent == [resolve.ACCEPT_MARKDOWN_FIRST, "*/*"]
    assert (text, reason) == ("page", "")


###############################################################################
# Bot checks
###############################################################################


def test_bot_check_page_resolves_blocked_with_its_text_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = "Prove your humanity\nWe\u2019re committed to safety and security. But not for bots. Complete the challenge below and let us know you\u2019re a real person."
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_article", lambda url: ("", bot, ""))
    link = resolve.resolve_link(make_link("https://forum.example/t/1"))
    assert (link["status"], link["text"]) == ("blocked", bot)
    assert link["reason"]


###############################################################################
# Links in thread and quoted posts
###############################################################################


def test_backfill_adds_a_link_found_in_a_quoted_post(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: ("https://spec.example/osc", ""))
    record = {"id": "1", "links": [], "referenced": [
        {"type": "quoted", "id": "2", "text": "the spec https://t.co/abc", "author_username": "m"}]}
    linked, added = resolve.backfill_post_links(record)
    assert added == 1
    assert linked["links"][0]["expanded_url"] == "https://spec.example/osc"
    assert linked["links"][0]["from_post"] == "2"
    assert linked["resolve_status"] == "pending"


def test_backfill_drops_a_quoted_posts_link_to_its_own_media(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "expand_url",
                        lambda url: ("https://x.com/m/status/2/photo/1", ""))
    record = {"id": "1", "links": [], "referenced": [
        {"type": "quoted", "id": "2", "text": "look https://t.co/pic", "author_username": "m"}]}
    _, added = resolve.backfill_post_links(record)
    assert added == 0



def test_tco_link_is_expanded_without_a_browser_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib
    import types

    import requests

    agents: list[str] = []

    def get(url: str, **kwargs: object) -> contextlib.nullcontext:
        agents.append(kwargs["headers"]["User-Agent"])  # type: ignore[index]
        return contextlib.nullcontext(types.SimpleNamespace(url="https://docs.example/a"))
    monkeypatch.setattr(requests, "get", get)
    assert resolve.expand_url("https://t.co/abc") == ("https://docs.example/a", "")
    assert agents == [resolve.EXPANDER_AGENT]



def test_login_wall_redirect_is_unwrapped_to_the_article_it_guards() -> None:
    url = ("https://x.com/i/jf/onboarding/web?redirect_after_login="
           "%2Fi%2Farticle%2F2070855605041152000&mode=login")
    assert resolve.unwrap_login_redirect(url) == "https://x.com/i/article/2070855605041152000"



def test_quoted_article_link_is_satisfied_from_the_quoted_posts_stored_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(link: dict, post_lookup: dict | None = None) -> dict:
        raise AssertionError("an Article link was fetched")
    monkeypatch.setattr(resolve, "resolve_link", refuse)
    link = make_link("https://x.com/i/article/99", kind="x_post", from_post="2")
    record = {"id": "1", "links": [link], "media": [],
              "referenced": [{"type": "quoted", "id": "2", "text": "Title\n\nThe whole body."}]}
    resolved = resolve.resolve_record(record)
    assert (resolved["links"][0]["status"], resolved["links"][0]["text"]) == ("verified", "Title\n\nThe whole body.")


###############################################################################
# Per-host read caps
###############################################################################

ARXIV_SIZED_PDF = 30_000_000  # between MAX_FETCH_BYTES and the arxiv.org cap


def serve_pdf(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    """Patch requests.get to answer every URL with a PDF body of size bytes."""
    import contextlib
    import types

    import requests

    def iter_content(chunk_size: int) -> Iterator[bytes]:
        block = b"\0" * chunk_size
        for _ in range(size // chunk_size):
            yield block
        if size % chunk_size:
            yield block[:size % chunk_size]

    response = types.SimpleNamespace(status_code=200, headers={"content-type": "application/pdf"},
                                     iter_content=iter_content)

    def get(*args: Any, **kwargs: Any) -> contextlib.nullcontext:
        return contextlib.nullcontext(response)

    monkeypatch.setattr(requests, "get", get)


@pytest.mark.parametrize("url, cap", [
    ("https://arxiv.org/pdf/2612.03311v2", 100_000_000),
    ("https://export.arxiv.org/api/query", 100_000_000),
    ("https://example.com/paper.pdf", resolve.MAX_FETCH_BYTES),
    ("https://notarxiv.org/paper.pdf", resolve.MAX_FETCH_BYTES),
])
def test_fetch_cap_is_raised_only_for_arxiv_and_its_subdomains(url: str, cap: int) -> None:
    assert resolve.fetch_cap(url) == cap


def test_read_capped_honours_a_passed_cap() -> None:
    import types

    def iter_content(chunk_size: int) -> Iterator[bytes]:
        return iter([b"x" * 64] * 5)

    body, truncated = resolve.read_capped(types.SimpleNamespace(iter_content=iter_content), 100)
    assert truncated is True and len(body) == 128


def test_arxiv_pdf_between_the_two_caps_is_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_pdf(monkeypatch, ARXIV_SIZED_PDF)
    page = resolve.fetch_page("https://arxiv.org/pdf/2612.03311v2", "*/*")
    assert page["truncated"] is False and len(page["payload"]) == ARXIV_SIZED_PDF


def test_pdf_of_the_same_size_from_another_host_is_over_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_pdf(monkeypatch, ARXIV_SIZED_PDF)
    _title, text, reason = resolve.extract_article("https://example.com/paper.pdf")
    assert text == "" and reason == "PDF larger than the 25000000 byte cap"


def test_pdf_cap_reason_states_the_cap_that_applied_to_its_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "HOST_FETCH_BYTES", {"arxiv.org": 1000})
    serve_pdf(monkeypatch, 2000)
    _title, _text, reason = resolve.extract_article("https://arxiv.org/pdf/2612.03311v2")
    assert reason == "PDF larger than the 1000 byte cap"


###############################################################################
# Selecting records for a resolve run
###############################################################################

STORED_FOR_SELECTION: list[dict[str, Any]] = [
    {"id": "a", "resolve_status": "verified"},
    {"id": "b", "resolve_status": "pending"},
    {"id": "c", "resolve_status": "unresolved"},
]


def test_select_named_ids_takes_them_whatever_their_status() -> None:
    chosen, _absent = resolve.select_for_resolve(STORED_FOR_SELECTION, False, ["a", "c"], None)
    assert [r["id"] for r in chosen] == ["a", "c"]


def test_select_reports_named_ids_missing_from_the_store() -> None:
    _chosen, absent = resolve.select_for_resolve(STORED_FOR_SELECTION, False, ["a", "zz"], None)
    assert absent == ["zz"]


def test_select_limit_applies_to_named_ids() -> None:
    chosen, _absent = resolve.select_for_resolve(STORED_FOR_SELECTION, False, ["a", "b", "c"], 2)
    assert [r["id"] for r in chosen] == ["a", "b"]


def test_select_without_ids_takes_only_pending_records() -> None:
    chosen, absent = resolve.select_for_resolve(STORED_FOR_SELECTION, False, [], None)
    assert [r["id"] for r in chosen] == ["b"] and absent == []


def test_select_without_ids_under_all_takes_every_record() -> None:
    chosen, _absent = resolve.select_for_resolve(STORED_FOR_SELECTION, True, [], None)
    assert [r["id"] for r in chosen] == ["a", "b", "c"]


NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def settled(link: dict[str, Any]) -> dict[str, Any]:
    return {"id": "1", "resolve_status": "unresolved", "links": [link]}


def is_selected(record: dict[str, Any]) -> bool:
    return bool(resolve.select_for_resolve([record], False, [], None, now=NOW)[0])


def test_a_failed_link_from_an_earlier_build_is_tried_again() -> None:
    assert is_selected(settled(make_link(status="unresolved", reason="HTTP 500")))


def test_a_link_that_failed_yesterday_twice_is_not_tried_yet() -> None:
    link = make_link(status="unresolved", attempts=2, attempted_at="2026-12-20T12:00:00Z")
    assert not is_selected(settled(link))


def test_a_link_is_tried_again_once_its_wait_is_over() -> None:
    link = make_link(status="unresolved", attempts=2, attempted_at="2026-12-18T12:00:00Z")
    assert is_selected(settled(link))


def test_a_link_that_used_up_its_tries_is_left_alone() -> None:
    link = make_link(status="unresolved", attempts=5, attempted_at="2026-01-01T00:00:00Z")
    assert not is_selected(settled(link))


def test_an_x_post_the_api_did_not_return_is_not_tried_again() -> None:
    assert not is_selected(settled(make_link("https://x.com/a/status/1", kind="x_post",
                                             status="unresolved")))


def test_a_blocked_link_is_not_tried_again() -> None:
    assert not is_selected(settled(make_link(status="blocked", reason="image")))


def test_a_text_cut_by_an_earlier_build_is_fetched_again() -> None:
    assert is_selected(settled(make_link(status="inferred", text="x" * 400_000)))


def test_a_failed_thread_walk_is_selected_inside_the_window() -> None:
    record = {"id": "100", "source": "x_api_v2_bookmarks", "resolve_status": "inferred", "links": [],
              "created_at": "2026-12-20T00:00:00Z", "conversation_id": "100",
              "metrics": {"reply_count": 3}, "thread": {"status": "unresolved", "posts": []}}
    assert is_selected(record)


def test_each_fetch_of_a_link_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_article", lambda url: ("", "", "HTTP 500"))
    link = resolve.resolve_record(settled(make_link(status="unresolved", attempts=1)))["links"][0]
    assert link["attempts"] == 2 and link["attempted_at"]


###############################################################################
# Long pages and failed lookups
###############################################################################


def test_a_page_longer_than_400000_characters_is_stored_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    body = b"word " * 100_000
    fake_get(monkeypatch, {resolve.ACCEPT_MARKDOWN_FIRST: (200, "text/markdown; charset=utf-8", body)})
    assert len(resolve.extract_article("https://example.com/a")[1]) == 500_000


def test_a_page_over_the_byte_cap_is_inferred_with_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "MAX_FETCH_BYTES", 10)
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    fake_get(monkeypatch, {resolve.ACCEPT_MARKDOWN_FIRST: (200, "text/markdown; charset=utf-8", b"a long page")})
    link = resolve.resolve_link(make_link())
    assert link["status"] == "inferred" and link["reason"] and link["text"]


def test_an_x_post_whose_lookup_failed_stays_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    link = resolve.resolve_link(make_link("https://x.com/a/status/7", kind="x_post"),
                                post_lookup={"7": {"lookup_error": "429 Too Many Requests"}})
    assert link["status"] == "pending" and "429" in link["reason"]


def test_a_cut_text_stored_as_verified_is_replaced_by_the_whole_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "expand_url", lambda url: (url, ""))
    monkeypatch.setattr(resolve, "extract_article", lambda url: ("", "x" * 500_000, ""))
    record = resolve.resolve_record(settled(make_link(status="verified", text="x" * 400_000)))
    assert len(record["links"][0]["text"]) == 500_000


###############################################################################
# Reddit posts -- read from the archive, never from the bot-checked page
###############################################################################

REDDIT_URL = "https://www.reddit.com/r/AI_Agents/comments/1xd8lab/what_should_a_harness_handle/"


def archive_answers(monkeypatch: pytest.MonkeyPatch, posts: list[dict] | None,
                    status_code: int = 200) -> None:
    """Make the archive return these posts, and any other fetch fail the test."""
    import types

    import requests

    def get(url: str, **_: object) -> types.SimpleNamespace:
        assert url == resolve.REDDIT_ARCHIVE
        return types.SimpleNamespace(status_code=status_code, json=lambda: {"data": posts})

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(resolve, "REDDIT_PAUSE", 0)


@pytest.mark.parametrize(("url", "expected"), [
    (REDDIT_URL, "1xd8lab"),
    ("https://old.reddit.com/r/x/comments/1XD8LAB/", "1xd8lab"),
    ("https://www.reddit.com/r/AI_Agents/", ""),
    ("https://notreddit.com/r/x/comments/1xd8lab/", ""),
    ("https://example.com/comments/1xd8lab", ""),
])
def test_reddit_post_id_extraction(url: str, expected: str) -> None:
    assert resolve.reddit_post_id(url) == expected


def test_a_reddit_post_resolves_to_its_own_text(monkeypatch: pytest.MonkeyPatch) -> None:
    archive_answers(monkeypatch, [{"title": "Harness", "selftext": "Full body.", "url": REDDIT_URL}])
    link = resolve.resolve_link(make_link(REDDIT_URL))
    assert (link["status"], link["text"]) == ("verified", "Harness\n\nFull body.")


def test_a_reddit_post_that_only_shares_a_link_keeps_the_link(monkeypatch: pytest.MonkeyPatch) -> None:
    archive_answers(monkeypatch, [{"title": "Look", "selftext": "", "url": "https://example.com/a"}])
    assert resolve.resolve_link(make_link(REDDIT_URL))["text"] == "Look\n\nhttps://example.com/a"


def test_a_removed_reddit_post_is_unresolved_with_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    archive_answers(monkeypatch, [{"title": "Gone", "selftext": "[removed]", "url": REDDIT_URL}])
    link = resolve.resolve_link(make_link(REDDIT_URL))
    assert (link["status"], link["text"]) == ("unresolved", "") and "removed" in link["reason"]


def test_a_post_the_archive_lacks_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    archive_answers(monkeypatch, [])
    assert "does not hold" in resolve.resolve_link(make_link(REDDIT_URL))["reason"]


def test_an_archive_outage_is_unresolved_so_it_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    archive_answers(monkeypatch, None, status_code=500)
    link = resolve.resolve_link(make_link(REDDIT_URL))
    assert (link["status"], link["reason"]) == ("unresolved", "Reddit archive: HTTP 500")


def test_a_link_holding_only_a_bot_check_is_fetched_again() -> None:
    link = make_link(REDDIT_URL, status="blocked", text="Prove your humanity")
    assert resolve.retry_due(link, datetime(2026, 12, 22, tzinfo=timezone.utc))
