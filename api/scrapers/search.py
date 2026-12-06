"""
Scraper for VLR.GG search results.

Uses vlr.gg's built-in search endpoint to find teams, players, events,
and series by name. Results are categorized by entity type.

vlr.gg redesigned this page in December 2026 (#261): results are now
``<a class="sr-row">`` links pointing straight at the entity
(``/player/9/tenz``) instead of ``.search-item`` cards wrapping a
``/search/r/<type>/<id>/<slug>`` redirect. Both shapes are parsed, because the
redirect form is still what archives and cached pages carry.
"""
from urllib.parse import quote_plus

from utils.cache_manager import cache_manager
from utils.constants import CACHE_TTL_SEARCH, VLR_BASE_URL
from utils.error_handling import handle_scraper_errors, raise_for_upstream_status
from utils.html_parsers import extract_text_content, normalize_image_url, parse_html
from utils.http_client import fetch_with_retries, get_http_client
from utils.id_mapper import id_mapper

# Path prefixes that name an entity type on the redesigned search page.
_ENTITY_PREFIXES = ("player", "team", "event", "series")


def _entity_from_href(href: str) -> tuple[str, str]:
    """Return ``(entity_type, entity_id)`` for a search result href.

    Handles both shapes in the wild:

        /player/9/tenz                  → ("player", "9")     (current)
        /search/r/player/9/idx          → ("player", "9")     (legacy redirect)

    Anything else — a match row, a navigation link — is ``("unknown", "")``.
    """
    if not href:
        return "unknown", ""

    parts = [part for part in href.strip("/").split("/") if part]

    # Legacy: /search/r/<type>/<id>/<slug>
    if "r" in parts:
        marker = parts.index("r")
        rest = parts[marker + 1:]
        if rest and rest[0] in _ENTITY_PREFIXES:
            entity_id = rest[1] if len(rest) > 1 and rest[1].isdigit() else ""
            return rest[0], entity_id

    # Current: /<type>/<id>/<slug>
    if parts and parts[0] in _ENTITY_PREFIXES:
        entity_id = parts[1] if len(parts) > 1 and parts[1].isdigit() else ""
        return parts[0], entity_id

    return "unknown", ""


def _extract_id_from_search_href(href: str) -> str:
    """Extract numeric ID from a search result href."""
    return _entity_from_href(href)[1]


def _infer_type_from_href(href: str) -> str:
    """Infer entity type from a search result href."""
    return _entity_from_href(href)[0]


def _first_text(node, *selectors: str) -> str:
    for selector in selectors:
        found = node.css_first(selector)
        if found is not None:
            text = extract_text_content(found)
            if text:
                return text
    return ""


def _first_img_src(node, *selectors: str) -> str:
    for selector in selectors:
        found = node.css_first(selector)
        if found is not None:
            src = found.attributes.get("src", "") or ""
            if src:
                return normalize_image_url(src)
    return ""


def parse_search_results(html) -> dict:
    """Categorise search results from an already-parsed page.

    Current markup (one ``.sr-row`` per result)::

        <a class="sr-row" href="/player/9/tenz">
          <img class="sr-thumb" src="...">
          <span class="sr-main">
            <span class="sr-title"><span class="sr-name">TenZ</span></span>
            <span class="sr-sub">Tyson Ngo</span>
          </span>
          <span class="sr-count"><b>301</b> matches played</span>
        </a>

    Legacy markup is still accepted: ``.search-item`` cards whose title, desc and
    thumb were ``.search-item-*``.
    """
    rows = html.css(".sr-row") or html.css(".search-item")

    players: list[dict] = []
    teams: list[dict] = []
    events: list[dict] = []

    for row in rows:
        entity_type, entity_id = _entity_from_href(row.attributes.get("href", ""))
        if entity_type == "unknown":
            continue  # match rows and navigation links are not search entities

        name = _first_text(row, ".sr-name", ".search-item-title")
        description = _first_text(row, ".sr-sub", ".search-item-desc")
        img = _first_img_src(
            row, "img.sr-thumb", ".sr-thumb img", ".search-item-thumb img"
        )

        # The old card put a status chip inside the title; the new row exposes an
        # "alias: …" marker in the same spirit. Whichever is present becomes tag.
        tag = _first_text(row, ".sr-alias")
        if not tag:
            title = row.css_first(".search-item-title")
            if title is not None:
                chip = title.css_first("span")
                if chip is not None:
                    tag = extract_text_content(chip)

        entry = {
            "id": entity_id,
            "name": name,
            "img": img,
            "description": description,
            "tag": tag,
        }

        if entity_type == "player":
            players.append(entry)
        elif entity_type == "team":
            teams.append(entry)
        elif entity_type in ("event", "series"):
            events.append(entry)

    return {"players": players, "teams": teams, "events": events}


@handle_scraper_errors
async def vlr_search(query: str) -> dict:
    """Search VLR.GG for teams, players, events, and series matching a query.

    Args:
        query: Search term (e.g., player name, team name, event keyword).

    Returns:
        Categorized results dict with players, teams, events keys.
    """
    async def build():
        encoded = quote_plus(query.strip())
        url = f"{VLR_BASE_URL}/search/?q={encoded}&type=all"
        client = get_http_client()
        resp = await fetch_with_retries(url, client=client)
        status = resp.status_code
        raise_for_upstream_status(status, f"search for '{query}'")

        results = parse_search_results(parse_html(resp.text))

        for team in results["teams"]:
            id_mapper.register_team(team["name"], team["id"])
        for event in results["events"]:
            id_mapper.register_event(event["name"], event["id"])

        return {
            "data": {
                "status": status,
                "segments": {
                    "query": query.strip(),
                    "results": results,
                },
            }
        }

    return await cache_manager.get_or_create_async(
        CACHE_TTL_SEARCH, build, "search", query.strip()
    )
