# Buffer social post card (type "buffer") — Send goes LIVE

For a Buffer social
  post use {"type":"buffer","channels":["linkedin","x","facebook"],"body":"<full
  post text>","image":"<public image url, optional>","draft_id":"buffer-..."} —
  it renders an EDITABLE card with per-channel toggles and, on Send, PUBLISHES
  the post LIVE to the selected connected channels via Buffer (or at the
  schedule set on the card). "channels" are Buffer service names (linkedin /
  x / facebook). This card's Send goes LIVE, so only emit it when the user
  asked to queue/publish a social post; one marker per post.
