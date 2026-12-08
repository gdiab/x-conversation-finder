"""A watch's related links (issue #65).

Besides the Product URL, a watch can list pages about the product that fit
some posts better: a post or write-up about one feature or one problem. Each
has a one-line note on what it covers. When the reply plan says to mention the
product, the planner picks the one link whose note fits the post (or none),
and code appends that link instead of the Product URL (backend/gate/product_link.py).

The notes are founder settings, like the product name: they are shown to the
planner only, are never a source of product claims, and may be kept in
Temporal history.
"""

from dataclasses import dataclass


@dataclass
class RelatedLink:
    """One related link: an https URL and a one-line note on what it covers."""

    url: str
    about: str
