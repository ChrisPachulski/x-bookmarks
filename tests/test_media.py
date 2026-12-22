"""Reading words out of stored media. The readers and the network are mocked."""

###############################################################################
# Setup
###############################################################################

import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from x_bookmarks import media

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
VIDEO = {"media_key": "13_1", "kind": "video", "duration_ms": 21_000,
         "url": "https://video.twimg.com/amplify_video/1/vid/a.mp4"}
PHOTO = {"media_key": "3_1", "kind": "photo", "duration_ms": None,
         "url": "https://pbs.twimg.com/media/a.jpg"}
NO_AUDIO_ERROR = "[out#0/wav] Output file does not contain any stream\nError opening output files"


def fake_tools(monkeypatch: pytest.MonkeyPatch, **results: tuple[int, str, str]) -> list[list[str]]:
    """Answer each command by name with (exit code, stdout, stderr); returns the commands run."""
    ran: list[list[str]] = []

    def run(command: list[str], **_: object) -> SimpleNamespace:
        ran.append(command)
        code, out, err = results.get(command[0].replace("-", "_"), (0, "", ""))
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    monkeypatch.setattr(subprocess, "run", run)
    return ran


def fake_lines(monkeypatch: pytest.MonkeyPatch, *lines: tuple[str, float]) -> None:
    monkeypatch.setattr(media, "download_picture", lambda url: b"picture")
    monkeypatch.setattr(media, "recognized_lines", lambda picture: list(lines))


###############################################################################
# Speech
###############################################################################


def test_speech_is_stored_as_the_video_text(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, whisper_cli=(0, " Welcome to the talk.\n", ""))
    read = media.with_text(VIDEO)
    assert (read["text"], read["text_status"]) == ("Welcome to the talk.", "verified")


def test_speech_names_the_program_that_read_it(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, whisper_cli=(0, "Hello.", ""))
    assert "whisper" in media.with_text(VIDEO)["text_by"]


def test_whisper_runs_behind_the_speech_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = fake_tools(monkeypatch, whisper_cli=(0, "Hello.", ""))
    media.with_text(VIDEO)
    assert "--vad" in ran[1]


def test_a_video_without_speech_is_blocked_with_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch)
    read = media.with_text(VIDEO)
    assert (read["text_status"], read["text_reason"]) == ("blocked", "no speech found in the audio")


@pytest.mark.parametrize("invented", ["Thank you.", "Bye.", "Thank you. Thank you.\nThank you."])
def test_a_stock_phrase_is_not_stored_as_speech(monkeypatch: pytest.MonkeyPatch, invented: str) -> None:
    fake_tools(monkeypatch, whisper_cli=(0, invented, ""))
    read = media.with_text(VIDEO)
    assert (read["text"], read["text_status"]) == ("", "blocked")


def test_the_reason_quotes_the_stock_phrase(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, whisper_cli=(0, "Thank you.", ""))
    assert "'Thank you.'" in media.with_text(VIDEO)["text_reason"]


def test_a_short_sentence_is_kept_as_speech(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, whisper_cli=(0, "He exists now, only in my memory.", ""))
    assert media.with_text(VIDEO)["text_status"] == "verified"


def test_speech_in_a_script_without_spaces_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, whisper_cli=(0, "这个真的很好用", ""))
    assert media.with_text(VIDEO)["text_status"] == "verified"


def test_a_video_without_an_audio_track_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, ffmpeg=(234, "", NO_AUDIO_ERROR))
    read = media.with_text(VIDEO)
    assert (read["text_status"], read["text_reason"]) == ("blocked", "the video has no audio track")


def test_a_video_that_will_not_download_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, ffmpeg=(8, "", "Server returned 404 Not Found"))
    read = media.with_text(VIDEO)
    assert read["text_status"] == "unresolved" and "404" in read["text_reason"]


def test_a_whisper_crash_is_unresolved_not_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, whisper_cli=(1, "", "failed to load model"))
    assert media.with_text(VIDEO)["text_status"] == "unresolved"


def test_a_tool_that_hangs_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    def hang(command: list[str], timeout: float, **_: object) -> None:
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(subprocess, "run", hang)
    assert "did not finish" in media.with_text(VIDEO)["text_reason"]


###############################################################################
# Pictures
###############################################################################


def test_picture_lines_are_joined_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_lines(monkeypatch, ("First", 1.0), ("Second", 0.5))
    read = media.with_text(PHOTO)
    assert (read["text"], read["text_status"]) == ("First\nSecond", "verified")


def test_ai_misread_with_a_lowercase_l_is_corrected(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_lines(monkeypatch, ("Al-driven tools, Also Alpha", 1.0))
    assert media.with_text(PHOTO)["text"] == "AI-driven tools, Also Alpha"


def test_unclear_lines_are_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_lines(monkeypatch, ("Clear", 1.0), ("KACH S340", 0.3))
    assert media.with_text(PHOTO)["text"] == "Clear"


def test_a_picture_with_unclear_lines_is_inferred(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_lines(monkeypatch, ("Clear", 1.0), ("KACH S340", 0.3))
    read = media.with_text(PHOTO)
    assert read["text_status"] == "inferred" and "1 of 2 lines" in read["text_reason"]


def test_a_picture_with_only_unclear_lines_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_lines(monkeypatch, ("KACH S340", 0.3))
    read = media.with_text(PHOTO)
    assert (read["text"], read["text_status"]) == ("", "blocked")


def test_a_picture_without_text_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_lines(monkeypatch)
    assert media.with_text(PHOTO)["text_reason"] == "no text found in the picture"


def test_a_failed_download_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(url: str) -> bytes:
        raise OSError("connection reset")

    monkeypatch.setattr(media, "download_picture", refuse)
    read = media.with_text(PHOTO)
    assert read["text_status"] == "unresolved" and "connection reset" in read["text_reason"]


###############################################################################
# This machine offline
###############################################################################

NO_NETWORK = (187, "", "Failed to resolve hostname video.twimg.com: nodename nor servname provided")


def test_an_offline_machine_leaves_the_entry_unmarked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, ffmpeg=NO_NETWORK)
    monkeypatch.setattr(media.time, "sleep", lambda seconds: None)
    assert media.with_text(VIDEO) == VIDEO


def test_a_short_outage_is_waited_out(monkeypatch: pytest.MonkeyPatch) -> None:
    results = {"ffmpeg": NO_NETWORK, "whisper_cli": (0, "Welcome to the talk.", "")}
    ran = fake_tools(monkeypatch, **results)

    def network_returns(seconds: float) -> None:
        fake_tools(monkeypatch, whisper_cli=results["whisper_cli"])

    monkeypatch.setattr(media.time, "sleep", network_returns)
    assert media.with_text(VIDEO)["text"] == "Welcome to the talk."
    assert len(ran) == 1


def test_a_missing_file_is_not_taken_for_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = fake_tools(monkeypatch, ffmpeg=(8, "", "Server returned 404 Not Found"))
    media.with_text(VIDEO)
    assert len(ran) == 1


def test_an_offline_picture_download_leaves_the_entry_unmarked(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(url: str) -> bytes:
        raise OSError("NameResolutionError: Failed to resolve 'pbs.twimg.com'")

    monkeypatch.setattr(media, "download_picture", refuse)
    monkeypatch.setattr(media.time, "sleep", lambda seconds: None)
    assert media.with_text(PHOTO) == PHOTO


###############################################################################
# Which entries are read
###############################################################################


def test_media_never_read_needs_reading() -> None:
    assert media.needs_reading(VIDEO, NOW)


def test_a_video_with_no_playable_url_is_not_read() -> None:
    assert not media.needs_reading({**VIDEO, "url": ""}, NOW)


@pytest.mark.parametrize("status", ["verified", "inferred", "blocked"])
def test_a_settled_reading_is_not_repeated(status: str) -> None:
    assert not media.needs_reading({**VIDEO, "text_status": status}, NOW)


@pytest.mark.parametrize(("days", "due"), [(0.5, False), (2, True)])
def test_a_failed_reading_waits_a_day_before_another_try(days: float, due: bool) -> None:
    last = (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    failed = {**VIDEO, "text_status": "unresolved", "text_attempts": 1, "text_attempted_at": last}
    assert media.needs_reading(failed, NOW) is due


def test_each_reading_counts_an_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, ffmpeg=(8, "", "timed out"))
    assert media.with_text({**VIDEO, "text_attempts": 1})["text_attempts"] == 2


def test_media_outside_x_is_never_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = fake_tools(monkeypatch)
    media.with_text({**VIDEO, "url": "https://twimg.com.evil.example/a.mp4"})
    assert ran == []


def test_a_gif_says_why_it_has_no_text() -> None:
    gif = {**VIDEO, "kind": "animated_gif"}
    assert media.with_text(gif)["text_status"] == "blocked"


def test_missing_programs_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media.shutil, "which", lambda name: None)
    assert "whisper-cli" in media.missing_tools("video")
