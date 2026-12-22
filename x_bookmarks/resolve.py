"""Turn bookmarked links into stored content.

A bookmark on its own is a pointer. This stage follows it: articles become
text, videos become transcripts, and anything that cannot be retrieved is
marked with a reason rather than silently dropped.

Nothing here summarizes. Raw text is what gets stored, because a downstream
consumer can always summarize but can never un-summarize.

Every failure is per-item and non-fatal. One dead link must not cost a run.
"""

import logging
import re
import time
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict

from .fetch import awaiting_thread, utc_now
from .records import (
    AGENT_NOTICE_REASON,
    BOT_CHECK_REASON,
    BookmarkRecord,
    LinkRecord,
    classify_link,
    add_links,
    derive_status,
    is_agent_notice,
    is_bot_check,
    is_bare_link,
    is_cut_text,
    is_x_article,
    mis_decoded_count,
    record_status,
    status_id_from_x_url,
    post_body,
    unlinked_post_urls,
    url_host,
)

log = logging.getLogger(__name__)

REQUEST_TIMEOUT = 30
# Days to wait after each failed fetch of a link; after the last, it is left alone.
RETRY_AFTER_DAYS = (1, 3, 7, 21)

# Bound on how much of a response body is read. A bookmarked URL is attacker-
# controllable content; an unbounded read lets one link exhaust memory.
MAX_FETCH_BYTES = 25_000_000
# Hosts (and their subdomains) whose documents run larger: arXiv PDFs with
# figures pass 25 MB, and they are the papers this store exists to keep.
HOST_FETCH_BYTES = {"arxiv.org": 100_000_000}

# Markdown first: sites behind Cloudflare's Markdown for Agents serve the page
# as clean Markdown with a declared charset; everyone else ignores it.
ACCEPT_MARKDOWN_FIRST = "text/markdown, text/html;q=0.9, */*;q=0.8"

# A browser-ish agent: a bare python-requests UA is refused by a meaningful
# share of publishers before any paywall logic runs.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

EXPANDER_AGENT = "x-bookmarks/1.0"

# Reddit answers a plain fetch with a bot check. Arctic Shift is a public archive
# that serves Reddit's public posts by id; it asks callers to pace themselves.
REDDIT_ARCHIVE = "https://arctic-shift.photon-reddit.com/api/posts/ids"
REDDIT_PAUSE = 0.5  # seconds after each archive request
_REDDIT_POST = re.compile(r"/comments/([a-z0-9]+)", re.I)

# `v` may sit anywhere in the query string (watch?feature=...&v=...), and
# hosts arrive in mixed case; both forms are real bookmarks.
_YT_ID = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|embed/|shorts/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})",
    re.I,
)


###############################################################################
# Network guards
###############################################################################


def is_private_host(host: str) -> bool:
    """True when the host resolves to a loopback, private, or reserved address.

    A bookmarked URL (or a redirect it takes) can point at 127.0.0.1, the
    link-local metadata range, or a LAN service; fetching those turns the
    resolver into a proxy for probing the local network. Unresolvable hosts
    return False -- the fetch will fail on its own with a clearer reason.
    """
    import ipaddress
    import socket

    if not host:
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (address.is_private or address.is_loopback
                or address.is_link_local or address.is_reserved):
            return True
    return False


def fetch_cap(url: str) -> int:
    """The read cap for a URL: its host's or a parent domain's entry, else MAX_FETCH_BYTES."""
    host = url_host(url)
    for domain, cap in HOST_FETCH_BYTES.items():
        if host == domain or host.endswith("." + domain):
            return cap
    return MAX_FETCH_BYTES


def read_capped(response: Any, cap: int | None = None) -> tuple[bytes, bool]:
    """Read a streamed response up to cap bytes (MAX_FETCH_BYTES when None). Returns (body, truncated)."""
    cap = MAX_FETCH_BYTES if cap is None else cap
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=65536):
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            return b"".join(chunks), True
    return b"".join(chunks), False


###############################################################################
# Decoding
###############################################################################


_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([^\s;\"']+)", re.I)
_META_CHARSET = re.compile(
    rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)", re.I)
# A page declares its charset in the head; a match deeper in is page content.
META_SNIFF_BYTES = 4096


def known_codec(name: str) -> str:
    """Python's canonical name for a codec, or "" when there is none."""
    import codecs

    if not name:
        return ""
    try:
        return codecs.lookup(name).name
    except LookupError:
        return ""


def body_encoding(payload: bytes, content_type: str) -> str:
    """Header charset, else meta charset, else UTF-8 when valid, else cp1252."""
    # requests reports ISO-8859-1 for any text/* response without a charset,
    # which stored UTF-8 pages as mojibake marked verified.
    header = _HEADER_CHARSET.search(content_type or "")
    declared = known_codec(header.group(1) if header else "")
    if not declared:
        meta = _META_CHARSET.search(payload[:META_SNIFF_BYTES])
        declared = known_codec(meta.group(1).decode("ascii", "ignore") if meta else "")
    if declared:
        return declared
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError as error:
        # A body cut at the byte cap can end partway through a character.
        return "utf-8" if error.start >= len(payload) - 3 else "cp1252"
    return "utf-8"


def undo_mis_decoding(text: str) -> str:
    """The text re-read as UTF-8 when it is UTF-8 that was decoded as cp1252 or Latin-1."""
    # A server that declares the wrong charset gets past body_encoding; real
    # text almost never survives cp1252-encode then UTF-8-decode, so a clean
    # page comes back unchanged.
    marks = mis_decoded_count(text)
    if not marks:
        return text
    for codec in ("cp1252", "latin-1"):
        try:
            fixed = text.encode(codec).decode("utf-8")
        except UnicodeError:
            continue
        if mis_decoded_count(fixed) < marks:
            return fixed
    return text


def persistable(text: str) -> str:
    """The text with surrogate pairs joined and lone surrogates replaced."""
    # pypdf emits math alphanumerics as UTF-16 halves, which the UTF-8 write
    # of the record refuses; the record then stayed pending forever.
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def clean_text(text: str) -> str:
    """Our own clean-up, applied whatever format the site served."""
    return persistable(undo_mis_decoding(text))


_FRONT_MATTER_TITLE = re.compile(r"\A---\s*\n(?:.*\n)*?title:\s*[\"']?(.+?)[\"']?\s*\n", re.M)
_MARKDOWN_HEADING = re.compile(r"^#\s+(.+)$", re.M)


def markdown_title(text: str) -> str:
    """Title from YAML front matter, else the first level-one heading."""
    match = _FRONT_MATTER_TITLE.search(text) or _MARKDOWN_HEADING.search(text)
    return match.group(1).strip() if match else ""


###############################################################################
# Link expansion
###############################################################################


def unwrap_login_redirect(url: str) -> str:
    """The X page a login wall was guarding, else the URL unchanged."""
    # A logged-out fetch of an X Article lands on the login flow with the
    # Article's path in redirect_after_login.
    from urllib.parse import parse_qs, unquote, urlsplit

    parts = urlsplit(url)
    if url_host(url) not in ("x.com", "twitter.com") or not parts.path.startswith(("/i/jf/", "/i/flow/")):
        return url
    target = (parse_qs(parts.query).get("redirect_after_login") or [""])[0]
    return f"https://x.com{unquote(target)}" if target.startswith("/") else url


def expand_url(url: str) -> tuple[str, str]:
    """Follow redirects to a final URL. Returns (final_url, reason).

    The API's expanded_url is usually the real destination already, but
    newsletter and tracking wrappers add another hop or two that would
    otherwise be stored as the canonical location. One streamed GET rather
    than HEAD-then-GET: it serves HEAD-hostile servers in a single code path,
    and the context manager closes the connection before the body downloads.
    """
    import requests

    # t.co answers a browser with a 200 page that redirects by script, and
    # anything else with a real 301.
    agent = EXPANDER_AGENT if url_host(url) == "t.co" else USER_AGENT
    try:
        with requests.get(
            url, allow_redirects=True, timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": agent}, stream=True,
        ) as response:
            return unwrap_login_redirect(str(response.url)), ""
    except Exception as exc:
        return url, f"{type(exc).__name__}: {exc}"


###############################################################################
# Article text
###############################################################################


class PageBody(TypedDict):
    status: int
    content_type: str
    payload: bytes
    truncated: bool
    reason: str  # why there is no body, else empty


def fetch_page(url: str, accept: str) -> PageBody:
    """GET one page, reading the body only when it is text or PDF."""
    import requests

    try:
        with requests.get(
            url, timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT, "Accept": accept}, stream=True,
        ) as response:
            status = response.status_code
            content_type = (response.headers.get("content-type") or "").lower()
            is_pdf = ("pdf" in content_type
                      or url.lower().split("?", 1)[0].endswith(".pdf"))
            reason = ""
            if status in (402, 451):
                reason = f"paywalled or legally blocked (HTTP {status})"
            elif status in (401, 403):
                reason = f"access denied (HTTP {status})"
            elif status >= 400:
                reason = f"HTTP {status}"
            elif not is_pdf and "html" not in content_type and "text" not in content_type:
                reason = f"not a text document ({content_type or 'unknown type'})"
            if reason:
                return PageBody(status=status, content_type=content_type,
                                payload=b"", truncated=False, reason=reason)
            payload, truncated = read_capped(response, fetch_cap(url))
            return PageBody(status=status, content_type=content_type,
                            payload=payload, truncated=truncated, reason="")
    except Exception as exc:
        return PageBody(status=0, content_type="", payload=b"", truncated=False,
                        reason=f"fetch failed: {type(exc).__name__}: {exc}")


def extract_article(url: str) -> tuple[str, str, str]:
    """Fetch and extract readable article text.

    Returns (title, text, reason). An empty text with an empty reason means
    the page fetched cleanly but held no extractable article body -- which is
    a real outcome for video pages and app shells, not an error. A text with
    a reason is partial.
    """
    page = fetch_page(url, ACCEPT_MARKDOWN_FIRST)
    if page["status"] in (406, 415):
        # A server that refuses the Markdown preference instead of ignoring it.
        page = fetch_page(url, "*/*")
    if page["reason"]:
        return "", "", page["reason"]
    content_type, payload, truncated = page["content_type"], page["payload"], page["truncated"]
    is_pdf = "pdf" in content_type or url.lower().split("?", 1)[0].endswith(".pdf")

    # A bookmarked PDF is a paper or a writeup -- squarely the kind of thing
    # this pipeline exists to capture, so it gets extracted rather than
    # rejected for not being HTML.
    if is_pdf:
        if truncated:
            return "", "", f"PDF larger than the {fetch_cap(url)} byte cap"
        text, reason = extract_pdf(payload)
        return "", persistable(text), reason

    cut = ""
    if truncated:
        log.warning("body of %s truncated at %d bytes", url, fetch_cap(url))
        cut = f"page larger than the {fetch_cap(url)} byte cap; only its start was read"
    body = payload.decode(body_encoding(payload, content_type), errors="replace")
    if "markdown" in content_type:
        text = clean_text(body)
        return markdown_title(text), text, cut
    title, text = extract_from_html(body, url)
    return title, clean_text(text), cut


def reddit_post_id(url: str) -> str:
    """Id of the Reddit post a URL points at, else empty."""
    host = url_host(url)
    match = _REDDIT_POST.search(url)
    return match.group(1).lower() if match and f".{host}".endswith(".reddit.com") else ""


def extract_reddit_post(post_id: str) -> tuple[str, str, str]:
    """Title and text of a Reddit post from the archive. Returns (title, text, reason)."""
    import requests

    try:
        response = requests.get(REDDIT_ARCHIVE, params={"ids": post_id}, timeout=REQUEST_TIMEOUT,
                                headers={"User-Agent": EXPANDER_AGENT})
        time.sleep(REDDIT_PAUSE)
        if response.status_code != 200:
            return "", "", f"Reddit archive: HTTP {response.status_code}"
        posts = response.json().get("data") or []
    except Exception as exc:
        return "", "", f"Reddit archive: {type(exc).__name__}: {exc}"
    if not posts:
        return "", "", "the Reddit archive does not hold this post"
    title = str(posts[0].get("title") or "")
    body = str(posts[0].get("selftext") or "")
    if body in ("[removed]", "[deleted]"):
        return title, "", "the post's text was removed from Reddit"
    # A post that only shares a link has no text of its own; the link is its content.
    content = body or str(posts[0].get("url") or "")
    return title, clean_text("\n\n".join(part for part in (title, content) if part)), ""


def extract_pdf(payload: bytes) -> tuple[str, str]:
    """Text from PDF bytes. Returns (text, reason).

    A scanned PDF yields no text layer and extracts to nothing; that is
    reported as its own reason rather than a generic failure, because the
    remedy is different (OCR, not a retry).
    """
    try:
        import pypdf
    except ImportError:
        return "", "pypdf not installed"

    import io

    try:
        reader = pypdf.PdfReader(io.BytesIO(payload))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:
        return "", f"PDF parse failed: {type(exc).__name__}: {exc}"

    text = "\n\n".join(page for page in pages if page.strip())
    if not text.strip():
        return "", f"PDF has no text layer ({len(pages)} pages, likely scanned)"
    return text, ""


def extract_from_html(html: str, url: str) -> tuple[str, str]:
    """Trafilatura extraction. Returns (title, text), empty when nothing extracts.

    No lower-quality fallback: whole-page regex strips were being stored as
    "verified" article text when trafilatura found no body. An honest empty
    result becomes unresolved with a reason, which a later re-run can retry.
    """
    try:
        import trafilatura
    except ImportError:
        log.warning("trafilatura not installed -- article extraction disabled")
        return "", ""

    try:
        extracted = trafilatura.extract(
            html, include_comments=False, include_tables=True,
            favor_recall=True, url=url,
        )
        metadata = trafilatura.extract_metadata(html)
        title = getattr(metadata, "title", "") or ""
        return title, extracted or ""
    except Exception as exc:
        log.debug("trafilatura failed on %s: %s", url, exc)
        return "", ""


###############################################################################
# Video transcripts
###############################################################################


def youtube_video_id(url: str) -> str:
    match = _YT_ID.search(url or "")
    return match.group(1) if match else ""


def extract_transcript(url: str) -> tuple[str, str]:
    """Raw YouTube transcript text. Returns (text, reason).

    Deliberately not the `youtube-transcripts` skill: that is an interactive
    NotebookLM/playwright workflow which returns a synthesized overview rather
    than raw text, and its NotebookLM auth is a main-session gate. This needs
    batch-safe raw transcripts, which the library gives directly.
    """
    video_id = youtube_video_id(url)
    if not video_id:
        return "", "not a recognized YouTube URL"

    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return "", "youtube-transcript-api not installed"

    try:
        api = YouTubeTranscriptApi()
        try:
            fetched = api.fetch(video_id)
        except Exception:
            # The English default missed; a transcript in any language is
            # still raw content worth storing over nothing.
            fetched = next(iter(api.list(video_id))).fetch()
        return " ".join(snippet.text for snippet in fetched), ""
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"


###############################################################################
# Per-link and per-record resolution
###############################################################################


def resolve_x_post(
    resolved: dict[str, Any],
    url: str,
    post_lookup: dict[str, dict[str, str]],
) -> LinkRecord:
    """Resolve an X permalink from API data only -- never by scraping.

    Fetching x.com returns the page's OG metadata, which in practice is a few
    hundred characters of *reply* text. Storing that as the post's content
    marks a record verified while holding the wrong thing entirely, which is
    worse than an honest failure.
    """
    if is_x_article(url):
        # Reached only when the Article body is not on this record -- i.e. a
        # link to someone else's Article. There is no read endpoint keyed by
        # article id, so this cannot be resolved from the article link alone.
        resolved.update(
            status="blocked",
            reason="Article body not carried on this bookmark; it belongs to "
                   "another post and there is no read endpoint keyed by "
                   "article id",
        )
        return resolved  # type: ignore[return-value]

    status_id = status_id_from_x_url(url)
    if not status_id:
        resolved.update(status="unresolved",
                        reason="X link with no post id in the URL")
        return resolved  # type: ignore[return-value]

    post = post_lookup.get(status_id)
    if post and post.get("lookup_error"):
        # The request failed, so nothing is known about the post itself.
        resolved.update(status="pending",
                        reason=f"post lookup failed: {post['lookup_error']}")
        return resolved  # type: ignore[return-value]
    if not post or not post.get("text"):
        resolved.update(
            status="unresolved",
            reason=f"post {status_id} not returned by the API "
                   "(deleted, protected, or an Article rather than a post)",
        )
        return resolved  # type: ignore[return-value]

    author = post.get("author_username") or ""
    # A post whose text is only a URL is a pointer -- an Article whose body
    # was not returned. Keep the URL, but partial is inferred, never verified.
    bare = is_bare_link(post["text"])
    resolved.update(
        status="inferred" if bare else "verified",
        text=post["text"],
        reason=("post text is only a link; the body behind it was not "
                "returned by the API") if bare else "",
        title=resolved.get("title") or (f"@{author}" if author else ""),
    )
    return resolved  # type: ignore[return-value]


def resolve_link(
    link: LinkRecord,
    post_lookup: dict[str, dict[str, str]] | None = None,
) -> LinkRecord:
    """Resolve one link into content, never raising."""
    resolved = dict(link)
    url = link.get("expanded_url") or link.get("short_url") or ""
    if not url:
        resolved.update(status="blocked", reason="no URL on this link")
        return resolved  # type: ignore[return-value]

    if is_private_host(url_host(url)):
        resolved.update(
            status="blocked",
            reason=f"{url_host(url) or 'URL'} resolves to a private or "
                   "loopback address; refusing to fetch",
        )
        return resolved  # type: ignore[return-value]

    final_url, redirect_reason = (url, "") if reddit_post_id(url) else expand_url(url)
    if final_url != url:
        resolved["expanded_url"] = final_url
    # The redirect chain itself may land somewhere private; re-check before
    # any content fetch touches the final destination.
    if is_private_host(url_host(final_url)):
        resolved.update(
            status="blocked",
            reason=f"redirects to {url_host(final_url) or 'a private host'}; "
                   "refusing to fetch a private or loopback address",
        )
        return resolved  # type: ignore[return-value]
    # Re-classify: the true kind is only knowable after the redirect resolves.
    kind = classify_link(final_url)
    resolved["kind"] = kind

    if kind == "image":
        resolved.update(status="blocked", reason="image, no text to extract")
        return resolved  # type: ignore[return-value]

    if kind == "x_post":
        return resolve_x_post(resolved, final_url, post_lookup or {})

    if kind == "video":
        text, reason = extract_transcript(final_url)
        if text:
            resolved.update(status="verified", text=text, reason="")
        else:
            host = url_host(final_url)
            resolved.update(
                status="unresolved",
                reason=reason or f"no transcript available from {host}",
            )
        return resolved  # type: ignore[return-value]

    post_id = reddit_post_id(final_url)
    title, text, reason = extract_reddit_post(post_id) if post_id else extract_article(final_url)
    if title and not resolved.get("title"):
        resolved["title"] = title
    if text and is_bot_check(text):
        resolved.update(status="blocked", text=text, reason=BOT_CHECK_REASON)
    elif text and is_agent_notice(text):
        # Raw text is kept -- it is what the page served -- but it is not the
        # page, so it reads as partial rather than retrieved.
        resolved.update(status="inferred", text=text, reason=AGENT_NOTICE_REASON)
    elif text:
        resolved.update(status="inferred" if reason else "verified", text=text, reason=reason)
    else:
        resolved.update(
            status="unresolved",
            reason=reason or redirect_reason or "no extractable text",
        )
    return resolved  # type: ignore[return-value]


def post_lookup_from_records(
    records: list[BookmarkRecord],
) -> dict[str, dict[str, str]]:
    """Seed a lookup from quoted-post text already captured at fetch time.

    Most X links in a bookmark are the post it quotes, and that text arrives
    with the bookmark itself. Seeding from it means the API lookup only has
    to cover what is genuinely missing.
    """
    lookup: dict[str, dict[str, str]] = {}
    for record in records:
        for reference in (record.get("referenced") or []):
            text = reference.get("text") or ""
            # A bare link is an Article's post text, not its body. Seeding it
            # would stop the lookup that can return the body.
            if reference.get("id") and text and not is_bare_link(text):
                lookup[reference["id"]] = {
                    "text": reference["text"],
                    "author_username": reference.get("author_username", ""),
                }
    return lookup


def missing_x_post_ids(
    records: list[BookmarkRecord],
    lookup: dict[str, dict[str, str]],
    skip_resolved: bool = True,
) -> list[str]:
    """X post ids still needing an API lookup after seeding."""
    wanted: list[str] = []
    for record in records:
        for link in (record.get("links") or []):
            if link.get("kind") != "x_post":
                continue
            if skip_resolved and link.get("status") == "verified" and link.get("text"):
                continue
            url = link.get("expanded_url") or ""
            # Article ids are not post ids; looking them up returns a
            # guaranteed Not Found and wastes a paid call every run.
            if is_x_article(url):
                continue
            status_id = status_id_from_x_url(url)
            if status_id and status_id not in lookup:
                wanted.append(status_id)
    return list(dict.fromkeys(wanted))


def resolve_record(
    record: BookmarkRecord,
    skip_resolved: bool = True,
    post_lookup: dict[str, dict[str, str]] | None = None,
) -> BookmarkRecord:
    """Resolve every link on one bookmark.

    Already-verified links are left alone by default so re-runs cost nothing
    and cannot degrade content that was retrieved when the source was up.
    """
    links = record.get("links") or []
    if not links:
        # Nothing to resolve, but a thumbnail-only video or an incomplete
        # thread still keeps the record below verified.
        return derive_status(record)  # type: ignore[return-value, arg-type]

    # An Article link on a bookmark points at that bookmark's own long-form
    # body, which the fetch already carried in. Satisfy it from the record
    # rather than sending it down the lookup path, which cannot resolve it.
    article = record.get("article") or {}

    # A page snapshot is one content state of a living page, stored under an
    # id built from that state's hash. Its text is the page as it was; a
    # re-resolve would put today's page under the old state's id.
    snapshot = bool((record.get("extra") or {}).get("content_sha1"))
    keep_settled = skip_resolved or snapshot

    out: list[LinkRecord] = []
    for link in links:
        # A text an earlier build cut reads verified on disk but is not whole.
        whole = snapshot or not is_cut_text(link.get("text") or "")
        if keep_settled and whole and link.get("status") == "verified" and link.get("text"):
            out.append(link)
            continue
        # A quoted post's Article link points at the body that post already
        # carries on this record (the fetch returns article.plain_text).
        quoted_body = (post_body(record, link["from_post"])
                       if link.get("from_post") and is_x_article(link.get("expanded_url") or "")
                       else "")
        if quoted_body:
            out.append({**link, "status": "verified", "text": quoted_body, "reason": ""})  # type: ignore[arg-type]
            continue
        if is_x_article(link.get("expanded_url") or "") and article.get("text"):
            out.append({  # type: ignore[arg-type]
                **link,
                "status": "verified",
                "text": article["text"],
                "title": link.get("title") or article.get("title", ""),
                "reason": "",
            })
            continue
        out.append({**resolve_link(link, post_lookup=post_lookup),  # type: ignore[arg-type]
                    "attempts": (link.get("attempts") or 0) + 1, "attempted_at": utc_now()})

    return derive_status({**record, "links": out})  # type: ignore[return-value]


def is_pdf_url(url: str) -> bool:
    """True when the URL path names a PDF (arxiv.org/pdf/... included)."""
    path = url.lower().split("?", 1)[0]
    return path.endswith(".pdf") or "/pdf/" in path


def redecode_record(
    record: BookmarkRecord,
    post_lookup: dict[str, dict[str, str]] | None = None,
) -> tuple[BookmarkRecord, int]:
    """Re-fetch page links stored with the wrong charset. Returns (record, links replaced)."""
    # A re-fetch wins only when non-empty with fewer marks; the stored copy is
    # kept as mis_decoded_text (append-only). PDF text comes from pypdf, not a charset.
    links: list[LinkRecord] = []
    replaced = 0
    for link in (record.get("links") or []):
        stored = link.get("text") or ""
        marks = mis_decoded_count(stored)
        if (link.get("kind") != "article" or not marks
                or is_pdf_url(link.get("expanded_url") or "")
                or link.get("mis_decoded_text")):
            links.append(link)
            continue
        fresh = resolve_link(link, post_lookup=post_lookup)
        text = fresh.get("text") or ""
        if text and mis_decoded_count(text) < marks:
            links.append({**fresh, "mis_decoded_text": stored})
            replaced += 1
        else:
            links.append(link)
    return derive_status({**record, "links": links}), replaced  # type: ignore[return-value]


def backfill_post_links(record: BookmarkRecord) -> tuple[BookmarkRecord, int]:
    """Add pending links for t.co URLs in thread and quoted posts. Returns (record, added)."""
    # Stored posts kept only their text, so each t.co is expanded to learn
    # where it goes; one that lands on its own post is a media placeholder.
    record_id = str(record.get("id") or "")
    found: list[LinkRecord] = []
    for post_id, short in unlinked_post_urls(record):
        final, _ = expand_url(short)
        kind = classify_link(final)
        if kind == "x_post" and status_id_from_x_url(final) in (post_id, record_id):
            continue
        found.append(LinkRecord(short_url=short, expanded_url=final, display_url="",
                                kind=kind, status="pending", reason="", title="",
                                text="", from_post=post_id))
    links = add_links(list(record.get("links") or []), found)
    added = len(links) - len(record.get("links") or [])
    if not added:
        return record, 0
    return derive_status({**record, "links": links}), added  # type: ignore[return-value]


def retry_wait_over(attempts: int, attempted_at: str, now: datetime) -> bool:
    """True when a fetch that failed this many times may be tried again."""
    if attempts == 0:
        return True
    if attempts > len(RETRY_AFTER_DAYS):
        return False
    last = datetime.strptime(attempted_at or "1970-01-01T00:00:00Z",
                             "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return now - last >= timedelta(days=RETRY_AFTER_DAYS[attempts - 1])


def retry_due(link: LinkRecord, now: datetime) -> bool:
    """True when a failed, cut-short or bot-checked link has waited long enough for another fetch."""
    # An X post the API answered for and did not return is gone; a lookup that
    # failed leaves its link pending, which every run takes.
    text = link.get("text") or ""
    failed = link.get("status") == "unresolved" and link.get("kind") != "x_post"
    if not failed and not is_cut_text(text) and not is_bot_check(text):
        return False
    return retry_wait_over(link.get("attempts") or 0, link.get("attempted_at") or "", now)


def needs_resolving(record: BookmarkRecord, now: datetime) -> bool:
    """True for a record with work never tried, or failed and due another try."""
    return (record.get("resolve_status") in (None, "", "pending")
            or awaiting_thread(record, now)
            or any(retry_due(link, now) for link in (record.get("links") or [])))


def select_for_resolve(stored: Iterable[BookmarkRecord], resolve_all: bool,
                       ids: Sequence[str], limit: int | None,
                       now: datetime | None = None) -> tuple[list[BookmarkRecord], list[str]]:
    """The records a resolve run takes, and the requested ids absent from the store."""
    # With ids, exactly those records whatever their status; without, records
    # with work left (every record under resolve_all). limit caps either selection.
    now = now or datetime.now(timezone.utc)
    if ids:
        wanted = set(ids)
        chosen = [record for record in stored if record["id"] in wanted]
        absent = sorted(wanted - {record["id"] for record in chosen})
    else:
        chosen = [record for record in stored
                  if resolve_all or needs_resolving(record, now)]
        absent = []
    return (chosen[:limit] if limit else chosen), absent


def resolve_records(
    records: list[BookmarkRecord],
    skip_resolved: bool = True,
    on_resolved: Any = None,
    post_lookup: dict[str, dict[str, str]] | None = None,
) -> list[BookmarkRecord]:
    """Resolve a batch, persisting as it goes when a callback is supplied.

    The callback is what makes a long run interruptible: content is on disk
    as soon as it is retrieved, so a crash at item 300 keeps the first 299.
    """
    out: list[BookmarkRecord] = []
    for index, record in enumerate(records, start=1):
        try:
            resolved = resolve_record(record, skip_resolved=skip_resolved,
                                      post_lookup=post_lookup)
        except Exception as exc:
            log.warning("resolve failed for %s: %s", record.get("id"), exc)
            resolved = {**record, "resolve_status": "unresolved"}  # type: ignore[assignment]

        out.append(resolved)
        if on_resolved:
            try:
                on_resolved(resolved)
            except Exception as exc:
                log.warning("persist callback failed for %s: %s",
                            record.get("id"), exc)
        if index % 25 == 0:
            log.info("resolved %d/%d", index, len(records))
    return out
