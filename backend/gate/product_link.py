"""The watch's product URL at the end of a draft (issue #41).

The Start Watch form's "Product URL" is stored on the watch and passed to its
Reviews. Code, never the model, appends it to a draft that passed its check
and names the product, so the copied reply pastes into X ready to post:

- *Which drafts.* A passing draft whose reply plan says to mention the
  product, or that has a sentence checked as a product claim (a written
  draft's "claim" sentence, an assembled draft's claim segment). Other drafts
  get no link.
- *The check is unchanged.* The written check and the claim gate run on the
  sentences without the link, so the URL never fires the number, name or
  feature triggers.
- *Length.* X counts any link as 23 characters (t.co). With the link and the
  space before it, the sentences get at most 280 - 24 = 256 characters.
- *Edits.* A founder edit that ends with the product URL is checked without
  it, under the 256-character budget; an edit without it is checked as
  before. The link is never required.
- *Related links (issue #65).* A watch can also list related links. When the
  reply plan picked one, it is the link appended instead of the product URL
  (reply_link), with the same rules; an edit ending with any of the watch's
  links is checked without it (watch_links, strip_link).

Everything here is pure and runs inside activities or the API, never in
workflow code.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from backend.models.related_link import RelatedLink
    from backend.models.reply_plan import ReplyPlan

# X shortens every link to a t.co URL of this many characters, whatever its length
X_LINK_CHARS = 23
# The link is appended after one space
PRODUCT_LINK_CHARS = X_LINK_CHARS + 1
MAX_PRODUCT_URL_CHARS = 2048
# Issue #65: a watch's related links
MAX_RELATED_LINKS = 8
MAX_RELATED_LINK_ABOUT_CHARS = 200


def product_url_error(url: str) -> Optional[str]:
    """Why `url` cannot be a watch's product URL, or None."""
    return link_url_error(url, "Product URL")


def link_url_error(url: str, label: str) -> Optional[str]:
    """Why `url` cannot be a link a draft ends with, or None; `label` names
    the field in the message.

    An https URL with a host, without spaces, so it reads as one link on X
    and as one trailing word in an edited draft.
    """
    if not url:
        return f"{label} is required"
    if len(url) > MAX_PRODUCT_URL_CHARS:
        return f"{label} must be at most {MAX_PRODUCT_URL_CHARS} characters"
    if any(ch.isspace() for ch in url):
        return f"{label} must not contain spaces"
    try:
        parts = urlsplit(url)
    except ValueError:
        return f"{label} is not a valid URL"
    if parts.scheme.lower() != "https" or not url.lower().startswith("https://"):
        return f"{label} must start with https://"
    try:
        host = parts.hostname
    except ValueError:
        host = None
    if not host or "." not in host.strip("."):
        return f"{label} must name a site, such as https://example.com"
    return None


def related_links_error(links: Sequence["RelatedLink"], product_url: Optional[str] = None) -> Optional[str]:
    """Why `links` cannot be a watch's related links, or None (issue #65).

    At most MAX_RELATED_LINKS; each URL valid as a product URL is, and
    different from the others and from the product URL; each note one
    non-empty line of at most MAX_RELATED_LINK_ABOUT_CHARS characters. The
    values are checked as given: callers trim them first.
    """
    if len(links) > MAX_RELATED_LINKS:
        return f"At most {MAX_RELATED_LINKS} related links"
    seen = {product_url} if product_url else set()
    for number, link in enumerate(links, 1):
        label = f"Related link {number}"
        error = link_url_error(link.url, f"{label} URL")
        if error:
            return error
        if link.url in seen:
            return f"{label} URL repeats another link of the watch"
        seen.add(link.url)
        if not link.about:
            return f"{label} needs a note on what it covers"
        if "\n" in link.about or "\r" in link.about:
            return f"{label} note must be one line"
        if len(link.about) > MAX_RELATED_LINK_ABOUT_CHARS:
            return f"{label} note must be at most {MAX_RELATED_LINK_ABOUT_CHARS} characters"
    return None


def watch_links(product_url: Optional[str], related_links: Optional[Sequence["RelatedLink"]]) -> List[str]:
    """Every link a draft of the watch can end with: the product URL, then
    the related links' URLs (issue #65)."""
    links = [product_url] if product_url else []
    return links + [link.url for link in related_links or [] if link.url not in links]


def reply_link(plan: Optional["ReplyPlan"], product_url: Optional[str]) -> Optional[str]:
    """The link a passing draft that names the product gets (issue #65): the
    related link the reply plan picked, else the watch's product URL."""
    if plan is not None and plan.related_link is not None:
        return plan.related_link.url
    return product_url


@dataclass(frozen=True)
class DraftLink:
    """The link a model draft that names the product ends with, as its
    written check needs it (issues #41, #65, #67): the URL (None for a watch
    without links), the characters it takes, and the founder's note on a
    picked related link ("" otherwise), which the draft must not copy."""

    url: Optional[str]
    note: str = ""

    @property
    def chars(self) -> int:
        return PRODUCT_LINK_CHARS if self.url else 0


def draft_link(plan: Optional["ReplyPlan"], product_url: Optional[str]) -> DraftLink:
    """The one place the check_written_draft activity and the redraft harness
    get a model draft's link from, so their checks cannot drift."""
    picked = plan.related_link if plan is not None else None
    return DraftLink(url=reply_link(plan, product_url), note=picked.about if picked is not None else "")


def append_product_link(body: str, url: str) -> str:
    """The draft as it is posted: the checked sentences, one space, the URL.

    A body that already holds the URL as a word of its own (a brief
    sentence quoting it, inserted verbatim or paraphrased) gets no second
    copy. A longer URL that starts with it ("<url>/pricing") is another link
    and does not count."""
    if holds_product_link(body, url):
        return body
    return f"{body.rstrip()} {url}"


# Punctuation that can close a sentence or a bracket right after a link
_AFTER_LINK = ".,;:!?)]}\"'\u201d\u2019"


def holds_product_link(body: str, url: str) -> bool:
    """Whether a word of `body` is exactly `url`, or `url` between opening
    and closing or sentence punctuation only."""
    for word in body.split():
        word = word.lstrip("([{\"'\u201c\u2018")
        if word == url:
            return True
        if word.startswith(url) and word[len(url):] and all(ch in _AFTER_LINK for ch in word[len(url):]):
            return True
    return False


def linked_max_chars(text: str, url: str, body: str, max_chars: int) -> int:
    """The length left for `body` (the text without its trailing product link,
    see strip_link) under X's `max_chars`: the link counts as
    X_LINK_CHARS, and the whitespace before it as typed (a founder's edit can
    put a line break or two spaces there)."""
    separator = len(text.rstrip()) - len(url) - len(body)
    return max_chars - X_LINK_CHARS - max(separator, 0)


def strip_link(text: str, urls: Sequence[str]) -> Tuple[str, Optional[str]]:
    """Split a trailing link off a text: (the text without it, the link or None).

    The link must be the text's last word, exactly one of `urls` (the
    watch's links, see watch_links), with whitespace (or nothing) before it.
    A URL anywhere else, or a changed one (an added period, another path),
    is part of the text and is checked as such. When one URL starts with
    another, the longest that matches is taken. Without a match the text is
    returned unchanged.
    """
    if text is None:
        return text, None
    trimmed = text.rstrip()
    for url in sorted((u for u in urls if u), key=len, reverse=True):
        if not trimmed.endswith(url):
            continue
        body = trimmed[: -len(url)]
        if body and not body[-1].isspace():
            continue
        return body.rstrip(), url
    return text, None


def writer_max_chars(max_chars: int, product_url: Optional[str], mention_product: Optional[bool]) -> int:
    """The length the writer is asked for: the link's share comes off when
    the plan says to mention the product, the drafts that get the link."""
    if product_url and mention_product is True:
        return max_chars - PRODUCT_LINK_CHARS
    return max_chars
