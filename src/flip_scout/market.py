"""The bot's market model: ONE table (store.listings) with every listing it has seen –
from the searches (Vinted, willhaben, Kleinanzeigen, with the result of the checks) and
from the willhaben market scan (every new PC / PC part in Vienna, no AI).

Each listing gets one product name ("RTX 3070", "Ryzen 5 5600X", "iPhone 13 Pro",
"DDR4 16 GB" …). From the genuine offers (ok = 1: passed the checks, or a clearly
recognized single part) the price bands per product are computed: günstig (cheapest
30 %), Standard, teuer (dearest 30 %). The 30 % rule, the PC formula and /markt use them.
"""

from __future__ import annotations

import json
import logging
import re
import statistics
import time

from .components import CASE_KEY, Catalog, find_components, find_psus
from .store import Store

log = logging.getLogger(__name__)

# willhaben category id -> kind
KINDS = {
    "5833": "pc",
    "5880": "cpu",
    "5882": "gpu",
    "5885": "mainboard",
    "5887": "ram",
    "5883": "storage",
    "5869": "storage",  # Festplatten / Speicherkarten -> interne Festplatten (SSDs)
    "5886": "psu",
    "5881": "case",
    "5884": "cooling",
}
# for single parts: which recognized components belong to the listing's own kind
PART_COMPONENTS = {
    "cpu": "cpu",
    "gpu": "gpu",
    "mainboard": "mainboard",
    "ram": "ram",
    "storage": "ssd",
    "psu": "psu",
    "case": "case",
}
TEXT_CHARS = 400  # stored part of the short text ("das Nötigste")


# search profiles -> product kind (for the overview)
PROFILE_KINDS = {
    "gpu": "gpu",
    "gpu_amd": "gpu",
    "ryzen": "cpu",
    "ram_ddr4": "ram",
    "ssd": "ssd",
    "iphone_defekt": "phone",
    "pixel": "phone",
    "nothing": "phone",
    "switch": "console",
    "xbox": "console",
    "laptop": "laptop",
    "laptop_ddr5": "laptop",
    "macbook_defekt": "laptop",
    "macbook_m": "laptop",
    "minipc": "pc",
    "oled_monitor": "monitor",
    "osiris": "shoes",
    "smart_plug": "smarthome",
}
# catalog component kind for a product kind
KIND_COMPONENT = {"gpu": "gpu", "cpu": "cpu", "ram": "ram", "ssd": "ssd", "mainboard": "mainboard"}


def listing_row(item, now: float, **extra) -> dict:
    """A listing as stored in store.listings (only the essentials)."""
    row = {
        "source": item.source,
        "ad_id": item.id,
        "first_seen": now,
        "last_seen": now,
        "title": item.title,
        "price": item.price or None,
        "url": item.url,
        "location": item.location,
        "private": None if item.private is None else int(item.private),
        "condition": item.condition,
        "category": getattr(item, "category", ""),
        "text": (item.description or "")[:TEXT_CHARS],
    }
    row.update(extra)
    if isinstance(row.get("components"), dict):
        row["components"] = json.dumps(row["components"], ensure_ascii=False)
    return row


def is_genuine_part(kind: str, title: str, text: str, condition: str, components: dict) -> bool:
    """Market scan without AI: a clearly recognized single part, not junk, not defective."""
    own = PART_COMPONENTS.get(kind)
    keys = components.get(own, []) if own else []
    if len(keys) != 1 or condition == "defekt":
        return False
    return not (JUNK.search(title or "") or JUNK_TEXT.search((text or "")[:200]))


def market_row(item, catalog: Catalog, now: float) -> dict:
    """The market scan's listing row: kind from willhaben's category, parts from the text."""
    kind = KINDS.get(item.category, "other")
    found = find_components(f"{item.title}\n{item.description}", catalog)
    if kind == "psu":
        found["psu"] = find_psus(f"{item.title}\n{item.description}", catalog, psu_listing=True)
    elif kind == "case":
        found["case"] = [CASE_KEY]  # cases only roughly: one key
    if kind in PART_COMPONENTS:
        # a GPU listing that mentions "läuft mit Ryzen 5 3600" is still only a GPU
        own = PART_COMPONENTS[kind]
        found = {own: found[own]} if own in found else {}
    own_keys = found.get(PART_COMPONENTS.get(kind, ""), [])
    ok = is_genuine_part(kind, item.title, item.description, item.condition, found)
    if len(find_components(item.title, catalog)) >= 2:
        ok = False  # "B450 Tomahawk + Ryzen 5 3600": a bundle, not the price of one part
    return listing_row(
        item,
        now,
        kind="ssd" if kind == "storage" else kind,
        product=own_keys[0] if len(own_keys) == 1 else "",
        product_from="text" if own_keys else "",
        components=found,
        search="Marktlog",
        ok=int(ok),
    )


def product_for(item, profile_key: str, ai_data: dict | None, catalog, price_keys) -> tuple:
    """(kind, product, from) of a listing seen by a search: the catalog name found in the
    text (exact model, e.g. 'Ryzen 5 5600X'), else the AI's model key of the profile."""
    kind = PROFILE_KINDS.get(profile_key, profile_key)
    component = KIND_COMPONENT.get(kind)
    if catalog is not None and component:
        found = find_components(f"{item.title}\n{item.description}", catalog).get(component, [])
        if len(found) == 1:
            return kind, found[0], "text"
    key = (ai_data or {}).get("modell_key") or ""
    if key and key in price_keys:
        return kind, key, "ki"
    return kind, "", ""


def migrate_old_market(store: Store) -> int:
    """One time: the old market log (table market) into store.listings."""
    rows = store.old_market_rows()
    for r in rows:
        kind = r["kind"]
        own_keys = r["components"].get(PART_COMPONENTS.get(kind, ""), [])
        genuine = is_genuine_part(kind, r["title"], r["text"], r["condition"], r["components"])
        store.listing_upsert(
            {
                **r,
                "last_seen": r["first_seen"],
                "kind": "ssd" if kind == "storage" else kind,
                "product": own_keys[0] if len(own_keys) == 1 else "",
                "product_from": "text" if own_keys else "",
                "components": json.dumps(r["components"], ensure_ascii=False),
                "category": "",
                "search": "Marktlog",
                "ok": int(genuine),
            }
        )
    store.drop_old_price_tables()
    if rows:
        log.info("Marktlog: %d alte Anzeigen in das gemeinsame Preismodell übernommen", len(rows))
    return len(rows)


class MarketLogger:
    def __init__(self, store: Store, client, catalog: Catalog, paths: list[str], rows: int = 100):
        self.store = store
        self.client = client  # WillhabenClient
        self.catalog = catalog
        self.paths = paths
        self.rows = rows

    def scan(self, now: float | None = None) -> int:
        """Fetches the newest listings of each path and stores the new ones. Returns the
        number of new listings. Raises nothing (the alert bot must keep running)."""
        now = now or time.time()
        new = 0
        for path in self.paths:
            try:
                items = self.client.search("", {"path": path, "rows": self.rows})
            except Exception as exc:
                log.warning("Marktlog %s fehlgeschlagen: %s", path, exc)
                continue
            for item in items:
                if self.store.listing_upsert(market_row(item, self.catalog, now)):
                    new += 1
        if new:
            log.info("Marktlog: %d neue Hardware-Anzeigen gespeichert", new)
        return new


def price_stats(
    store: Store,
    days: float = 60,
    now: float | None = None,
    quantile: float = 0.10,
    good_quantile: float = 0.05,
    source: str | tuple[str, ...] | None = "willhaben",
    private_only: bool = True,
    max_price: float | None = None,
    product: str | None = None,
) -> dict[str, dict]:
    """Prices per product from the genuine offers (ok = 1, not defective, not junk, with a
    price; private sellers only by default; willhaben = Vienna by default):
    count, min, q (cheap quantile), good (cheapest 5 %), p30, median, p70."""
    since = (now or time.time()) - days * 86400
    prices: dict[str, list[float]] = {}
    for row in store.listings(since=since, source=source, ok=True, product=product):
        if not row["product"] or not row["price"] or row["condition"] == "defekt":
            continue
        if private_only and row["private"] == 0:
            continue
        if max_price is not None and row["price"] > max_price:
            continue
        if JUNK.search(row["title"]) or JUNK_TEXT.search((row["text"] or "")[:200]):
            continue
        if BUNDLE_TITLE.search(row["title"] or ""):
            continue  # bundles are not the price of one part (also for old rows)
        prices.setdefault(row["product"], []).append(float(row["price"]))
    stats = {}
    for key, values in prices.items():
        if len(values) >= 3:
            middle = statistics.median(values)
            values = [v for v in values if v >= OUTLIER * middle]
        values.sort()
        n = len(values)
        stats[key] = {
            "count": n,
            "min": values[0],
            "q": values[int(n * quantile)],
            "good": values[int(n * good_quantile)],
            "p30": values[max(0, int(n * 0.30) - 1)],
            "median": statistics.median(values),
            "p70": values[min(n - 1, int(n * 0.70))],
            "values": values,
        }
    return stats


BAND_MIN_COUNT = 5  # below this, no verdict (too few offers)


def verdict(entry: dict | None, price: float) -> str:
    """'günstig' (among the cheapest 30 %), 'teuer' (among the dearest 30 %), 'Standard';
    '' with fewer than BAND_MIN_COUNT offers."""
    if not entry or entry["count"] < BAND_MIN_COUNT:
        return ""
    if price <= entry["p30"]:
        return "günstig"
    if price >= entry["p70"]:
        return "teuer"
    return "Standard"


PC_PARTS = ("cpu", "gpu", "mainboard", "ram", "ssd")  # exact prices (owner, 08.12.)
FLAT_PARTS = ("psu", "case", "cooling_air", "cooling_water")  # flat prices if set

# Listings that are not the part itself: empty boxes, wanted ads, accessories. Left out
# of the price statistics (works for already logged listings too).
JUNK = re.compile(
    r"\b(?:nur|leere?|leerer)\s+(?:die\s+)?(?:original)?(?:ovp|karton|verpackung|box)\b"
    r"|\bovp\b.*\bohne\b|^\s*ovp\b|(?<!mit )(?<!inkl\. )(?<!inkl )\bverpackung\b"
    r"|\bohne\s+(?:grafikkarte|gpu|cpu|prozessor)\b|\b(?:suche|tausche?|gesucht)\b"
    r"|adapter|halterung|halter\b|backplate|wasserblock|kühlblock|kühler\s+für|abdeckung"
    r"|top\s?case|festplattengehäuse|einbaurahmen|kabel|riser|\bhub\b",
    re.I,
)
JUNK_TEXT = re.compile(r"\bnur\s+(?:die\s+)?(?:original)?(?:ovp|verpackung|karton)\b", re.I)
# bundle words in a title: the price is for several parts (left out of the statistics)
BUNDLE_TITLE = re.compile(
    r"konvolut|bundle|paket|sammlung|aufl[öo]sung|restposten|\blot\b|\bcombo\b", re.I
)
OUTLIER = 0.3  # with 3+ prices: below 30 % of the median is no real offer (box, typo)


def part_is_cheap(key: str, price: float, stats: dict, catalog: Catalog) -> bool | None:
    """Owner's rule for single parts: within the cheapest 5 % of the logged listings of
    that part. None = not enough logged prices yet (fewer than catalog.min_count)."""
    s = stats.get(key)
    if not s or s["count"] < catalog.min_count:
        return None
    return price <= s["good"]


def pc_value(components: dict[str, list[str]], stats: dict, catalog: Catalog) -> dict:
    """Owner's formula for a whole desktop PC: sum of the cheap part prices (stats "q") of
    CPU, GPU, mainboard, RAM and SSD, plus flat prices for PSU, case (and cooling, once
    set); a good offer is at most (1 - pc_discount) of it. A part that is unknown or has
    no logged price yet makes the PC not ratable ("missing").
    Returns {"parts": {kind: (key, €)}, "missing": [...], "value": €, "max_price": €}."""
    parts: dict[str, tuple[str, float]] = {}
    missing: list[str] = []
    for kind in PC_PARTS:
        keys = components.get(kind, [])
        priced = [(k, stats[k]["q"]) for k in keys if k in stats]
        if not priced:
            missing.append(kind)
        elif kind == "ssd":
            parts[kind] = (" + ".join(k for k, _ in priced), sum(p for _, p in priced))
        else:
            parts[kind] = priced[0]
    for kind in ("psu", "case"):
        if kind in catalog.flat_prices:
            parts[kind] = ("pauschal", catalog.flat_prices[kind])
    water = bool(components.get("cooling_water"))
    cooling = "cooling_water" if water else "cooling_air"
    if cooling in catalog.flat_prices:
        parts["cooling"] = ("pauschal", catalog.flat_prices[cooling])
    value = sum(p for _, p in parts.values())
    return {
        "parts": parts,
        "missing": missing,
        "value": value,
        "max_price": round(value * (1 - catalog.pc_discount), 2),
    }


def report(store: Store, days: float = 28, catalog: Catalog | None = None) -> str:
    """Overview of the willhaben market in Vienna (private offers): per product the
    number of offers and the price bands."""
    quantile = catalog.part_quantile if catalog else 0.10
    good = catalog.part_good_quantile if catalog else 0.05
    stats = price_stats(store, days, quantile=quantile, good_quantile=good)
    rows = store.listings(since=time.time() - days * 86400)
    by_source: dict[str, int] = {}
    for r in rows:
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
    lines = [
        f"Preismodell: {len(rows)} Anzeigen in {days:g} Tagen "
        f"({', '.join(f'{k} {v}' for k, v in sorted(by_source.items()))})",
        f"Preisbänder willhaben Wien, privat: {len(stats)} Produkte "
        "(günstig bis = günstigste 30 %, teuer ab = teuerste 30 %)",
    ]
    for key in sorted(stats, key=lambda k: (-stats[k]["count"], k)):
        s = stats[key]
        lines.append(
            f"{key:24} {s['count']:4}×  min {s['min']:6.0f} €  günstig bis {s['p30']:6.0f} €"
            f"  Median {s['median']:6.0f} €  teuer ab {s['p70']:6.0f} €"
        )
    if catalog:
        rated = []
        for row in rows:
            if row["kind"] != "pc" or not row["price"]:
                continue
            v = pc_value(row["components"], stats, catalog)
            if v["value"] and not v["missing"]:
                rated.append((row, v))
        lines.append(f"\nPCs mit vollständig bewertbaren Teilen: {len(rated)}")
        for row, v in rated[-20:]:
            mark = "✅ günstig" if row["price"] <= v["max_price"] else ""
            lines.append(
                f"{row['price']:6.0f} € | Teile {v['value']:6.0f} € → max {v['max_price']:6.0f} €"
                f" | {row['title'][:40]} {mark}"
            )
    return "\n".join(lines)


def market_answer(store: Store, query: str, days: float = 28) -> str:
    """/markt <Produkt> [Preis]: price bands of the matching products (willhaben Wien,
    private) and, with a price, whether it is günstig / Standard / teuer."""
    words = query.split()
    stats = price_stats(store, days)
    vinted = price_stats(store, days, source="vinted", private_only=False)

    def find(needle: str) -> list[str]:
        keys = [*stats, *(k for k in vinted if k not in stats)]
        return [k for k in keys if needle in k.lower().replace("-", " ")]

    price = None
    last = words[-1].replace(",", ".").replace("€", "") if words else ""
    # a trailing number is a price, unless it belongs to the name ("rtx 4060")
    if last.replace(".", "", 1).isdigit() and not find(" ".join(words).lower().replace("-", " ")):
        price = float(last)
        words.pop()
    needle = " ".join(words).lower().replace("-", " ")
    if not needle:
        return "So geht's: /markt rtx 3070  oder  /markt rtx 3070 240"
    matches = find(needle)
    if not matches:
        return f"Zu „{' '.join(words)}“ gibt es in den letzten {days:g} Tagen noch keine Preise."
    lines = [f"📈 Preise der letzten {days:g} Tage"]
    for key in sorted(matches, key=lambda k: -(stats.get(k) or {}).get("count", 0))[:6]:
        lines.append(f"\n{key}")
        for label, st in (("willhaben Wien", stats.get(key)), ("Vinted", vinted.get(key))):
            if not st:
                continue
            lines.append(
                f"  {label}: {st['count']} Angebote · ab {st['min']:.0f} € · günstig bis "
                f"{st['p30']:.0f} € · Median {st['median']:.0f} € · teuer ab {st['p70']:.0f} €"
            )
        if price is not None:
            v = verdict(stats.get(key), price) or verdict(vinted.get(key), price)
            text = {"günstig": "🟢 günstig", "Standard": "🟡 Standard", "teuer": "🔴 teuer"}.get(
                v, f"❔ zu wenige Angebote (mind. {BAND_MIN_COUNT})"
            )
            lines.append(f"  {price:g} € → {text}")
    return "\n".join(lines)
