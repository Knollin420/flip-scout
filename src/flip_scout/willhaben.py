"""willhaben.at: send a message to a seller with the owner's own login.

The owner logs in in his browser (including the captcha) and stores the browser's
cookie header as WILLHABEN_COOKIE in .env. Nothing here logs in or solves captchas.
The request is the same one the website sends when you press "Nachricht absenden".
"""

from __future__ import annotations

import json
import logging
import re
import time

from .vinted import VintedError

log = logging.getLogger(__name__)

BASE = "https://www.willhaben.at"
SEND_PATHS = ("/webapi/iad-messaging/sendrequest", "/webapi/iad-messaging/sendrequest/chat")
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class WillhabenError(VintedError):
    """willhaben request failed (counts like a failed Vinted request)."""


class WillhabenLoginExpired(WillhabenError):
    """The stored cookie is no longer logged in."""


def _cookie_value(cookie: str, name: str) -> str:
    for part in cookie.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return ""


def account_from_page(page: str) -> tuple[str, str]:
    """(e-mail, first name) of the logged-in user from a willhaben page, or ("", "")."""
    m = _NEXT_DATA.search(page)
    data = m.group(1) if m else ""
    email = re.search(r'"(?:email|emailAddress)"\s*:\s*"([^"@\s]+@[^"\s]+)"', data)
    first = re.search(r'"firstName"\s*:\s*"([^"]{1,40})"', data)
    return (email.group(1) if email else "", first.group(1) if first else "")


def haggle_offer(price: float, limit: float, percent: float = 20.0, max_off: float = 50.0) -> float:
    """Price to propose above the limit: asking price minus percent (at most max_off €),
    never above the limit; rounded down to 5 € (whole euros below 50 €)."""
    import math

    offer = min(limit, price - min(price * percent / 100, max_off))
    step = 5 if offer >= 50 else 1
    return float(max(step, math.floor(offer / step) * step))


def message_text(
    plain: str,
    offer: str,
    name: str,
    price: float,
    limit: float | None,
    percent: float = 20.0,
    max_off: float = 50.0,
) -> tuple[str, float | None]:
    """The automatic message: with a price proposal when the price is above the owner's
    own limit. Returns (text, proposed price or None)."""
    proposal = None
    if offer and limit is not None and price > limit:
        proposal = haggle_offer(price, limit, percent, max_off)
    template = offer if proposal is not None else plain
    if not template:
        return "", None
    shown = f"{proposal:g} €" if proposal is not None else ""
    text = template.format(name=(name or "").strip(), limit=shown, offer=shown)
    text = re.sub(r"Hallo\s+,", "Hallo,", text)
    return text.strip(), proposal


def question_text(template: str, questions: dict[str, str], name: str, unclear: list[str]) -> str:
    """Question to the seller about what stayed unclear (keys of `questions`, e.g. cpu,
    ram). '' when nothing to ask."""
    asked = [questions[k] for k in unclear if questions.get(k)]
    if not template or not asked:
        return ""
    text = template.format(name=(name or "").strip(), fragen="\n".join(asked))
    return re.sub(r"Hallo\s+,", "Hallo,", text).strip()


def message_payload(ad_id: int, text: str, email: str, first_name: str) -> dict:
    """Exactly what the website sends (copied from a real request)."""
    return {
        "fromFullName": first_name,
        "firstName": first_name,
        "shareTenantProfile": False,
        "from": email,
        "adId": int(ad_id),
        "copyToSender": False,
        "showTelephoneNumber": False,
        "telephone": "",
        "selectedContactSuggestions": [],
        "mailContent": text,
    }


def parse_cookie(cookie: str) -> dict[str, str]:
    """'a=1; b=2' -> {'a': '1', 'b': '2'}; a name pasted twice: the later one counts."""
    jar: dict[str, str] = {}
    for part in (cookie or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if key and sep:
            jar.pop(key, None)
            jar[key] = value
    return jar


def _set_cookie_lines(resp) -> list[str]:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return []
    get_list = getattr(headers, "get_list", None) or getattr(headers, "getlist", None)
    if get_list is not None:
        return [h for h in get_list("set-cookie") if h]
    one = headers.get("set-cookie") if hasattr(headers, "get") else None
    return [one] if one else []


def _expired(attrs: str) -> bool:
    a = attrs.lower()
    if re.search(r"max-age\s*=\s*(0|-\d+)\b", a):
        return True
    m = re.search(r"expires\s*=\s*([^;]+)", a)
    if m:
        from email.utils import parsedate_to_datetime

        try:
            return parsedate_to_datetime(m.group(1).strip()).timestamp() < time.time()
        except (TypeError, ValueError):
            return False
    return False


class WillhabenMessenger:
    """The owner's willhaben login (cookie). Like a browser, it keeps the cookies willhaben
    sends back (Set-Cookie: a renewed session) and stores them in `store` (owner 15.12.2026),
    so the login lives as long as in the browser. No extra requests, never a login."""

    def __init__(self, cookie: str, session=None, timeout: float = 25.0, store=None):
        if session is None:
            from curl_cffi import requests

            session = requests.Session(impersonate="chrome")
        self.session = session
        self.timeout = timeout
        self.store = store  # Path of the renewed cookie (data/), or None
        self.jar = parse_cookie(cookie)
        if store is not None:
            self._load(cookie)

    @property
    def cookie(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.jar.items())

    @staticmethod
    def _fingerprint(cookie: str) -> str:
        import hashlib

        return hashlib.sha256((cookie or "").encode()).hexdigest()

    def _load(self, env_cookie: str) -> None:
        """The renewed cookie, unless the owner put a new one into .env since then."""
        try:
            saved = json.loads(self.store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if saved.get("env") == self._fingerprint(env_cookie) and saved.get("cookie"):
            self.jar = parse_cookie(saved["cookie"])

    def _save(self, env_cookie: str | None = None) -> None:
        if self.store is None:
            return
        try:
            old = json.loads(self.store.read_text(encoding="utf-8")) if self.store.exists() else {}
        except (OSError, ValueError):
            old = {}
        data = {
            "env": self._fingerprint(env_cookie) if env_cookie is not None else old.get("env"),
            "cookie": self.cookie,
            "updated": time.time(),
        }
        tmp = self.store.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.store)

    def remember(self, env_cookie: str) -> None:
        """Links the stored cookie to the .env cookie it grew from: on the first start and
        whenever the owner has put a new cookie into .env (then that one counts)."""
        if self.store is None:
            return
        try:
            saved = json.loads(self.store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if saved.get("env") != self._fingerprint(env_cookie):
            self._save(env_cookie)

    def _absorb(self, resp) -> None:
        """Takes over the cookies willhaben sets in a response (like a browser)."""
        changed = False
        for line in _set_cookie_lines(resp):
            pair, _, attrs = line.partition(";")
            name, sep, value = pair.strip().partition("=")
            if not name or not sep:
                continue
            if _expired(attrs) or value in ("", "deleted"):
                changed |= self.jar.pop(name, None) is not None
            elif self.jar.get(name) != value:
                self.jar[name] = value
                changed = True
        jar = getattr(self.session, "cookies", None)
        if jar is not None and hasattr(jar, "clear"):
            jar.clear()  # only our own jar is sent (no doubled names)
        if changed:
            self._save()

    def _headers(self, referer: str) -> dict:
        return {
            "Cookie": self.cookie,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": BASE,
            "Referer": referer,
            "x-bbx-csrf-token": _cookie_value(self.cookie, "x-bbx-csrf-token"),
            "X-WH-Client": "api@willhaben.at;responsive_web;server;1.0.0;desktop",
        }

    def account(self, ad_url: str) -> tuple[str, str]:
        resp = self.session.get(ad_url, headers={"Cookie": self.cookie}, timeout=self.timeout)
        self._absorb(resp)
        email, first = account_from_page(resp.text)
        if not email:
            raise WillhabenLoginExpired("willhaben-Login abgelaufen oder Cookie ungültig")
        return email, first

    CHAT_API = BASE + "/webapi/chat-api/v1"

    def _get_json(self, url: str):
        """GET on the chat API (what the website's message page reads; nothing changes)."""
        headers = {**self._headers(BASE + "/iad/myprofile/chat")}
        headers.pop("Content-Type", None)
        resp = self.session.get(url, headers=headers, timeout=self.timeout)
        self._absorb(resp)
        if resp.status_code in (401, 403):
            raise WillhabenLoginExpired(f"HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise WillhabenError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise WillhabenError("Antwort ist kein JSON") from exc

    def conversations(self, limit: int = 100) -> list[dict]:
        """Newest conversations (ad_info.id = willhaben ad id, last_message.is_mine)."""
        data = self._get_json(f"{self.CHAT_API}/conversations?limit={limit}&offset=0")
        return data.get("conversations") or []

    def conversation_for(self, ad_id: int, conversations: list[dict]) -> dict | None:
        return next(
            (c for c in conversations if (c.get("ad_info") or {}).get("id") == int(ad_id)), None
        )

    def delete_conversation(self, conversation_id: str) -> bool:
        """Deletes one conversation from the owner's inbox (what the website's trash button
        does). False if willhaben refuses (e.g. 423 locked)."""
        headers = self._headers(BASE + "/iad/myprofile/chat")
        resp = self.session.delete(
            f"{self.CHAT_API}/conversations",
            data=json.dumps({"ids": [conversation_id]}),
            headers=headers,
            timeout=self.timeout,
        )
        self._absorb(resp)
        if resp.status_code in (401, 403):
            raise WillhabenLoginExpired(f"HTTP {resp.status_code}")
        if not 200 <= resp.status_code < 300:
            log.info("Chat %s nicht gelöscht: HTTP %s", conversation_id, resp.status_code)
            return False
        return True

    def messages(self, conversation_id: str, limit: int = 20) -> list[dict]:
        """Messages of a conversation, newest first (text, is_mine, created_at)."""
        data = self._get_json(
            f"{self.CHAT_API}/conversations/{conversation_id}/messages?limit={limit}&offset=0"
        )
        return data.get("messages") or []

    def replies(self, ad_id: int, since: str, conversations: list[dict] | None = None) -> list[str]:
        """The seller's messages about this ad written after `since` (ISO time, UTC),
        oldest first. Reads the message list only if the conversation has news."""
        convs = self.conversations() if conversations is None else conversations
        conv = next((c for c in convs if (c.get("ad_info") or {}).get("id") == int(ad_id)), None)
        if not conv or (conv.get("updated_at") or "") < since:
            return []
        found = [
            m
            for m in self.messages(conv["conversation_id"])
            if not m.get("is_mine")
            and m.get("type") != "system_message"  # willhaben's own cards (PayLivery …)
            and (m.get("created_at") or "") > since
            and m.get("text")
        ]
        return [m["text"].strip() for m in sorted(found, key=lambda m: m.get("created_at", ""))]

    def send(self, ad_id: int, ad_url: str, text: str) -> str:
        """Sends one message. Returns the endpoint used. Raises if nothing was sent."""
        email, first = self.account(ad_url)
        body = json.dumps(message_payload(ad_id, text, email, first))
        last = ""
        for path in SEND_PATHS:
            resp = self.session.post(
                BASE + path, data=body, headers=self._headers(ad_url), timeout=self.timeout
            )
            self._absorb(resp)
            if 200 <= resp.status_code < 300:
                return path
            last = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code in (401, 403):
                raise WillhabenLoginExpired(last)
            if resp.status_code != 404 or "Cannot POST" not in resp.text:
                break  # a real answer from the right endpoint: do not try the other one
        raise WillhabenError(last)


# --- search ------------------------------------------------------------------

IMAGE_BASE = "https://cache.willhaben.at/mmo/"
_TAG = re.compile(r"<[^>]+>")


def _attrs(ad: dict) -> dict[str, str]:
    return {
        a.get("name"): (a.get("values") or [""])[0]
        for a in (ad.get("attributes") or {}).get("attribute", [])
    }


def _next_data(page: str) -> dict:
    m = _NEXT_DATA.search(page)
    if not m:
        raise WillhabenError("Keine Seitendaten (Bot-Schutz-Seite?)")
    return json.loads(m.group(1))


def html_to_text(text: str) -> str:
    import html

    text = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.I)
    return html.unescape(_TAG.sub("", text)).strip()


CONDITIONS = {
    "22": "neu",
    "2546": "neuwertig",
    "23": "gebraucht",
    "24": "defekt",
    "2539": "Ausstellungsstück",
    "5013256": "generalüberholt",
}


def condition_from_ids(raw: str) -> str:
    """'[21;23, 2535;2536]' -> 'gebraucht' (willhaben's condition attribute)."""
    for value in re.findall(r"\d+", raw):
        if value in CONDITIONS:
            return CONDITIONS[value]
    return ""


def parse_search_page(page: str):
    """Items of a willhaben search result page (marketplace)."""
    from .vinted import Item

    data = _next_data(page)
    result = (data.get("props", {}).get("pageProps", {}) or {}).get("searchResult") or {}
    ads = (result.get("advertSummaryList") or {}).get("advertSummary") or []
    items = []
    for ad in ads:
        a = _attrs(ad)
        try:
            item_id = int(a.get("ADID") or ad.get("id"))
        except (TypeError, ValueError):
            continue
        price_raw = a.get("PRICE") or a.get("PRICE/AMOUNT") or ""
        try:
            price = float(str(price_raw).replace(",", "."))
        except ValueError:
            price = 0.0
        published = a.get("PUBLISHED")
        tree = [c for c in (a.get("categorytreeids") or "").split(";") if c]
        photos = [IMAGE_BASE + p for p in (a.get("ALL_IMAGE_URLS") or "").split(";") if p]
        items.append(
            Item(
                id=item_id,
                title=a.get("HEADING") or ad.get("description") or "",
                price=price,
                url=f"{BASE}/iad/{a['SEO_URL']}"
                if a.get("SEO_URL")
                else f"{BASE}/iad/object?adId={item_id}",
                photo_urls=photos,
                created_ts=float(published) / 1000 if published and published.isdigit() else None,
                promoted=a.get("IS_BUMPED") == "1",
                description=html_to_text(a.get("BODY_DYN") or ""),
                description_source="summary" if a.get("BODY_DYN") else "",
                source="willhaben",
                location=a.get("LOCATION") or "",
                private=a.get("ISPRIVATE") == "1" if "ISPRIVATE" in a else None,
                category=tree[-1] if tree else "",
                condition=condition_from_ids(a.get("categorytreeattributeids") or ""),
            )
        )
    return items


def apply_item_page(item, page: str) -> None:
    """Full description, large photos and the seller's first name from the item page."""
    details = (_next_data(page).get("props", {}).get("pageProps", {}) or {}).get(
        "advertDetails"
    ) or {}
    a = _attrs(details)
    desc = html_to_text(a.get("DESCRIPTION") or "")
    if desc:
        item.description, item.description_source = desc, "page"
    images = (details.get("advertImageList") or {}).get("advertImage") or []
    photos = [i.get("referenceImageUrl") or i.get("mainImageUrl") for i in images]
    if photos := [p for p in photos if p]:
        item.photo_urls = photos
    name = (details.get("sellerProfileUserData") or {}).get("name")
    if name:
        item.seller_name = str(name).strip()
    if "ISPRIVATE" in a:
        item.private = a["ISPRIVATE"] == "1"


class WillhabenClient:
    """Searches willhaben by category and area only (no search words, no price filter in
    the URL: robots.txt excludes those). Everything else is filtered by the bot."""

    MAX_PHOTO_BYTES = 5 * 1024 * 1024
    CACHE_SECONDS = 60

    def __init__(
        self,
        area_id: int = 900,
        rows: int = 30,
        private_only: bool = True,
        session=None,
        timeout: float = 25.0,
    ):
        if session is None:
            from curl_cffi import requests

            session = requests.Session(impersonate="chrome")
        self.session = session
        self.area_id = area_id
        self.rows = rows
        self.private_only = private_only
        self.timeout = timeout
        self._cache: dict[str, tuple[float, list]] = {}

    SORT_NEWEST = 1
    SORT_PRICE_ASC = 3
    PAGE_ROWS = 100

    def search_url(self, params: dict, sort: int = 1, page: int = 1) -> str:
        path = str(params.get("path", "")).strip("/")
        if not path:
            raise WillhabenError("willhaben-Suche ohne Kategorie (params.path)")
        rows = int(params.get("rows") or self.rows)
        return (
            f"{BASE}/iad/kaufen-und-verkaufen/marktplatz/{path}"
            f"?areaId={self.area_id}&sort={sort}&rows={rows}"
            + ("&ISPRIVATE=1" if self.private_only else "")
            + (f"&page={page}" if page > 1 else "")
        )

    def search_by_price(self, term, params, max_pages=40, price_to=None, sleep=None) -> list:
        """'Günstigste finden': the category sorted by price (cheapest first), page by page
        (sorting and paging are allowed for marketplace categories; no search words or
        price filters in the URL). Stops at the last page or once the prices are above
        price_to. The search term filters locally like in search()."""
        from dataclasses import replace

        words = " ".join((term or "").lower().split())
        found = []
        for page in range(1, max_pages + 1):
            if page > 1 and sleep:
                sleep()
            items = self._category(
                {**params, "rows": self.PAGE_ROWS}, sort=self.SORT_PRICE_ASC, page=page
            )
            found += [
                replace(i, photo_cache={})
                for i in items
                if not words or words in " ".join(f"{i.title} {i.description}".lower().split())
            ]
            if len(items) < self.PAGE_ROWS:
                break  # last page
            if price_to is not None and items[-1].price > price_to:
                break  # sorted by price: the rest is more expensive
        return found

    def search(self, term, params, price_from=None, price_to=None, per_page=None):
        """Newest private listings of the category. A search term is NOT sent to willhaben
        (robots.txt); it filters the category's listings here: title or short text must
        contain it (finds listings where the seller forgot to pick the brand)."""
        from dataclasses import replace

        words = " ".join((term or "").lower().split())
        items = [
            replace(i, photo_cache={})
            for i in self._category(params)
            if not words or words in " ".join(f"{i.title} {i.description}".lower().split())
        ]
        return items

    def _category(self, params, sort: int = 1, page: int = 1) -> list:
        import time

        url = self.search_url(params, sort=sort, page=page)
        cached = self._cache.get(url)
        if cached and time.time() - cached[0] < self.CACHE_SECONDS:
            return cached[1]  # same category, same run: no second request
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except Exception as exc:
            raise WillhabenError(f"Netzwerkfehler: {exc}") from exc
        if resp.status_code != 200:
            raise WillhabenError(f"HTTP {resp.status_code}")
        try:
            items = parse_search_page(resp.text)
        except ValueError as exc:
            raise WillhabenError("Seitendaten nicht lesbar") from exc
        self._cache[url] = (time.time(), items)
        return items

    def load_details(self, item) -> None:
        """Never raises: without the page the short description from the search is used."""
        try:
            resp = self.session.get(item.url, timeout=self.timeout)
            if resp.status_code == 200:
                apply_item_page(item, resp.text)
            else:
                log.info("willhaben-Anzeigenseite %s: HTTP %s", item.id, resp.status_code)
        except Exception as exc:
            log.info("willhaben-Anzeigenseite %s nicht ladbar: %s", item.id, exc)

    def download_photo(self, url: str):
        from .vinted import sniff_media_type

        try:
            resp = self.session.get(url, timeout=self.timeout)
        except Exception as exc:
            log.info("Foto-Download fehlgeschlagen: %s", exc)
            return None
        if resp.status_code != 200:
            return None
        data = resp.content
        media_type = sniff_media_type(data)
        if not media_type or len(data) > self.MAX_PHOTO_BYTES:
            return None
        return data, media_type
