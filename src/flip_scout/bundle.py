"""Bundles ("Konvolute") and whole PCs on willhaben (owner 11.12.2026).

Sellers who do not know what they sell often list a box of PC parts or a whole PC
without naming the parts. The bot values such a listing by its parts:

1. free: is it a bundle at all? (bundle word in the title, or 2+ different parts named;
   in willhaben's PC category every listing is a whole PC)
2. free: parts named in the description -> value from the price model (listings table:
   the cheapest 30 % of the last 3 weeks per part, willhaben Vienna, private)
3. AI only if needed: the parts on the first 3 photos (and in the text); if they already
   reach 40 % of the asking price, the AI also looks at the remaining photos
4. a hit if the parts are worth at least `bundle_margin` (40 €) more than the price

Parts without a catalog entry or without logged prices count 0 € (the value is a lower
bound). Defective parts count 0 €, PSU and case always 0 €. A CPU or GPU released
before 2016 rules the listing out (owner 11.12.2026).
The AI only lists the parts it sees (JSON); the value and the decision are made here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .components import (
    CASE_KEY,
    Catalog,
    find_chipsets,
    find_components,
    find_cpus,
    find_gpus,
    find_psus,
    find_ram,
    find_ssds,
)

PC_CATEGORY = "5833"  # willhaben: Computer / Tablets -> PCs

BUNDLE_WORDS = re.compile(
    r"konvolut|bundle|paket|sammlung|aufl[öo]sung|restposten|\blot\b|\bhardware\b"
    r"|pc[- ]?teile|computer[- ]?teile|diverse|aufr[üu]st|combo|\bteile\b",
    re.I,
)
# a specific CPU or GPU model in the text: the seller knows what he sells, the text decides
SPECIFIC_MODEL = re.compile(
    r"\bi[3579][- ]?\d{3,5}|\bryzen\s?[3579]\s?(?:pro\s?)?\d{4}|\bxeon\b|\bpentium\s?[a-z]?\d"
    r"|\bceleron\s?[a-z]?\d|\bathlon\b|\bfx[- ]?\d{4}|\bcore\s?2\b|\bphenom\b|\bcore\s?ultra"
    r"|\b(?:gtx|rtx|gt)\s?\d{3,4}|\brx\s?\d{3,4}|\bhd\s?\d{4}|\bquadro\b|\bm[1-4]\b",
    re.I,
)
# "see photos": the text does not list everything, the photos must be looked at
SEE_PHOTOS = re.compile(
    r"siehe\s+(?:fotos?|bilder?)|(?:auf|in)\s+den\s+(?:fotos|bildern)|wie\s+abgebildet"
    r"|was\s+(?:auf|in)\s+den\s+(?:fotos|bildern)|keine\s+ahnung|kenne\s+mich\s+nicht\s+aus",
    re.I,
)


def is_whole_pc(item) -> bool:
    return getattr(item, "category", "") == PC_CATEGORY


def bundle_problem(item, catalog: Catalog | None, max_price: float) -> str | None:
    """Free check before the item page. None = worth a closer look."""
    if item.price > max_price:
        return f"über Höchstpreis {max_price:g} €"
    if is_whole_pc(item):
        return None
    text = f"{item.title}\n{item.description}"
    if BUNDLE_WORDS.search(item.title):
        return None
    kinds = find_components(text, catalog) if catalog is not None else {}
    if len(kinds) >= 2:
        return None
    return "kein Konvolut (einzelnes Teil)"


@dataclass
class Part:
    kind: str  # ai.BUNDLE_PART_KINDS
    name: str  # as the AI or the text names it
    count: int = 1
    key: str = ""  # catalog / price model key, "" = not valued
    defect: str = "nein"  # nein | ja | unklar
    price: float | None = None  # per piece
    flat: bool = False
    source: str = ""  # where the price comes from (PriceBook)
    year: int = 0  # CPU/GPU: release year (AI), 0 = unknown

    @property
    def total(self) -> float:
        if self.price is None or self.defect == "ja":
            return 0.0
        return self.price * max(1, self.count)


@dataclass
class Valuation:
    parts: list[Part] = field(default_factory=list)

    @property
    def value(self) -> float:
        return round(sum(p.total for p in self.parts), 2)

    def lines(self) -> list[str]:
        out = []
        for p in sorted(self.parts, key=lambda p: -p.total):
            count = f"{p.count}× " if p.count > 1 else ""
            label = p.key or p.name
            if p.defect == "ja":
                out.append(f"• {count}{label}: 0 € (defekt)")
            elif p.price is None:
                out.append(f"• {count}{label}: ohne Preis")
            else:
                how = " pauschal" if p.flat else f" ({p.source})" if p.source else ""
                warn = " (ungetestet?)" if p.defect == "unklar" else ""
                out.append(f"• {count}{label}: {p.total:.0f} €{how}{warn}")
        return out


def _key_for(kind: str, name: str, catalog: Catalog) -> str:
    finder = {
        "cpu": lambda t: find_cpus(t, catalog),
        "grafikkarte": lambda t: find_gpus(t, catalog),
        "mainboard": lambda t: find_chipsets(t, catalog),
        "ram": find_ram,
        "ssd": lambda t: find_ssds(t if re.search(r"ssd|nvme", t, re.I) else f"SSD {t}", catalog),
        "netzteil": lambda t: find_psus(f"Netzteil {t}", catalog),
    }.get(kind)
    found = finder(name) if finder else []
    return found[0] if found else ""


COMPONENT_KIND = {
    "cpu": "cpu",
    "gpu": "grafikkarte",
    "mainboard": "mainboard",
    "ram": "ram",
    "ssd": "ssd",
    "psu": "netzteil",
}


def text_parts(text: str, catalog: Catalog) -> list[Part]:
    """The catalog parts named in the listing text (one of each)."""
    parts = []
    for kind, keys in find_components(text, catalog).items():
        for key in keys:
            parts.append(Part(COMPONENT_KIND[kind], key, key=key))
    return parts


def ai_parts(data: dict, catalog: Catalog) -> list[Part]:
    """The AI's part list (from text and photos) with catalog keys."""
    parts = []
    for raw in data.get("teile") or []:
        kind = raw.get("art") or "sonstiges"
        name = " ".join(str(raw.get("bezeichnung") or "").split())
        count = max(1, int(raw.get("anzahl") or 1))
        defect = raw.get("defekt") if raw.get("defekt") in ("ja", "nein", "unklar") else "unklar"
        key = CASE_KEY if kind == "gehaeuse" else _key_for(kind, name, catalog)
        year = int(raw.get("erscheinungsjahr") or 0)
        if kind == "ram" and re.search(r"\d\s*x\s*\d", name):
            count = 1  # "DDR4 2x8 GB" is already the total (owner: RAM by its total size)
        parts.append(Part(kind, name or kind, count, key, defect, year=year))
    return parts


def merge(ai: list[Part], text: list[Part]) -> list[Part]:
    """The AI's list plus catalog parts of the text of a kind the AI did not list at all
    (the AI read the same text: where it lists e.g. an SSD, its list counts, no doubles)."""
    kinds = {p.kind for p in ai}
    return ai + [p for p in text if p.kind not in kinds]


_RYZEN = re.compile(r"^Ryzen \d (\d{4})(\w*)$")


def ryzen_group(key: str) -> str:
    """The Ryzen search's price group of a catalog CPU key ('Ryzen 5 3600' ->
    'Ryzen 3000er (außer 3900)'); '' for CPUs that group list does not price."""
    m = _RYZEN.match(key)
    if not m:
        return ""
    num, suffix = int(m.group(1)), m.group(2).upper()
    if "X3D" in suffix:
        return "Ryzen 7 7800X3D" if key == "Ryzen 7 7800X3D" else "Ryzen X3D"
    if 1000 <= num < 2000:
        return "Ryzen 1000er"
    if 2000 <= num < 3000:
        return "Ryzen 2000er"
    if 3000 <= num < 4000:
        return (
            "Ryzen 9 3900 / 3900X / 3900XT / 3950X" if num >= 3900 else "Ryzen 3000er (außer 3900)"
        )
    if 4000 <= num < 5000:
        return "Ryzen 5 4500" if key == "Ryzen 5 4500" else "Ryzen 4000er"
    if 5000 <= num < 6000:
        if key == "Ryzen 5 5500":
            return "Ryzen 5 5500"
        return "Ryzen 5000er bis 5600X" if num <= 5600 else "Ryzen 5000er über 5600X"
    return ""


def limit_names(key: str) -> list[str]:
    """Names under which the owner's other searches may price this part."""
    names = [key]
    if group := ryzen_group(key):
        names.append(group)
    m = re.match(r"SSD \w+ (\d+) GB$", key)
    if m and int(m.group(1)) >= 960:
        names.append("SSD ab 960 GB")
    return names


class PriceBook:
    """Price per part (owner 11.12.2026): the cheapest 30 % mark (p30) of the logged offers
    of the last 3 weeks; with fewer than `recent_min` there, of the whole log (at least
    `all_min` prices); else the owner's own bundle price list; else his limit from the
    other searches (GPU, Ryzen, RAM, SSD); else no price (0 €). RAM: always by its total
    size (ram_per_16gb, e.g. DDR4 30 € per 16 GB)."""

    def __init__(
        self,
        recent: dict,
        whole: dict,
        own: dict[str, float] | None = None,
        limits: dict[str, float] | None = None,
        recent_min: int = 4,
        all_min: int = 2,
        days: float = 21,
        ram_per_16gb: dict[str, float] | None = None,
        fixed: dict[str, float] | None = None,
    ):
        self.ram_per_16gb = ram_per_16gb or {}
        self.fixed = fixed or {}
        self.recent, self.whole = recent, whole
        self.own, self.limits = own or {}, limits or {}
        self.recent_min, self.all_min, self.days = recent_min, all_min, days

    def price(self, key: str) -> tuple[float | None, str]:
        if key in self.fixed:  # the owner's fixed price beats the log
            return float(self.fixed[key]), "fester Preis"
        ram = re.match(r"^(DDR\d) (\d+) GB$", key)
        if ram and ram.group(1) in self.ram_per_16gb:
            # owner 11.12.2026: RAM only by its total size, e.g. DDR4 30 € per 16 GB
            gb = int(ram.group(2))
            return round(gb / 16 * self.ram_per_16gb[ram.group(1)], 2), "RAM-Formel"
        s = self.recent.get(key)
        if s and s["count"] >= self.recent_min:
            return float(s["p30"]), ""
        s = self.whole.get(key)
        if s and s["count"] >= self.all_min:
            return float(s["p30"]), "Log gesamt"
        if key in self.own:
            return float(self.own[key]), "deine Liste"
        for name in limit_names(key):
            if name in self.limits:
                return float(self.limits[name]), "dein Limit"
        return None, ""


def owner_limits(profiles: dict) -> dict[str, float]:
    """All max_prices of the owner's other searches (one table)."""
    out: dict[str, float] = {}
    for p in profiles.values():
        if p.bundle:
            continue
        for name, price in p.max_prices.items():
            out.setdefault(name, price)
    return out


ZERO_KINDS = ("netzteil", "gehaeuse")  # owner 11.12.2026: PSU and case count 0 €
OLD_CPU_GROUPS = {"Intel 6. Gen (LGA1151)"}  # released 2015
MIN_YEAR = 2016  # owner 11.12.2026: CPU and GPU not released before 2016


def age_problem(parts: list[Part], catalog: Catalog) -> str | None:
    """A CPU or GPU released before 2016 rules the listing out. Catalog parts: by their
    group (only Intel's 6th generation is older); other models: the AI's release year."""
    cpu_groups = catalog.cpus
    for p in parts:
        if p.kind not in ("cpu", "grafikkarte"):
            continue
        what = "CPU" if p.kind == "cpu" else "Grafikkarte"
        if p.key in cpu_groups:
            if cpu_groups[p.key] in OLD_CPU_GROUPS:
                return f"{what} {p.key} ist von 2015 (vor {MIN_YEAR})"
            continue
        if p.key in catalog.gpus:
            continue
        if 0 < p.year < MIN_YEAR:
            return f"{what} {p.name} ist von {p.year} (vor {MIN_YEAR})"
    return None


def value(parts: list[Part], book: PriceBook, catalog: Catalog, whole_pc: bool) -> Valuation:
    """Prices the parts (PriceBook). PSU and case always count 0 € (owner 11.12.2026)."""
    parts = [Part(**p.__dict__) for p in parts]
    for p in parts:
        if p.kind in ZERO_KINDS:
            p.price, p.source = 0.0, ""
            continue
        price, source = book.price(p.key) if p.key else (None, "")
        if price is not None:
            p.price, p.source = price, source
    return Valuation(parts)


def text_decides(text: str) -> bool:
    """The description names a specific CPU or GPU and does not point to the photos:
    the seller knows what he sells, no AI needed to find more parts."""
    return bool(SPECIFIC_MODEL.search(text)) and not SEE_PHOTOS.search(text)
