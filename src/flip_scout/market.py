"""willhaben hardware market log: every new PC and PC part listing, stored with the
catalog components found in it (no AI). From this log the bot later learns typical
prices per component (price_stats); the formula for whole PCs and the seller messages
come later together with the owner (docs/pc-market.md).
"""

from __future__ import annotations

import json
import logging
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


def market_row(item, catalog: Catalog, now: float) -> dict:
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
    return {
        "ad_id": item.id,
        "source": item.source,
        "kind": kind,
        "title": item.title,
        "price": item.price or None,
        "condition": item.condition,
        "private": None if item.private is None else int(item.private),
        "location": item.location,
        "published": item.created_ts,
        "first_seen": now,
        "components": json.dumps(found, ensure_ascii=False),
        "url": item.url,
        "text": (item.description or "")[:TEXT_CHARS],
    }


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
                if self.store.market_add(market_row(item, self.catalog, now)):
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
) -> dict[str, dict]:
    """Prices per component key from single-part listings (not defective, with a price,
    exactly one component named): count, min, the cheap quantile ("q", default the
    cheapest 10 %) and the median."""
    since = (now or time.time()) - days * 86400
    prices: dict[str, list[float]] = {}
    for row in store.market_rows(since=since):
        own = PART_COMPONENTS.get(row["kind"])
        keys = row["components"].get(own, []) if own else []
        if len(keys) != 1 or not row["price"] or row["condition"] == "defekt":
            continue
        prices.setdefault(keys[0], []).append(float(row["price"]))
    stats = {}
    for key, values in prices.items():
        values.sort()
        stats[key] = {
            "count": len(values),
            "min": values[0],
            "q": values[int(len(values) * quantile)],
            "good": values[int(len(values) * good_quantile)],
            "median": statistics.median(values),
        }
    return stats


PC_PARTS = ("cpu", "gpu", "mainboard", "ram", "ssd", "psu", "case")


def part_is_cheap(key: str, price: float, stats: dict, catalog: Catalog) -> bool | None:
    """Owner's rule for single parts: within the cheapest 5 % of the logged listings of
    that part. None = not enough logged prices yet (fewer than catalog.min_count)."""
    s = stats.get(key)
    if not s or s["count"] < catalog.min_count:
        return None
    return price <= s["good"]


def pc_value(components: dict[str, list[str]], stats: dict, catalog: Catalog) -> dict:
    """Owner's formula for a whole desktop PC: sum of the cheap part prices (stats "q"),
    unknown parts at their minimum price; a good offer is at most (1 - pc_discount) of it.
    Returns {"parts": {kind: (key, €)}, "missing": [...], "value": €, "max_price": €}."""
    parts: dict[str, tuple[str, float]] = {}
    missing: list[str] = []
    for kind in PC_PARTS:
        keys = components.get(kind, [])
        priced = [(k, stats[k]["q"]) for k in keys if k in stats]
        if priced:
            parts[kind] = (
                priced[0]
                if kind != "ssd"
                else (" + ".join(k for k, _ in priced), sum(p for _, p in priced))
            )
        elif kind == "psu" and components.get("gpu") and "psu_with_gpu" in catalog.min_prices:
            parts[kind] = ("Mindestpreis", catalog.min_prices["psu_with_gpu"])
        elif kind in catalog.min_prices:
            parts[kind] = ("Mindestpreis", catalog.min_prices[kind])
        elif keys or kind in ("cpu", "gpu"):
            missing.append(kind)  # named but no price known yet / main part unknown
    value = sum(p for _, p in parts.values())
    return {
        "parts": parts,
        "missing": missing,
        "value": value,
        "max_price": round(value * (1 - catalog.pc_discount), 2),
    }


def report(store: Store, days: float = 60, catalog: Catalog | None = None) -> str:
    quantile = catalog.part_quantile if catalog else 0.10
    good = catalog.part_good_quantile if catalog else 0.05
    stats = price_stats(store, days, quantile=quantile, good_quantile=good)
    rows = store.market_rows(since=time.time() - days * 86400)
    lines = [
        f"Marktlog: {len(rows)} Anzeigen in {days:g} Tagen, {len(stats)} Komponenten mit Preisen",
        f"(günstigste {quantile:.0%} = Wert, den die PC-Formel nutzt)",
    ]
    for key in sorted(stats, key=lambda k: (-stats[k]["count"], k)):
        s = stats[key]
        lines.append(
            f"{key:24} {s['count']:4}×  min {s['min']:6.0f} €  günstigste {quantile:.0%}"
            f" {s['q']:6.0f} €  Median {s['median']:6.0f} €  günstig bis {s['good']:6.0f} €"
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
