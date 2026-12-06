"""Unit tests for the search parser (issue #261).

vlr.gg redesigned the search page in December 2026: ``.search-item`` cards with
``/search/r/<type>/<id>`` redirects became ``.sr-row`` links pointing straight at
``/<type>/<id>``. Both shapes are parsed, so both are pinned here.
"""

import pytest

from api.scrapers.search import (
    _entity_from_href,
    _extract_id_from_search_href,
    _infer_type_from_href,
    parse_search_results,
)
from utils.html_parsers import parse_html

NEW_MARKUP = """
<html><body>
  <div class="sr-section">
    <a class="sr-row" href="/player/9/tenz" data-acp="p9">
      <img class="sr-thumb" src="//owcdn.net/img/tenz.png" alt="" loading="lazy">
      <span class="sr-main">
        <span class="sr-title"><i class="flag mod-ca"></i><span class="sr-name">TenZ</span>
          <span class="sr-alias">alias: Tenz</span>
        </span>
        <span class="sr-sub">Tyson Ngo</span>
      </span>
    </a>
    <a class="sr-row" href="/team/2/sentinels">
      <img class="sr-thumb" src="//owcdn.net/img/sen.png" alt="">
      <span class="sr-main">
        <span class="sr-title"><span class="sr-name">Sentinels</span></span>
      </span>
      <span class="sr-count"><b>301</b> matches played</span>
    </a>
    <a class="sr-row" href="/event/2748/sentinels-invitational-2025">
      <img class="sr-thumb" src="/img/event.png" alt="">
      <span class="sr-main">
        <span class="sr-title"><span class="sr-name">Sentinels Invitational 2025</span></span>
      </span>
    </a>
    <a class="sr-row" href="/series/1234/some-series">
      <span class="sr-title"><span class="sr-name">Some Series</span></span>
    </a>
    <!-- not an entity: a match row and a nav link must be ignored -->
    <a class="sr-row" href="/12345/sentinels-vs-fnatic">
      <span class="sr-name">Sentinels vs FNATIC</span>
    </a>
    <a class="sr-row" href="/rankings/na">
      <span class="sr-name">Rankings</span>
    </a>
  </div>
</body></html>
"""

LEGACY_MARKUP = """
<html><body>
  <div class="wf-card">
    <a class="search-item" href="/search/r/player/9/tenz">
      <div class="search-item-thumb"><img src="//owcdn.net/img/tenz.png"></div>
      <div class="search-item-title">TenZ <span>inactive</span></div>
      <div class="search-item-desc">Tyson Ngo</div>
    </a>
    <a class="search-item" href="/search/r/team/2/sentinels">
      <div class="search-item-title">Sentinels</div>
    </a>
  </div>
</body></html>
"""


def test_parses_the_redesigned_search_rows():
    results = parse_search_results(parse_html(NEW_MARKUP))

    assert len(results["players"]) == 1
    player = results["players"][0]
    assert player["id"] == "9"
    assert player["name"] == "TenZ"
    assert player["img"] == "https://owcdn.net/img/tenz.png"
    assert player["description"] == "Tyson Ngo"
    assert player["tag"] == "alias: Tenz"

    assert [team["name"] for team in results["teams"]] == ["Sentinels"]
    assert results["teams"][0]["id"] == "2"

    # event and series both land in events, as before
    assert [event["name"] for event in results["events"]] == [
        "Sentinels Invitational 2025",
        "Some Series",
    ]
    assert results["events"][0]["img"] == "https://www.vlr.gg/img/event.png"


def test_ignores_rows_that_are_not_search_entities():
    results = parse_search_results(parse_html(NEW_MARKUP))

    names = [entry["name"] for bucket in results.values() for entry in bucket]
    assert "Sentinels vs FNATIC" not in names
    assert "Rankings" not in names


def test_still_parses_the_legacy_search_card_markup():
    """Cached pages and archives still serve .search-item cards."""
    results = parse_search_results(parse_html(LEGACY_MARKUP))

    assert results["players"][0]["name"].startswith("TenZ")
    assert results["players"][0]["id"] == "9"
    assert results["players"][0]["description"] == "Tyson Ngo"
    assert results["players"][0]["tag"] == "inactive"
    assert results["teams"][0]["name"] == "Sentinels"
    assert results["teams"][0]["id"] == "2"


@pytest.mark.parametrize(
    "href,expected",
    [
        ("/player/9/tenz", ("player", "9")),
        ("/team/2/sentinels", ("team", "2")),
        ("/event/2748/sentinels-invitational-2025", ("event", "2748")),
        ("/series/1234/some-series", ("series", "1234")),
        ("/search/r/player/9/idx", ("player", "9")),
        ("/search/r/team/16647/idx", ("team", "16647")),
        ("/12345/sentinels-vs-fnatic", ("unknown", "")),
        ("/rankings/na", ("unknown", "")),
        ("", ("unknown", "")),
    ],
)
def test_entity_from_href_handles_both_shapes(href, expected):
    assert _entity_from_href(href) == expected


def test_href_helpers_keep_their_contract():
    """The two helpers predate the redesign; other modules may still import them."""
    assert _infer_type_from_href("/team/2/sentinels") == "team"
    assert _extract_id_from_search_href("/team/2/sentinels") == "2"
    assert _infer_type_from_href("/search/r/player/9/idx") == "player"
    assert _extract_id_from_search_href("/search/r/player/9/idx") == "9"
