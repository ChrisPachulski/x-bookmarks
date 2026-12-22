"""Append-only disk store for retrieved bookmarks.

The API only ever returns the 800 most recent bookmarks, so this store is the
only durable record beyond that window. Everything here is written to be
non-destructive: a record that has aged out of the API is never removed, and
re-running the pipeline can only ever add or enrich.

Layout:
    store/bookmarks/<id>.json   one self-contained record per bookmark
    store/manifest.jsonl        append-only index, one line per bookmark
"""

import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Iterator

from .records import (
    AGENT_NOTICE_REASON,
    BookmarkRecord,
    derive_status,
    is_agent_notice,
    is_bare_link,
    is_placeholder,
    link_identity,
    mis_decoded_count,
    thread_order,
)

log = logging.getLogger(__name__)

DEFAULT_STORE = Path("store")


###############################################################################
# Paths
###############################################################################


def bookmarks_dir(root: Path) -> Path:
    return root / "bookmarks"


def manifest_path(root: Path) -> Path:
    return root / "manifest.jsonl"


def record_path(root: Path, bookmark_id: str) -> Path:
    return bookmarks_dir(root) / f"{bookmark_id}.json"


def ensure_store(root: Path) -> Path:
    bookmarks_dir(root).mkdir(parents=True, exist_ok=True)
    return root


###############################################################################
# Atomic write
###############################################################################


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON via a temp file and rename.

    A half-written record is worse than a missing one -- the next run would
    treat it as present and never repair it. Rename is atomic within a
    filesystem, so a reader sees either the old file or the complete new one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


###############################################################################
# Reading
###############################################################################


def read_record(root: Path, bookmark_id: str) -> BookmarkRecord | None:
    path = record_path(root, bookmark_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("unreadable record %s: %s", path, exc)
        return None


def known_ids(root: Path) -> set[str]:
    """Every bookmark id already on disk."""
    directory = bookmarks_dir(root)
    if not directory.exists():
        return set()
    return {p.stem for p in directory.glob("*.json")}


def iter_records(root: Path) -> Iterator[BookmarkRecord]:
    """Yield every stored record. The downstream read path."""
    directory = bookmarks_dir(root)
    if not directory.exists():
        return
    for path in sorted(directory.glob("*.json")):
        try:
            yield json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("skipping unreadable record %s: %s", path, exc)


###############################################################################
# Writing -- merge, never truncate
###############################################################################


def merge_record(existing: BookmarkRecord, incoming: BookmarkRecord) -> BookmarkRecord:
    """Combine a stored record with a freshly fetched one.

    Incoming wins for volatile fields (metrics change), but content already on
    disk is never blanked or shortened: a re-fetch returns links unresolved
    and can omit an Article body, a quoted post or an author.
    """
    merged: dict[str, Any] = {**existing, **incoming}
    merged.update({key: value for key, value in existing.items()
                   if value and not incoming.get(key)})
    for key, combine in FIELD_MERGES.items():
        if existing.get(key) and incoming.get(key):
            merged[key] = combine(existing[key], incoming[key])  # type: ignore[literal-required]

    # Keyed on the t.co short URL, not expanded_url: resolution rewrites
    # expanded_url to the post-redirect destination while the API keeps
    # returning the original, so matching on it silently misses and lets a
    # pending re-fetch overwrite content that was already retrieved.
    existing_links = existing.get("links") or []
    incoming_links = incoming.get("links") or []
    # Fullest text last, so it is the copy kept where two links share a key.
    stored_links = {link_identity(link): link for link in
                    sorted(existing_links, key=lambda link: len(link.get("text") or ""))}
    links = [merge_link(stored_links.get(link_identity(link)), link)
             for link in incoming_links]
    # A link the API omits this time is still part of the durable record --
    # dropping it here would delete stored content the window can no longer
    # return.
    incoming_keys = {link_identity(link) for link in incoming_links}
    links.extend(link for link in existing_links if link_identity(link) not in incoming_keys)
    merged["links"] = links
    merged["media"] = merge_media(existing.get("media") or [],
                                  incoming.get("media") or [])
    if existing.get("thread") or incoming.get("thread"):
        merged["thread"] = merge_thread(existing.get("thread"),
                                        incoming.get("thread"))

    # Derived, never inherited. Carrying a status across a merge is how a
    # record ends up marked finished while holding links that were never
    # attempted -- which then makes the resolve stage skip it forever.
    return derive_status(merged)  # type: ignore[return-value]


# A page decoded with the right charset is about 1% shorter than its mojibake;
# a re-fetch shorter than this share of the stored copy has lost content.
REDECODED_MIN_SHARE = 0.9


def keeps_stored_text(stored: str, incoming: str) -> bool:
    """True when a verified re-resolution must not replace the stored text."""
    # Shorter means lost content, except the same page re-decoded: fewer marks,
    # nearly the same length. More marks never win, so an import cannot undo a repair.
    stored_marks = mis_decoded_count(stored)
    incoming_marks = mis_decoded_count(incoming)
    if incoming_marks > stored_marks:
        return True
    if incoming_marks < stored_marks and len(incoming) >= REDECODED_MIN_SHARE * len(stored):
        return False
    return len(incoming) < len(stored)


def merge_link(stored: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    """One link from its stored and incoming copies, keeping the fuller text."""
    if not stored:
        return incoming
    held, fresh = stored.get("text") or "", incoming.get("text") or ""
    settled = stored.get("status") == "verified"
    arrived = incoming.get("status") == "verified"
    carried = {**stored, **incoming,
               "title": incoming.get("title") or stored.get("title") or ""}
    if not held:
        merged = carried
    elif not fresh:
        # A partial capture may be retried, so its status moves; its text stays.
        merged = stored if settled else {**carried, "text": held}
    elif arrived and is_placeholder(held):
        merged = carried
    elif (settled and not arrived) or keeps_stored_text(held, fresh):
        merged = stored
    else:
        merged = carried
    if (incoming.get("attempts") or 0) > (stored.get("attempts") or 0):
        merged = {**merged, "attempts": incoming["attempts"],
                  "attempted_at": incoming.get("attempted_at") or ""}
    return merged


def fill_blanks(stored: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """The incoming fields, with the stored value wherever incoming has none."""
    return {**stored, **{key: value for key, value in incoming.items()
                         if value not in (None, "", [], {})}}


def fuller_text(stored: str, incoming: str) -> str:
    """The incoming text unless taking it would lose stored content."""
    return stored if keeps_stored_text(stored, incoming) else incoming


def merge_texted(stored: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """An Article body or a quoted post, keeping the fuller text."""
    return {**fill_blanks(stored, incoming),
            "text": fuller_text(stored.get("text") or "", incoming.get("text") or "")}


def merge_referenced(
    stored: list[dict[str, Any]], incoming: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Quoted and replied-to posts from both copies, matched by post id."""
    held = {item.get("id"): item for item in stored}
    merged = [merge_texted(held[item.get("id")], item) if item.get("id") in held else item
              for item in incoming]
    seen = {item.get("id") for item in incoming}
    return [*merged, *(item for item in stored if item.get("id") not in seen)]


_ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T")


def earliest_date(stored: str, incoming: str) -> str:
    """The earlier of two creation dates, ignoring one that is not ISO."""
    # An undated feed item carries its fetch time, which each re-fetch moves on.
    dated = [value for value in (stored, incoming) if _ISO_TIME.match(value)]
    return min(dated) if dated else stored


FIELD_MERGES: dict[str, Callable[[Any, Any], Any]] = {
    "text": fuller_text, "author": fill_blanks, "article": merge_texted,
    "referenced": merge_referenced, "extra": fill_blanks, "created_at": earliest_date,
}


# Which of two readings of one video or picture is kept. "blocked" says there
# are no words in it, which is an answer; "unresolved" is only a failed try.
_READING_RANK = {"verified": 4, "inferred": 3, "blocked": 2, "unresolved": 1}
_READING_FIELDS = ("text", "text_status", "text_reason", "text_by",
                   "text_attempts", "text_attempted_at")


def reading_worth(item: dict[str, Any]) -> tuple[int, int, int]:
    """Sort key for a reading: how settled, then how much text, then how recent."""
    return (_READING_RANK.get(item.get("text_status") or "", 0),
            len(item.get("text") or ""), item.get("text_attempts") or 0)


def merge_media_item(stored: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """One video or picture from both copies, keeping the better reading whole."""
    kept = max(incoming, stored, key=reading_worth)
    return {**fill_blanks(stored, incoming),
            **{key: kept[key] for key in _READING_FIELDS if key in kept}}


def merge_media(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Media from a re-fetch, never losing a playable url or words already stored.

    A copy fetched without `variants` -- an older build, or a database from
    a machine running one -- carries video with an empty url. Letting it win
    would put the thumbnail-only record back. No fetch carries the words read
    from the file. Keyed on media_key, which X assigns and never changes; an
    entry the re-fetch omits is kept.
    """
    stored = {item.get("media_key"): item for item in existing}
    media = [merge_media_item(stored[item.get("media_key")], item)
             if item.get("media_key") in stored else item
             for item in incoming]
    incoming_keys = {item.get("media_key") for item in incoming}
    media.extend(item for item in existing
                 if item.get("media_key") not in incoming_keys)
    return media


# Which of two thread walks speaks for the thread. A re-walk that failed or
# fell outside the search window must not un-settle one that succeeded.
_THREAD_RANK = {
    "verified": 3, "inferred": 2, "unresolved": 1, "blocked": 1, "pending": 0,
}


def merge_thread(
    existing: dict[str, Any] | None, incoming: dict[str, Any] | None,
) -> dict[str, Any]:
    """Two walks of one thread: posts are the union, never fewer than either.

    Where both copies hold a post, the longer text wins. The status and
    reason come from the better-ranked walk, the incoming one on a tie.
    """
    if not existing or not incoming:
        return dict(existing or incoming or {})
    posts = {post["id"]: post for post in existing.get("posts") or []}
    for post in incoming.get("posts") or []:
        prior = posts.get(post["id"])
        if not prior or len(post.get("text") or "") >= len(prior.get("text") or ""):
            posts[post["id"]] = post
    rank_in = _THREAD_RANK.get(incoming.get("status") or "", 0)
    rank_old = _THREAD_RANK.get(existing.get("status") or "", 0)
    speaker = incoming if rank_in >= rank_old else existing
    merged = {**speaker, "posts": sorted(posts.values(),
                                         key=lambda post: thread_order(post["id"]))}
    merged["conversation_id"] = (incoming.get("conversation_id")
                                 or existing.get("conversation_id") or "")
    return merged


def set_aside(path: Path) -> Path:
    """Rename a record that will not parse, so its replacement cannot destroy it."""
    number = 1
    while (kept := path.with_name(f"{path.name}.unreadable-{number}")).exists():
        number += 1
    os.replace(path, kept)
    log.warning("kept unreadable record as %s", kept)
    return kept


def put_record(root: Path, record: BookmarkRecord) -> bool:
    """Store one record. Returns True when it is new to the store."""
    bookmark_id = record.get("id") or ""
    if not bookmark_id:
        log.warning("refusing to store a record with no id")
        return False

    path = record_path(root, bookmark_id)
    existing = read_record(root, bookmark_id)
    if existing is None and path.exists():
        set_aside(path)
    payload = merge_record(existing, record) if existing else derive_status(record)
    write_json_atomic(path, payload)
    return existing is None


def reset_bare_x_post_links(root: Path) -> int:
    """Knock X-post links whose stored text is only a URL back to pending.

    Earlier builds marked a quoted Article verified while holding nothing but
    its t.co. The merge logic protects verified content, so a normal re-run
    cannot correct them -- they have to be reset explicitly, and only these:
    a link holding real post text is left alone. Any settled status counts,
    since a bare link is never content. Returns records touched.
    """
    repaired = 0
    for record in list(iter_records(root)):
        touched = False
        for link in (record.get("links") or []):
            if (link.get("kind") == "x_post"
                    and link.get("status") != "pending"
                    and is_bare_link(link.get("text") or "")):
                link.update(status="pending", text="", reason="")
                touched = True
        if touched:
            record["resolve_status"] = "pending"
            write_json_atomic(record_path(root, record["id"]), record)
            repaired += 1
    return repaired


def relabel_agent_notices(root: Path) -> int:
    """Mark stored links holding only an agent-directed notice as inferred.

    Earlier builds stored such a notice as a verified page. The merge logic
    protects verified content, so a re-resolve can never correct it, and
    resetting it to pending would put the only copy at the mercy of one
    re-fetch. So nothing is fetched: the text stays, the status and reason
    change, and the record's status is derived again. Returns records touched.
    """
    relabeled = 0
    for record in list(iter_records(root)):
        touched = False
        for link in (record.get("links") or []):
            if (link.get("status") == "verified"
                    and is_agent_notice(link.get("text") or "")):
                link.update(status="inferred", reason=AGENT_NOTICE_REASON)
                touched = True
        if touched:
            write_json_atomic(record_path(root, record["id"]),
                              derive_status(record))
            relabeled += 1
    return relabeled


def rederive_statuses(root: Path) -> int:
    """Derive every stored record's status again from what it holds.

    Status is derived when a record is merged or resolved, so a record that
    is never touched again keeps whatever an older build decided -- a video
    stored as a thumbnail goes on reading verified. Nothing is fetched and
    no content changes. Returns how many records changed status.
    """
    changed = 0
    for record in list(iter_records(root)):
        derived = derive_status(record)
        if derived != record:
            write_json_atomic(record_path(root, record["id"]), derived)
            changed += derived["resolve_status"] != record.get("resolve_status")
    return changed


def restore_first_dates(root: Path) -> int:
    """Put back creation dates that re-fetches moved. Returns records changed."""
    # The manifest line written when a record first arrived is never rewritten.
    path = manifest_path(root)
    if not path.exists():
        return 0
    first: dict[str, str] = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            first.setdefault(entry.get("id") or "", entry.get("created_at") or "")
    restored = 0
    for record in list(iter_records(root)):
        stored = record.get("created_at") or ""
        date = earliest_date(stored, first.get(record["id"]) or "")
        if date != stored:
            write_json_atomic(record_path(root, record["id"]), {**record, "created_at": date})
            restored += 1
    return restored


def append_manifest(root: Path, record: BookmarkRecord) -> None:
    """Append one index line. Cheap to grep, cheap to stream."""
    author = record.get("author") or {}
    line = {
        "id": record.get("id", ""),
        "created_at": record.get("created_at", ""),
        "author": author.get("username", ""),
        "text": (record.get("text") or "").replace("\n", " ")[:280],
        "links": [
            link.get("expanded_url", "")
            for link in (record.get("links") or [])
        ],
        "retrieved_at": record.get("retrieved_at", ""),
    }
    path = manifest_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, ensure_ascii=False) + "\n")


def save_records(root: Path, records: list[BookmarkRecord]) -> dict[str, int]:
    """Persist a batch. Returns counts of what was new versus updated."""
    ensure_store(root)
    added = 0
    updated = 0
    for record in records:
        if put_record(root, record):
            append_manifest(root, record)
            added += 1
        else:
            updated += 1
    return {"added": added, "updated": updated, "total": len(records)}
