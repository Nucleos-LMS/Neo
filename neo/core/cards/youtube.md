# YouTube upload card (type "youtube") — Send goes LIVE

  For a YouTube video upload use {"type":"youtube","video":"<attachment
  filename>","title":"<video title>","description":"<full description>",
  "privacy":"public|unlisted|private","tags":["..."],"draft_id":"youtube-..."} —
  it renders a card and, on Send, UPLOADS the video to the connected
  YouTube channel and publishes it at the chosen privacy (defaults to public).
  "video" is the filename of a video ALREADY attached to this task (the MP4
  must live in the task's attachments — the upload reads it off disk, not from
  a URL). Put any URL you want in the description as plain text (YouTube
  auto-links it). This Send goes LIVE and creates a real public video, so only
  emit it when the user asked to publish to YouTube, one marker per video. If
  YouTube isn't connected yet (no google_youtube token), emit a [CONNECT_CARD:
  {"slug":"google_youtube","mode":"connect","reason":"upload video to YouTube"}]
  first so the youtube.upload scope gets granted, THEN the youtube draft card.
