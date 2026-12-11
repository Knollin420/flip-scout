import json
from pathlib import Path

import pytest

from flip_scout.components import (
    find_chipsets,
    find_components,
    find_cpus,
    find_gpus,
    find_ram,
    find_ssds,
    load_catalog,
)
from flip_scout.market import MarketLogger, market_row, price_stats
from flip_scout.store import Store
from flip_scout.vinted import Item
from flip_scout.willhaben import condition_from_ids, parse_search_page

CATALOG = load_catalog(Path(__file__).resolve().parent.parent / "components.toml")


@pytest.mark.parametrize(
    "text, keys",
    [
        ("Intel Core i5-12400F boxed", ["i5-12400"]),
        ("i7 8700K mit Kühler", ["i7-8700K"]),
        ("i9-13900KS", ["i9-13900KS"]),
        ("AMD Ryzen 5 5600X", ["Ryzen 5 5600X"]),
        ("R7 5800X3D", ["Ryzen 7 5800X3D"]),
        ("Ryzen 5600X tray", ["Ryzen 5 5600X"]),
        ("Ryzen 5 1600 AF", ["Ryzen 5 1600"]),
        ("Core Ultra 7 265K", ["Ultra 7 265K"]),
        ("Intel i5-10400F boxed", ["i5-10400"]),
        ("i5 13400F", ["i5-13400"]),
        ("Ryzen 5 4600G", ["Ryzen 5 4600G"]),
        ("Ryzen 5 5600T", ["Ryzen 5 5600T"]),
        ("Ryzen 3 4300GE", ["Ryzen 3 4300G"]),
        ("Laptop i5-8250U", []),  # mobile CPU: not in the catalog
        ("i5-4570 alt", []),  # 4th gen: too old
        ("AMD Ryzen 5 5500U", []),
    ],
)
def test_cpus(text, keys):
    assert find_cpus(text, CATALOG) == keys


@pytest.mark.parametrize(
    "text, keys",
    [
        ("MSI RTX 3060 Ti Gaming X", ["RTX 3060 Ti"]),
        ("rtx3060ti", ["RTX 3060 Ti"]),
        ("Gigabyte GTX 1660 Super OC", ["GTX 1660 Super"]),
        ("Sapphire Pulse RX 6700XT 12GB", ["RX 6700 XT"]),
        ("Radeon RX 580 8GB", ["RX 580"]),
        ("RX 7900 XTX", ["RX 7900 XTX"]),
        ("Geforce 1080 Ti", ["GTX 1080 Ti"]),
        ("RX 560 4GB", []),  # below RX 570
        ("Sapphire RX 6950 XT Nitro+", ["RX 6950 XT"]),
        ("XFX RX 6750 GRE 10GB", ["RX 6750 GRE"]),
        ("Gigabyte RTX 2060 Super", ["RTX 2060 Super"]),
        ("Sapphire Vega 56 Pulse", ["RX Vega 56"]),
        ("AMD Radeon VII 16GB", ["Radeon VII"]),
        ("NVIDIA TITAN Xp", ["TITAN Xp"]),
        ("RX 9060 8GB", ["RX 9060"]),
        ("GTX 970", []),  # before the 1000 generation
    ],
)
def test_gpus(text, keys):
    assert find_gpus(text, CATALOG) == keys


def test_chipsets_ssd_ram():
    assert find_chipsets("Asus Prime X470-Pro", CATALOG) == ["X470"]
    assert find_chipsets("MSI B550M Mortar", CATALOG) == ["B550"]
    assert find_chipsets("ROG Strix B650E-F", CATALOG) == ["B650E"]
    assert find_chipsets("MSI MPG X570S Edge", CATALOG) == ["X570"]
    assert find_ssds("Samsung 970 EVO Plus 1TB NVMe", CATALOG) == ["SSD NVMe 1000 GB"]
    assert find_ssds("Crucial MX500 500GB SSD", CATALOG) == ["SSD SATA 500 GB"]
    assert find_ssds("WD Blue 1TB HDD", CATALOG) == []
    row = market_row(item(9, "WD Blue SSD 500GB M.2 2280", 30, "5869"), CATALOG, 0)
    assert row["kind"] == "ssd" and json.loads(row["components"]) == {"ssd": ["SSD NVMe 500 GB"]}
    assert row["product"] == "SSD NVMe 500 GB" and row["ok"] == 1
    assert find_ram("Corsair Vengeance 2x8GB DDR4 3200") == ["DDR4 16 GB"]
    assert find_ram("32GB DDR5 6000") == ["DDR5 32 GB"]
    assert find_ram("Ripjaws V 32GB DDR4, nicht für DDR5-Boards") == []


def test_boards_know_their_cpus():
    assert "Ryzen 5 5600X" in CATALOG.board_cpus("B450")
    assert "Ryzen 5 2600" not in CATALOG.board_cpus("B550")
    assert "i5-12400" in CATALOG.board_cpus("B660")
    assert "i5-11400" not in CATALOG.board_cpus("B660")


def test_whole_pc():
    found = find_components(
        "Gaming PC Ryzen 5 3600, RTX 2070 Super, B450, 16GB DDR4 (2x8GB), 1TB NVMe SSD",
        CATALOG,
    )
    assert found == {
        "cpu": ["Ryzen 5 3600"],
        "gpu": ["RTX 2070 Super"],
        "mainboard": ["B450"],
        "ram": ["DDR4 16 GB"],
        "ssd": ["SSD NVMe 1000 GB"],
    }


def test_condition_and_category_from_willhaben():
    assert condition_from_ids("[21;23, 2535;2536]") == "gebraucht"
    assert condition_from_ids("[21;24]") == "defekt"
    ad = {
        "id": "1",
        "attributes": {
            "attribute": [
                {"name": n, "values": [v]}
                for n, v in {
                    "ADID": "1",
                    "HEADING": "RTX 3060",
                    "PRICE": "180",
                    "categorytreeids": "5824;5878;5882",
                    "categorytreeattributeids": "[21;23]",
                }.items()
            ]
        },
    }
    data = {
        "props": {"pageProps": {"searchResult": {"advertSummaryList": {"advertSummary": [ad]}}}}
    }
    page = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
    (item,) = parse_search_page(page)
    assert item.category == "5882" and item.condition == "gebraucht"


def item(n, title, price, category, condition="gebraucht", text=""):
    return Item(
        id=n,
        title=title,
        price=price,
        category=category,
        condition=condition,
        description=text,
        source="willhaben",
        private=True,
    )


def test_part_listing_keeps_only_its_own_kind():
    row = market_row(
        item(1, "RTX 3060 12GB", 200, "5882", text="lief mit Ryzen 5 3600"), CATALOG, 0
    )
    assert row["kind"] == "gpu" and json.loads(row["components"]) == {"gpu": ["RTX 3060"]}


def test_logger_and_price_stats():
    store = Store(":memory:")

    class Client:
        def __init__(self, items):
            self.items = items
            self.calls = []

        def search(self, term, params):
            self.calls.append(params)
            return self.items

    items = [
        item(1, "RTX 3060", 200, "5882"),
        item(2, "RTX 3060 Gaming", 180, "5882"),
        item(3, "RTX 3060 defekt", 50, "5882", condition="defekt"),
        item(4, "RTX 3060 und RTX 3070", 500, "5882"),  # two cards: no single price
        item(5, "Gaming PC i5-12400 RTX 3060", 600, "5833"),
    ]
    client = Client(items)
    logger = MarketLogger(store, client, CATALOG, ["a"], rows=100)
    assert logger.scan(now=1000) == 5 and client.calls == [{"path": "a", "rows": 100}]
    assert logger.scan(now=1100) == 0  # already logged
    stats = price_stats(store, days=1, now=2000)
    st = stats["RTX 3060"]
    assert (st["count"], st["min"], st["q"], st["good"], st["median"]) == (2, 180, 180, 180, 190)
    pc = store.listings(kind="pc")[0]
    assert pc["components"] == {"cpu": ["i5-12400"], "gpu": ["RTX 3060"]}


def test_pc_value_owner_formula():
    from flip_scout.market import pc_value

    stats = {
        "i5-12400": {"q": 80},
        "RTX 3060": {"q": 150},
        "B660": {"q": 50},
        "DDR4 16 GB": {"q": 25},
        "SSD NVMe 500 GB": {"q": 20},
    }
    comps = {
        "cpu": ["i5-12400"],
        "gpu": ["RTX 3060"],
        "mainboard": ["B660"],
        "ram": ["DDR4 16 GB"],
        "ssd": ["SSD NVMe 500 GB"],
        "psu": ["Netzteil ab 850 W"],  # wattage does not matter: flat 20 €
    }
    v = pc_value(comps, stats, CATALOG)
    assert v["parts"]["psu"] == ("pauschal", 20) and v["parts"]["case"] == ("pauschal", 20)
    assert v["value"] == 80 + 150 + 50 + 25 + 20 + 20 + 20 and v["missing"] == []
    assert v["max_price"] == round(365 * 0.85, 2)  # 15 % below the parts
    partly = pc_value({"cpu": ["i5-12400"], "gpu": ["RTX 3060"]}, stats, CATALOG)
    assert partly["missing"] == ["mainboard", "ram", "ssd"]  # exact prices only: not rated
    unpriced = pc_value({**comps, "cpu": ["i9-14900K"]}, stats, CATALOG)
    assert unpriced["missing"] == ["cpu"]  # named, but no price logged yet


def test_junk_is_left_out_of_prices():
    store = Store(":memory:")
    rows = [
        item(1, "Gigabyte RTX 5080 Gaming OC", 1000, "5882"),
        item(2, "OVP Gigabyte RTX5080 - nur OVP", 20, "5882"),
        item(3, "ROG Astral RTX 5090 - OVP mit Zubehör, ohne Grafikkarte", 50, "5882"),
        item(4, "Suche RTX 5080", 900, "5882"),
        item(5, "OVP Gigabyte RTX5080", 20, "5882"),
        item(6, "RTX 5090 Founders Edition Verpackung", 100, "5882"),
        item(7, "Gigabyte RTX 5080", 30, "5882", text="Nur Originalverpackung"),
        item(8, "RTX 5080 mit Verpackung", 950, "5882"),
    ]
    for r in rows:
        store.listing_upsert(market_row(r, CATALOG, 1000))
    stats = price_stats(store, days=1, now=2000)
    assert stats["RTX 5080"]["count"] == 2 and stats["RTX 5080"]["min"] == 950
    assert "RTX 5090" not in stats


def test_outliers_far_below_the_median_do_not_count():
    store = Store(":memory:")
    for n, price in enumerate([300, 320, 310, 290, 15]):
        store.listing_upsert(market_row(item(n, "RTX 3070", price, "5882"), CATALOG, 1000))
    assert price_stats(store, days=1, now=2000)["RTX 3070"]["min"] == 290


def test_quantile_is_the_cheapest_ten_percent():
    store = Store(":memory:")
    for n in range(20):
        row = market_row(item(n, "RTX 3060", 100 + 10 * n, "5882"), CATALOG, 1000)
        store.listing_upsert(row)
    s = price_stats(store, days=1, now=2000)["RTX 3060"]
    assert s["q"] == 120 and s["min"] == 100  # 10 % of 20 = the 3rd cheapest


def test_psu_classes_and_cases():
    from flip_scout.components import find_psus

    assert find_psus("be quiet Pure Power 11 600W", CATALOG, psu_listing=True) == [
        "Netzteil 500-649 W"
    ]
    assert find_psus("Gaming PC, Netzteil 850 Watt", CATALOG) == ["Netzteil ab 850 W"]
    assert find_psus("Gaming PC 750W", CATALOG) == []  # no 'Netzteil' in a PC text
    row = market_row(item(9, "Fractal Define R5", 40, "5881"), CATALOG, 0)
    assert json.loads(row["components"]) == {"case": ["Gehäuse"]}


def test_part_cheap_only_in_the_cheapest_five_percent():
    from flip_scout.market import part_is_cheap

    store = Store(":memory:")
    for n in range(40):
        store.listing_upsert(market_row(item(n, "RTX 3060", 100 + 5 * n, "5882"), CATALOG, 1000))
    stats = price_stats(store, days=1, now=2000)
    assert stats["RTX 3060"]["good"] == 110  # 5 % of 40 = the 3rd cheapest
    assert part_is_cheap("RTX 3060", 110, stats, CATALOG) is True
    assert part_is_cheap("RTX 3060", 115, stats, CATALOG) is False
    few = {"RTX 3070": {"count": 5, "good": 200}}
    assert part_is_cheap("RTX 3070", 100, few, CATALOG) is None  # under 20 prices: no verdict


def test_no_intel_arc():
    assert find_gpus("Intel Arc A770 16GB", CATALOG) == []


def test_question_texts(repo_config):
    from flip_scout.willhaben import question_text

    s = repo_config.settings
    text = question_text(s.willhaben_question, s.willhaben_questions, "Anna", ["cpu", "ram"])
    assert (
        text.startswith("Hallo Anna,") and "Welcher Prozessor" in text and "DDR4 oder DDR5" in text
    )
    assert question_text(s.willhaben_question, s.willhaben_questions, "", []) == ""
    assert s.willhaben_no_interest.startswith("Ah okay, vielen dank für die Antwort")


def test_owner_gpu_limits_in_profiles(repo_config):
    from flip_scout.rules import title_problem

    nv, amd = repo_config.profiles["gpu"], repo_config.profiles["gpu_amd"]
    assert title_problem(nv, "MSI RTX 3070 Ti Gaming", 200)  # Ti is not wanted
    assert title_problem(nv, "RTX 3070 Founders", 280)  # over 260
    assert not title_problem(nv, "RTX 3070 Founders", 250)
    assert not title_problem(nv, "Palit RTX 4060 Ti 16GB", 290)  # 16 GB is still a 4060 Ti
    assert title_problem(amd, "Sapphire RX 6700 XT Pulse", 250)  # over 220
    assert not title_problem(amd, "Sapphire RX 6700 XT Pulse", 210)
    assert title_problem(amd, "RX 6650 XT", 100)  # other model
    assert repo_config.profiles["ryzen"].max_prices["Ryzen 7 7800X3D"] == 200
    ssd = repo_config.profiles["ssd"]
    assert ssd.max_prices == {"SSD ab 960 GB": 50} and ssd.min_capacity_gb == 960


def test_ssd_capacity_free_check(repo_config):
    from flip_scout.rules import capacity_problem

    ssd = repo_config.profiles["ssd"]
    assert capacity_problem(ssd, "Kingston A400 240GB SSD")
    assert capacity_problem(ssd, "2x Samsung 870 EVO 500 GB")
    assert not capacity_problem(ssd, "Crucial MX500 1TB")
    assert not capacity_problem(ssd, "Kingston 960GB SATA SSD")
    assert not capacity_problem(ssd, "WD Blue 1,5 TB")
    assert not capacity_problem(ssd, "Samsung SSD gebraucht")  # no size: the AI checks
    assert not capacity_problem(repo_config.profiles["gpu"], "RTX 3060 12GB")  # option off


def test_rejected_listings_are_kept_but_not_counted(env, store, cfg):
    from .conftest import FakeAI, ai_answer, make_item

    pipe, vinted, _, _ = env(FakeAI(ai_answer(passt="nein")))
    store.add_search("iPhone", "iphone", [""])
    pipe.run_once()
    vinted.results[""] = [
        make_item(1, title="iPhone Hülle", price=10),
        make_item(2, title="iPhone 13 Pro", price=50),
    ]
    pipe.run_once()
    rows = {r["ad_id"]: r for r in store.listings()}
    assert rows[1]["stage"] == "Ausschlusswort im Titel" and rows[1]["ok"] == 0
    assert rows[2]["stage"] == "Text-Check" and rows[2]["ok"] == 0
    assert price_stats(store, days=1, source=None, private_only=False) == {}


def test_verdict_bands_and_market_answer():
    from flip_scout.market import market_answer, verdict

    store = Store(":memory:")
    import time as _t

    now = _t.time()
    for n, price in enumerate([200, 210, 220, 230, 240, 250, 260, 270, 280, 290]):
        store.listing_upsert(market_row(item(n, "RTX 3070", price, "5882"), CATALOG, now))
    st = price_stats(store, days=1)["RTX 3070"]
    assert (st["p30"], st["p70"]) == (220, 270)
    assert verdict(st, 215) == "günstig" and verdict(st, 250) == "Standard"
    assert verdict(st, 275) == "teuer" and verdict({"count": 3}, 100) == ""
    text = market_answer(store, "rtx 3070 215")
    assert "willhaben Wien: 10 Angebote" in text and "🟢 günstig" in text
    text = market_answer(store, "rtx 3070")  # model number, not a price
    assert "RTX 3070" in text and "günstig" not in text.split("\n", 1)[1].split("·")[-1]
    assert "€ →" not in text


def test_old_market_log_is_migrated(tmp_path):
    import sqlite3

    from flip_scout.market import migrate_old_market

    db = tmp_path / "old.db"
    store = Store(db)
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE market (ad_id INTEGER PRIMARY KEY, source TEXT, kind TEXT, title TEXT,"
        " price REAL, condition TEXT, private INTEGER, location TEXT, published REAL,"
        " first_seen REAL, components TEXT, url TEXT, text TEXT);"
        "INSERT INTO market VALUES (7, 'willhaben', 'gpu', 'RTX 3070', 250, 'gebraucht', 1,"
        " 'Wien', 0, 100, '{\"gpu\": [\"RTX 3070\"]}', 'u', '');"
    )
    con.commit()
    con.close()
    assert migrate_old_market(store) == 1
    (row,) = store.listings()
    assert (row["product"], row["ok"], row["search"]) == ("RTX 3070", 1, "Marktlog")
    assert store.old_market_rows() == []  # old table is gone


def test_first_text_check_is_slim(env, store, cfg):
    from flip_scout.ai import build_schema

    from .conftest import FakeAI, ai_answer, make_item

    p = cfg.profiles["iphone"]
    full, slim = build_schema(p), build_schema(p, slim=True)
    assert {"zustand", "positiv", "offen"} <= set(full["properties"])
    assert not {"zustand", "positiv", "offen"} & set(slim["properties"])
    assert {"passt", "modell_key", "defekte", "no_go", "icloud"} <= set(slim["required"])
    ai = FakeAI(ai_answer(modell_key="iPhone 12"))
    pipe, vinted, _, notifier = env(ai)
    store.add_search("iPhone", "iphone", [""])
    pipe.run_once()
    vinted.results[""] = [make_item(1, price=50)]
    assert pipe.run_once().hits == 1
    assert ai.slim == [True, False]  # slim text check, full photo check (alert texts)
