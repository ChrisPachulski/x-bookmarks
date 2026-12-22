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


###############################################################################
# feeds
###############################################################################


def test_feeds_exits_non_zero_when_every_source_failed(tmp_path: Path) -> None:
    assert run_feeds(tmp_path, [DEAD_FEED]).returncode == 1


def test_feeds_exits_zero_when_only_some_sources_failed(tmp_path: Path) -> None:
    assert run_feeds(tmp_path, [DEAD_FEED, SKIPPED]).returncode == 0


def test_feeds_names_the_sources_that_failed(tmp_path: Path) -> None:
    assert "1 of 2 sources FAILED: dead" in run_feeds(tmp_path, [DEAD_FEED, SKIPPED]).stderr
