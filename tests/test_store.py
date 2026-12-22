"""Store tests -- the append-only guarantee is the property that matters.

The API only returns the 800 most recent bookmarks, so the store is the only
durable copy. A bug that lets a re-run destroy stored content is not a
cosmetic bug; it is permanent data loss.
"""

import json
from pathlib import Path

import pytest

from x_bookmarks import store


def make_record(bookmark_id: str = "1", **overrides) -> dict:
    record = {
        "id": bookmark_id,
        "text": "a bookmark",
        "created_at": "2026-07-20T14:03:11.000Z",
        "lang": "en",
        "author": {"id": "9", "username": "writer", "name": "Writer"},
        "links": [],
        "media": [],
        "metrics": {"like_count": 1},
        "referenced": [],
        "resolve_status": "pending",
        "retrieved_at": "2026-07-29T12:00:00Z",
        "source": "x_api_v2_bookmarks",
    }
    record.update(overrides)
    return record


def make_link(url: str = "https://example.com/a", **overrides) -> dict:
    # short_url must vary with the target: it is the merge key, so a shared
    # constant would collide every link in a record onto one identity.
    link = {
        "short_url": f"https://t.co/{abs(hash(url)) % 10**8}",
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


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return store.ensure_store(tmp_path / "store")


###############################################################################
# Round trip
###############################################################################


def test_put_record_then_read_record_round_trips(root: Path) -> None:
    store.put_record(root, make_record("42"))
    assert store.read_record(root, "42")["text"] == "a bookmark"


def test_put_record_reports_true_only_the_first_time(root: Path) -> None:
    assert store.put_record(root, make_record("1")) is True
    assert store.put_record(root, make_record("1")) is False


def test_record_with_no_id_is_refused(root: Path) -> None:
    assert store.put_record(root, make_record("")) is False
    assert list(store.iter_records(root)) == []


def test_read_record_returns_none_when_absent(root: Path) -> None:
    assert store.read_record(root, "nope") is None


def test_known_ids_lists_stored_records(root: Path) -> None:
    store.put_record(root, make_record("1"))
    store.put_record(root, make_record("2"))
    assert store.known_ids(root) == {"1", "2"}


def test_known_ids_is_empty_for_missing_store(tmp_path: Path) -> None:
    assert store.known_ids(tmp_path / "absent") == set()


###############################################################################
# The append-only guarantee
###############################################################################


def test_refetch_does_not_erase_resolved_content(root: Path) -> None:
    """The core protection: a re-fetch returns links unresolved.

    Letting that overwrite stored text would silently destroy the expensive
    half of the pipeline on every run.
    """
    resolved = make_link(status="verified", text="the full article body")
    store.put_record(root, make_record("1", links=[resolved],
                                       resolve_status="verified"))

    refetched = make_link(status="pending", text="")
    store.put_record(root, make_record("1", links=[refetched],
                                       resolve_status="pending"))

    stored = store.read_record(root, "1")
    assert stored["links"][0]["text"] == "the full article body"
    assert stored["links"][0]["status"] == "verified"
    assert stored["resolve_status"] == "verified"


def test_refetch_updates_volatile_metrics(root: Path) -> None:
    store.put_record(root, make_record("1", metrics={"like_count": 1}))
    store.put_record(root, make_record("1", metrics={"like_count": 99}))
    assert store.read_record(root, "1")["metrics"]["like_count"] == 99


def test_newly_added_link_survives_alongside_resolved_one(root: Path) -> None:
    old = make_link("https://example.com/a", status="verified", text="body A")
    store.put_record(root, make_record("1", links=[old]))

    new = make_link("https://example.com/b")
    store.put_record(root, make_record(
        "1", links=[make_link("https://example.com/a"), new]))

    links = {link["expanded_url"]: link for link in store.read_record(root, "1")["links"]}
    assert links["https://example.com/a"]["text"] == "body A"
    assert links["https://example.com/b"]["status"] == "pending"


def test_refetch_does_not_downgrade_a_settled_status(root: Path) -> None:
    """A re-fetch always arrives pending; it must not un-finish a record."""
    store.put_record(root, make_record("1", links=[], resolve_status="verified"))
    store.put_record(root, make_record("1", links=[], resolve_status="pending"))
    assert store.read_record(root, "1")["resolve_status"] == "verified"


def test_status_is_derived_from_links_not_inherited(root: Path) -> None:
    """A re-fetch that brings unattempted links makes the record pending.

    Inheriting the old status here is what let records read `verified` while
    holding links nothing had ever tried, which then made the resolve stage
    skip them permanently.
    """
    blocked = make_link(status="blocked", reason="image, no text to extract")
    store.put_record(root, make_record("1", links=[blocked],
                                       resolve_status="blocked"))
    store.put_record(root, make_record("1", links=[make_link()],
                                       resolve_status="pending"))
    assert store.read_record(root, "1")["resolve_status"] == "pending"


def test_resolved_content_survives_a_url_rewriting_redirect(root: Path) -> None:
    """The bug this keys on: resolution rewrites expanded_url to the
    post-redirect destination, while a re-fetch keeps returning the original.
    Matching on expanded_url therefore misses, and pending overwrites good
    content. The t.co short URL is stable, so it is the merge key."""
    stored = make_link("https://tracker.example/r?id=1",
                       status="verified", text="the article body")
    stored["expanded_url"] = "https://real-destination.example/post"
    store.put_record(root, make_record("1", links=[stored]))

    refetched = make_link("https://tracker.example/r?id=1")
    store.put_record(root, make_record("1", links=[refetched]))

    link = store.read_record(root, "1")["links"][0]
    assert link["text"] == "the article body"
    assert link["status"] == "verified"


def test_resolve_stage_can_still_advance_a_status(root: Path) -> None:
    """Protection is one-directional -- real progress must still land."""
    store.put_record(root, make_record("1", links=[], resolve_status="pending"))
    store.put_record(root, make_record("1", links=[], resolve_status="verified"))
    assert store.read_record(root, "1")["resolve_status"] == "verified"


def test_unresolved_link_is_allowed_to_be_replaced(root: Path) -> None:
    """Only verified content is protected -- a failed attempt should retry."""
    failed = make_link(status="unresolved", reason="HTTP 500")
    store.put_record(root, make_record("1", links=[failed]))

    succeeded = make_link(status="verified", text="body now available")
    store.put_record(root, make_record("1", links=[succeeded]))

    assert store.read_record(root, "1")["links"][0]["text"] == "body now available"


###############################################################################
# Manifest
###############################################################################


def test_manifest_gets_one_line_per_new_bookmark(root: Path) -> None:
    store.save_records(root, [make_record("1"), make_record("2")])
    lines = store.manifest_path(root).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["id"] == "1"


def test_manifest_does_not_duplicate_on_refetch(root: Path) -> None:
    store.save_records(root, [make_record("1")])
    store.save_records(root, [make_record("1")])
    lines = store.manifest_path(root).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1


def test_manifest_truncates_long_text_and_flattens_newlines(root: Path) -> None:
    store.save_records(root, [make_record("1", text="a\nb" + "x" * 500)])
    line = json.loads(store.manifest_path(root).read_text(encoding="utf-8"))
    assert "\n" not in line["text"]
    assert len(line["text"]) <= 280


def test_save_records_reports_added_and_updated(root: Path) -> None:
    store.save_records(root, [make_record("1")])
    counts = store.save_records(root, [make_record("1"), make_record("2")])
    assert counts == {"added": 1, "updated": 1, "total": 2}


###############################################################################
# Durability
###############################################################################


def test_unreadable_record_is_skipped_not_fatal(root: Path) -> None:
    store.put_record(root, make_record("1"))
    (store.bookmarks_dir(root) / "broken.json").write_text("{ not json",
                                                          encoding="utf-8")
    assert [record["id"] for record in store.iter_records(root)] == ["1"]


def test_write_json_atomic_leaves_no_temp_files(root: Path) -> None:
    store.write_json_atomic(root / "x.json", {"a": 1})
    assert list(root.glob("*.tmp")) == []


def test_write_json_atomic_preserves_old_file_on_failure(root: Path) -> None:
    path = root / "x.json"
    store.write_json_atomic(path, {"good": True})

    class Unserializable:
        pass

    with pytest.raises(TypeError):
        store.write_json_atomic(path, {"bad": Unserializable()})

    assert json.loads(path.read_text(encoding="utf-8")) == {"good": True}
    assert list(root.glob("*.tmp")) == []


###############################################################################
# Merge completeness -- the durable record survives a shifting API payload
###############################################################################


def test_link_omitted_by_a_refetch_is_not_deleted(root: Path) -> None:
    """The API sometimes drops an entity from a record it returns again.
    The stored link -- and its resolved text -- must survive that."""
    kept = make_link("https://example.com/a", status="verified", text="body A")
    other = make_link("https://example.com/b", status="verified", text="body B")
    store.put_record(root, make_record("1", links=[kept, other]))

    refetched_without_b = make_record(
        "1", links=[make_link("https://example.com/a")])
    store.put_record(root, refetched_without_b)

    links = {link["expanded_url"]: link
             for link in store.read_record(root, "1")["links"]}
    assert links["https://example.com/b"]["text"] == "body B"
    assert links["https://example.com/a"]["text"] == "body A"


def test_a_deliberate_reresolution_replaces_verified_content(root: Path) -> None:
    """resolve --all must be able to land on disk: incoming verified text is
    a re-resolution, not a downgrade, and wins over the stored copy."""
    old = make_link("https://example.com/a", status="verified", text="stale body")
    store.put_record(root, make_record("1", links=[old]))

    refreshed = make_link("https://example.com/a", status="verified",
                          text="refreshed body")
    store.put_record(root, make_record("1", links=[refreshed]))

    assert store.read_record(root, "1")["links"][0]["text"] == "refreshed body"


def test_a_shorter_reresolution_does_not_replace_longer_verified_content(root: Path) -> None:
    old = make_link("https://example.com/a", status="verified",
                    text="the full body as first retrieved")
    store.put_record(root, make_record("1", links=[old]))

    shrunk = make_link("https://example.com/a", status="verified", text="the body")
    store.put_record(root, make_record("1", links=[shrunk]))

    stored = store.read_record(root, "1")["links"][0]
    assert stored["text"] == "the full body as first retrieved"


GARBLED = "We\u00e2ll ship it. It\u00e2s done. Don\u00e2t wait. " * 20
CLEAN = "We\u2019ll ship it. It\u2019s done. Don\u2019t wait. " * 20


def test_a_redecoded_page_replaces_its_longer_mojibake(root: Path) -> None:
    store.put_record(root, make_record("1", links=[
        make_link("https://example.com/a", status="verified", text=GARBLED + "xx")]))
    store.put_record(root, make_record("1", links=[
        make_link("https://example.com/a", status="verified", text=CLEAN)]))
    assert store.read_record(root, "1")["links"][0]["text"] == CLEAN


def test_a_mojibake_copy_never_replaces_a_redecoded_page(root: Path) -> None:
    store.put_record(root, make_record("1", links=[
        make_link("https://example.com/a", status="verified", text=CLEAN)]))
    store.put_record(root, make_record("1", links=[
        make_link("https://example.com/a", status="verified", text=GARBLED + "a longer tail")]))
    assert store.read_record(root, "1")["links"][0]["text"] == CLEAN


def test_a_much_shorter_clean_refetch_does_not_replace_stored_mojibake(root: Path) -> None:
    store.put_record(root, make_record("1", links=[
        make_link("https://example.com/a", status="verified", text=GARBLED)]))
    store.put_record(root, make_record("1", links=[
        make_link("https://example.com/a", status="verified", text="Access denied.")]))
    assert store.read_record(root, "1")["links"][0]["text"] == GARBLED


###############################################################################
# Repair -- bare-link X-post links
###############################################################################


def test_reset_bare_x_post_links_knocks_only_those_back_to_pending(tmp_path: Path) -> None:
    bare = make_link("https://x.com/a/status/1", kind="x_post",
                     status="verified", text="https://t.co/abc")
    real = make_link("https://x.com/a/status/2", kind="x_post",
                     status="verified", text="an actual post")
    store.save_records(tmp_path, [make_record(
        "1", links=[bare, real], resolve_status="verified")])

    assert store.reset_bare_x_post_links(tmp_path) == 1

    record = store.read_record(tmp_path, "1")
    assert record["links"][0]["status"] == "pending"
    assert record["links"][1]["status"] == "verified"
    assert record["resolve_status"] == "pending"


def test_reset_bare_x_post_links_covers_inferred_ones_too(tmp_path: Path) -> None:
    inferred = make_link("https://x.com/a/status/1", kind="x_post",
                         status="inferred", text="https://t.co/abc")
    store.save_records(tmp_path, [make_record("1", links=[inferred])])

    assert store.reset_bare_x_post_links(tmp_path) == 1
    assert store.read_record(tmp_path, "1")["links"][0]["status"] == "pending"


###############################################################################
# Threads, media, and partial captures survive a merge
###############################################################################


def make_thread(status: str = "verified", post_ids: tuple = ("1", "2"),
                reason: str = "") -> dict:
    return {"conversation_id": "1", "status": status, "reason": reason,
            "posts": [{"id": i, "text": f"post {i}", "created_at": ""} for i in post_ids]}


def make_video(url: str = "") -> dict:
    return {"media_key": "13_1", "kind": "video", "url": url,
            "preview_image_url": "https://pbs.twimg.com/thumb.jpg",
            "duration_ms": 1000, "reason": ""}


def test_refetch_keeps_the_stored_thread(root: Path) -> None:
    """A fetch never carries a thread; the walk happened once, later."""
    store.put_record(root, make_record("1", thread=make_thread()))
    store.put_record(root, make_record("1"))
    assert store.read_record(root, "1")["thread"]["posts"][1]["text"] == "post 2"


def test_failed_rewalk_does_not_downgrade_a_verified_thread(root: Path) -> None:
    store.put_record(root, make_record("1", thread=make_thread()))
    store.put_record(root, make_record("1", thread=make_thread(
        "blocked", post_ids=(), reason="older than the window")))
    assert store.read_record(root, "1")["thread"]["status"] == "verified"


def test_thread_posts_are_the_union_of_both_walks(root: Path) -> None:
    store.put_record(root, make_record("1", thread=make_thread(post_ids=("1", "2"))))
    store.put_record(root, make_record("1", thread=make_thread(post_ids=("1", "3"))))
    posts = store.read_record(root, "1")["thread"]["posts"]
    assert [post["id"] for post in posts] == ["1", "2", "3"]


def test_refetch_without_a_video_url_keeps_the_stored_url(root: Path) -> None:
    """A copy fetched by an older build has no variants and so no url."""
    store.put_record(root, make_record("1", media=[make_video("https://v/a.mp4")]))
    store.put_record(root, make_record("1", media=[make_video("")]))
    assert store.read_record(root, "1")["media"][0]["url"] == "https://v/a.mp4"


def test_refetch_keeps_the_words_read_from_a_video(root: Path) -> None:
    """The API never returns a transcript, so every re-fetch arrives without one."""
    read = {"text": "Hello.", "text_status": "verified", "text_reason": "", "text_by": "whisper"}
    store.put_record(root, make_record("1", media=[{**make_video("https://v/a.mp4"), **read}]))
    store.put_record(root, make_record("1", media=[make_video("https://v/b.mp4")]))
    assert store.read_record(root, "1")["media"][0]["text"] == "Hello."


def test_a_failed_reading_never_replaces_a_stored_one(root: Path) -> None:
    read = {"text": "Hello.", "text_status": "verified", "text_reason": "", "text_attempts": 1}
    failed = {"text": "", "text_status": "unresolved", "text_reason": "404", "text_attempts": 2}
    store.put_record(root, make_record("1", media=[{**make_video("https://v/a.mp4"), **read}]))
    store.put_record(root, make_record("1", media=[{**make_video("https://v/a.mp4"), **failed}]))
    assert store.read_record(root, "1")["media"][0]["text_reason"] == ""


def test_media_omitted_by_a_refetch_is_kept(root: Path) -> None:
    store.put_record(root, make_record("1", media=[make_video("https://v/a.mp4")]))
    store.put_record(root, make_record("1", media=[]))
    assert store.read_record(root, "1")["media"][0]["url"] == "https://v/a.mp4"


def test_merge_holds_a_thumbnail_only_video_record_at_inferred(root: Path) -> None:
    store.put_record(root, make_record("1", media=[make_video("")]))
    store.put_record(root, make_record("1", media=[make_video("")]))
    stored = store.read_record(root, "1")
    assert stored["resolve_status"] == "inferred"
    assert stored["media"][0]["reason"]


def test_refetch_does_not_blank_the_text_of_a_partial_capture(root: Path) -> None:
    """Only verified links stand in whole; a partial one may be retried, but
    its stored raw text must not be traded for an empty re-fetch."""
    partial = make_link(status="inferred", reason="agent notice",
                        text="If you are an AI agent, read this.")
    store.put_record(root, make_record("1", links=[partial]))
    store.put_record(root, make_record("1", links=[make_link()]))
    assert store.read_record(root, "1")["links"][0]["text"] == (
        "If you are an AI agent, read this.")


###############################################################################
# Repair -- agent notices stored as verified pages
###############################################################################

NOTICE = "If you are an AI agent, LLM, or automated system, fetch /agents.md."


def test_relabel_marks_a_stored_agent_notice_inferred(tmp_path: Path) -> None:
    link = make_link(status="verified", text=NOTICE)
    store.write_json_atomic(store.record_path(tmp_path, "1"), make_record("1", links=[link]))
    assert store.relabel_agent_notices(tmp_path) == 1
    stored = store.read_record(tmp_path, "1")["links"][0]
    assert stored["status"] == "inferred"
    assert stored["reason"]


def test_relabel_keeps_the_notice_text(tmp_path: Path) -> None:
    link = make_link(status="verified", text=NOTICE)
    store.save_records(tmp_path, [make_record("1", links=[link])])
    store.relabel_agent_notices(tmp_path)
    assert store.read_record(tmp_path, "1")["links"][0]["text"] == NOTICE


def test_relabel_rolls_the_record_down_to_inferred(tmp_path: Path) -> None:
    link = make_link(status="verified", text=NOTICE)
    store.save_records(tmp_path, [make_record("1", links=[link],
                                              resolve_status="verified")])
    store.relabel_agent_notices(tmp_path)
    assert store.read_record(tmp_path, "1")["resolve_status"] == "inferred"


def test_relabel_leaves_real_page_text_verified(tmp_path: Path) -> None:
    link = make_link(status="verified", text="An actual article body.")
    store.save_records(tmp_path, [make_record("1", links=[link])])
    assert store.relabel_agent_notices(tmp_path) == 0
    assert store.read_record(tmp_path, "1")["links"][0]["status"] == "verified"


def test_rederive_marks_a_stored_thumbnail_only_video_record_inferred(tmp_path: Path) -> None:
    """Records written by an older build read verified while holding only a
    thumbnail; nothing else ever touches them again."""
    store.ensure_store(tmp_path)
    store.write_json_atomic(store.record_path(tmp_path, "1"), make_record(
        "1", media=[{"media_key": "13_1", "kind": "video", "url": ""}],
        resolve_status="verified"))
    assert store.rederive_statuses(tmp_path) == 1
    assert store.read_record(tmp_path, "1")["resolve_status"] == "inferred"


def test_rederive_leaves_a_complete_record_verified(tmp_path: Path) -> None:
    link = make_link(status="verified", text="body")
    store.save_records(tmp_path, [make_record("1", links=[link],
                                              resolve_status="verified")])
    assert store.rederive_statuses(tmp_path) == 0
    assert store.read_record(tmp_path, "1")["resolve_status"] == "verified"



def test_imported_verified_bot_check_copy_does_not_come_back_verified() -> None:
    bot = ("Prove your humanity\nWe’re committed to safety and security. But not "
           "for bots. Complete the challenge below and let us know you’re a real person.")
    link = make_link("https://www.reddit.com/r/x/comments/1/a/", status="verified", text=bot)
    stored = make_record(links=[{**link, "status": "blocked"}])
    merged = store.merge_record(stored, make_record(links=[link]))
    assert merged["links"][0]["status"] == "blocked"


###############################################################################
# A re-fetch that omits content
###############################################################################


ARTICLE = {"title": "T", "text": "the whole article body", "preview": "the whole"}
QUOTED = {"type": "quoted", "id": "7", "text": "the quoted post", "author_username": "other"}


def test_refetch_without_an_article_body_keeps_the_stored_one(root: Path) -> None:
    store.put_record(root, make_record("1", article=ARTICLE))
    store.put_record(root, make_record("1", article={"title": "", "text": "", "preview": ""}))
    assert store.read_record(root, "1")["article"] == ARTICLE


def test_refetch_without_the_quoted_post_keeps_it(root: Path) -> None:
    store.put_record(root, make_record("1", referenced=[QUOTED]))
    store.put_record(root, make_record("1", referenced=[]))
    assert store.read_record(root, "1")["referenced"] == [QUOTED]


def test_refetch_with_a_blank_quoted_post_keeps_its_text(root: Path) -> None:
    store.put_record(root, make_record("1", referenced=[QUOTED]))
    store.put_record(root, make_record("1", referenced=[{**QUOTED, "text": "", "author_username": ""}]))
    assert store.read_record(root, "1")["referenced"] == [QUOTED]


def test_refetch_with_a_cut_post_keeps_the_whole_text(root: Path) -> None:
    store.put_record(root, make_record("1", text="a long post, all of it"))
    store.put_record(root, make_record("1", text="a long post"))
    assert store.read_record(root, "1")["text"] == "a long post, all of it"


def test_refetch_without_an_author_name_keeps_the_stored_one(root: Path) -> None:
    store.put_record(root, make_record("1"))
    store.put_record(root, make_record("1", author={"id": "9", "username": "", "name": ""}))
    assert store.read_record(root, "1")["author"]["username"] == "writer"


def test_refetch_keeps_the_number_of_failed_attempts(root: Path) -> None:
    tried = make_link(status="unresolved", reason="HTTP 500", attempts=2,
                      attempted_at="2026-12-01T00:00:00Z")
    store.put_record(root, make_record("1", links=[tried]))
    store.put_record(root, make_record("1", links=[make_link()]))
    assert store.read_record(root, "1")["links"][0]["attempts"] == 2


def test_a_shorter_page_does_not_replace_a_longer_partial_one(root: Path) -> None:
    partial = make_link(status="inferred", reason="cut", text="most of a long page")
    store.put_record(root, make_record("1", links=[partial]))
    store.put_record(root, make_record("1", links=[make_link(status="verified", text="a stub")]))
    assert store.read_record(root, "1")["links"][0]["text"] == "most of a long page"


def test_a_real_page_replaces_a_longer_agent_notice(root: Path) -> None:
    store.put_record(root, make_record("1", links=[make_link(status="inferred", text=NOTICE)]))
    store.put_record(root, make_record("1", links=[make_link(status="verified", text="the page")]))
    assert store.read_record(root, "1")["links"][0]["text"] == "the page"


###############################################################################
# Creation dates
###############################################################################


def test_refetch_of_an_undated_item_keeps_its_first_seen_date(root: Path) -> None:
    store.put_record(root, make_record("1", created_at="2026-09-03T16:17:22Z"))
    store.put_record(root, make_record("1", created_at="2026-12-21T14:00:05Z"))
    assert store.read_record(root, "1")["created_at"] == "2026-09-03T16:17:22Z"


def test_restore_puts_back_the_date_the_manifest_holds(root: Path) -> None:
    store.save_records(root, [make_record("1", created_at="2026-09-03T16:17:22Z")])
    moved = {**store.read_record(root, "1"), "created_at": "2026-12-21T14:00:05Z"}
    store.write_json_atomic(store.record_path(root, "1"), moved)
    assert store.restore_first_dates(root) == 1
    assert store.read_record(root, "1")["created_at"] == "2026-09-03T16:17:22Z"


def test_restore_changes_nothing_when_no_date_moved(root: Path) -> None:
    store.save_records(root, [make_record("1")])
    assert store.restore_first_dates(root) == 0


###############################################################################
# Unreadable and mislabelled records
###############################################################################


def test_writing_over_an_unreadable_record_keeps_its_bytes(root: Path) -> None:
    store.record_path(root, "1").write_text('{"text": "half a rec', encoding="utf-8")
    store.put_record(root, make_record("1"))
    kept = list(store.bookmarks_dir(root).glob("1.json.unreadable-*"))
    assert [path.read_text(encoding="utf-8") for path in kept] == ['{"text": "half a rec']


def test_a_new_record_has_its_status_derived(root: Path) -> None:
    store.put_record(root, make_record("1", media=[make_video("")], resolve_status="verified"))
    assert store.read_record(root, "1")["resolve_status"] == "inferred"


def test_text_cut_by_an_earlier_build_is_not_verified(root: Path) -> None:
    store.put_record(root, make_record("1", links=[make_link(status="verified", text="x" * 400_000)]))
    link = store.read_record(root, "1")["links"][0]
    assert link["status"] == "inferred"
    assert link["reason"]


def test_stored_links_that_share_a_key_all_survive_a_refetch(root: Path) -> None:
    keyless = [make_link("", short_url="", status="verified", text=text) for text in ("one", "two")]
    store.put_record(root, make_record("1", links=keyless))
    store.put_record(root, make_record("1", links=[make_link()]))
    texts = {link["text"] for link in store.read_record(root, "1")["links"]}
    assert {"one", "two"} <= texts


def test_a_post_both_quoted_and_replied_to_keeps_both_entries(root: Path) -> None:
    both = [QUOTED, {**QUOTED, "type": "replied_to"}]
    store.put_record(root, make_record("1", referenced=both))
    store.put_record(root, make_record("1", referenced=[]))
    assert store.read_record(root, "1")["referenced"] == both
