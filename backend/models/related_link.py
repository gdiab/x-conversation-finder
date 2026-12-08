"""A watch's related links (issue #65).

Besides the Product URL, a watch can list pages about the product that fit
some posts better: a post or write-up about one feature or one problem. Each
has a one-line note on what it covers. When the reply plan says to mention the
product, the planner picks the one link whose note fits the post (or none),
and code appends that link instead of the Product URL (backend/gate/product_link.py).

The notes are founder settings, like the product name: they are shown to the
planner (and the picked one's to the written drafter), are never a source of
product claims, and may be kept in Temporal history.
"""

from dataclasses import dataclass
from typing import Optional, Sequence


@dataclass
class RelatedLink:
    """One related link: an https URL and a one-line note on what it covers."""

    url: str
    about: str


def pick_related_link(
    choice: object, mention_product: object, related_links: Optional[Sequence[RelatedLink]]
) -> Optional[RelatedLink]:
    """The related link a planner's answer picks: `choice` is the model's raw
    `related_link` value, a number from 1. Read once, where the answer is
    parsed. Anything but a listed number is no pick, and so is any value
    when the plan does not say to mention the product: no pick means the
    product URL, which is always safe, so a bad value is not worth a re-plan."""
    links = list(related_links or [])
    if mention_product is not True or isinstance(choice, bool) or not isinstance(choice, int):
        return None
    return links[choice - 1] if 1 <= choice <= len(links) else None
