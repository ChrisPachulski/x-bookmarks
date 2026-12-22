"""Property tests for the store's merge: the hard invariants, over random records.

The example tests in test_store.py pin known cases. These generate pairs of
records (a stored copy and an incoming one) and check that no pair breaks the
append-only guarantee. Thread posts are generated in id order, the order
records.assemble_thread always produces.
"""

from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from x_bookmarks.records import link_identity
from x_bookmarks.store import merge_record

###############################################################################
# Generators
###############################################################################

PAIRS = settings(max_examples=200, database=None, deadline=None,
                 suppress_health_check=list(HealthCheck))
TEXT = st.text(alphabet="ab ", max_size=30)
STATUS = st.sampled_from(["verified", "unresolved", "blocked", "inferred", "pending"])
SHORT_URLS = ["https://t.co/a", "https://t.co/b", "https://t.co/c"]
POST_IDS = ["100", "101", "102"]


def link(short_url: str) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({
        "short_url": st.just(short_url),
        "expanded_url": st.sampled_from(["https://example.com/x", "https://example.org/final"]),
        "display_url": st.just(""), "kind": st.just("article"), "status": STATUS,
        "reason": st.just("r"), "title": st.just(""), "text": TEXT,
    })


def links() -> st.SearchStrategy[list[dict[str, Any]]]:
    keys = st.lists(st.sampled_from(SHORT_URLS), unique=True, max_size=3)
    return keys.flatmap(lambda chosen: st.tuples(*[link(key) for key in chosen]).map(list))


def media_item(media_key: str) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({
        "media_key": st.just(media_key), "kind": st.sampled_from(["photo", "video"]),
        "url": st.sampled_from(["", "https://video.example/x.mp4"]),
        "preview_image_url": st.just("https://img.example/p.jpg"),
        "duration_ms": st.none(), "reason": st.just(""),
    }).flatmap(lambda item: st.one_of(st.just(item), reading().map(lambda read: {**item, **read})))


def reading() -> st.SearchStrategy[dict[str, Any]]:
    """What media.with_text adds to an entry; only a settled reading holds text."""
    empty = st.sampled_from(["blocked", "unresolved"]).map(lambda status: ("", status))
    filled = st.tuples(st.text(alphabet="ab", min_size=1, max_size=30),
                       st.sampled_from(["verified", "inferred"]))
    return st.tuples(st.one_of(empty, filled), st.integers(1, 5)).map(lambda drawn: {
        "text": drawn[0][0], "text_status": drawn[0][1], "text_reason": drawn[0][1],
        "text_by": "reader", "text_attempts": drawn[1], "text_attempted_at": "2026-12-22T00:00:00Z",
    })


def media() -> st.SearchStrategy[list[dict[str, Any]]]:
    keys = st.lists(st.sampled_from(["m1", "m2"]), unique=True, max_size=2)
    return keys.flatmap(lambda chosen: st.tuples(*[media_item(key) for key in chosen]).map(list))


def post(post_id: str) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({
        "id": st.just(post_id), "text": TEXT, "created_at": st.just("2026-01-01T00:00:00Z"),
    })


def thread() -> st.SearchStrategy[dict[str, Any] | None]:
    ids = st.lists(st.sampled_from(POST_IDS), unique=True, max_size=3).map(sorted)
    posts = ids.flatmap(lambda chosen: st.tuples(*[post(post_id) for post_id in chosen]).map(list))
    return st.one_of(st.none(), st.fixed_dictionaries({
        "conversation_id": st.just("100"), "status": STATUS, "reason": st.just("r"), "posts": posts,
    }))


def quoted(post_id: str) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({
        "type": st.just("quoted"), "id": st.just(post_id), "text": TEXT,
        "author_username": st.sampled_from(["", "other"]),
    })


def referenced() -> st.SearchStrategy[list[dict[str, Any]]]:
    keys = st.lists(st.sampled_from(["7", "8"]), unique=True, max_size=2)
    return keys.flatmap(lambda chosen: st.tuples(*[quoted(key) for key in chosen]).map(list))


def record() -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({
        "id": st.just("100"), "text": TEXT, "source": st.just("x_api_v2_bookmarks"),
        "links": links(), "media": media(), "thread": thread(), "referenced": referenced(),
        "article": st.fixed_dictionaries({"title": st.sampled_from(["", "T"]), "text": TEXT}),
        "author": st.fixed_dictionaries({"username": st.sampled_from(["", "writer"])}),
        "created_at": st.sampled_from(["2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z"]),
        "resolve_status": STATUS,
    })


def by_identity(found: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {link_identity(item): item for item in found}


###############################################################################
# Links
###############################################################################


@PAIRS
@given(record(), record())
def test_merge_never_loses_a_link(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    merged = by_identity(merge_record(stored, incoming)["links"])
    assert set(by_identity(stored["links"])) | set(by_identity(incoming["links"])) <= set(merged)


@PAIRS
@given(record(), record())
def test_merge_never_blanks_stored_link_text(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    merged = by_identity(merge_record(stored, incoming)["links"])
    for key, old in by_identity(stored["links"]).items():
        if old["text"]:
            assert merged[key]["text"], (old, merged[key])


@PAIRS
@given(record(), record())
def test_merge_never_shortens_verified_link_text(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    merged = by_identity(merge_record(stored, incoming)["links"])
    for key, old in by_identity(stored["links"]).items():
        if old["status"] == "verified" and old["text"]:
            assert len(merged[key]["text"]) >= len(old["text"]), (old, merged[key])


@PAIRS
@given(record(), record())
def test_merge_never_downgrades_a_verified_link(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    merged = by_identity(merge_record(stored, incoming)["links"])
    for key, old in by_identity(stored["links"]).items():
        if old["status"] == "verified" and old["text"]:
            assert merged[key]["status"] == "verified", (old, merged[key])


@PAIRS
@given(record(), record())
def test_verified_text_survives_a_merge_in_either_direction(
    one: dict[str, Any], two: dict[str, Any],
) -> None:
    # Two machines each hold a copy and import the other's.
    for merged in (merge_record(one, two), merge_record(two, one)):
        found = by_identity(merged["links"])
        for side in (one, two):
            for key, old in by_identity(side["links"]).items():
                if old["status"] == "verified" and old["text"]:
                    assert found[key]["text"], (old, found[key])


###############################################################################
# Threads and media
###############################################################################


@PAIRS
@given(record(), record())
def test_merge_never_drops_or_shortens_a_thread_post(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    merged = merge_record(stored, incoming).get("thread") or {}
    found = {item["id"]: item for item in merged.get("posts") or []}
    for side in (stored, incoming):
        for item in ((side.get("thread") or {}).get("posts") or []):
            assert item["id"] in found, item
            assert len(found[item["id"]]["text"]) >= len(item["text"]), (item, found[item["id"]])


@PAIRS
@given(record(), record())
def test_merge_never_loses_a_playable_media_url(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    found = {item["media_key"]: item for item in merge_record(stored, incoming)["media"]}
    for item in stored["media"]:
        assert item["media_key"] in found, item
        if item["url"]:
            assert found[item["media_key"]]["url"], (item, found[item["media_key"]])


@PAIRS
@given(record(), record())
def test_merge_never_loses_words_read_from_media(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    for merged in (merge_record(stored, incoming), merge_record(incoming, stored)):
        found = {item["media_key"]: item for item in merged["media"]}
        for item in (*stored["media"], *incoming["media"]):
            if item.get("text"):
                assert found[item["media_key"]]["text"], (item, found[item["media_key"]])
                assert found[item["media_key"]]["text_status"] in ("verified", "inferred")


@PAIRS
@given(record(), record())
def test_a_merged_reading_comes_whole_from_one_copy(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    sides = [item for side in (stored, incoming) for item in side["media"]]
    for item in merge_record(stored, incoming)["media"]:
        if item.get("text_status"):
            assert any(all(item[key] == side.get(key) for key in ("text", "text_status", "text_reason"))
                       for side in sides if side["media_key"] == item["media_key"]), item


###############################################################################
# The record's own content
###############################################################################


@PAIRS
@given(record(), record())
def test_merge_never_shortens_the_post_or_its_article(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    merged = merge_record(stored, incoming)
    assert len(merged["text"]) >= len(stored["text"])
    assert len(merged["article"]["text"]) >= len(stored["article"]["text"])


@PAIRS
@given(record(), record())
def test_merge_never_drops_or_shortens_a_quoted_post(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    found = {item["id"]: item for item in merge_record(stored, incoming)["referenced"]}
    for item in stored["referenced"]:
        assert len(found[item["id"]]["text"]) >= len(item["text"]), (item, found[item["id"]])


@PAIRS
@given(record(), record())
def test_merge_never_blanks_an_author_or_moves_a_date_later(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    merged = merge_record(stored, incoming)
    assert merged["author"]["username"] or not stored["author"]["username"]
    assert merged["created_at"] <= stored["created_at"]


###############################################################################
# Idempotence
###############################################################################


@PAIRS
@given(record(), record())
def test_merging_the_same_fetch_twice_changes_nothing(stored: dict[str, Any], incoming: dict[str, Any]) -> None:
    once = merge_record(stored, incoming)
    assert merge_record(once, incoming) == once
