"""kleinanzeigen.de: search result pages and item pages (no login, no messages).

Kleinanzeigen's robots.txt excludes radius searches (".../r5" … "r200"), price filters
("/preis:") and sorting ("/sort…"). So a search is a category and/or search word page
without location; radius (around a postal code), price and words are filtered by the bot
itself. The page's own search word ("k0") is allowed.

Search params: {"path": "s-notebooks/macbook/k0c278", "plz": "38118", "radius_km": "40"}
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from datetime import datetime, timedelta

from .geo import distance_km, plz_from_text
from .vinted import Item, VintedError, sniff_media_type

log = logging.getLogger(__name__)

BASE = "https://www.kleinanzeigen.de"
TZ = "Europe/Berlin"
# path parts the robots.txt excludes for bots
_FORBIDDEN = re.compile(r"/preis:|/sort|/anbieter:|\+options:|r\d+$|/s-suchanfrage")


class KleinanzeigenError(VintedError):
    """Kleinanzeigen request failed (counts like a failed Vinted request)."""


def _text(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def parse_price(raw: str) -> float:
    """'1.199 €' -> 1199; '280 € VB' -> 280; 'VB' / 'Zu verschenken' -> 0."""
    m = re.search(r"(\d[\d.]*)(?:,(\d{1,2}))?\s*€", raw or "")
    if not m:
        return 0.0
    return float(m.group(1).replace(".", "") + (f".{m.group(2)}" if m.group(2) else ""))


def parse_time(raw: str, now: datetime) -> float | None:
    """'Heute, 16:33' / 'Gestern, 09:05' / '05.12.2026' -> timestamp (German time)."""
    raw = (raw or "").strip()
    m = re.match(r"(Heute|Gestern),\s*(\d{1,2}):(\d{2})", raw)
    if m:
        day = now if m.group(1) == "Heute" else now - timedelta(days=1)
        return day.replace(
            hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0
        ).timestamp()
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", raw)
    if m:
        return now.replace(
            year=int(m.group(3)),
            month=int(m.group(2)),
            day=int(m.group(1)),
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        ).timestamp()
    return None


def _now() -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(TZ))


def parse_search_page(page: str, now: datetime | None = None) -> list[Item]:
    """Listings of a result page. Top ads (paid, often old) have no time: promoted."""
    now = now or _now()
    parts = re.split(r"(?=<article\b)", page)[1:]
    items = []
    for part in parts:
        part = part.split("</article>", 1)[0]
        m = re.search(r'data-adid="(\d+)"[^>]*data-href="([^"]+)"', part)
        if not m:
            continue
        ad_id, href = int(m.group(1)), m.group(2)
        title = re.search(
            r"<h2[^>]*>.*?<a[^>]*>(.*?)</a>|<h3[^>]*>\s*<a[^>]*>(.*?)</a>", part, re.S
        )
        title_text = _text(next((g for g in title.groups() if g), "")) if title else ""
        short = re.search(r"</h[23]>\s*<p[^>]*>(.*?)</p>", part, re.S)
        price = re.search(r"<p[^>]*>\s*([^<]*€[^<]*|VB|Zu verschenken)\s*</p>", part)
        when = re.search(
            r"<span[^>]*>\s*((?:Heute|Gestern)[^<]*|\d\d\.\d\d\.\d{4})\s*</span>", part
        )
        place = re.search(r"<span[^>]*>\s*(\d{5} [^<]+?)\s*</span>", part)
        image = re.search(r'"contentUrl":"([^"]+)"', part)
        created = parse_time(when.group(1), now) if when else None
        items.append(
            Item(
                id=ad_id,
                title=title_text,
                price=parse_price(price.group(1)) if price else 0.0,
                url=BASE + href,
                photo_urls=[image.group(1)] if image else [],
                created_ts=created,
                promoted=created is None,  # top ad
                description=_text(short.group(1)) if short else "",
                description_source="summary" if short else "",
                source="kleinanzeigen",
                location=_text(place.group(1)) if place else "",
                private=False if "/pro/" in part else None,  # PRO = shop; else on the page
            )
        )
    return items


def apply_item_page(item: Item, page: str) -> None:
    """Full description, all photos, seller name, private/commercial, seller attributes."""
    m = re.search(r'id="viewad-description-text"[^>]*>(.*?)</p>', page, re.S)
    desc = _text(m.group(1)) if m else ""
    attrs = re.search(r'"ad_attributes":"([^"]*)"', page)
    if attrs and attrs.group(1):
        # the seller's own picks (often wrong, e.g. "M3" for an Intel model): only a hint
        picked = ", ".join(
            f"{k.removesuffix('_s')}={v}"
            for k, _, v in (a.partition(":") for a in attrs.group(1).split("|"))
            if v and k not in ("versand_s", "seller_badges_s")
        )
        desc += f"\n\n(Vom Verkäufer gewählte Merkmale, nicht immer richtig: {picked})"
    if desc.strip():
        item.description, item.description_source = desc.strip(), "page"
    blocks = re.findall(
        r'class="galleryimage-element[^"]*"\s*data-ix="\d+">\s*'
        r'<script type="application/ld\+json">(.*?)</script>',
        page,
        re.S,
    )
    photos = []
    for block in blocks:
        try:
            photos.append(json.loads(block)["contentUrl"])
        except (ValueError, KeyError):
            continue
    if photos:
        item.photo_urls = photos
    seller = re.search(r'"ad_seller_type":"(\w+)"', page)
    if seller:
        item.private = seller.group(1) == "Private"
    name = re.search(
        r'id="viewad-contact".*?userprofile-vip[^>]*>\s*(?:<a[^>]*>)?\s*([^<]+?)\s*<', page, re.S
    )
    if name:
        item.seller_name = html.unescape(name.group(1)).strip()


class KleinanzeigenClient:
    """Newest listings of a category/search word page; radius and words filtered here."""

    MAX_PHOTO_BYTES = 5 * 1024 * 1024
    CACHE_SECONDS = 60

    def __init__(self, session=None, timeout: float = 25.0, now=_now):
        if session is None:
            from curl_cffi import requests

            session = requests.Session(impersonate="chrome")
        self.session = session
        self.timeout = timeout
        self.now = now
        self._cache: dict[str, tuple[float, list]] = {}

    @staticmethod
    def search_url(params: dict) -> str:
        path = str(params.get("path", "")).strip("/")
        if not path:
            raise KleinanzeigenError("Kleinanzeigen-Suche ohne Pfad (params.path)")
        if _FORBIDDEN.search(path):
            raise KleinanzeigenError(
                f"Pfad {path!r} ist für Bots gesperrt (robots.txt: Umkreis/Preis/Sortierung)"
            )
        return f"{BASE}/{path}"

    def search(self, term, params, price_from=None, price_to=None, per_page=None) -> list[Item]:
        """Newest listings; only those within params radius_km of params plz (if set) and,
        with a search term, those whose title or short text contains it."""
        from dataclasses import replace

        words = " ".join((term or "").lower().split())
        home = str(params.get("plz") or "")
        radius = float(params.get("radius_km") or 0)
        out = []
        for item in self._page(params):
            if words and words not in " ".join(f"{item.title} {item.description}".lower().split()):
                continue
            if home and radius:
                km = distance_km(home, plz_from_text(item.location))
                if km is None or km > radius:
                    continue
            out.append(replace(item, photo_cache={}))
        return out

    def _page(self, params) -> list[Item]:
        url = self.search_url(params)
        cached = self._cache.get(url)
        if cached and time.time() - cached[0] < self.CACHE_SECONDS:
            return cached[1]
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except Exception as exc:
            raise KleinanzeigenError(f"Netzwerkfehler: {exc}") from exc
        if resp.status_code != 200:
            raise KleinanzeigenError(f"HTTP {resp.status_code}")
        items = parse_search_page(resp.text, self.now())
        if not items and "data-adid" not in resp.text:
            raise KleinanzeigenError("Keine Anzeigen auf der Seite (Bot-Schutz-Seite?)")
        self._cache[url] = (time.time(), items)
        return items

    def load_details(self, item: Item) -> None:
        """Never raises: without the page the short text from the search is used."""
        try:
            resp = self.session.get(item.url, timeout=self.timeout)
            if resp.status_code == 200:
                apply_item_page(item, resp.text)
            else:
                log.info("Kleinanzeigen-Anzeigenseite %s: HTTP %s", item.id, resp.status_code)
        except Exception as exc:
            log.info("Kleinanzeigen-Anzeigenseite %s nicht ladbar: %s", item.id, exc)

    def download_photo(self, url: str):
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except Exception as exc:
            log.info("Foto-Download fehlgeschlagen: %s", exc)
            return None
        if resp.status_code != 200:
            return None
        media_type = sniff_media_type(resp.content)
        if not media_type or len(resp.content) > self.MAX_PHOTO_BYTES:
            return None
        return resp.content, media_type
