# The website

This folder makes [yourneo.ai](https://yourneo.ai): the start page and the docs pages.

```bash
python3 site/build.py --out /tmp/neo-site
python3 -m http.server -d /tmp/neo-site 8080
```

It needs Python 3 and nothing else. When a change here, in `docs/` or in the start page's
pictures and styles reaches `main`, `.github/workflows/pages.yml` builds the site and
publishes it with GitHub Pages. A pull request builds it and publishes nothing.

| File | What it is |
| --- | --- |
| `index.html`, `404.html` | The start page and the page for a wrong address |
| `content/` | The docs pages, in Markdown |
| `img/docs/` | The screenshots in the docs, from a test Neo with a made-up company. In a guide: `![what it shows](name.webp) Caption` |
| `gen_docs.py` | Turns `content/` into pages |
| `content/product.json` | The apps and the example's output, written by `product_facts.py` |
| `product_facts.py` | Asks Neo itself for that file. Needs a Python with Neo's packages |
| `build.py` | Collects everything into one folder and adds the content policy |
| `extra.css`, `docs.css` | Styles added to `neo/web/static/echo-landing/styles.css` |

Pictures, fonts and the main styles are taken from `neo/web/static`, so there is one copy.

## The pages are checked against the code

`gen_docs.py` stops, and nothing is published, when one of these is not true:

- A command on the start page or a docs page is in `docs/SELF-HOST.md`, `README.md` or
  `neo/core/setup_link.py`, word for word. The few that are not are listed as `EXTRA`, each with
  the code that proves it.
- `{{include: docs/SELF-HOST.md # Heading}}` puts that section of the guide on the page.
- `<!-- fact: path :: pattern -->` names the file that proves a sentence. The pattern matches it.
- Every link to a file or heading in this repository leads somewhere.

- On the guide pages, **bold** text is a word on Neo's screen, so it must be in the web app's source.
- The list of apps is what Neo itself lists. After a change to an app or the example, run
  `python3 site/product_facts.py` and commit the file.

A sentence without a `fact` is not checked, so give one to anything the code could change.

`neo/tests/test_site.py` runs the same build.

## Downloads

The Mac buttons point at the newest release on GitHub. The app files are attached to the
release and never kept in git. The Windows app is coming soon; until then the page sends
Windows users to Neo in the browser.
