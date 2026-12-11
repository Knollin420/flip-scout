"""Hardware catalog (components.toml) and free text recognition of components.

Recognizes the catalog's CPUs, GPUs, mainboard chipsets, SSDs and RAM kits in listing
titles and texts, without AI. Only catalog models count (that is the owner's minimum
requirement); everything else is ignored.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Catalog:
    cpu_groups: dict[str, list[str]] = field(default_factory=dict)  # group -> keys
    gpus: list[str] = field(default_factory=list)
    boards: dict[str, dict] = field(default_factory=dict)  # name -> chipsets, cpus, note
    ssd_capacities: list[int] = field(default_factory=list)
    pc_discount: float = 0.15
    part_quantile: float = 0.10
    flat_prices: dict[str, float] = field(default_factory=dict)
    part_good_quantile: float = 0.05
    min_count: int = 20
    psu_classes: list[int] = field(default_factory=lambda: [500, 650, 850])

    @property
    def cpus(self) -> dict[str, str]:
        """key -> group"""
        return {k: g for g, keys in self.cpu_groups.items() for k in keys}

    @property
    def chipsets(self) -> dict[str, str]:
        """chipset -> board group"""
        return {c: name for name, b in self.boards.items() for c in b.get("chipsets", [])}

    def board_cpus(self, chipset: str) -> list[str]:
        """CPU keys that run on a chipset."""
        group = self.chipsets.get(chipset.upper())
        groups = set(self.boards.get(group, {}).get("cpus", [])) if group else set()
        return [k for k, g in self.cpus.items() if g in groups]


def load_catalog(path: Path) -> Catalog:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    cpu = raw.get("cpu", {})
    gpu = raw.get("gpu", {})
    return Catalog(
        cpu_groups={**cpu.get("intel", {}), **cpu.get("amd", {})},
        gpus=[*gpu.get("amd", []), *gpu.get("nvidia", [])],
        boards=dict(raw.get("mainboard", {})),
        ssd_capacities=list(raw.get("ssd", {}).get("capacities_gb", [])),
        pc_discount=float(raw.get("formula", {}).get("pc_discount", 0.15)),
        part_quantile=float(raw.get("formula", {}).get("part_quantile", 0.10)),
        flat_prices={k: float(v) for k, v in raw.get("flat_prices", {}).items()},
        part_good_quantile=float(raw.get("formula", {}).get("part_good_quantile", 0.05)),
        min_count=int(raw.get("formula", {}).get("min_count", 20)),
        psu_classes=list(raw.get("psu", {}).get("classes_w", [500, 650, 850])),
    )


def _norm(text: str) -> str:
    return " ".join((text or "").lower().replace("®", "").replace("™", "").split())


# --- CPUs ----------------------------------------------------------------------

_INTEL = re.compile(r"\bi([3579])\s*-?\s*(\d{4,5})\s*(ks|kf|k|f|t)?\b")
_ULTRA = re.compile(r"\bultra\s*([579])\s*(\d{3})\s*(kf|k|f|t)?\b")
_RYZEN = re.compile(
    r"\b(?:ryzen|r)\s*([3579])\s*(?:pro\s*)?-?\s*(\d{4})\s*(x3d|xt|x|gt|ge|g|f|af|t)?\b"
)
_RYZEN_NO_TIER = re.compile(r"\bryzen\s+(\d{4})\s*(x3d|xt|x|gt|g|f|t)?\b")


def _cpu_key(prefix: str, number: str, suffix: str) -> str:
    s = (suffix or "").upper()
    if prefix.startswith("i"):
        keep = "KS" if s == "KS" else ("K" if s.startswith("K") else "")
        return f"{prefix}-{number}{keep}"
    if prefix.startswith("Ultra"):
        return f"{prefix} {number}{'K' if s.startswith('K') else ''}"
    if s == "AF":
        s = ""  # 1600 AF = 1600 (12 nm)
    if s == "GE":
        s = "G"
    return f"{prefix} {number}{s}"


def find_cpus(text: str, catalog: Catalog) -> list[str]:
    """Catalog CPU keys named in the text ('i5 12400F' -> 'i5-12400', 'R5 5600X' ->
    'Ryzen 5 5600X'). Laptop CPUs (8250U, 5500U) are not in the catalog."""
    t = _norm(text)
    known = catalog.cpus
    tiers = {k.split()[2]: k.split()[1] for k in known if k.startswith("Ryzen ")}
    found: list[str] = []

    def add(key: str) -> None:
        if key in known and key not in found:
            found.append(key)

    for tier, number, suffix in _INTEL.findall(t):
        add(_cpu_key(f"i{tier}", number, suffix))
    for tier, number, suffix in _ULTRA.findall(t):
        add(_cpu_key(f"Ultra {tier}", number, suffix))
    for tier, number, suffix in _RYZEN.findall(t):
        add(_cpu_key(f"Ryzen {tier}", number, suffix))
    for number, suffix in _RYZEN_NO_TIER.findall(t):  # "Ryzen 5600X"
        model = f"{number}{(suffix or '').upper()}"
        if model in tiers:
            add(f"Ryzen {tiers[model]} {model}")
    return found


# --- GPUs ----------------------------------------------------------------------

_NVIDIA = re.compile(r"\b(gtx|rtx|gt)\s*-?\s*(\d{4})\s*(ti\s*super|ti|super)?\b")
_NVIDIA_BARE = re.compile(r"\b(?:geforce|nvidia)\s+(\d{4})\s*(ti\s*super|ti|super)?\b")
_AMD = re.compile(r"\b(?:rx|radeon)\s*-?\s*(\d{3,4})\s*(xtx|xt|gre)?\b")
_VEGA = re.compile(r"\bvega\s*(56|64)\b")
_RADEON_VII = re.compile(r"\bradeon\s+vii\b")
_TITAN = re.compile(r"\btitan\s*(xp|x|rtx)\b")


def find_gpus(text: str, catalog: Catalog) -> list[str]:
    """Catalog GPU keys ('rtx3060ti' -> 'RTX 3060 Ti', 'RX 6700XT' -> 'RX 6700 XT')."""
    t = _norm(text)
    known = set(catalog.gpus)
    by_number = {" ".join(k.split()[1:]): k for k in known if not k.startswith("RX")}
    found: list[str] = []

    def add(key: str) -> None:
        if key in known and key not in found:
            found.append(key)

    for prefix, number, extra in _NVIDIA.findall(t):
        add(" ".join(x for x in (prefix.upper(), number, _title(extra)) if x))
    for number, extra in _NVIDIA_BARE.findall(t):
        key = by_number.get(" ".join(x for x in (number, _title(extra)) if x))
        if key:
            add(key)
    for number, extra in _AMD.findall(t):
        add(" ".join(x for x in ("RX", number, extra.upper()) if x))
    for number in _VEGA.findall(t):
        add(f"RX Vega {number}")
    if _RADEON_VII.search(t):
        add("Radeon VII")
    for model in _TITAN.findall(t):
        add({"xp": "TITAN Xp", "x": "TITAN X", "rtx": "TITAN RTX"}[model])
    return found


def _title(extra: str) -> str:
    return " ".join(w.capitalize() for w in (extra or "").split())


# --- Mainboards, SSDs, RAM -------------------------------------------------------


def find_chipsets(text: str, catalog: Catalog) -> list[str]:
    t = _norm(text)
    found = []
    for chipset in catalog.chipsets:
        if re.search(rf"\b{chipset.lower()}(?:m|s|-|\b)", t) and chipset not in found:
            found.append(chipset)
    # 'B650E' also matches 'B650': keep only the longer name
    return [c for c in found if not any(o != c and o.startswith(c) for o in found)]


_CAPACITY = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(tb|gb)\b")


_SSD_WORD = re.compile(r"\bssd\b|nvme|\bm\.?2\b")
_HDD_WORD = re.compile(
    r"\bhdd\b|festplatte|hard\s?dis[ck]|\bsshd\b|\b(?:5400|7200)\s?(?:rpm|u/?min)|3[,.]5\s?(?:zoll|\"|'')"
)
_NEAR = 40  # characters between a capacity and its "SSD" / "HDD" word


def find_ssds(text: str, catalog: Catalog) -> list[str]:
    """'Samsung 970 EVO 1TB NVMe' -> ['SSD NVMe 1000 GB']. A capacity counts as an SSD only
    if the nearest storage word is SSD/NVMe/M.2 ('240 GB SSD und 1 TB HDD': only 240 GB)."""
    t = _norm(text)
    ssd_words = [m.start() for m in _SSD_WORD.finditer(t)]
    if not ssd_words:
        return []
    hdd_words = [m.start() for m in _HDD_WORD.finditer(t)]
    found = []
    for m in _CAPACITY.finditer(t):
        pos = m.start()
        to_ssd = min(abs(w - pos) for w in ssd_words)
        to_hdd = min((abs(w - pos) for w in hdd_words), default=10**6)
        if to_ssd > _NEAR or to_hdd < to_ssd:
            continue
        window = t[max(0, pos - _NEAR) : m.end() + _NEAR]
        kind = "NVMe" if re.search(r"nvme|\bm\.?2\b|pcie", window) else "SATA"
        amount, unit = m.group(1), m.group(2)
        gb = float(amount.replace(",", ".")) * (1000 if unit == "tb" else 1)
        size = min(catalog.ssd_capacities, key=lambda c: abs(c - gb), default=0)
        if size and abs(size - gb) <= 0.1 * size:
            key = f"SSD {kind} {size} GB"
            if key not in found:
                found.append(key)
    return found


_KIT = re.compile(r"\b(\d)\s*x\s*(\d{1,2})\s*gb\b")
_RAM_GB = re.compile(r"\b(\d{1,3})\s*gb\b")


def find_ram(text: str) -> list[str]:
    """'2x8GB DDR4' -> ['DDR4 16 GB']; the type must be named, and only one of the two
    ('DDR4, passt nicht in DDR5-Boards' would be ambiguous)."""
    t = _norm(text)
    kinds = [k for k in ("DDR4", "DDR5") if k.lower() in t]
    if len(kinds) != 1:
        return []
    kind = kinds[0]
    kit = _KIT.search(t)
    if kit:
        total = int(kit.group(1)) * int(kit.group(2))
    else:
        sizes = [
            int(g) for g in _RAM_GB.findall(t) if int(g) in (4, 8, 16, 24, 32, 48, 64, 96, 128)
        ]
        if not sizes:
            return []
        total = sizes[0]
    return [f"{kind} {total} GB"]


_WATT = re.compile(r"\b(\d{3,4})\s*(?:w|watt)\b")
CASE_KEY = "Gehäuse"


def find_psus(text: str, catalog: Catalog, psu_listing: bool = False) -> list[str]:
    """Rough PSU class by wattage. In a whole PC the word Netzteil/PSU must be there."""
    t = _norm(text)
    if not psu_listing and not re.search(r"netzteil|\bpsu\b|power supply", t):
        return []
    watts = [int(w) for w in _WATT.findall(t) if 200 <= int(w) <= 2000]
    if not watts:
        return []
    w = watts[0]
    bounds = sorted(catalog.psu_classes)
    if w < bounds[0]:
        return [f"Netzteil bis {bounds[0] - 1} W"]
    for low, high in zip(bounds, bounds[1:], strict=False):
        if low <= w < high:
            return [f"Netzteil {low}-{high - 1} W"]
    return [f"Netzteil ab {bounds[-1]} W"]


KINDS = ("cpu", "gpu", "mainboard", "ram", "ssd", "psu")


def find_components(text: str, catalog: Catalog) -> dict[str, list[str]]:
    """All catalog components named in a text (for whole PCs and single parts)."""
    found = {
        "cpu": find_cpus(text, catalog),
        "gpu": find_gpus(text, catalog),
        "mainboard": find_chipsets(text, catalog),
        "ram": find_ram(text),
        "ssd": find_ssds(text, catalog),
        "psu": find_psus(text, catalog),
    }
    return {k: v for k, v in found.items() if v}
