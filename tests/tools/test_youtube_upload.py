"""Tests for the youtube_upload publisher tool.

The YouTube client is mocked — tests/conftest.py blocks real network access.
Covers the tool contract, registry discovery, input validation, a schema-valid
publish_log, non-fatal thumbnail/caption failures, the unaudited-project
privacy downgrade, resumable-upload retries, and dry_run.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools.publishers import youtube_upload as yt_module
from tools.publishers.youtube_upload import YouTubeUpload
from tools.base_tool import ToolStatus, ToolTier
from tools.tool_registry import ToolRegistry
from schemas.artifacts import validate_artifact


class _HttpLikeError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.resp = MagicMock(status=status)


def _make_file(path: Path, data: bytes = b"\x00\x00\x00\x18ftypmp42fakevideo") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _fake_client(privacy="public", chunk_side_effect=None):
    client = MagicMock()
    request = MagicMock()
    response = {"id": "abc123XYZ", "status": {"privacyStatus": privacy}}
    request.next_chunk.side_effect = chunk_side_effect or [(None, response)]
    client.videos.return_value.insert.return_value = request
    return client


@pytest.fixture
def patched(monkeypatch):
    """Patch the API client and media wrapper; return a holder to swap the client."""
    holder = {"client": _fake_client()}
    monkeypatch.setattr(YouTubeUpload, "_build_client", lambda self: holder["client"])
    monkeypatch.setattr(
        YouTubeUpload, "_media", staticmethod(lambda path, mimetype=None, resumable=False: str(path))
    )
    monkeypatch.setattr(yt_module.time, "sleep", lambda s: None)
    return holder


def test_contract_metadata():
    info = YouTubeUpload().get_info()
    assert info["name"] == "youtube_upload"
    assert info["capability"] == "publish"
    assert info["provider"] == "youtube"
    assert info["tier"] == ToolTier.PUBLISH.value
    assert info["resource_profile"]["network_required"] is True
    assert "env:YOUTUBE_CLIENT_SECRETS_FILE" in info["dependencies"]


def test_registry_discovers_tool():
    reg = ToolRegistry()
    reg.discover()
    assert "youtube_upload" in reg._tools
    assert reg._tools["youtube_upload"].capability == "publish"


def test_status_unavailable_without_env(monkeypatch):
    monkeypatch.delenv("YOUTUBE_CLIENT_SECRETS_FILE", raising=False)
    assert YouTubeUpload().get_status() == ToolStatus.UNAVAILABLE


def test_status_requires_token_file(monkeypatch, tmp_path):
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRETS_FILE", str(tmp_path / "secret.json"))
    monkeypatch.setenv("YOUTUBE_TOKEN_FILE", str(tmp_path / "token.json"))
    assert YouTubeUpload().get_status() == ToolStatus.UNAVAILABLE
    (tmp_path / "token.json").write_text("{}", encoding="utf-8")
    assert YouTubeUpload().get_status() == ToolStatus.AVAILABLE


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"title": "x" * 101}, "title is 101 chars"),
        ({"title": "a <b> c"}, "must not contain"),
        ({"description": "d" * 5001}, "description is 5001 chars"),
        ({"tags": ["t" * 100] * 6}, "tags total"),
        ({"thumbnail_path": "/nope/thumb.png"}, "thumbnail_path provided but not found"),
    ],
)
def test_validation_errors(tmp_path, patched, overrides, message):
    video = _make_file(tmp_path / "final.mp4")
    result = YouTubeUpload().execute({"video_path": str(video), "title": "OK", **overrides})
    assert result.success is False
    assert message in result.error
    patched["client"].videos.assert_not_called()


def test_missing_video_errors(tmp_path, patched):
    result = YouTubeUpload().execute({"video_path": str(tmp_path / "nope.mp4"), "title": "X"})
    assert result.success is False
    assert "not found" in result.error


def test_successful_upload_with_thumbnail_and_captions(tmp_path, patched):
    video = _make_file(tmp_path / "projects" / "demo" / "renders" / "final.mp4")
    thumb = _make_file(tmp_path / "thumb.png", b"\x89PNG")
    subs = tmp_path / "subs.srt"
    subs.write_text("1\n00:00:00,000 --> 00:00:01,000\nhai\n", encoding="utf-8")

    result = YouTubeUpload().execute(
        {
            "video_path": str(video),
            "title": "Qwen 3 dalam 60 Detik",
            "description": "Penjelasan singkat.",
            "tags": ["ai", "qwen"],
            "hashtags": ["shorts", "#ai"],
            "thumbnail_path": str(thumb),
            "subtitles_path": str(subs),
            "default_language": "id",
            "timestamp": "2026-10-21T10:30:00+00:00",
        }
    )
    assert result.success is True, result.error
    assert result.data["url"] == "https://youtu.be/abc123XYZ"
    assert result.data["thumbnail_set"] is True
    assert result.data["caption_uploaded"] is True
    # '#shorts' makes this a Short, so the API thumbnail is not its Shorts cover.
    assert result.data["warnings"] == [yt_module.SHORTS_COVER_WARNING]

    log = result.data["publish_log"]
    validate_artifact("publish_log", log)
    entry = log["entries"][0]
    assert entry["status"] == "published"
    assert entry["platform"] == "youtube"
    assert entry["video_id"] == "abc123XYZ"
    assert entry["visibility"] == "public"

    client = patched["client"]
    body = client.videos.return_value.insert.call_args.kwargs["body"]
    assert body["status"] == {"privacyStatus": "public", "selfDeclaredMadeForKids": False}
    assert body["snippet"]["tags"] == ["ai", "qwen"]
    assert body["snippet"]["defaultLanguage"] == "id"
    assert body["snippet"]["description"].endswith("#shorts #ai")
    client.thumbnails.return_value.set.assert_called_once()
    caption_body = client.captions.return_value.insert.call_args.kwargs["body"]
    assert caption_body["snippet"]["language"] == "id"


def test_thumbnail_and_caption_failures_are_warnings(tmp_path, patched):
    client = patched["client"]
    client.thumbnails.return_value.set.return_value.execute.side_effect = _HttpLikeError(403)
    client.captions.return_value.insert.return_value.execute.side_effect = _HttpLikeError(400)
    video = _make_file(tmp_path / "final.mp4")
    thumb = _make_file(tmp_path / "thumb.png", b"\x89PNG")
    subs = _make_file(tmp_path / "subs.srt", b"1\n")

    result = YouTubeUpload().execute(
        {"video_path": str(video), "title": "T", "thumbnail_path": str(thumb), "subtitles_path": str(subs)}
    )
    assert result.success is True
    assert result.data["thumbnail_set"] is False
    assert result.data["caption_uploaded"] is False
    assert len(result.data["warnings"]) == 2
    assert "verified channel" in result.data["warnings"][0]


@pytest.mark.parametrize(
    "probed, expect_warning",
    [((1080, 1920, 41.0), True), ((1920, 1080, 41.0), False), ((1080, 1920, 600.0), False), (None, False)],
)
def test_shorts_cover_warning_from_video_shape(tmp_path, patched, monkeypatch, probed, expect_warning):
    monkeypatch.setattr(yt_module, "_probe_video", lambda path: probed)
    video = _make_file(tmp_path / "final.mp4")
    thumb = _make_file(tmp_path / "thumb.png", b"\x89PNG")
    inputs = {"video_path": str(video), "title": "T", "thumbnail_path": str(thumb)}

    result = YouTubeUpload().execute(inputs)
    assert result.success is True
    assert result.data["thumbnail_set"] is True
    assert (yt_module.SHORTS_COVER_WARNING in result.data["warnings"]) is expect_warning

    note = YouTubeUpload().dry_run(inputs)["shorts_cover_note"]
    assert (note == yt_module.SHORTS_COVER_WARNING) is expect_warning


def test_no_shorts_cover_warning_without_thumbnail(tmp_path, patched, monkeypatch):
    monkeypatch.setattr(yt_module, "_probe_video", lambda path: (1080, 1920, 41.0))
    video = _make_file(tmp_path / "final.mp4")
    inputs = {"video_path": str(video), "title": "T", "hashtags": ["shorts"]}
    assert YouTubeUpload().execute(inputs).data["warnings"] == []
    assert YouTubeUpload().dry_run(inputs)["shorts_cover_note"] is None


def test_privacy_downgrade_warns(tmp_path, patched):
    patched["client"] = _fake_client(privacy="private")
    video = _make_file(tmp_path / "final.mp4")
    result = YouTubeUpload().execute({"video_path": str(video), "title": "T"})
    assert result.success is True
    assert result.data["privacy_status"] == "private"
    assert result.data["publish_log"]["entries"][0]["visibility"] == "private"
    assert any("Unaudited" in w for w in result.data["warnings"])


def test_publish_at_forces_private(tmp_path, patched):
    patched["client"] = _fake_client(privacy="private")
    video = _make_file(tmp_path / "final.mp4")
    result = YouTubeUpload().execute(
        {"video_path": str(video), "title": "T", "publish_at": "2026-11-01T09:00:00Z"}
    )
    assert result.success is True
    body = patched["client"].videos.return_value.insert.call_args.kwargs["body"]
    assert body["status"]["privacyStatus"] == "private"
    assert body["status"]["publishAt"] == "2026-11-01T09:00:00Z"
    assert result.data["warnings"] == []


def test_retries_transient_upload_errors(tmp_path, patched):
    response = {"id": "vid1", "status": {"privacyStatus": "public"}}
    patched["client"] = _fake_client(chunk_side_effect=[_HttpLikeError(503), (None, None), (None, response)])
    video = _make_file(tmp_path / "final.mp4")
    result = YouTubeUpload().execute({"video_path": str(video), "title": "T"})
    assert result.success is True
    assert result.data["video_id"] == "vid1"


def test_non_retryable_upload_error_fails(tmp_path, patched):
    patched["client"] = _fake_client(chunk_side_effect=[_HttpLikeError(403)])
    video = _make_file(tmp_path / "final.mp4")
    result = YouTubeUpload().execute({"video_path": str(video), "title": "T"})
    assert result.success is False
    assert "YouTube upload failed" in result.error
    entry = result.data["publish_log"]["entries"][0]
    assert entry["status"] == "failed"
    validate_artifact("publish_log", result.data["publish_log"])


def test_dry_run_does_not_call_api(tmp_path, patched):
    video = _make_file(tmp_path / "final.mp4")
    report = YouTubeUpload().dry_run({"video_path": str(video), "title": "T", "privacy_status": "unlisted"})
    assert report["validation_error"] is None
    assert report["request_body"]["status"]["privacyStatus"] == "unlisted"
    patched["client"].videos.assert_not_called()

    bad = YouTubeUpload().dry_run({"video_path": str(video), "title": "x" * 200})
    assert bad["would_execute"] is False
    assert bad["request_body"] is None
