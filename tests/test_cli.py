"""Command line tests: exit codes the weekly feeds job depends on."""

###############################################################################
# Setup
###############################################################################

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEAD_FEED = {"name": "dead", "kind": "rss", "url": "http://127.0.0.1:9/feed"}
SKIPPED = {"name": "skipped", "kind": "last30days", "topic": "t"}


def run_feeds(tmp_path: Path, sources: list[dict]) -> subprocess.CompletedProcess[str]:
    """cli.py feeds over the given sources, with no last30days engine present."""
    listing = tmp_path / "feeds.json"
    listing.write_text(json.dumps({"sources": sources}), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "cli.py", "--store", str(tmp_path / "store"), "feeds",
         "--sources", str(listing), "--engine", str(tmp_path / "absent.py")],
        cwd=REPO, capture_output=True, text=True, timeout=60)


def run_media(tmp_path: Path, media: list[dict], path: str) -> subprocess.CompletedProcess[str]:
    """cli.py media over one stored bookmark, with only `path` to find programs on."""
    folder = tmp_path / "store" / "bookmarks"
    folder.mkdir(parents=True)
    (folder / "1.json").write_text(json.dumps({"id": "1", "links": [], "media": media}), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "cli.py", "--store", str(tmp_path / "store"), "media"],
        cwd=REPO, capture_output=True, text=True, timeout=60, env={"PATH": path})


###############################################################################
# media
###############################################################################


def test_media_names_the_program_this_machine_lacks(tmp_path: Path) -> None:
    video = {"media_key": "13_1", "kind": "video", "url": "https://video.twimg.com/a.mp4"}
    assert "whisper-cli" in run_media(tmp_path, [video], path="").stderr


def test_media_leaves_an_unreadable_kind_untouched(tmp_path: Path) -> None:
    video = {"media_key": "13_1", "kind": "video", "url": "https://video.twimg.com/a.mp4"}
    run_media(tmp_path, [video], path="")
    stored = json.loads((tmp_path / "store" / "bookmarks" / "1.json").read_text(encoding="utf-8"))
    assert "text_status" not in stored["media"][0]


def test_media_persists_what_it_read(tmp_path: Path) -> None:
    gif = {"media_key": "16_1", "kind": "animated_gif", "url": "https://video.twimg.com/a.mp4"}
    run_media(tmp_path, [gif], path="")
    stored = json.loads((tmp_path / "store" / "bookmarks" / "1.json").read_text(encoding="utf-8"))
    assert stored["media"][0]["text_status"] == "blocked"


###############################################################################
# feeds
###############################################################################


def test_feeds_exits_non_zero_when_every_source_failed(tmp_path: Path) -> None:
    assert run_feeds(tmp_path, [DEAD_FEED]).returncode == 1


def test_feeds_exits_zero_when_only_some_sources_failed(tmp_path: Path) -> None:
    assert run_feeds(tmp_path, [DEAD_FEED, SKIPPED]).returncode == 0


def test_feeds_names_the_sources_that_failed(tmp_path: Path) -> None:
    assert "1 of 2 sources FAILED: dead" in run_feeds(tmp_path, [DEAD_FEED, SKIPPED]).stderr
