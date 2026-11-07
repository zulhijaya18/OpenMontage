"""YouTube uploader — the networked PUBLISH-tier provider.

Uploads a finished render to the authenticated user's YouTube channel via the
YouTube Data API v3, then (optionally) sets a custom thumbnail and uploads an
SRT caption track. Returns a schema-valid `publish_log` entry with
`status: "published"`.

Auth is the OAuth installed-app flow (a user channel, not a service account),
so it does not go through `tools/google_credentials.py`. Run once:

    python -m tools.publishers.youtube_upload auth

which opens a browser consent screen and stores a refresh token at
`YOUTUBE_TOKEN_FILE` (default `~/.config/openmontage/youtube_token.json`).

Note: Google locks videos uploaded by an *unaudited* API project to private,
whatever `privacy_status` was requested. The tool reads back the resulting
privacy status and reports a warning instead of claiming a public upload.

Shorts: `thumbnails.set` succeeds but only changes the 16:9 thumbnail used in
search and on the watch page. The vertical Shorts cover (channel Shorts tab,
Shorts shelf) cannot be set through the Data API, so the tool warns whenever a
thumbnail is set on a Short.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    RetryPolicy,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolStatus,
    ToolTier,
)

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    # captions.insert needs force-ssl; thumbnails.set accepts either.
    "https://www.googleapis.com/auth/youtube.force-ssl",
    # Read-only channel analytics (views per day, CTR, retention) for performance reviews.
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
DEFAULT_TOKEN_FILE = "~/.config/openmontage/youtube_token.json"

MAX_TITLE_CHARS = 100
MAX_DESCRIPTION_CHARS = 5000
MAX_TAGS_CHARS = 500
CHUNK_SIZE = 8 * 1024 * 1024
MAX_UPLOAD_RETRIES = 8
RETRYABLE_STATUS = {500, 502, 503, 504}
SHORTS_MAX_SECONDS = 180
SHORTS_COVER_WARNING = (
    "Custom thumbnail was set, but YouTube does not use API thumbnails as the Shorts cover "
    "(channel Shorts tab, Shorts shelf); that vertical cover cannot be set through the Data API. "
    "Upload a 9:16 image in YouTube Studio on desktop (Details > Thumbnail) where custom Shorts "
    "thumbnails are available, or pick a frame in the YouTube mobile app."
)


def _token_path() -> Path:
    return Path(os.environ.get("YOUTUBE_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()


def _probe_video(path: Path) -> Optional[tuple[int, int, float]]:
    """(width, height, duration_seconds) via ffprobe, or None if it cannot be read."""
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        info = json.loads(out)
        stream = info["streams"][0]
        return int(stream["width"]), int(stream["height"]), float(info["format"]["duration"])
    except Exception:
        return None


def _client_secrets_path() -> Optional[Path]:
    val = os.environ.get("YOUTUBE_CLIENT_SECRETS_FILE")
    return Path(val).expanduser() if val else None


def _save_credentials(creds: Any) -> None:
    path = _token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(creds.to_json(), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover - non-POSIX filesystems
        pass


def authorize() -> Path:
    """Run the one-time browser consent flow and store the refresh token."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    secrets = _client_secrets_path()
    if not secrets or not secrets.is_file():
        raise SystemExit(
            "YOUTUBE_CLIENT_SECRETS_FILE must point to the OAuth client JSON "
            "(Google Cloud Console → Credentials → OAuth client ID → Desktop app)."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(secrets), SCOPES)
    creds = flow.run_local_server(port=0, prompt="select_account consent")
    _save_credentials(creds)
    return _token_path()


class YouTubeUpload(BaseTool):
    name = "youtube_upload"
    version = "0.1.0"
    tier = ToolTier.PUBLISH
    capability = "publish"
    provider = "youtube"
    stability = ToolStability.BETA
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.STOCHASTIC
    runtime = ToolRuntime.API

    dependencies = [
        "env:YOUTUBE_CLIENT_SECRETS_FILE",
        "python:googleapiclient",
        "python:google_auth_oauthlib",
    ]
    install_instructions = (
        "1) pip install google-api-python-client google-auth-oauthlib. "
        "2) In Google Cloud Console enable 'YouTube Data API v3' and create an "
        "OAuth client ID of type 'Desktop app'; download its JSON. "
        "3) Set YOUTUBE_CLIENT_SECRETS_FILE=/path/to/client_secret.json in .env "
        "(optional YOUTUBE_TOKEN_FILE, default ~/.config/openmontage/youtube_token.json). "
        "4) Run once: python -m tools.publishers.youtube_upload auth. "
        "Public uploads require the API project to pass Google's YouTube API "
        "compliance audit; unaudited projects have uploads locked to private. "
        "Custom thumbnails require a verified channel."
    )

    agent_skills = []

    capabilities = ["upload_video", "set_thumbnail", "upload_captions", "write_publish_log"]
    supports = {
        "uploads": True,
        "thumbnail": True,
        "captions": True,
        "scheduled_publish": True,
        "free": True,
    }
    best_for = [
        "publishing a finished render straight to the user's YouTube channel",
        "uploading Shorts with title, description, tags, thumbnail and SRT captions",
    ]
    not_good_for = [
        "other platforms (TikTok, Instagram) — use export_bundle and upload manually",
        "generating SEO metadata or thumbnails (the publish-director prepares those)",
    ]

    input_schema = {
        "type": "object",
        "required": ["video_path", "title"],
        "properties": {
            "video_path": {
                "type": "string",
                "description": "Path to the final rendered video (from render_report.outputs[].path).",
            },
            "title": {"type": "string", "maxLength": MAX_TITLE_CHARS},
            "description": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": f"Keyword tags; combined length must stay under {MAX_TAGS_CHARS} chars.",
            },
            "hashtags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Appended to the end of the description (e.g. '#shorts').",
            },
            "category_id": {
                "type": "string",
                "default": "22",
                "description": "YouTube category id (22 People & Blogs, 27 Education, 28 Science & Technology).",
            },
            "privacy_status": {
                "type": "string",
                "enum": ["public", "unlisted", "private"],
                "default": "public",
            },
            "publish_at": {
                "type": "string",
                "description": "ISO-8601 time to go public. Forces privacy_status=private until then.",
            },
            "made_for_kids": {"type": "boolean", "default": False},
            "default_language": {"type": "string", "description": "BCP-47, e.g. 'id' or 'en'."},
            "thumbnail_path": {"type": "string"},
            "subtitles_path": {"type": "string", "description": "SRT caption file."},
            "caption_language": {"type": "string", "default": "id"},
            "caption_name": {"type": "string", "default": ""},
            "project_name": {"type": "string"},
            "timestamp": {
                "type": "string",
                "description": "Override the ISO-8601 timestamp (mainly for deterministic tests).",
            },
        },
    }
    output_schema = {
        "type": "object",
        "properties": {
            "publish_log": {"type": "object"},
            "video_id": {"type": "string"},
            "url": {"type": "string"},
            "privacy_status": {"type": "string"},
            "thumbnail_set": {"type": "boolean"},
            "caption_uploaded": {"type": "boolean"},
            "warnings": {"type": "array", "items": {"type": "string"}},
        },
    }

    resource_profile = ResourceProfile(
        cpu_cores=1, ram_mb=256, vram_mb=0, disk_mb=0, network_required=True
    )
    retry_policy = RetryPolicy(max_retries=0)
    side_effects = [
        "uploads a video to the authenticated YouTube channel (public by default)",
        "sets the video's thumbnail and caption track when provided",
        "refreshes and rewrites the OAuth token file",
    ]
    user_visible_verification = [
        "Open the returned URL / YouTube Studio and confirm title, description, tags, thumbnail, captions and visibility",
    ]

    # ---- Status ----

    def get_status(self) -> ToolStatus:
        status = super().get_status()
        if status != ToolStatus.AVAILABLE:
            return status
        if not _token_path().is_file():
            return ToolStatus.UNAVAILABLE
        return status

    # ---- Validation / payload ----

    def _validate(self, inputs: dict[str, Any]) -> Optional[str]:
        video = Path(inputs.get("video_path", "")).expanduser()
        if not video.is_file():
            return f"video_path not found: {video}"
        title = (inputs.get("title") or "").strip()
        if not title:
            return "title is required"
        if len(title) > MAX_TITLE_CHARS:
            return f"title is {len(title)} chars; YouTube allows {MAX_TITLE_CHARS}"
        if "<" in title or ">" in title:
            return "title must not contain '<' or '>'"
        description = self._full_description(inputs)
        if len(description) > MAX_DESCRIPTION_CHARS:
            return f"description is {len(description)} chars; YouTube allows {MAX_DESCRIPTION_CHARS}"
        tags = inputs.get("tags") or []
        # YouTube counts quoted multi-word tags plus separating commas.
        tags_len = sum(len(t) + (2 if " " in t else 0) for t in tags) + max(len(tags) - 1, 0)
        if tags_len > MAX_TAGS_CHARS:
            return f"tags total {tags_len} chars; YouTube allows {MAX_TAGS_CHARS}"
        for key in ("subtitles_path", "thumbnail_path"):
            val = inputs.get(key)
            if val and not Path(val).expanduser().is_file():
                return f"{key} provided but not found: {val}"
        return None

    @staticmethod
    def _full_description(inputs: dict[str, Any]) -> str:
        description = inputs.get("description", "") or ""
        hashtags = [h if h.startswith("#") else f"#{h}" for h in inputs.get("hashtags") or []]
        missing = [h for h in hashtags if h not in description]
        if missing:
            description = (description.rstrip() + "\n\n" + " ".join(missing)).strip()
        return description

    def _is_short(self, inputs: dict[str, Any]) -> bool:
        """A '#shorts' tag in the title/description, or a vertical video of at most 3 minutes."""
        text = f"{inputs.get('title', '')} {self._full_description(inputs)}".lower()
        if "#shorts" in text:
            return True
        probed = _probe_video(Path(inputs.get("video_path", "")).expanduser())
        return bool(probed and probed[1] > probed[0] and probed[2] <= SHORTS_MAX_SECONDS)

    def _build_body(self, inputs: dict[str, Any]) -> dict[str, Any]:
        snippet: dict[str, Any] = {
            "title": inputs["title"].strip(),
            "description": self._full_description(inputs),
            "categoryId": str(inputs.get("category_id", "22")),
        }
        if inputs.get("tags"):
            snippet["tags"] = list(inputs["tags"])
        if inputs.get("default_language"):
            snippet["defaultLanguage"] = inputs["default_language"]
            snippet["defaultAudioLanguage"] = inputs["default_language"]

        status: dict[str, Any] = {
            "privacyStatus": inputs.get("privacy_status", "public"),
            "selfDeclaredMadeForKids": bool(inputs.get("made_for_kids", False)),
        }
        if inputs.get("publish_at"):
            # YouTube only honours publishAt on private videos.
            status["privacyStatus"] = "private"
            status["publishAt"] = inputs["publish_at"]
        return {"snippet": snippet, "status": status}

    def dry_run(self, inputs: dict[str, Any]) -> dict[str, Any]:
        report = super().dry_run(inputs)
        error = self._validate(inputs)
        report.update(
            {
                "would_execute": error is None and report["status"] == ToolStatus.AVAILABLE.value,
                "validation_error": error,
                "request_body": self._build_body(inputs) if error is None else None,
                "thumbnail_path": inputs.get("thumbnail_path"),
                "subtitles_path": inputs.get("subtitles_path"),
                "shorts_cover_note": (
                    SHORTS_COVER_WARNING
                    if error is None and inputs.get("thumbnail_path") and self._is_short(inputs)
                    else None
                ),
            }
        )
        return report

    # ---- API client ----

    def _build_client(self) -> Any:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        token = _token_path()
        if not token.is_file():
            raise RuntimeError(
                f"No YouTube token at {token}. Run: python -m tools.publishers.youtube_upload auth"
            )
        creds = Credentials.from_authorized_user_file(str(token), SCOPES)
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                _save_credentials(creds)
            else:
                raise RuntimeError(
                    "YouTube token is invalid. Re-run: python -m tools.publishers.youtube_upload auth"
                )
        return build("youtube", "v3", credentials=creds, cache_discovery=False)

    @staticmethod
    def _media(path: Path, mimetype: Optional[str] = None, resumable: bool = False) -> Any:
        from googleapiclient.http import MediaFileUpload

        kwargs: dict[str, Any] = {"resumable": resumable}
        if resumable:
            kwargs["chunksize"] = CHUNK_SIZE
        if mimetype:
            kwargs["mimetype"] = mimetype
        return MediaFileUpload(str(path), **kwargs)

    @staticmethod
    def _http_status(exc: Exception) -> Optional[int]:
        resp = getattr(exc, "resp", None)
        status = getattr(resp, "status", None)
        try:
            return int(status) if status is not None else None
        except (TypeError, ValueError):
            return None

    def _resumable_upload(self, request: Any) -> dict[str, Any]:
        response = None
        retries = 0
        while response is None:
            try:
                _, response = request.next_chunk()
            except Exception as exc:
                status = self._http_status(exc)
                retryable = status in RETRYABLE_STATUS or (status is None and isinstance(exc, (IOError, ConnectionError)))
                if not retryable or retries >= MAX_UPLOAD_RETRIES:
                    raise
                retries += 1
                time.sleep(min(2**retries, 60) * random.uniform(0.5, 1.0))
        return response

    # ---- Execution ----

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        error = self._validate(inputs)
        if error:
            return ToolResult(success=False, error=error)

        start = time.time()
        video_path = Path(inputs["video_path"]).expanduser()
        body = self._build_body(inputs)
        requested_privacy = body["status"]["privacyStatus"]
        timestamp = inputs.get("timestamp") or datetime.now(timezone.utc).isoformat()
        metadata_used = {
            "title": body["snippet"]["title"],
            "description": body["snippet"]["description"],
            "hashtags": list(inputs.get("hashtags") or []),
        }

        try:
            youtube = self._build_client()
            request = youtube.videos().insert(
                part="snippet,status",
                body=body,
                media_body=self._media(video_path, resumable=True),
            )
            response = self._resumable_upload(request)
        except Exception as exc:
            entry = {
                "platform": "youtube",
                "status": "failed",
                "timestamp": timestamp,
                "metadata_used": metadata_used,
                "error": str(exc),
            }
            return ToolResult(
                success=False,
                error=f"YouTube upload failed: {exc}",
                data={"publish_log": {"version": "1.0", "entries": [entry]}},
                duration_seconds=time.time() - start,
            )

        video_id = response["id"]
        url = f"https://youtu.be/{video_id}"
        warnings: list[str] = []

        actual_privacy = (response.get("status") or {}).get("privacyStatus", requested_privacy)
        if actual_privacy != requested_privacy:
            warnings.append(
                f"Requested privacy '{requested_privacy}' but YouTube set '{actual_privacy}'. "
                "Unaudited API projects have uploads locked to private — request a YouTube API "
                "compliance audit, or publish manually in YouTube Studio."
            )

        thumbnail_set = False
        if inputs.get("thumbnail_path"):
            try:
                youtube.thumbnails().set(
                    videoId=video_id,
                    media_body=self._media(Path(inputs["thumbnail_path"]).expanduser()),
                ).execute()
                thumbnail_set = True
                if self._is_short(inputs):
                    warnings.append(SHORTS_COVER_WARNING)
            except Exception as exc:
                warnings.append(
                    f"Thumbnail not set ({exc}). Custom thumbnails need a verified channel "
                    "(youtube.com/verify) and an image under 2 MB."
                )

        caption_uploaded = False
        if inputs.get("subtitles_path"):
            try:
                youtube.captions().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "videoId": video_id,
                            "language": inputs.get("caption_language", "id"),
                            "name": inputs.get("caption_name", ""),
                            "isDraft": False,
                        }
                    },
                    media_body=self._media(
                        Path(inputs["subtitles_path"]).expanduser(),
                        mimetype="application/octet-stream",
                    ),
                ).execute()
                caption_uploaded = True
            except Exception as exc:
                warnings.append(f"Caption track not uploaded ({exc}).")

        entry: dict[str, Any] = {
            "platform": "youtube",
            "status": "published",
            "url": url,
            "video_id": video_id,
            "visibility": actual_privacy,
            "timestamp": timestamp,
            "metadata_used": metadata_used,
        }
        publish_log = {"version": "1.0", "entries": [entry]}
        try:
            from schemas.artifacts import validate_artifact

            validate_artifact("publish_log", publish_log)
        except Exception as exc:  # pragma: no cover - defensive
            return ToolResult(success=False, error=f"publish_log failed schema validation: {exc}")

        return ToolResult(
            success=True,
            data={
                "publish_log": publish_log,
                "video_id": video_id,
                "url": url,
                "privacy_status": actual_privacy,
                "publish_at": body["status"].get("publishAt"),
                "thumbnail_set": thumbnail_set,
                "caption_uploaded": caption_uploaded,
                "warnings": warnings,
            },
            artifacts=[url],
            duration_seconds=time.time() - start,
        )


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "auth":
        from tools.base_tool import _load_dotenv

        _load_dotenv()
        print(f"Saved YouTube token to {authorize()}")
    else:
        print("Usage: python -m tools.publishers.youtube_upload auth")
        sys.exit(1)
