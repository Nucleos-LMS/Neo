"""Finish a connection the way a person does: read the question, press Connect.

A callback that would store a connection first asks whose Neo it goes to
(connect_confirm.py). Tests about what happens AFTER the yes go through here, so
each of them also proves that the question came first."""
import html
import re
from urllib.parse import urlsplit


def agree(client, url, answer="yes", asked=True):
    """GET the callback, press the button, return what the route then said.
    ``asked=False`` hands back the first page when no question was put."""
    page = client.get(url, follow_redirects=False)
    ask = re.search(r'name="ask" value="([^"]+)"', page.text)
    if not ask and not asked:
        return page
    assert page.status_code == 200 and ask, f"no question before connecting: {page.status_code} {page.text[:300]}"
    action = html.unescape(re.search(r'<form method="post" action="([^"]+)"', page.text).group(1))
    host = urlsplit(str(client.base_url)).netloc
    # https: the question's cookie is Secure, as it is for a person.
    return client.post(f"https://{host}{action}", data={"ask": ask.group(1), "answer": answer},
                       headers={"origin": f"https://{host}", "sec-fetch-site": "same-origin"},
                       follow_redirects=False)
