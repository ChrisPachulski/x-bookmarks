"""Command line entry point for the bookmark retriever.

    python cli.py auth                 one-time consent, stores a refresh token
    python cli.py fetch                pull bookmarks, no content resolution
    python cli.py resolve              resolve links already in the store
    python cli.py resolve --id ID      resolve named records, whatever their status
    python cli.py run                  fetch, resolve, export, then read media
    python cli.py status               what is on disk right now
    python cli.py feeds                retrieve frontier sources (feeds.json)
    python cli.py threads              walk same-author threads (last 7 days)
    python cli.py media                read the words in stored videos and pictures

Every command is safe to re-run. The store is append-only by design.
"""

import argparse
import collections
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from x_bookmarks import auth, export, feeds, fetch, media, records, resolve, store

###############################################################################
# Setup
###############################################################################


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="x-bookmarks",
        description="Retrieve X bookmarks and the content behind them.",
    )
    parser.add_argument("--store", type=Path, default=store.DEFAULT_STORE,
                        help="store directory (default: ./store)")
    parser.add_argument("--verbose", action="store_true")

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("auth", help="run the one-time consent flow")

    fetch_parser = subparsers.add_parser("fetch", help="retrieve bookmarks")
    fetch_parser.add_argument("--max-pages", type=int, default=None,
                              help="stop after N pages (100 bookmarks each)")
    fetch_parser.add_argument("--full", action="store_true",
                              help="walk every page instead of stopping at "
                                   "the first page with nothing new")

    resolve_parser = subparsers.add_parser(
        "resolve", help="resolve links for records already stored")
    resolve_parser.add_argument("--all", action="store_true",
                                help="re-resolve links already marked verified; "
                                     "stored text is kept when the re-fetch "
                                     "is shorter, and page snapshots are "
                                     "never re-fetched")
    resolve_parser.add_argument("--limit", type=int, default=None,
                                help="resolve at most N records this run")
    resolve_parser.add_argument("--id", dest="ids", action="append", default=[],
                                help="resolve only this record id, whatever its "
                                     "status; links verified with text are "
                                     "kept; repeatable")
    resolve_parser.add_argument(
        "--repair", action="store_true",
        help="reset X-post links holding only a URL (quoted Articles from "
             "earlier builds), then re-resolve them through the API; also "
             "relabel stored pages that are only a notice to AI agents and "
             "derive every record's status again (both without network); "
             "re-fetch pages stored with the wrong charset; put back creation "
             "dates that re-fetches moved; add links found in stored thread and "
             "quoted posts")

    run_parser = subparsers.add_parser(
        "run", help="fetch, resolve, export, then read new videos and pictures")
    run_parser.add_argument("--max-pages", type=int, default=None)
    run_parser.add_argument("--all", action="store_true")
    run_parser.add_argument("--full", action="store_true",
                            help="walk every page rather than stopping early")

    subparsers.add_parser("status", help="summarize the store")

    threads_parser = subparsers.add_parser(
        "threads", help="walk same-author threads for stored bookmarks "
                        "(recent search reaches posts from the last 7 days)")
    threads_parser.add_argument("--id", dest="ids", action="append", default=[],
                                help="walk only this bookmark id, even if a "
                                     "thread is stored; repeatable")
    threads_parser.add_argument("--limit", type=int,
                                default=fetch.MAX_THREAD_SEARCHES,
                                help="at most N searches this run "
                                     f"(default {fetch.MAX_THREAD_SEARCHES})")

    media_parser = subparsers.add_parser(
        "media", help="read the words in stored videos and pictures, on this "
                      "machine (needs ffmpeg, whisper-cli and macOS)")
    media_parser.add_argument("--id", dest="ids", action="append", default=[],
                              help="read only this bookmark's media, even if "
                                   "already read; repeatable")
    media_parser.add_argument("--limit", type=int, default=None,
                              help="read at most N videos and pictures this run")

    feeds_parser = subparsers.add_parser(
        "feeds", help="retrieve frontier sources listed in feeds.json")
    feeds_parser.add_argument("--sources", type=Path, default=feeds.DEFAULT_SOURCES,
                              help="source list (default: ./feeds.json)")
    feeds_parser.add_argument("--only", action="append", default=[],
                              help="run only the named source(s); repeatable")
    feeds_parser.add_argument("--skip-kind", action="append", default=[],
                              help="skip every source of this kind (e.g. last30days)")
    feeds_parser.add_argument("--engine", type=Path, default=None,
                              help="last30days.py path (default: claude-sync skill)")
    feeds_parser.add_argument("--engine-python", default="python3",
                              help="interpreter for the last30days engine")

    export_parser = subparsers.add_parser(
        "export", help="rebuild bookmarks.db from the store")
    export_parser.add_argument("--db", type=Path, default=export.DEFAULT_DB,
                               help="database path (default: ./bookmarks.db)")

    import_parser = subparsers.add_parser(
        "import", help="merge a pulled bookmarks.db into the store")
    import_parser.add_argument("--db", type=Path, default=export.DEFAULT_DB,
                               help="database path (default: ./bookmarks.db)")

    sync_parser = subparsers.add_parser(
        "sync", help="import a pulled bookmarks.db, then re-export it")
    sync_parser.add_argument("--db", type=Path, default=export.DEFAULT_DB,
                             help="database path (default: ./bookmarks.db)")
    return parser


###############################################################################
# Commands
###############################################################################


def command_feeds(root: Path, sources_path: Path, only: list[str],
                  skip_kind: list[str], engine: Path | None,
                  engine_python: str) -> int:
    """Retrieve frontier sources into the store. Resolve and export are the
    same commands as for bookmarks; this only lands the pointers and any
    text the source carried."""
    if not sources_path.exists():
        print(f"no source list at {sources_path}", file=sys.stderr)
        return 1
    sources = feeds.load_sources(sources_path)
    if only:
        sources = [s for s in sources if s["name"] in set(only)]
    if skip_kind:
        sources = [s for s in sources if s["kind"] not in set(skip_kind)]
    if not sources:
        print("no sources selected")
        return 0
    known = store.known_ids(root)
    totals = {"added": 0, "updated": 0, "total": 0}

    def persist(records: list) -> None:
        counts = store.save_records(root, records)
        for key in totals:
            totals[key] += counts[key]

    counts = feeds.fetch_sources(root, sources, known, engine=engine,
                                 python=engine_python, on_records=persist)
    for name, c in counts.items():
        flag = " FAILED" if c.get("failed") else (" skipped" if c.get("skipped") else "")
        print(f"  {name:36s} {c.get('items', 0):4d} items  {c.get('new', 0):4d} new{flag}")
    for name, c in counts.items():
        if c.get("empty"):
            print(f"WARNING: {name} returned nothing to parse; its page or feed may have moved")
    print(f"feeds: {totals['total']} records, {totals['added']} new, "
          f"{totals['updated']} updated -- run `resolve` then `export`")
    failed = [name for name, c in counts.items() if c.get("failed")]
    if failed:
        print(f"WARNING: {len(failed)} of {len(counts)} sources FAILED: {', '.join(failed)}",
              file=sys.stderr)
    # The weekly job stops on a non-zero exit, so a run that retrieved anything
    # exits 0 and what it brought in still gets resolved and exported.
    return 1 if len(failed) == len(counts) else 0


def command_auth() -> int:
    """One-time consent. Prints the URL, takes the pasted redirect back."""
    app = auth.load_app_config()
    url, handler = auth.build_authorization_url(app)

    print("\n1. Open this URL and authorize the app:\n")
    print(f"   {url}\n")
    print("2. Your browser will be redirected to a URL that fails to load.")
    print("   That failure is expected -- nothing is listening on that port.")
    print("   Copy the FULL address bar contents and paste it below.\n")

    redirect_response = input("Redirect URL: ").strip()
    if not redirect_response:
        print("Nothing pasted. Consent not completed.", file=sys.stderr)
        return 1

    auth.complete_consent(handler, redirect_response)
    print(f"\nToken stored at {auth.TOKEN_PATH}. Consent will not be needed again.")
    return 0


def command_fetch(root: Path, max_pages: int | None, full: bool) -> fetch.FetchResult:
    """Retrieve bookmarks, persisting every page as soon as it arrives.

    Incremental by default: stop once a page holds nothing new. `--full`
    walks every page, which is what a first pull and any repair needs.
    Per-page persistence is what makes the interrupt handler's promise true:
    a Ctrl-C mid-pagination keeps every page already retrieved.
    """
    token = auth.get_access_token()
    known = None if full else store.known_ids(root)
    if known:
        print(f"incremental -- {len(known)} bookmarks already stored")

    totals = {"added": 0, "updated": 0, "total": 0}

    def persist_page(page_records: list) -> None:
        counts = store.save_records(root, page_records)
        for key in totals:
            totals[key] += counts[key]

    result = fetch.fetch_bookmarks(token, max_pages=max_pages,
                                   known_ids=known, on_page=persist_page)
    if not result["records"]:
        print("No bookmarks returned.")
        return result

    print(f"fetched {totals['total']}: {totals['added']} new, "
          f"{totals['updated']} already stored")
    if not result["complete"]:
        # An incremental re-run will early-stop before reaching what was
        # missed; only --full can recover it before it ages out of the window.
        print("fetch INCOMPLETE -- a page failed or the page cap stopped "
              "early. Run 'python cli.py fetch --full' to recover the gap.",
              file=sys.stderr)
    return result


def command_resolve(root: Path, resolve_all: bool, limit: int | None,
                    ids: list[str] | None = None) -> int:
    """Resolve links for stored records, persisting each as it completes."""
    # With ids, exactly those records whatever their status; links already
    # verified with text are kept (skip_resolved), so only the rest is fetched.
    pending, absent = resolve.select_for_resolve(store.iter_records(root), resolve_all,
                                                 ids or [], limit)
    for record_id in absent:
        print(f"no stored record {record_id}", file=sys.stderr)
    skip_resolved = bool(ids) or not resolve_all

    if not pending:
        print("Nothing to resolve. Use --all to re-resolve verified links.")
        return 0

    # X posts come from the API, never from scraping. Most are already in hand
    # as quoted-post text captured at fetch time; only the remainder cost a
    # lookup, batched 100 at a time.
    all_records = list(store.iter_records(root))
    post_lookup = resolve.post_lookup_from_records(all_records)
    seeded = len(post_lookup)

    missing = resolve.missing_x_post_ids(pending, post_lookup,
                                         skip_resolved=skip_resolved)
    client = None
    if missing:
        client = fetch.build_client(auth.get_access_token())
        looked_up = fetch.lookup_posts(client, missing)
        post_lookup.update(looked_up["posts"])
        post_lookup.update({post_id: {"lookup_error": error}
                            for post_id, error in looked_up["failed"].items()})

    # A thread is walked once: when its bookmark arrives, or on a later run
    # when that walk failed or never happened. A settled thread is never
    # searched again, even under --all.
    now = datetime.now(timezone.utc)
    arriving = [
        record for record in pending
        if fetch.awaiting_thread(record, now)
        or (record.get("source") == records.X_SOURCE
            and record.get("resolve_status") in (None, "", "pending")
            and not record.get("thread"))
    ]
    threads: dict = {}
    if arriving:
        try:
            client = client or fetch.build_client(auth.get_access_token())
            walk = fetch.fetch_threads(client, arriving)
        except Exception as error:
            # Walking threads is an extra. A machine without X access, or a
            # walk that breaks, must not cost the rest of the resolve.
            print(f"threads not walked: {type(error).__name__}: {error}",
                  file=sys.stderr)
        else:
            threads = walk["threads"]
            print(f"threads: {walk['searches']} searches, "
                  f"{walk['lookups']} posts looked up, "
                  f"{len(threads)} recorded")
    pending = [
        records.with_thread(record, threads[record["id"]])
        if record["id"] in threads else record
        for record in pending
    ]

    # A resolve whose write failed did not happen. Count persistence failures
    # here so the run cannot report success while content quietly went unsaved.
    persist_failures: list[str] = []

    def persist(record: dict) -> None:
        try:
            store.put_record(root, record)
        except Exception as exc:
            persist_failures.append(str(record.get("id")))
            print(f"FAILED to persist {record.get('id')}: {exc}", file=sys.stderr)

    print(f"resolving {len(pending)} records "
          f"({seeded} X posts seeded from quotes, {len(missing)} looked up)")
    resolve.resolve_records(
        pending,
        skip_resolved=skip_resolved,
        on_resolved=persist,
        post_lookup=post_lookup,
    )
    if persist_failures:
        print(f"resolved {len(pending)} records but {len(persist_failures)} "
              "FAILED to persist -- re-run resolve to retry them",
              file=sys.stderr)
        return 1
    print(f"resolved {len(pending)} records")
    return 0


def command_redecode(root: Path) -> int:
    """Re-fetch stored pages decoded with the wrong charset. Returns records repaired."""
    repaired = 0
    for record in list(store.iter_records(root)):
        try:
            fixed, replaced = resolve.redecode_record(record)
            if replaced:
                store.write_json_atomic(store.record_path(root, fixed["id"]), fixed)
                repaired += 1
        except Exception as exc:
            print(f"FAILED to re-decode {record.get('id')}: {exc}", file=sys.stderr)
    return repaired


def command_backfill_post_links(root: Path) -> tuple[int, int]:
    """Add links found in stored thread and quoted posts. Returns (records, links)."""
    touched = added = 0
    for record in list(store.iter_records(root)):
        if record.get("source") != records.X_SOURCE:
            continue
        try:
            linked, count = resolve.backfill_post_links(record)
            if count:
                store.put_record(root, linked)
                touched += 1
                added += count
        except Exception as exc:
            print(f"FAILED to add post links to {record.get('id')}: {exc}", file=sys.stderr)
    return touched, added


def command_threads(root: Path, ids: list[str], limit: int) -> int:
    """Walk same-author threads for bookmarks already in the store.

    Without --id, every bookmark with no thread, or whose walk failed: an older
    self-reply is marked blocked without a call, and only posts from the
    last 7 days are searched. With --id, exactly those bookmarks, re-walked
    even when a thread is stored -- the merge keeps the better walk.
    """
    stored = [record for record in store.iter_records(root)
              if record.get("source") == records.X_SOURCE]
    if ids:
        wanted = set(ids)
        targets = [record for record in stored if record["id"] in wanted]
        for absent in sorted(wanted - {record["id"] for record in targets}):
            print(f"no stored bookmark {absent}", file=sys.stderr)
    else:
        targets = [record for record in stored
                   if (record.get("thread") or {}).get("status") in (None, "unresolved")]
    if not targets:
        print("No bookmarks to walk.")
        return 0

    client = fetch.build_client(auth.get_access_token())
    walk = fetch.fetch_threads(client, targets, limit=limit)
    by_status: collections.Counter = collections.Counter()
    persist_failures: list[str] = []
    for record in targets:
        thread = walk["threads"].get(record["id"])
        if thread is None:
            continue
        try:
            store.put_record(root, records.with_thread(record, thread))
        except Exception as exc:
            persist_failures.append(record["id"])
            print(f"FAILED to persist {record['id']}: {exc}", file=sys.stderr)
            continue
        by_status[thread["status"]] += 1

    outcomes = ", ".join(f"{status} {count}"
                         for status, count in by_status.most_common())
    print(f"threads: {walk['searches']} searches, {walk['lookups']} posts "
          f"looked up, {sum(by_status.values())} recorded ({outcomes or 'none'})")
    return 1 if persist_failures else 0


def command_media(root: Path, ids: list[str], limit: int | None) -> int:
    """Read the words in stored media, shortest first, persisting each as it completes."""
    for absent in sorted(set(ids) - store.known_ids(root)):
        print(f"no stored bookmark {absent}", file=sys.stderr)
    now = datetime.now(timezone.utc)
    waiting = [(record["id"], item) for record in store.iter_records(root)
               if not ids or record["id"] in ids
               for item in (record.get("media") or [])
               if (item.get("url") and item.get("kind") in media.READERS if ids
                   else media.needs_reading(item, now))]
    readable = []
    for kind, count in collections.Counter(item["kind"] for _, item in waiting).items():
        missing = media.missing_tools(kind)
        if missing:
            print(f"WARNING: {count} {kind} entries not read; this machine lacks "
                  f"{', '.join(missing)}", file=sys.stderr)
        else:
            readable.extend(entry for entry in waiting if entry[1]["kind"] == kind)
    if not readable:
        print("No media to read.")
        return 1 if waiting else 0

    chosen = sorted(readable, key=lambda entry: entry[1].get("duration_ms") or 0)[:limit]
    by_outcome: collections.Counter = collections.Counter()
    persist_failures: list[str] = []
    for number, (record_id, item) in enumerate(chosen, start=1):
        done = media.with_text(item)
        if done == item:
            # Not a failure of the file, so nothing is marked and no retry is used up.
            print(f"STOPPED: this machine is offline; {len(chosen) - number + 1} entries "
                  "left unread. Run `media` again.", file=sys.stderr)
            break
        try:
            # Read again: a long video outlasts other commands writing the store.
            record = store.read_record(root, record_id)
            store.put_record(root, {**record, "media": [
                done if held.get("media_key") == item["media_key"] else held
                for held in record["media"]]})
        except Exception as exc:
            persist_failures.append(record_id)
            print(f"FAILED to persist {record_id}: {exc}", file=sys.stderr)
            continue
        by_outcome[f"{item['kind']} {done['text_status']}"] += 1
        logging.info("media %d/%d %s %s: %s", number, len(chosen), record_id, item["kind"],
                     done["text_reason"] or f"{len(done['text'])} characters")
    outcomes = ", ".join(f"{outcome} {count}" for outcome, count in sorted(by_outcome.items()))
    print(f"media: {sum(by_outcome.values())} read ({outcomes or 'none'}) -- run `export` next")
    return 1 if persist_failures or sum(by_outcome.values()) < len(chosen) else 0


def command_status(root: Path) -> None:
    """What is actually on disk, by honest status."""
    records = list(store.iter_records(root))
    if not records:
        print(f"Store at {root.resolve()} is empty.")
        return

    by_status = collections.Counter(
        record.get("resolve_status") or "pending" for record in records
    )
    link_statuses = collections.Counter(
        link.get("status") or "pending"
        for record in records
        for link in (record.get("links") or [])
    )
    with_text = sum(
        1 for record in records
        for link in (record.get("links") or [])
        if link.get("text")
    )

    print(f"store:     {root.resolve()}")
    print(f"bookmarks: {len(records)}")
    print("\nrecords by status:")
    for status, count in by_status.most_common():
        print(f"  {status:<12} {count}")
    print("\nlinks by status:")
    for status, count in link_statuses.most_common():
        print(f"  {status:<12} {count}")
    print(f"\nlinks with stored content: {with_text}")


def dispatch(args: argparse.Namespace) -> int:
    root: Path = args.store

    if args.command == "auth":
        return command_auth()

    if args.command == "fetch":
        result = command_fetch(root, args.max_pages, args.full)
        return 0 if result["complete"] else 1

    if args.command == "resolve":
        if args.repair:
            count = store.reset_bare_x_post_links(root)
            print(f"reset {count} records holding bare-link X-post text")
            relabeled = store.relabel_agent_notices(root)
            print(f"relabeled {relabeled} records whose stored page text is "
                  "only a notice to AI agents")
            rederived = store.rederive_statuses(root)
            print(f"{rederived} records changed status on re-derivation "
                  "(thumbnail-only video, incomplete thread)")
            redecoded = command_redecode(root)
            print(f"re-decoded {redecoded} records whose stored pages were "
                  "read with the wrong charset")
            restored = store.restore_first_dates(root)
            print(f"restored the first-seen date on {restored} records")
            linked, added = command_backfill_post_links(root)
            print(f"added {added} links found in thread and quoted posts "
                  f"to {linked} records")
        return command_resolve(root, args.all, args.limit, args.ids)

    if args.command == "run":
        # Import first. A pulled database can hold bookmarks this machine has
        # never fetched, and the export below rebuilds from the store alone --
        # so skipping this would quietly revert the other machine's rows.
        if export.DEFAULT_DB.exists():
            pulled = export.import_db(root, export.DEFAULT_DB)
            if pulled["added"]:
                print(f"imported {pulled['added']} bookmarks new to this "
                      f"machine from {export.DEFAULT_DB}")
        result = command_fetch(root, args.max_pages, args.full)
        resolve_code = 0
        if result["records"]:
            resolve_code = command_resolve(root, args.all, None)
        counts = export.export_db(root)
        print(f"exported {counts['bookmarks']} bookmarks to {export.DEFAULT_DB}")
        # After the export, so a long video never holds up the bookmarks. A machine
        # without the programs says so, which does not make the run a failure.
        command_media(root, [], None)
        export.export_db(root)
        return resolve_code if result["complete"] else 1

    if args.command == "feeds":
        return command_feeds(root, args.sources, args.only, args.skip_kind,
                             args.engine, args.engine_python)

    if args.command == "status":
        command_status(root)
        return 0

    if args.command == "media":
        return command_media(root, args.ids, args.limit)

    if args.command == "threads":
        return command_threads(root, args.ids, args.limit)

    if args.command == "export":
        counts = export.export_db(root, args.db)
        print(f"exported {counts['bookmarks']} bookmarks, "
              f"{counts['links']} links -> {args.db}")
        return 0

    if args.command == "import":
        counts = export.import_db(root, args.db)
        print(f"imported {counts['total']} bookmarks from {args.db}: "
              f"{counts['added']} new, {counts['updated']} merged, "
              f"{counts['skipped']} skipped")
        return 1 if counts["skipped"] else 0

    if args.command == "sync":
        pulled = export.import_db(root, args.db)
        written = export.export_db(root, args.db)
        print(f"imported {pulled['total']} ({pulled['added']} new, "
              f"{pulled['updated']} merged, {pulled['skipped']} skipped), "
              f"exported {written['bookmarks']} bookmarks -> {args.db}")
        return 1 if pulled["skipped"] else 0

    return 1


###############################################################################
# Execution
###############################################################################

parser = build_parser()
parsed_args = parser.parse_args()
configure_logging(parsed_args.verbose)

try:
    exit_code = dispatch(parsed_args)
except KeyboardInterrupt:
    print("\ninterrupted -- everything retrieved so far is already on disk")
    exit_code = 130
except RuntimeError as error:
    print(f"\n{error}", file=sys.stderr)
    exit_code = 1

sys.exit(exit_code)
