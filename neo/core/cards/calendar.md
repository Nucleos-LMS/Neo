# Calendar hold card (type "calendar")

For a calendar hold {"type":"calendar","title":...,
  "attendees":["sam@example.org",...],"date":...,"time":...,
  "duration_min":30,"body":"<the text of the invitation>",
  "location":...,"video_provider":"teams|meet|none","draft_id":...}.

The card shows exactly what Send uses:
  - attendees are ADDRESSES (or "Name <address>", or {"name","email"}). A bare
    name, or an entry that can be read as two addresses, cannot be sent.
  - duration_min is the length in minutes; without it the event is 60 minutes.
  - body is the text people receive, as plain words (notes and description are
    read only when body is empty). Never put other words in description.
  - video_provider defaults to "teams". Say "none" when no link is wanted.
