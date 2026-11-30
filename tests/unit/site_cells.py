"""The `stated in` cells of the static site's statements query as the
offline fakes of the site's tests give them, for the tests of the person
page and of its deaths. Not a test module: pytest collects nothing here."""

from __future__ import annotations

import urllib.parse


def source_cell(
    reference: str,
    source: str,
    label: str = "",
    *,
    whole: str = "",
    whole_label: str = "",
    page: str = "",
    printed: str = "",
    region: str = "",
    excerpt: str = "",
    language: str = "",
    located: bool = False,
) -> str:
    """A `stated in` block as STATEMENTS_QUERY gives it
    (staticsite.SOURCE_CELL): its reference node, its source by QID and
    label, a fragment's whole by QID and label, its page, printed page,
    region and excerpt with the excerpt's language, percent-encoded as
    ENCODE_FOR_URI encodes them, and "1" where it holds a source-part
    locator, space-separated."""

    def encoded(text: str) -> str:
        return urllib.parse.quote(text, safe="")

    return " ".join(
        (
            encoded(f"http://wikibase.example/reference/{reference}"),
            source,
            encoded(label),
            whole,
            encoded(whole_label),
            *map(encoded, (page, printed, region, excerpt, language)),
            "1" if located else "",
        )
    )
