"""German postal codes -> coordinates, distances (for radius filters done by the bot).

Data: data/plz_de.csv from GeoNames (https://www.geonames.org), CC BY 4.0.
"""

from __future__ import annotations

import math
import re
from functools import cache
from pathlib import Path

PLZ_FILE = Path(__file__).with_name("data") / "plz_de.csv"


@cache
def plz_coordinates() -> dict[str, tuple[float, float]]:
    coords = {}
    for line in PLZ_FILE.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        plz, lat, lon = line.split(",")
        coords[plz] = (float(lat), float(lon))
    return coords


def plz_from_text(text: str) -> str:
    """'38118 Braunschweig' -> '38118' ('' if none)."""
    m = re.search(r"\b(\d{5})\b", text or "")
    return m.group(1) if m else ""


def distance_km(plz_a: str, plz_b: str) -> float | None:
    """Great-circle distance between two postal codes; None if one is unknown."""
    coords = plz_coordinates()
    a, b = coords.get(plz_a), coords.get(plz_b)
    if a is None or b is None:
        return None
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371 * math.asin(math.sqrt(h))
