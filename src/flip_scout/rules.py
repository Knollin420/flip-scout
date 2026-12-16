"""Free text filters and the final decision from the AI's structured answer.

The AI only delivers data. Whether a listing is reported is decided here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Profile
from .cpu import UNKNOWN as CPU_UNKNOWN
from .cpu import cpu_problem, ddr5_problem, is_modern_cpu
from .store import Search

NO_MODEL = "keins"


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def find_word(text: str, words: list[str]) -> str | None:
    """Returns the first word that occurs in text (case-insensitive substring)."""
    hay = _norm(text)
    for word in words:
        w = _norm(word) if word.strip() else ""
        if w and w in hay:
            return word
    return None


def price_limit(profile: Profile, search: Search) -> float | None:
    """Highest price worth looking at: the search's own limit, else the highest
    price in the profile's table (models not in the table are never reported)."""
    if search.max_price is not None:
        return search.max_price
    return max(profile.max_prices.values()) if profile.max_prices else None


def min_price(profile: Profile, search: Search, everywhere: float | None) -> float | None:
    """Lowest price worth looking at: the search's or profile's own limit, but never
    below the limit for all searches."""
    own = search.min_price if search.min_price is not None else profile.min_price
    limits = [x for x in (own, everywhere) if x is not None]
    return max(limits) if limits else None


def seller_problem(item, no_feedback_max_price: float | None, min_feedback: int = 0) -> str | None:
    """Reason to skip because of the seller, or None. Unknown ratings never block."""
    if item.seller_feedback is None:
        return None
    if item.seller_feedback < min_feedback:
        return f"Verkäufer hat weniger als {min_feedback} Bewertung(en)"
    if no_feedback_max_price is not None and item.seller_feedback == 0:
        if item.price > no_feedback_max_price:
            return f"Verkäufer ohne Bewertungen, Preis über {no_feedback_max_price:g} €"
    return None


_SIZE_TOKEN = re.compile(r"\d+(?:[.,]\d+)?(?:\s+\d/\d)?")


def size_problem(profile: Profile, size: str) -> str | None:
    """Free size check: '44', 'EU 44', 'UK 10 / EU 44' match 44; '44.5' or '44 2/3' do not."""
    if not profile.sizes or not (size or "").strip():
        return None
    tokens = {t.replace(",", ".") for t in _SIZE_TOKEN.findall(size)}
    wanted = {s.replace(",", ".") for s in profile.sizes}
    return None if tokens & wanted else f"Größe {size} (gesucht: {', '.join(profile.sizes)})"


_UNITS = re.compile(
    r"(?<![\w.,])(\d{1,2})\s*(?:er\b|er[- ]?(?:set|pack)|x\b|stück|stk\b|pcs\b|pz\b|pezzi"
    r"|pièces|pieces|-?pack\b)"
    r"|\b(?:x|lot de|lot of|set of|pack of|set aus|pack de|lotto di|kit da)\s*(\d{1,2})\b",
    re.I,
)


_SET_WORDS = re.compile(
    r"\b(?:set|sets|lot|lots|pack|packs|kit|bundle|paket|satz|lotto|confezione|stück|pcs)\b",
    re.I,
)


_CAPACITY = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(tb|gb)\b", re.I)


def capacity_problem(profile: Profile, title: str) -> str | None:
    """Free check for min_capacity_gb: the title names only capacities below it
    ('SSD 240GB', '2x 512 GB'). No capacity named: the AI decides."""
    if not profile.min_capacity_gb:
        return None
    sizes = [
        float(n.replace(",", ".")) * (1000 if unit.lower() == "tb" else 1)
        for n, unit in _CAPACITY.findall(title or "")
    ]
    if sizes and max(sizes) < profile.min_capacity_gb * 0.99:
        return f"laut Titel nur {max(sizes):g} GB (gesucht: ab {profile.min_capacity_gb} GB)"
    return None


def units_problem(profile: Profile, title: str) -> str | None:
    """Free check for min_units: the title names exactly one count, and it is too small
    ('2er Set', 'x2', 'Lot de 2'). No count or several counts: the AI decides.
    min_units_in_title: titles without any count or set word are skipped too."""
    if not profile.min_units:
        return None
    counts = {int(a or b) for a, b in _UNITS.findall(title or "")}
    if len(counts) == 1 and 0 < (n := next(iter(counts))) < profile.min_units:
        return f"laut Titel nur {n} Stück (gesucht: ab {profile.min_units})"
    if profile.min_units_in_title and not counts and not _SET_WORDS.search(title or ""):
        return "keine Stückzahl/kein Set im Titel"
    return None


def _model_text(text: str) -> str:
    """'Apple iPhone13 Pro-Max!' -> ' apple iphone 13 pro max ' (spaces around tokens)."""
    text = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    text = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", text)
    return f" {' '.join(text.split())} "


def title_model(profile: Profile, title: str) -> str | None:
    """The one model named in the title: a price key, a skip model, or None when no
    model or several different models are named (then the AI decides)."""
    names = [*profile.max_prices, *profile.title_skip_models]
    hay = _model_text(title)
    spans = []
    for name in names:
        needle = _model_text(name)
        start = hay.find(needle)
        while start != -1:
            spans.append((start, start + len(needle), name))
            start = hay.find(needle, start + 1)
    # drop matches inside a longer one ('iPhone 13' inside 'iPhone 13 Pro')
    kept = {
        n
        for s, e, n in spans
        if not any(s2 <= s and e <= e2 and (e2 - s2) > (e - s) for s2, e2, _ in spans)
    }
    return kept.pop() if len(kept) == 1 else None


def find_phrase(text: str, words: list[str], max_between: int = 2) -> str | None:
    """Like find_word, but a phrase right after 'kein/keine/nicht/ohne' does not count.
    max_between: words allowed between the negation and the phrase ('nicht über WhatsApp':
    1). 0 = only a direct negation ('kein DDR5', but not 'ohne RAM, DDR5-Slot')."""
    hay = _norm(text)
    negated = re.compile(rf"\b(kein|keine|nicht|ohne)(\s+\S+){{0,{max_between}}}\s*$")
    for word in words:
        w = _norm(word)
        for m in re.finditer(re.escape(w), hay):
            if not negated.search(hay[max(0, m.start() - 30) : m.start()]):
                return word
    return None


fixed_price_word = find_phrase  # "Festpreis" etc. (kein Festpreis does not count)


def cpu_limit(profile: Profile, ai: dict | None) -> tuple[str, float] | None:
    """(price key, limit) for a cpu_check profile: the modern or the other tier."""
    if not profile.max_prices:
        return None
    if profile.cpu_modern_key and profile.cpu_other_key:
        modern = is_modern_cpu((ai or {}).get("cpu", ""))
        key = profile.cpu_modern_key if modern else profile.cpu_other_key
        return key, profile.max_prices[key]
    key = max(profile.max_prices, key=profile.max_prices.get)
    return key, profile.max_prices[key]


def original_limit(profile: Profile, search: Search, ai: dict | None, title: str) -> float | None:
    """The owner's own price limit for this listing (before willhaben's +20 %)."""
    if search.max_price is not None:
        return search.max_price
    if not profile.max_prices:
        return None
    if profile.cpu_check:
        return cpu_limit(profile, ai)[1]
    key = (ai or {}).get("modell_key")
    if key in profile.max_prices:
        return profile.max_prices[key]
    model = title_model(profile, title) if profile.title_models else None
    return profile.max_prices.get(model) if model else None


def title_problem(profile: Profile, title: str, price: float) -> str | None:
    """Free check before page load and AI: a model clearly named in the title that is
    not wanted or too expensive. None = no decision, the normal checks follow."""
    if not profile.title_models:
        return None
    model = title_model(profile, title)
    if model is None:
        return None
    if model not in profile.max_prices:
        return f"Titel: {model} nicht in Preisliste"
    limit = profile.max_prices[model]
    if price > limit:
        return f"Titel: {model}: {price:.0f} € > {limit:.0f} €"
    return None


def keyword_hit(profile: Profile, text: str) -> bool:
    hay = _norm(text)
    if profile.must_include and all(_norm(w) in hay for w in profile.must_include):
        return True
    return bool(profile.any_include and find_word(text, profile.any_include))


@dataclass
class Decision:
    notify: bool
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


DDR5_WORDS = ["ddr5", "ddr 5", "pc5-"]  # also matches LPDDR5(X)
OLD_RAM_WORDS = ["ddr4", "ddr 4", "pc4-", "ddr3", "ddr 3", "pc3-"]  # also LPDDR4(X)/LPDDR3
RAM_UNKNOWN = "RAM-Typ nicht erkennbar"
UNKNOWN_PROBLEMS = (CPU_UNKNOWN, RAM_UNKNOWN)


def ram_kind(value: str) -> str | None:
    """'DDR5' / 'LPDDR5X' -> 'ddr5'; 'DDR4' / 'LPDDR4X' / 'DDR3' -> 'old'; else None."""
    v = (value or "").lower().replace(" ", "")
    if "ddr5" in v:
        return "ddr5"
    if "ddr4" in v or "ddr3" in v:
        return "old"
    return None


def ram_from_text(text: str) -> tuple[str | None, str | None]:
    """RAM type the listing names itself (not negated): ('ddr5'|'old'|None, word).
    Both named ('DDR4, aufrüstbar auf DDR5?'): None, the AI decides."""
    new = find_phrase(text, DDR5_WORDS, max_between=0)
    old = find_phrase(text, OLD_RAM_WORDS, max_between=0)
    if new and not old:
        return "ddr5", new
    if old and not new:
        return "old", old
    return None, None


def cpu_check_problem(profile: Profile, ai: dict, text: str = "") -> str | None:
    """CPU rule of a cpu_check profile: None = ok, CPU_UNKNOWN/RAM_UNKNOWN or the reason.
    ddr5: DDR5/LPDDR5 must really be built in. A CPU without DDR5 support rules it out;
    a DDR5-capable CPU alone is not enough (many such laptops have DDR4). The RAM type
    comes from the listing text, else from the AI (text, photos) or the model research."""
    cpu = ai.get("cpu", "")
    if profile.cpu_check == "ddr5":
        problem = ddr5_problem(cpu)
        if problem not in (None, CPU_UNKNOWN):
            return problem  # the CPU cannot use DDR5 at all
        kind, word = ram_from_text(text)
        if kind is None:
            kind, word = ram_kind(ai.get("ram_typ", "")), ai.get("ram_typ", "")
        if kind == "ddr5":
            return None
        if kind == "old":
            return f"kein DDR5-RAM verbaut ({word.upper()})"
        return RAM_UNKNOWN
    return cpu_problem(cpu, ai.get("cpu_kerne") or None, profile.cpu_check == "minipc")


def cpu_variant_problem(profile: Profile, cpu: str) -> str | None:
    """CPU part of the rule only (for researched CPU variants)."""
    if profile.cpu_check == "ddr5":
        return ddr5_problem(cpu)
    return cpu_problem(cpu, None, profile.cpu_check == "minipc")


# a concrete CPU model in a title (not just "i5" or "Intel")
_TITLE_CPU = re.compile(
    r"\bi[3579]\s*-?\s*\d{4,5}[a-z]{0,2}\d?\b|\bryzen\s*[3579]\s*(?:pro\s*)?\d{4}|\bcore\s*2|\bceleron|\bpentium"
    r"|\batom\b|\bathlon|\bamd\s*[ae]\d|\b[ae]\d{1,2}\s*-\s*\d{3,4}|\bn\d{3,4}\b"
    r"|\b3(?:015|020|045|050|150)[eu]\b",
    re.I,
)


def title_cpu_problem(profile: Profile, title: str) -> str | None:
    """Free check before page load and AI: the title names a CPU the rules rule out.
    ddr5: also DDR4 in the title. laptop/minipc: only when a concrete CPU model is named,
    and never for reasons that need the core count (the AI knows it)."""
    if profile.cpu_check in ("laptop", "minipc"):
        m = _TITLE_CPU.search(title or "")
        if not m:
            return None
        problem = cpu_problem(
            m.group(0) if "ryzen" not in m.group(0).lower() else title,
            None,
            profile.cpu_check == "minipc",
        )
        if problem in (None, CPU_UNKNOWN) or problem.startswith(("CPU nicht in der", "i3 11.")):
            return None
        return f"Titel: {problem}"
    if profile.cpu_check != "ddr5":
        return None
    kind, word = ram_from_text(title)
    if kind == "old":
        return f"Titel: kein DDR5-RAM ({word.upper()})"
    problem = ddr5_problem(title)
    if problem in (None, CPU_UNKNOWN) or problem.startswith("CPU nicht in der"):
        return None
    return f"Titel: {problem}"


FEATURE_LABELS = {
    "touchscreen": "Touchscreen",
    "stift": "Stift-Unterstützung",
    "drehbar_360": "360°-Scharnier",
}


def decide(
    profile: Profile, search: Search, price: float, ai: dict, final: bool, text: str = ""
) -> Decision:
    """final=False: after the text check (unclear -> look at photos).
    final=True: after the photo check (unclear -> report, with questions).
    text: title + description, for rules that read the listing itself (DDR5 named)."""
    passt = ai.get("passt", "unklar")
    if passt == "nein":
        return Decision(False, "KI: passt nicht")
    if profile.reject_flags:
        # shared datasheet: the AI only states facts, this profile's rules decide
        hit = [f for f in profile.reject_flags if ai.get(f) is True]
        if hit:
            return Decision(False, "Ausschluss: " + ", ".join(f.replace("_", " ") for f in hit))
    elif profile.no_go and ai.get("no_go"):
        return Decision(False, f"No-Go: {ai.get('no_go_grund') or 'ja'}")
    elif profile.ok_defects and ai.get("defekte") and ai.get("defekte_ok") is False:
        return Decision(False, f"Defekte nicht okay: {', '.join(ai['defekte'])}")
    for flag in profile.require_flags:
        # owner 16.12.2026 (DDR5 touch search): the feature must be there
        value = ai.get(flag, "unklar")
        if value == "nein":
            return Decision(False, f"kein {FEATURE_LABELS.get(flag, flag)}")
        if value != "ja" and final:
            return Decision(False, f"{FEATURE_LABELS.get(flag, flag)} unklar")

    warnings: list[str] = []
    if profile.check_simlock and ai.get("simlock") == "gesperrt":
        return Decision(False, "SIM-Lock / Netzsperre")
    if profile.check_icloud:
        icloud = ai.get("icloud", "unklar")
        if icloud == "gesperrt":
            return Decision(False, "iCloud gesperrt")
        if icloud == "unklar":
            warnings.append("❓ iCloud: unklar – Verkäufer fragen!")

    if profile.cpu_check:
        # The AI only reads the CPU; whether it is good enough is decided by fixed rules.
        problem = cpu_check_problem(profile, ai, text)
        if problem in UNKNOWN_PROBLEMS:
            if final:
                return Decision(False, f"{problem} ({ai.get('cpu') or '?'})")
        elif problem:
            return Decision(False, problem)
        tier = cpu_limit(profile, ai) if problem is None else None
        if tier is not None and price > tier[1]:
            return Decision(False, f"{tier[0]}: {price:.0f} € > {tier[1]:.0f} €")
    elif profile.max_prices:
        key = ai.get("modell_key") or NO_MODEL
        if key in profile.max_prices:
            limit = profile.max_prices[key]
            if price > limit:
                return Decision(False, f"{key}: {price:.0f} € > {limit:.0f} €")
        elif passt == "unklar" and not final:
            pass  # model not recognisable from the text alone: the photo check decides
        elif search.max_price is None or profile.title_models:
            # profiles with a fixed model list never report other models, even when the
            # search has its own (lower) price cap
            return Decision(False, f"Modell nicht in Preistabelle ({ai.get('modell') or '?'})")
        else:
            warnings.append(f"ℹ️ Modell nicht in Preistabelle – nur Grenze {search.max_price:.0f} €")

    if profile.min_units:
        units = int(ai.get("stueckzahl") or 0)
        if units <= 0 and final:
            return Decision(False, "Stückzahl unklar")
        if 0 < units < profile.min_units:
            return Decision(False, f"nur {units} Stück (gesucht: ab {profile.min_units})")

    if passt == "unklar" and final:
        warnings.append("❓ KI unsicher – selbst prüfen")
    return Decision(True, "passt" if passt == "ja" else "unklar", warnings)


_SIMLOCK = re.compile(
    r"sim[- ]?lock|net(?:z|work)?[- ]?lock|net(?:z|work)[- ]?sperre|sim[- ]?sperre"
    r"|(?:netz)?betreiber[- ]?sperre|provider[- ]?sperre"
    r"|\b(?:a1|magenta|t-mobile|drei|hot|spusu|yesss|bob|telering)[- ]?(?:sim[- ]?)?"
    r"(?:lock|sperre|gesperrt)"
    r"|gesperrt\s+(?:auf|für)\s+(?:a1|magenta|t-mobile|drei)"
    r"|\bnur\s+(?:mit\s+|für\s+)?(?:a1|magenta|t-mobile|drei)\b",
    re.I,
)
_SIMLOCK_NOT_BEFORE = re.compile(r"\b(?:kein|keine|keinen|ohne|nicht|no)\b[^.\n]{0,20}$", re.I)
_SIMLOCK_NOT_AFTER = re.compile(
    r"^[\s:-]*(?:frei|free|entfernt|aufgehoben|gelöst|geloest|entsperrt|offen|nein)", re.I
)


def simlock_problem(text: str) -> str | None:
    """Free check (owner 12.12.2026): the listing names a SIM / network lock ('A1-Sperre',
    'Simlock Magenta'). Negated mentions ('ohne Simlock', 'simlockfrei') do not count."""
    for m in _SIMLOCK.finditer(text or ""):
        before, after = text[max(0, m.start() - 25) : m.start()], text[m.end() : m.end() + 20]
        if _SIMLOCK_NOT_BEFORE.search(before) or _SIMLOCK_NOT_AFTER.search(after):
            continue
        return f"SIM-Lock laut Text: {m.group(0)!r}"
    return None


def deal_outcome(
    kind: str, reply: dict, asking: float, proposal: float | None, limit: float | None
) -> tuple[str, float | None]:
    """willhaben: what the seller's answer means for the owner (owner's rule 09.12.2026).
    kind 'available' (price within the limit, we asked if it is still available) or
    'offer' (price above the limit, we proposed `proposal`).
    Returns ('melden', price) -> Telegram; ('absagen', None) -> polite no;
    ('vorbei', None) -> sold/gone, nothing to say. Any other answer (no clear no) counts
    as yes; 'warten' is no longer returned."""
    if reply.get("simlock") == "ja":
        return "absagen", None  # the seller says it is network locked (owner 12.12.2026)
    available = reply.get("verfuegbar", "unklar")
    accepted = reply.get("preis_akzeptiert", "unklar")
    counter = float(reply.get("gegenangebot_eur") or 0)
    if available == "nein":
        return "vorbei", None
    if counter > 0:
        if limit is not None and counter <= limit:
            return "melden", counter
        return "absagen", None
    # owner 10.12.2026: any answer that does not say no means the price is okay
    if kind == "offer":
        if accepted == "nein":
            return "absagen", None
        return "melden", proposal
    return "melden", asking


def history_verdict(prices: list[float], price: float, min_count: int, good_share: float) -> str:
    """'gut' = among the cheapest `good_share` of the logged offers; 'mittel' = above that;
    '' = fewer than min_count logged offers (no verdict)."""
    if len(prices) < min_count:
        return ""
    ordered = sorted(prices)
    limit = ordered[max(0, int(len(ordered) * good_share) - 1)]
    return "gut" if price <= limit else "mittel"


# Owner 10.12.2026: devices that are clearly too old on the photos are not asked about.
TOO_OLD = {
    "laptop": {"vor 2015", "2015-2017"},  # wanted: Intel from the 8th gen (2018) on
    "minipc": {"vor 2015", "2015-2017"},
    "ddr5": {"vor 2015", "2015-2017", "2018-2020"},  # DDR5 laptops: 2021 and later
}


def age_problem(profile: Profile, ai: dict | None) -> str | None:
    """The AI's age estimate (text + photos) rules the device out."""
    age = (ai or {}).get("geraet_alter") or "unklar"
    if age in TOO_OLD.get(profile.cpu_check, set()):
        return f"laut Fotos/Text zu alt ({age})"
    return None
