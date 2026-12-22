<h1 align="center">x-bookmarks</h1>

<p align="center"><em>A bookmark is a promise to your future self. X breaks it after 800.</em></p>

<p align="center">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-blue">
  <img alt="X API v2 user context" src="https://img.shields.io/badge/X_API-v2_user_context-black">
  <img alt="append-only store" src="https://img.shields.io/badge/store-append--only-2ea44f">
  <img alt="tests: pytest" src="https://img.shields.io/badge/tests-pytest-yellow">
</p>

Every bookmark you save on X rides a conveyor belt. The API returns only the
**800 most recent**; past that, a bookmark is still saved -- and permanently
unreachable. The thread you kept to read later is exactly the one that won't
be there when later comes.

**x-bookmarks** is a retrieval pipeline that gets there first: it pulls your
bookmarks and the content behind them -- article text, video transcripts,
quoted posts -- and lands everything on disk in a stable, greppable format.

**Retrieval only.** Classification, review surfaces, digests, and analysis are
the job of separate skills that read the store this writes. This project's
only job is to make the content exist locally.

## How it works

```
fetch ────────────> resolve ────────────> export
bookmark pages      links become text     portable SQLite copy
      └─────────── store/  (JSON, append-only) ───────────┘
```

Three stages, one command: `fetch` pulls bookmark pages from the API,
`resolve` follows each link into stored text, `export` rewrites the portable
`bookmarks.db`. `run` does all three, then reads new videos and pictures.

## Features

- **Content, not pointers** -- articles become text, PDFs are extracted,
  YouTube links become raw transcripts, and X permalinks resolve through the
  API -- never by scraping, which returns reply text masquerading as the post.
  Reddit answers a plain fetch with a bot check, so Reddit posts are read by id
  from [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift), a public
  archive; comments are not stored.
  Native X video is stored as its playable file URL, and a bookmarked post
  that belongs to a same-author thread carries the rest of that thread.
- **Words inside media** -- `media` writes down the speech in stored X videos
  and the text shown in pictures. Both are read on your own machine; nothing
  is uploaded, and no API is called.
- **Append-only store** -- no code path deletes a record, truncates stored
  content, or lets a re-fetch downgrade a verified link or blank an Article,
  a quoted post or an author. Re-running only adds or enriches. A record file
  that will not parse is renamed `<id>.json.unreadable-N`, never overwritten.
- **Failed links are retried** -- a link that failed is fetched again by later
  `resolve` runs, 1, 3, 7 and 21 days after each failure, then left alone.
- **Honest statuses** -- every record and link says what happened:
  `verified`, `unresolved`, `blocked`, `inferred`, or `pending`, with a
  populated `reason` whenever it is not `verified`.
- **Interruption-safe** -- content is written as each item completes, page by
  page and record by record. A crash or Ctrl-C keeps everything retrieved so
  far.
- **Travels between machines** -- the store is exported to `bookmarks.db`,
  and other machines pull that file over SSH with `pull-db.sh` instead of
  re-fetching against the sliding window. It is not in git: it outgrew
  GitHub's 100 MB file limit.
- **Raw text, never summaries** -- a consumer can always summarize, but can
  never un-summarize.

## Frontier sources

The same pipeline also retrieves sources that are not bookmarks: the
places where harness and agent engineering is actually published. They
are listed in `feeds.json` and land in the same store, marked
`source: feed:<name>`, so `resolve` and `export` treat them like any other
record.

| kind | what it is | example |
|---|---|---|
| `rss` | an RSS or Atom URL (GitHub release feeds are Atom) | `anthropics/claude-code/releases.atom` |
| `index` | a listing page whose links under `prefix` are the items, for sites with no feed | `anthropic.com/engineering` |
| `page` | one living page, stored again whenever its text changes | the Claude API release notes |
| `arxiv` | an arXiv API query, newest first; the link is the PDF so the full paper is captured. When the API fails, the same query is matched locally over an OAI-PMH harvest of the last 10 days (`all:` terms only) | `all:"agent harness"` |
| `last30days` | a topic run through the last30days engine; every item it returns is a record | `AI agent harness engineering` |

```bash
.venv/bin/python cli.py feeds                       # every source
.venv/bin/python cli.py feeds --skip-kind last30days  # feeds only, ~15 s
.venv/bin/python cli.py feeds --only arxiv-agent-harness
.venv/bin/python cli.py resolve && .venv/bin/python cli.py export
```

`defaults` in `feeds.json` window each source to the last 45 days and 50
items (archive feeds serve their whole history); items with no date, such
as index-page links, are always kept. Retrieval stops there: ranking and
the weekly brief are the `frontier-scan` skill's job, reading `bookmarks.db`.

A later version of an arXiv paper joins the record of the version already
stored, as a second link. `feeds` names the sources that failed and exits
non-zero only when every one did, so a weekly job still resolves the rest.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python cli.py auth   # one-time consent -- setup details below
.venv/bin/python cli.py run    # fetch, resolve, export, then read media
```

<details>
<summary><strong>First-run setup: register an app and store the client id</strong></summary>

### 1. Register an app (one time, manual)

At [developer.x.com](https://developer.x.com):

- Create a project and app, then enable **User authentication settings**.
- App permissions: **Read**.
- Type of App: **Native App** (public client, so no client secret needed).
- Callback URI: `http://127.0.0.1:8765/callback`
- Website URL: anything you own.

Copy the **OAuth 2.0 Client ID**.

Bookmarks require OAuth 2.0 user context with the `bookmark.read`,
`tweet.read`, and `users.read` scopes. An app-only bearer token will not work,
no matter which tier it came from.

As of February 2026 X defaults new developers to pay-per-use; reading your own
account data is roughly $0.001 per resource. Confirm current rates against
your own dashboard.

### 2. Store the client id

```bash
mkdir -p ~/.config/x-bookmarks
printf '{"client_id": "YOUR_CLIENT_ID"}' > ~/.config/x-bookmarks/app.json
```

Or set `X_BOOKMARKS_CLIENT_ID` in the environment. Env wins over the file.

If you registered a confidential client instead of a native app, add
`"client_secret"` alongside it.

</details>

<details>
<summary><strong>The consent flow, and why the redirect "fails"</strong></summary>

```bash
.venv/bin/python cli.py auth
```

Open the printed URL, authorize, then paste back the URL your browser was
redirected to. That page will fail to load -- expected, nothing is listening
on that port. The address bar is what matters.

The refresh token is stored at `~/.config/x-bookmarks/token.json` (mode 0600)
and refreshes silently from then on. You only repeat this if you revoke access.

</details>

Here it is after a full run:

```
$ cli.py status
store:     ~/x-bookmarks/store
bookmarks: 198

records by status:
  verified     195
  unresolved   2
  inferred     1

links by status:
  verified     121
  unresolved   3

links with stored content: 121
```

## Commands

```bash
.venv/bin/python cli.py run          # fetch, resolve, export, then read media
.venv/bin/python cli.py fetch        # bookmarks only, no content
.venv/bin/python cli.py resolve      # resolve links already stored
.venv/bin/python cli.py status       # what is on disk
.venv/bin/python cli.py threads      # walk threads for stored bookmarks
.venv/bin/python cli.py media        # read the words in videos and pictures
.venv/bin/python cli.py export       # rebuild bookmarks.db from the store
```

Useful flags:

```bash
cli.py fetch --max-pages 1      # first 100 bookmarks, for a smoke test
cli.py resolve --limit 20       # resolve a slice at a time
cli.py resolve --all            # re-resolve links already verified; a
                                # shorter re-fetch never replaces stored
                                # text, and page snapshots are left alone
cli.py resolve --repair         # one-time: reset X-post links stored by the
                                # old scraping path, re-resolve via the API,
                                # relabel stored notices to AI agents,
                                # derive every record's status again, and put
                                # back creation dates that re-fetches moved
cli.py threads --id 123         # walk one bookmark's thread, even if walked
cli.py threads --limit 10       # at most 10 searches this run
cli.py media --limit 20         # shortest first, so pictures come before video
cli.py media --id 123           # read one bookmark's media again
cli.py --store /path/to/store   # somewhere other than ./store
```

### Reading videos and pictures

`run` ends with this step, after its export, because a long talk takes minutes;
`media` does it alone. It reads only what was never read. A failed read is retried
like a failed link, except when this machine is offline: then the step waits up to
three minutes, and stops with nothing marked if the network stays down. Pictures
use the text recognition built into macOS, installed with
`requirements.txt`. Videos need two programs and two model files (1.6 GB):

```bash
brew install ffmpeg whisper-cpp
mkdir -p ~/.cache/whisper.cpp && cd ~/.cache/whisper.cpp
curl -LO https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
curl -LO https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v6.2.0.bin
```

A machine without them says so and leaves those entries unread. The second
file detects speech: without it, Whisper invents words for silent clips. Music
can still pass it, so a transcript of three distinct words or fewer is not
stored as speech; the reason quotes it.

### Threads and what they cost

`resolve` walks a thread once: a post that replies to its own author, or the
opening post of a conversation that drew replies. That happens when the
bookmark first arrives, or on a later run if the walk failed, was over the
search cap, or the post had no replies yet. Each walk is one recent search,
`conversation_id:<id> from:<author>`, one page of at most 100 posts, billed
per post returned; at most 50 searches run per command. The author's replies to other people come back in that
search and are dropped, so a popular post can cost more than its thread.
Recent search reaches back 7 days. A self-reply older than that is marked
`blocked` without a call; an older opening post is not walked at all.
`threads` runs the same walk over bookmarks already stored.

A capped or partially failed fetch exits non-zero and says so: an incremental
re-run stops at the first fully known page, so the only way to recover a gap
before it ages out of the 800-bookmark window is `fetch --full`.

Every command is safe to re-run and safe to interrupt. Content is written as
each item completes -- fetch persists page by page, resolve record by record --
so a crash keeps everything retrieved up to that point.

## The 800-bookmark ceiling

`GET /2/users/:id/bookmarks` returns at most the **800 most recent** bookmarks.
That is an endpoint limit, not a client one.

The practical consequence: this store is the only durable record beyond 800.
As new bookmarks accumulate the API window slides forward and older items
become permanently unreachable. So the store is append-only -- a record that
has aged out of the API is never removed, and re-running can only add or
enrich, never destroy.

Bookmarks already older than the window when you first run this are not
recoverable here. A data archive export from X is the only route to those.

## Store layout

```
store/
  bookmarks/<id>.json   one self-contained record per bookmark
  manifest.jsonl        append-only index, one line per bookmark
bookmarks.db            SQLite copy (untracked), rebuilt by `run` and `export`
```

`bookmarks.db` is a derived artifact: three tables (`bookmarks`, `links`,
`media`) for querying, with each full record preserved in a JSON column. It exists so other
machines get the content without re-fetching against the API's sliding window.
Regenerate it; never hand-edit it.

### Moving it between machines

`bookmarks.db` is not in git. Pull it from the machine that fetches:

```bash
./pull-db.sh user@host:x-bookmarks/bookmarks.db
# or set X_BOOKMARKS_PEER to that source and run ./pull-db.sh
```

The peer's file lands in `.incoming/peer.db`. On a machine with a store and
`.venv`, it is merged through `cli.py import` (append-only, no status
downgrade) and `bookmarks.db` is re-exported. On a machine with no store,
`bookmarks.db` is replaced only if the pulled copy holds every bookmark id the
local one has; otherwise the script stops and leaves it alone.

### Record shape

Each record is one `BookmarkRecord`: `id`, `text`, `created_at`, `lang`,
`author {id, username, name}`, `links`, `media`, `metrics`, `referenced`,
`article`, `resolve_status`, `retrieved_at`, and `source`, plus
`conversation_id` and `thread` where they apply (`x_bookmarks/records.py`,
`BookmarkRecord`). The fields that carry retrieved content:

- `links[]` -- one entry per outbound link. `short_url` is the t.co form and
  is a link's stable identity: resolution rewrites `expanded_url` to the
  post-redirect destination while the API keeps returning the original, so
  only `short_url` safely matches a stored link to a re-fetched one
  (`records.py`, `link_identity`). `text` holds the resolved content -- article body or
  video transcript, depending on `kind` -- and `reason` says why whenever
  `status` is not `verified`. `attempts` and `attempted_at` record the
  fetches tried so far.
- `article` -- when the bookmarked post is an X Article (long-form), its full
  body rides along on the bookmark itself: `text` is the whole piece, up to
  100,000 characters, and `preview` is the short teaser. Both arrive with the
  fetch at no extra API cost (`records.py`, `ArticleRecord`).
- `referenced[]` -- quoted, replied-to, or retweeted posts, each carrying its
  `text` and `author_username` where the API supplied them in the same
  response (`records.py`, `ReferencedRecord`). When the quoted post is itself an Article,
  `text` is the Article's title and body, not the bare t.co the post carries.
- `text` on the record, and on every `referenced[]` entry, is the whole post.
  The API truncates `text` at 280 characters and puts the full post under
  `note_tweet`; the fetch asks for both and stores the long one
  (`records.py`, `post_text`). `links[]` follows the same split: the API
  lists links in the first 280 characters under `entities` and the rest
  under `note_tweet.entities`, and both are stored (`build_links`).
- `media[]` -- for a photo, `url` is the image. For video and GIFs it is the
  highest-bitrate mp4 from the API's `variants`, with `preview_image_url` the
  thumbnail. The file itself is not kept. A video with no playable url
  says why in its `reason`. After `media` has read an entry, `text` holds the
  words, `text_by` names the program that produced them, and `text_status` and
  `text_reason` work as on a link: `blocked` means there was nothing to read (no
  speech, no text), `inferred` that lines too unclear to trust were left out.
  These do not change the record's own `resolve_status`.
- `thread` -- present once a thread walk ran. `posts` is the whole
  same-author thread in order, the bookmarked post included, each with `id`,
  `text`, and `created_at`; `status` and `reason` work as on a link.

Reading it downstream:

```python
import json, glob
for path in glob.glob("store/bookmarks/*.json"):
    record = json.load(open(path))
    for link in record["links"]:
        if link["status"] == "verified":
            print(record["id"], link["kind"], len(link["text"]))
```

Records are stored raw and never summarized -- a consumer can always
summarize, but can never un-summarize.

## Status vocabulary

Every record and link carries an honest status:

| status | meaning |
|---|---|
| `verified` | content retrieved and confirmed |
| `unresolved` | fetch attempted and failed; `reason` says why |
| `blocked` | cannot be attempted (image, private-address host, another author's X Article) |
| `inferred` | partial -- some content captured, some known missing; `reason` says what |
| `pending` | not yet attempted |

A record whose links partly failed reads `inferred`, never `verified`. So
does a record whose links all resolved but whose own content is incomplete:
a video stored as a thumbnail only, or a `thread` that is not `verified`
(`records.py`, `rollup_status`). A page whose extracted text is only a notice
addressed to AI agents is kept raw and marked `inferred`, not `verified`.
A record with no links and no such gap reads `verified` -- nothing to resolve
is a complete record.

## Tests

```bash
.venv/bin/python -m pytest tests/ -q
```

External services are mocked; transform logic is tested against a fixture
captured from a real API response shape. The whole suite runs without
credentials, so app registration blocks nothing.
