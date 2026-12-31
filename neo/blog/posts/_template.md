---
# TEMPLATE. Copy this file to <slug>.md (lowercase letters, digits and hyphens;
# the file name becomes the URL: /blog/<slug>), fill it in, and remove
# "draft: true" to publish. A file that starts with "_" is never a post.
title: The title of the post
date: 2026-01-01
author: Your Name
summary: One or two plain sentences. Shown on the blog index, in the RSS feed and in link previews.
cover: /static/blog/example-cover.webp   # optional; images live in vulcan/static/blog/
cover_alt: A short description of the cover image
draft: true
---

Open with the point, in a paragraph or two. Plain sentences read best.

## A section heading

Body text supports **bold**, *italic*, `inline code` and [links](https://example.com).

- Lists work
- Like this

1. And numbered lists
2. Like this

> A quote or a callout looks like this.

### Code

```python
def approve(card):
    # Nothing leaves until a person taps Send.
    return card.status == "approved"
```

### Images

Put the file in `vulcan/static/blog/` and reference it from there:

![What the image shows](/static/blog/example-figure.webp)

### Tables

| Step | Who does it |
| --- | --- |
| Draft | Neo |
| Send | You |
