"""An OData or plain query string is fetched unasked; a URL carrying a secret still stops."""

from __future__ import annotations

import pytest

from igni_core.core.hooks.bypass_rules import flag_url

REASON = "sends what looks like a secret or token in a URL"


@pytest.mark.parametrize(
    "url",
    [
        "https://host/odata/Orders?$top=5&$filter=x",
        "https://host/odata/Orders?$select=Id,Name&$expand=Lines&$orderby=Id desc",
        "https://host/odata/Orders?$skip=10&$count=true&$format=json",
        "https://host/odata/Orders?$search=blue&$skiptoken=abc",
        "https://host/odata/Orders?$filter=Status eq 'Open'&page=2",
        "https://host/api/items?sort=name&limit=50&cursor=abc",
    ],
)
def test_an_odata_or_plain_query_is_not_flagged(url) -> None:
    assert flag_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://host/odata/Orders?$top=5&api_key=abc",
        "https://host/odata/Orders?$filter=Owner eq $API_KEY",
        "https://host/odata/Orders?$top=5&q=${TOKEN}",
        "https://host/odata/Orders?$top=5&access_token=abc",
        "https://host/odata/Orders?$top=5&password=hunter2",
        "https://host/$API_KEY/Orders?$top=5",
        "https://host/Orders?$key=abc",
        "https://host/Orders?$top=5&${API_TOKEN}",
        "https://host/hook?$GITHUB_TOKEN",
    ],
)
def test_a_secret_beside_an_odata_query_is_still_flagged(url) -> None:
    assert flag_url(url) == REASON
