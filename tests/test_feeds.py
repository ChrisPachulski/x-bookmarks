"""Feed retrieval tests -- parsers are pure and run on fixtures; the driver
is exercised with fetchers monkeypatched so nothing touches the network.
"""

import contextlib
import functools
import json
import logging
import types
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

import pytest
import requests

from x_bookmarks import feeds, porter, store

RSS = b"""<?xml version="1.0"?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel><title>Blog</title>
<item><title>First post</title><link>https://example.com/a</link>
<pubDate>Tue, 01 Sep 2026 10:00:00 GMT</pubDate><dc:creator>Ann</dc:creator>
<description>&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;</description></item>
<item><title>Second</title><link>/relative</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>v1.2.0</title><link rel="alternate" href="https://github.com/o/r/releases/tag/v1.2.0"/>
<updated>2026-09-01T12:00:00Z</updated><author><name>bot</name></author>
<content type="html">&lt;b&gt;notes&lt;/b&gt;</content></entry>
</feed>"""

ARXIV = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>http://arxiv.org/abs/2604.25850v1</id><title>Agentic Harness Engineering</title>
<summary>We study harnesses.</summary><published>2026-04-28T00:00:00Z</published>
<author><name>A. Author</name></author>
<link href="http://arxiv.org/abs/2604.25850v1" rel="alternate" type="text/html"/>
<link title="pdf" href="http://arxiv.org/pdf/2604.25850v1" rel="related" type="application/pdf"/>
</entry></feed>"""

INDEX = b"""<html><body>
<a href="/engineering/">Engineering</a>
<a href="/engineering/building-effective-agents">Building effective agents</a>
<a href="/engineering/building-effective-agents?utm=x">dup</a>
<a href="/news/something">news</a>
<a href="https://www.anthropic.com/engineering/writing-tools-for-agents">tools</a>
</body></html>"""


def test_rss_items_carry_title_link_date_author_and_plain_summary():
    items = feeds.parse_feed(RSS, "https://example.com/feed")
    assert items[0]["url"] == "https://example.com/a"
    assert items[0]["title"] == "First post"
    assert items[0]["published"] == "2026-09-01T10:00:00Z"
    assert items[0]["author"] == "Ann"
    assert items[0]["summary"] == "Hello & welcome"


def test_rss_relative_link_resolves_against_feed_url():
    items = feeds.parse_feed(RSS, "https://example.com/feed")
    assert items[1]["url"] == "https://example.com/relative"
    assert items[1]["published"] == ""


def test_atom_entries_use_alternate_link_and_updated_date():
    items = feeds.parse_feed(ATOM)
    assert items[0]["url"] == "https://github.com/o/r/releases/tag/v1.2.0"
    assert items[0]["published"] == "2026-09-01T12:00:00Z"
    assert items[0]["summary"] == "notes"


def test_non_xml_payload_yields_no_items():
    assert feeds.parse_feed(b"<!DOCTYPE html><html></html>", "https://x") == []


def test_arxiv_link_is_the_pdf_and_abs_url_is_kept():
    items = feeds.parse_arxiv(ARXIV)
    assert items[0]["url"] == "https://arxiv.org/pdf/2604.25850v1"
    assert items[0]["extra"]["abs_url"] == "http://arxiv.org/abs/2604.25850v1"
    assert items[0]["summary"] == "We study harnesses."


def test_index_keeps_only_links_under_prefix_deduplicated():
    items = feeds.parse_index(INDEX, "https://www.anthropic.com/engineering", "/engineering/")
    urls = [i["url"] for i in items]
    assert urls == [
        "https://www.anthropic.com/engineering/building-effective-agents",
        "https://www.anthropic.com/engineering/writing-tools-for-agents",
    ]
    assert items[0]["title"] == "building effective agents"


def test_last30days_items_follow_engine_ranking_then_the_rest():
    payload = {
        "items_by_source": {
            "reddit": [{"item_id": "R1", "url": "https://r/1", "title": "one", "body": "b1"}],
            "hackernews": [{"item_id": "H1", "url": "https://h/1", "title": "two", "snippet": "s2",
                            "published_at": "2026-09-01T00:00:00Z"}],
            "x": [{"item_id": "X1", "url": "", "title": "no url"}],
        },
        "ranked_candidates": [{"item_id": "H1"}],
    }
    items = feeds.parse_last30days(payload, max_items=10)
    assert [i["url"] for i in items] == ["https://h/1", "https://r/1"]
    assert items[0]["summary"] == "s2"
    assert items[0]["extra"]["engine_source"] == "hackernews"


def test_record_id_is_stable_for_the_same_url():
    item = feeds.FeedItem(url="https://e/a", title="t", summary="", published="", author="", extra={})
    a = feeds.item_to_record(item, "src", 1, "2026-09-03T00:00:00Z")
    b = feeds.item_to_record(item, "src", 1, "2026-09-04T00:00:00Z")
    assert a["id"] == b["id"] and a["id"].startswith("feed-")
    assert a["source"] == "feed:src"
    assert a["links"][0]["status"] == "pending"
    assert a["resolve_status"] == "pending"
    assert a["created_at"] == "2026-09-03T00:00:00Z"  # no published date: retrieval time


def test_index_items_leave_the_link_title_for_the_article_to_fill():
    item = feeds.parse_index(INDEX, "https://www.anthropic.com/engineering", "/engineering/")[0]
    record = feeds.item_to_record(item, "src", 1, "2026-09-03T00:00:00Z")
    assert record["links"][0]["title"] == ""
    assert record["text"] == "building effective agents"


def test_page_source_stores_markdown_bodies_without_html_extraction(monkeypatch):
    monkeypatch.setattr(feeds, "http_get", lambda url, headers=None: b"---\ntitle: notes\n---\n## 2026-09-01\nAdded X.")
    got = feeds.fetch_page({"name": "n", "url": "https://docs/notes.md"}, set())
    assert got[0][2].startswith("---\ntitle: notes") and "Added X." in got[0][2]


def test_page_snapshot_record_is_verified_with_its_text():
    item = feeds.FeedItem(url="https://e/notes", title="notes", summary="", published="", author="", extra={})
    record = feeds.item_to_record(item, "notes", 1, "2026-09-03T00:00:00Z",
                                  record_id="feed-abc", link_text="the page text")
    assert record["id"] == "feed-abc"
    assert record["resolve_status"] == "verified"
    assert record["links"][0]["text"] == "the page text"


def test_driver_persists_records_and_survives_a_failing_source(tmp_path, monkeypatch):
    def ok(source):
        return [feeds.FeedItem(url="https://e/a", title="t", summary="", published="", author="", extra={})]

    def boom(source):
        raise RuntimeError("feed is down")

    monkeypatch.setattr(feeds, "fetch_rss", ok)
    monkeypatch.setattr(feeds, "fetch_index", boom)
    root = store.ensure_store(tmp_path / "store")
    saved: list = []
    counts = feeds.fetch_sources(
        root,
        [{"name": "good", "kind": "rss", "url": "u"}, {"name": "bad", "kind": "index", "url": "u", "prefix": "/"}],
        set(), on_records=lambda records: saved.extend(records),
    )
    assert counts["good"] == {"items": 1, "new": 1}
    assert counts["bad"] == {"items": 0, "failed": 1}
    assert saved[0]["source"] == "feed:good"


def test_page_source_skips_an_unchanged_snapshot(monkeypatch):
    monkeypatch.setattr(feeds, "http_get", lambda url, headers=None: b"<html><body><p>Same text here, long enough to extract as a paragraph of notes.</p></body></html>")
    from x_bookmarks import resolve
    monkeypatch.setattr(resolve, "extract_from_html", lambda html, url: ("page text", ""))
    first = feeds.fetch_page({"name": "n", "url": "https://e/notes"}, set())
    assert len(first) == 1
    _item, record_id, text = first[0]
    assert text == "page text"
    again = feeds.fetch_page({"name": "n", "url": "https://e/notes"}, {record_id})
    assert again == []


def test_last30days_source_is_skipped_when_engine_is_missing(tmp_path):
    counts = feeds.fetch_sources(
        tmp_path, [{"name": "l", "kind": "last30days", "topic": "t"}], set(),
        engine=tmp_path / "missing.py", on_records=lambda r: None,
    )
    assert counts["l"] == {"items": 0, "skipped": 1}


def test_feed_records_round_trip_through_export(tmp_path):
    from x_bookmarks import export
    root = store.ensure_store(tmp_path / "store")
    item = feeds.FeedItem(url="https://e/a", title="t", summary="s", published="", author="", extra={"k": 1})
    store.save_records(root, [feeds.item_to_record(item, "src", 2, "2026-09-03T00:00:00Z")])
    db = tmp_path / "b.db"
    counts = export.export_db(root, db)
    assert counts == {"bookmarks": 1, "links": 1}
    records, skipped = export.read_db_records(db)
    assert skipped == 0 and records[0]["source"] == "feed:src" and records[0]["extra"]["tier"] == 2


def test_window_keeps_recent_dated_and_all_undated_items_newest_first():
    from datetime import datetime, timezone
    now = datetime(2026, 9, 3, tzinfo=timezone.utc)
    mk = lambda url, published: feeds.FeedItem(url=url, title="", summary="", published=published, author="", extra={})
    items = [mk("old", "2026-01-01T00:00:00Z"), mk("undated", ""), mk("new", "2026-09-01T00:00:00Z"),
             mk("newer", "2026-09-02T00:00:00Z")]
    kept = feeds.within_window(items, since_days=45, max_items=2, now=now)
    assert [i["url"] for i in kept] == ["undated", "newer"]


def test_driver_applies_the_window_to_archive_feeds(tmp_path, monkeypatch):
    def archive(source):
        return [feeds.FeedItem(url=f"https://e/{i}", title="", summary="",
                               published=f"20{i:02d}-01-01T00:00:00Z", author="", extra={}) for i in range(10, 27)]
    monkeypatch.setattr(feeds, "fetch_rss", archive)
    saved: list = []
    feeds.fetch_sources(tmp_path, [{"name": "a", "kind": "rss", "url": "u", "since_days": 36500, "max_items": 3}],
                        set(), on_records=lambda r: saved.extend(r))
    assert [r["links"][0]["expanded_url"] for r in saved] == ["https://e/26", "https://e/25", "https://e/24"]


def test_load_sources_folds_defaults_into_each_source(tmp_path):
    path = tmp_path / "feeds.json"
    path.write_text(json.dumps({"defaults": {"since_days": 7}, "sources": [
        {"name": "a", "kind": "rss", "url": "u"}, {"name": "b", "kind": "rss", "url": "u", "since_days": 1}]}))
    loaded = feeds.load_sources(path)
    assert loaded[0]["since_days"] == 7 and loaded[1]["since_days"] == 1


###############################################################################
# arXiv OAI-PMH fallback
###############################################################################

OAI_PAGE = (Path(__file__).parent / "fixtures" / "arxiv_oai_page.xml").read_bytes()
OAI_TOKEN = "verb%3DListRecords%26metadataPrefix%3DarXivRaw%26from%3D2026-12-03%26set%3Dcs%26skip%3D1300"
OAI_LAST_PAGE = b"""<?xml version="1.0" encoding="UTF-8"?>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><ListRecords>
<record><header><identifier>oai:arXiv.org:2612.04000</identifier><datestamp>2026-12-04</datestamp></header>
<metadata><arXivRaw xmlns="http://arxiv.org/OAI/arXivRaw/"><id>2612.04000</id>
<version version="v1"><date>Fri, 04 Dec 2026 08:00:00 GMT</date></version>
<title>A benchmark for agentic coding</title><authors>Dee Ray</authors><categories>cs.SE</categories>
<abstract>Tasks.</abstract></arXivRaw></metadata></record>
<record><header><identifier>oai:arXiv.org:2612.04001</identifier><datestamp>2026-12-04</datestamp></header>
<metadata><arXivRaw xmlns="http://arxiv.org/OAI/arXivRaw/"><id>2612.04001</id>
<version version="v1"><date>Fri, 04 Dec 2026 10:00:00 GMT</date></version>
<title>Protein folding at scale</title><authors>Eve Fox</authors><categories>q-bio.BM</categories>
<abstract>Folding.</abstract></arXivRaw></metadata></record>
<resumptionToken completeListSize="5" cursor="1300"/>
</ListRecords></OAI-PMH>"""
CODING_QUERY = 'all:"coding agent" OR all:"coding agents" OR all:"agentic coding"'


@pytest.fixture(autouse=True)
def fresh_harvest_cache() -> Iterator[None]:
    feeds.harvest_arxiv_oai.cache_clear()
    yield
    feeds.harvest_arxiv_oai.cache_clear()


def oai_get(calls: list[str]) -> Callable[..., bytes]:
    """A fake http_get serving the fixture page, then the last page for its token."""
    def get(url: str, headers: dict[str, str] | None = None,
            fail_on_truncation: bool = False) -> bytes:
        calls.append(url)
        return OAI_LAST_PAGE if "resumptionToken=" in url else OAI_PAGE
    return get


def test_arxiv_query_or_chain_matches_any_phrase() -> None:
    query = 'all:"agent harness" OR all:"harness engineering"'
    assert feeds.arxiv_query_matches(query, "Notes on Harness Engineering.")
    assert not feeds.arxiv_query_matches(query, "an engineering harness")


def test_arxiv_query_and_binds_a_parenthesised_or_group() -> None:
    query = 'all:"context engineering" AND (all:agent OR all:LLM)'
    assert feeds.arxiv_query_matches(query, "Context engineering for an LLM")
    assert not feeds.arxiv_query_matches(query, "Context engineering for databases")
    assert not feeds.arxiv_query_matches(query, "An LLM agent")


def test_arxiv_query_hyphenated_phrase_matches_spaced_words() -> None:
    query = 'all:"LLM-as-a-judge" OR all:"agent evaluation" OR all:"agent benchmark"'
    assert feeds.arxiv_query_matches(query, "We use an LLM as a judge.")


def test_arxiv_query_term_does_not_match_part_of_a_word() -> None:
    assert not feeds.arxiv_query_matches("all:agent", "A reagent was added")


def test_arxiv_query_phrase_matches_stemmed_variants() -> None:
    assert feeds.arxiv_query_matches('all:"agent harness"', "Built on an agentic harness")


def test_arxiv_query_phrase_matches_inflected_words() -> None:
    assert feeds.arxiv_query_matches('all:"agent evaluation"', "two agents evaluated jointly")


def test_arxiv_query_stop_word_matches_any_stop_word_in_its_place() -> None:
    assert feeds.arxiv_query_matches('all:"LLM-as-a-judge"', "We use an LLM as the judge.")


def test_arxiv_query_stop_word_still_needs_a_word_in_its_place() -> None:
    assert not feeds.arxiv_query_matches('all:"LLM-as-a-judge"', "An LLM judge")


@pytest.mark.parametrize("word, expected", [
    ("caresses", "caress"), ("ponies", "poni"), ("ties", "ti"), ("cats", "cat"), ("feed", "feed"),
    ("agreed", "agre"), ("plastered", "plaster"), ("bled", "bled"), ("motoring", "motor"), ("sing", "sing"),
    ("conflated", "conflat"), ("troubled", "troubl"), ("sized", "size"), ("hopping", "hop"),
    ("tanned", "tan"), ("falling", "fall"), ("hissing", "hiss"), ("fizzed", "fizz"), ("failing", "fail"),
    ("filing", "file"), ("happy", "happi"), ("sky", "sky"), ("relational", "relat"),
    ("conditional", "condit"), ("rational", "ration"), ("generalizations", "gener"),
    ("oscillators", "oscil"), ("agentic", "agent"), ("agents", "agent"), ("evaluation", "evalu"),
    ("evaluates", "evalu"), ("evaluated", "evalu"), ("coding", "code"), ("harnesses", "har"),
    ("harness", "har"), ("benchmarks", "benchmark"), ("reagent", "reagent"),
])
def test_porter_stem_matches_known_pairs(word: str, expected: str) -> None:
    assert porter.stem(word) == expected


@pytest.mark.parametrize("step, word, expected", [
    ("step2", "valenci", "valence"), ("step2", "conformabli", "conformable"), ("step2", "vileli", "vile"),
    ("step2", "vietnamization", "vietnamize"), ("step2", "sensibiliti", "sensible"),
    ("step3", "triplicate", "triplic"), ("step3", "formative", "form"), ("step3", "goodness", "good"),
    ("step4", "revival", "reviv"), ("step4", "replacement", "replac"), ("step4", "adoption", "adopt"),
    ("step4", "homologou", "homolog"), ("step4", "bowdlerize", "bowdler"),
    ("step5a", "probate", "probat"), ("step5a", "rate", "rate"), ("step5a", "cease", "ceas"),
    ("step5b", "controll", "control"), ("step5b", "roll", "roll"),
])
def test_porter_steps_match_the_papers_examples(step: str, word: str, expected: str) -> None:
    assert getattr(porter, step)(word) == expected


@pytest.mark.parametrize("words, m", [
    ("tr ee tree y by", 0), ("trouble oats trees ivy", 1), ("troubles private oaten orrery", 2)])
def test_porter_measure_matches_the_papers_examples(words: str, m: int) -> None:
    assert [porter.measure(w) for w in words.split()] == [m] * len(words.split())


def test_arxiv_query_with_another_field_prefix_raises() -> None:
    with pytest.raises(ValueError, match="ti:agent"):
        feeds.arxiv_query_matches('all:"coding agent" OR ti:agent', "")


def test_oai_item_links_the_latest_version_and_dates_from_v1() -> None:
    entries, _token = feeds.parse_arxiv_oai(OAI_PAGE)
    item = entries[0][0]
    assert item["url"] == "https://arxiv.org/pdf/2003.03731v5"
    assert item["published"] == "2020-03-08T06:20:10Z"
    assert item["extra"] == {"abs_url": "https://arxiv.org/abs/2003.03731v5",
                             "arxiv_id": "2003.03731v5", "retrieved_via": "oai-pmh"}


def test_oai_item_author_is_the_first_author() -> None:
    entries, _token = feeds.parse_arxiv_oai(OAI_PAGE)
    assert entries[0][0]["author"] == "Allen H. Wang"
    assert entries[1][0]["author"] == "Ann Lee"
    assert feeds.parse_arxiv_oai(OAI_LAST_PAGE)[0][0][0]["author"] == "Dee Ray"


def test_oai_deleted_record_is_skipped() -> None:
    entries, _token = feeds.parse_arxiv_oai(OAI_PAGE)
    assert [e[0]["extra"]["arxiv_id"] for e in entries] == ["2003.03731v5", "2612.03311v2"]


def test_oai_page_returns_its_resumption_token() -> None:
    assert feeds.parse_arxiv_oai(OAI_PAGE)[1] == OAI_TOKEN
    assert feeds.parse_arxiv_oai(OAI_LAST_PAGE)[1] == ""


def test_oai_page_that_is_not_xml_raises() -> None:
    with pytest.raises(ValueError, match="not XML"):
        feeds.parse_arxiv_oai(b"Rate exceeded.")


def test_oai_item_text_is_collapsed_like_the_api_route() -> None:
    item, match_text = feeds.parse_arxiv_oai(OAI_PAGE)[0][1]
    assert item["title"] == "Harnesses for Coding Agents"
    assert item["summary"].startswith("We compare harness designs") and "judge & human" in item["summary"]
    assert "Cy Diaz" in match_text and "cs.SE" in match_text and "14 pages" in match_text


def test_harvest_follows_the_resumption_token(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    monkeypatch.setattr(feeds, "http_get", oai_get(calls))
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    feeds.harvest_arxiv_oai("2026-11-25")
    assert calls == [f"{feeds.ARXIV_OAI}?verb=ListRecords&metadataPrefix=arXivRaw&from=2026-11-25",
                     f"{feeds.ARXIV_OAI}?verb=ListRecords&resumptionToken={OAI_TOKEN}"]


def test_harvest_drops_papers_first_submitted_before_from_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feeds, "http_get", oai_get([]))
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    kept = feeds.harvest_arxiv_oai("2026-11-25")
    assert sorted(i["extra"]["arxiv_id"] for i, _text in kept) == ["2612.03311v2", "2612.04000v1", "2612.04001v1"]


def test_harvest_keeps_one_entry_per_paper_listed_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feeds, "http_get", lambda url, headers=None, fail_on_truncation=False:
                        OAI_PAGE.replace(OAI_TOKEN.encode(), b"") if "resumptionToken=" in url else OAI_PAGE)
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    kept = feeds.harvest_arxiv_oai("2026-11-25")
    assert [i["extra"]["arxiv_id"] for i, _text in kept] == ["2612.03311v2"]


def test_oai_page_cut_at_the_read_cap_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    response = types.SimpleNamespace(raise_for_status=lambda: None)
    monkeypatch.setattr(requests, "get", lambda url, **kwargs: contextlib.nullcontext(response))
    monkeypatch.setattr(feeds, "read_capped", lambda r: (b"<OAI-PMH>", True))
    with pytest.raises(ValueError, match="read cap"):
        feeds.http_get(feeds.ARXIV_OAI, fail_on_truncation=True)


def test_arxiv_falls_back_to_oai_when_the_api_answers_429(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    harvest = oai_get(calls)

    def get(url: str, headers: dict[str, str] | None = None,
            fail_on_truncation: bool = False) -> bytes:
        if url.startswith(feeds.ARXIV_API):
            raise requests.HTTPError("429 Client Error: Rate exceeded.")
        return harvest(url)

    monkeypatch.setattr(feeds, "http_get", get)
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    # The fixture's papers are from December 2026; on the real clock they leave the fallback window.
    on_the_day = functools.partial(feeds.fetch_arxiv_fallback, now=datetime(2026, 12, 5, tzinfo=timezone.utc))
    monkeypatch.setattr(feeds, "fetch_arxiv_fallback", on_the_day)
    items = feeds.fetch_arxiv({"name": "a", "query": CODING_QUERY, "max_results": 25})
    assert [i["extra"]["arxiv_id"] for i in items] == ["2612.04000v1", "2612.03311v2"]
    assert all(i["extra"]["retrieved_via"] == "oai-pmh" for i in items)


def test_arxiv_fallback_returns_only_max_results_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feeds, "http_get", oai_get([]))
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    items = feeds.fetch_arxiv_fallback({"query": CODING_QUERY, "max_results": 1}, now=now)
    assert [i["url"] for i in items] == ["https://arxiv.org/pdf/2612.04000v1"]


def test_arxiv_fallback_refuses_an_unsupported_query_before_harvesting(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_harvest(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("harvested")

    monkeypatch.setattr(feeds, "harvest_arxiv_oai", no_harvest)
    with pytest.raises(ValueError, match="abs:agent"):
        feeds.fetch_arxiv_fallback({"query": "abs:agent"})


def test_arxiv_does_not_harvest_when_the_api_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_harvest(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("harvested")

    monkeypatch.setattr(feeds, "http_get", lambda url, headers=None: ARXIV)
    monkeypatch.setattr(feeds, "harvest_arxiv_oai", no_harvest)
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    items = feeds.fetch_arxiv({"name": "a", "query": CODING_QUERY})
    assert [i["url"] for i in items] == ["https://arxiv.org/pdf/2604.25850v1"]



###############################################################################
# Index sources: exclusions, moved-prefix aliases, empty parses
###############################################################################

MOVED_INDEX = b"""<html><body>
<a href="/research/team/alignment">Alignment team</a>
<a href="/research/building-effective-agents">Building effective agents</a>
<a href="/research/writing-tools-for-agents">Writing tools</a>
</body></html>"""
MOVED_SOURCE = {"name": "eng", "kind": "index", "url": "https://www.anthropic.com/engineering",
                "prefix": "/research/", "exclude": ["/research/team/"], "aliases": ["/engineering/"]}


def index_item(url: str) -> feeds.FeedItem:
    return feeds.FeedItem(url=url, title="", summary="", published="", author="", extra={})


def test_index_exclude_drops_links_under_an_excluded_prefix() -> None:
    items = feeds.parse_index(MOVED_INDEX, MOVED_SOURCE["url"], "/research/", ["/research/team/"])
    assert [i["url"] for i in items] == ["https://www.anthropic.com/research/building-effective-agents",
                                         "https://www.anthropic.com/research/writing-tools-for-agents"]


def test_index_item_stored_under_an_alias_is_dropped() -> None:
    known = {feeds.stable_id("https://www.anthropic.com/engineering/building-effective-agents")}
    item = index_item("https://www.anthropic.com/research/building-effective-agents")
    assert feeds.drop_stored_aliases([item], MOVED_SOURCE, known) == []


def test_index_item_with_no_stored_alias_is_kept() -> None:
    known = {feeds.stable_id("https://www.anthropic.com/engineering/building-effective-agents")}
    item = index_item("https://www.anthropic.com/research/writing-tools-for-agents")
    assert feeds.drop_stored_aliases([item], MOVED_SOURCE, known) == [item]


def test_driver_does_not_store_again_an_index_item_stored_under_an_alias(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def moved_page(url: str, headers: dict[str, str] | None = None) -> bytes:
        return MOVED_INDEX

    monkeypatch.setattr(feeds, "http_get", moved_page)
    known = {feeds.stable_id("https://www.anthropic.com/engineering/building-effective-agents")}
    saved: list = []
    counts = feeds.fetch_sources(tmp_path, [MOVED_SOURCE], known, on_records=saved.extend)
    assert [r["links"][0]["expanded_url"] for r in saved] == [
        "https://www.anthropic.com/research/writing-tools-for-agents"]
    assert counts["eng"] == {"items": 1, "new": 1}


def test_source_that_parses_to_nothing_warns_and_is_flagged_empty(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def nothing(source: dict) -> list[feeds.FeedItem]:
        return []

    monkeypatch.setattr(feeds, "fetch_index", nothing)
    with caplog.at_level(logging.WARNING, logger="x_bookmarks.feeds"):
        counts = feeds.fetch_sources(tmp_path, [MOVED_SOURCE], set())
    assert counts["eng"] == {"items": 0, "new": 0, "empty": 1}
    assert "eng returned nothing to parse" in caplog.text


def test_source_with_only_items_older_than_the_window_does_not_warn(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def old_items(source: dict) -> list[feeds.FeedItem]:
        return [feeds.FeedItem(url="https://e/old", title="", summary="",
                               published="2001-01-01T00:00:00Z", author="", extra={})]

    monkeypatch.setattr(feeds, "fetch_rss", old_items)
    with caplog.at_level(logging.WARNING, logger="x_bookmarks.feeds"):
        counts = feeds.fetch_sources(tmp_path, [{"name": "old", "kind": "rss", "url": "u"}], set())
    assert counts["old"] == {"items": 0, "new": 0}
    assert "nothing to parse" not in caplog.text


###############################################################################
# arXiv revisions
###############################################################################


def arxiv_item(version: str) -> feeds.FeedItem:
    return feeds.FeedItem(url=f"https://arxiv.org/pdf/{version}", title="Paper", summary="Abstract",
                          published="2026-11-01T00:00:00Z", author="A", extra={"arxiv_id": version})


def store_versions(root: Path, monkeypatch: pytest.MonkeyPatch, versions: list[str]) -> None:
    """Run the driver once per version, as weekly runs would meet them."""
    source = {"name": "papers", "kind": "arxiv", "query": "q", "since_days": 100_000}
    for version in versions:
        def fetched(source: dict, version: str = version) -> list[feeds.FeedItem]:
            return [arxiv_item(version)]

        monkeypatch.setattr(feeds, "fetch_arxiv", fetched)
        feeds.fetch_sources(root, [source], store.known_ids(root),
                            on_records=functools.partial(store.save_records, root))


def test_a_revised_paper_joins_the_record_of_its_first_version(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_versions(tmp_path, monkeypatch, ["2611.00001v1", "2611.00001v2", "2611.00001v3"])
    assert len(store.known_ids(tmp_path)) == 1


def test_a_revised_paper_keeps_a_link_to_each_version(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_versions(tmp_path, monkeypatch, ["2611.00001v1", "2611.00001v2"])
    record = next(store.iter_records(tmp_path))
    assert [link["expanded_url"][-2:] for link in record["links"]] == ["v2", "v1"]


def test_a_version_stored_on_its_own_stays_on_its_own() -> None:
    known = {feeds.stable_id(f"https://arxiv.org/pdf/2611.00001v{n}") for n in (1, 2)}
    assert feeds.arxiv_record_id(arxiv_item("2611.00001v2"), known) is None


def test_a_paper_never_stored_gets_its_own_record() -> None:
    assert feeds.arxiv_record_id(arxiv_item("2611.00001v2"), set()) is None
