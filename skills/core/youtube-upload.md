# YouTube Upload Skill

## When to Use

Use the `youtube_upload` tool (capability `publish`, provider `youtube`) in a
pipeline's `publish` stage when the user wants the finished render pushed to
their YouTube channel instead of (or in addition to) a local `export_bundle`.

It uploads the video, then optionally sets a custom thumbnail and an SRT
caption track, and returns a schema-valid `publish_log` entry with
`status: "published"`, the `video_id` and `url`.

## Tool

| Tool | Capability | Notes |
|------|-----------|-------|
| `youtube_upload` | Upload video + thumbnail + captions | OAuth user channel, `privacy_status` defaults to `public` |
| `export_bundle` | Local packaging | Run first when the user also wants an offline bundle |

## Setup (one time)

Read `install_instructions` from the registry. In short: enable YouTube Data
API v3, create an OAuth client of type **Desktop app**, set
`YOUTUBE_CLIENT_SECRETS_FILE`, then run
`python -m tools.publishers.youtube_upload auth`. The tool reports
`UNAVAILABLE` until the token file exists. In a restricted shared installation,
surface this as an administrator setup request instead.

## Metadata Mapping

| Input | Source |
|-------|--------|
| `video_path` | `render_report.outputs[].path` (normally `projects/<id>/renders/final.mp4`) |
| `title` | SEO title from this stage (≤100 chars hard limit; aim ≤60 for YouTube search) |
| `description` | Prepared description + chapter lines (`0:00 - Intro` ...). First line must start at `0:00` for chapters to work |
| `tags` | Keyword tags (combined ≤500 chars) |
| `hashtags` | Appended to the description if missing; include `#shorts` for Shorts |
| `thumbnail_path` | `projects/<id>/exports/thumbnails/thumbnail.png` (16:9) — for Shorts use the `-1080x1920` variant only if a vertical thumbnail was approved |
| `subtitles_path` | `projects/<id>/assets/subtitles.srt` |
| `caption_language` / `default_language` | Narration language (`id` for Bahasa Indonesia, `en` for English) |
| `category_id` | `27` Education, `28` Science & Technology, `22` People & Blogs (default) |
| `made_for_kids` | Always ask if unclear; default `false` |
| `privacy_status` / `publish_at` | Default `public`. `publish_at` (ISO-8601) schedules it and forces private until then |

**Shorts:** vertical (9:16) and ≤3 minutes is classified as a Short
automatically; add `#shorts` to the title or description to be explicit.

## Approval Protocol (Binding)

Uploading is outward-facing and, at the default, **public**. Before calling
`execute`:

1. Call `youtube_upload.dry_run(inputs)` and present the `request_body`
   (title, description, tags, privacy, made-for-kids), thumbnail and caption
   paths to the user.
2. Get explicit approval for this specific upload. The publish gate's
   approval of the metadata is not approval to upload unless the user said so.
3. Log the choice in `decision_log` (`category: "provider_selection"`,
   `subject: "Publish destination"`), including the privacy status.

Never retry a failed `videos.insert` blindly — a partial failure may have
created a video already. Check the user's channel first.

## Reading the Result

- Persist `data["publish_log"]` as the stage artifact (merge with the
  `export_bundle` entry if both ran — one entry per platform/action).
- Always show `data["url"]` and every item in `data["warnings"]` verbatim:
  - **privacy mismatch** — the API project is not audited, so YouTube locked
    the video to private. Tell the user; they can publish manually in YouTube
    Studio or request the YouTube API compliance audit.
  - **thumbnail not set** — usually an unverified channel or an image over 2 MB.
  - **caption not uploaded** — the video is still live; captions can be added
    in YouTube Studio.
- Quota: the default project quota is 10,000 units/day and an upload is the
  most expensive call. On `quotaExceeded`, stop and tell the user rather than
  looping.
