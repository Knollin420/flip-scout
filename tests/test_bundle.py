"""Bundles ("Konvolute") and whole PCs on willhaben (owner 11.12.2026)."""

from pathlib import Path

from flip_scout import bundle as b
from flip_scout.components import load_catalog
from flip_scout.config import Profile

from .conftest import NOW, FakeAI, make_item
from .test_ask_seller import Messenger

CATALOG = load_catalog(Path(__file__).resolve().parent.parent / "components.toml")

# logged single-part prices (willhaben Vienna, private): p30 of 4 prices = the cheapest
PRICES = {
    "Ryzen 5 3600": [45, 55, 60, 65],
    "RTX 3070": [250, 280, 300, 310],
    "B450": [30, 40, 50, 55],
    "SSD SATA 1000 GB": [60, 70, 80, 85],
}


def log_prices(store):
    n = 0
    for product, prices in PRICES.items():
        for price in prices:
            n += 1
            store.listing_upsert(
                {
                    "source": "willhaben",
                    "ad_id": 9000 + n,
                    "first_seen": NOW - 3600,
                    "last_seen": NOW - 3600,
                    "title": product,
                    "price": price,
                    "private": 1,
                    "product": product,
                    "ok": 1,
                    "search": "Marktlog",
                }
            )


def part(art, name, count=1, defect="nein"):
    return {
        "art": art,
        "bezeichnung": name,
        "anzahl": count,
        "defekt": defect,
        "erscheinungsjahr": 0,
    }


def answer(*parts, whole="nein", paket="ja"):
    return {
        "ist_paket": paket,
        "komplett_pc": whole,
        "teile": list(parts),
        "verhandelbar": "unklar",
        "zusammenfassung": "Kiste mit PC-Teilen",
    }


def bundle_env(env, store, cfg, *answers, messenger=None):
    cfg.profiles["konvolut"] = Profile(key="konvolut", label="Konvolut", bundle=True)
    cfg.ai.max_full_photos = 12
    ai = FakeAI({})
    ai.bundle_answers = list(answers)
    pipe, wh, _, notifier = env(ai)
    pipe.willhaben, pipe.catalog, pipe.messenger = wh, CATALOG, messenger
    log_prices(store)
    store.add_search("Konvolut · willhaben", "konvolut", [""], source="willhaben")
    pipe.run_once()  # remembers the stock
    return pipe, wh, ai, notifier


def wh_item(n, title, price, description="", photos=8, category="5884"):
    item = make_item(n, title=title, price=price, photos=photos)
    item.source, item.private, item.seller_name, item.category = "willhaben", True, "Anna", category
    item.description = description
    return item


def run(pipe, wh, item, description=None):
    wh.results[""] = [item]
    if description is not None:
        wh.descriptions[item.id] = description
    return pipe.run_once()


def test_free_bundle_check():
    assert b.bundle_problem(wh_item(1, "Hardware Konvolut", 200), CATALOG, 300) is None
    assert b.bundle_problem(wh_item(1, "B450 Tomahawk + Ryzen 5 3600", 120), CATALOG, 300) is None
    assert b.bundle_problem(wh_item(1, "Gaming PC", 250, category="5833"), CATALOG, 300) is None
    assert b.bundle_problem(wh_item(1, "RTX 3070", 200), CATALOG, 300) == (
        "kein Konvolut (einzelnes Teil)"
    )
    assert b.bundle_problem(wh_item(1, "Konvolut", 350), CATALOG, 300) == "über Höchstpreis 300 €"


def test_valuation_lower_bound_defects_psu_and_case_zero(store):
    log_prices(store)
    from flip_scout.market import price_stats

    stats = b.PriceBook(price_stats(store, days=21, now=NOW), {})
    parts = b.ai_parts(
        answer(
            part("cpu", "AMD Ryzen 5 3600"),
            part("grafikkarte", "RTX 3070", defect="ja"),
            part("ssd", "SATA 1 TB", count=2),
            part("hdd", "HDD 2 TB"),
            part("netzteil", "Netzteil 850 W"),
            part("gehaeuse", "Gehäuse"),
        ),
        CATALOG,
    )
    v = b.value(parts, stats, CATALOG, whole_pc=True)
    # CPU 45 + 2x SSD 60; GPU defective, HDD unknown, PSU and case 0 € (owner 11.12.2026)
    assert v.value == 45 + 120
    lines = "\n".join(v.lines())
    assert "RTX 3070: 0 € (defekt)" in lines and "HDD 2 TB: ohne Preis" in lines
    assert "2× SSD SATA 1000 GB: 120 €" in lines and "Gehäuse: 0 €" in lines


def test_text_names_the_parts_no_ai_needed(env, store, cfg):
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, answer())
    item = wh_item(1, "PC Teile Paket", 150)
    run(pipe, wh, item, "Ryzen 5 3600 und B450 Board, alles läuft")  # 45 + 30 < 150 + 40
    assert ai.bundle_calls == [] and notifier.hits == []


def test_photos_reveal_the_parts_and_the_bundle_is_reported(env, store, cfg):
    first = answer(part("cpu", "Ryzen 5 3600"), part("grafikkarte", "RTX 3070"))
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, first)
    item = wh_item(1, "Hardware Konvolut", 200)
    assert run(pipe, wh, item, "Alles aus dem Keller, keine Ahnung was es ist").hits == 1
    assert ai.bundle_calls == [(1, 3, 1, "")]  # only the first 3 photos: 295 ≥ 240
    text = notifier.hits[0]
    assert "💰 Teilewert ≈ 295 € · Preis 200 € · Spanne +95 €" in text
    assert "RTX 3070: 250 €" in text and "Ryzen 5 3600: 45 €" in text


def test_first_photos_reach_40_percent_then_all_photos(env, store, cfg):
    first = answer(part("cpu", "Ryzen 5 3600"), part("mainboard", "MSI B450"))  # 75 €
    full = answer(
        part("cpu", "Ryzen 5 3600"), part("mainboard", "MSI B450"), part("grafikkarte", "RTX 3070")
    )
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, first, full)
    item = wh_item(1, "Konvolut", 180, photos=8)  # 40 % of 180 = 72 <= 75
    assert run(pipe, wh, item, "").hits == 1
    (_, n1, p1, _), (_, n2, p2, known) = ai.bundle_calls
    assert (n1, p1, n2, p2) == (3, 1, 5, 4)  # photos 1-3, then 4-8
    assert "Ryzen 5 3600 (cpu" in known
    assert "8 Fotos" in notifier.hits[0]


def test_first_photos_below_40_percent_stop(env, store, cfg):
    first = answer(part("cpu", "Ryzen 5 3600"))  # 45 € < 40 % of 200
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, first)
    run(pipe, wh, wh_item(1, "Konvolut", 200), "")
    assert len(ai.bundle_calls) == 1 and notifier.hits == []


def test_not_a_bundle_by_ai(env, store, cfg):
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, answer(paket="nein"))
    run(pipe, wh, wh_item(1, "Diverse Kabel Konvolut", 50), "")
    assert notifier.hits == []


def test_whole_pc_without_psu_and_case_value(env, store, cfg):
    pc = answer(part("cpu", "Ryzen 5 3600"), part("grafikkarte", "RTX 3070"), whole="ja")
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, pc)
    item = wh_item(1, "Gaming PC", 250, category="5833")
    assert run(pipe, wh, item, "Gaming PC, läuft, siehe Bilder").hits == 1
    assert "Teilewert ≈ 295 €" in notifier.hits[0]  # 45 + 250, no PSU/case


def test_cpu_or_gpu_before_2016_rules_out(env, store, cfg):
    old_pc = answer(
        part("cpu", "Intel Core i3-540") | {"erscheinungsjahr": 2010},
        part("grafikkarte", "RTX 3070") | {"erscheinungsjahr": 2020},
        whole="ja",
    )
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, old_pc)
    run(pipe, wh, wh_item(1, "Älterer PC", 39, category="5833"), "")
    assert notifier.hits == [] and len(ai.bundle_calls) == 1


def test_age_rule():
    def parts(*raw):
        return b.ai_parts(answer(*raw), CATALOG)

    old = part("grafikkarte", "GTX 970") | {"erscheinungsjahr": 2014}
    assert "von 2014" in b.age_problem(parts(old), CATALOG)
    assert "i5-6500 ist von 2015" in b.age_problem(parts(part("cpu", "i5-6500")), CATALOG)
    assert b.age_problem(parts(part("cpu", "i5-7500")), CATALOG) is None  # catalog: 2017
    unclear = part("cpu", "CPU, Modell unklar")  # year 0: not ruled out (value 0 anyway)
    assert b.age_problem(parts(unclear, part("kuehler", "Kühler")), CATALOG) is None


def test_fixed_price_beats_the_log():
    book = b.PriceBook({"GT 1030": stat(10, 40)}, {}, fixed={"GT 1030": 10})
    assert book.price("GT 1030") == (10, "fester Preis")


def test_willhaben_deal_limit_is_value_minus_margin(env, store, cfg):
    s = cfg.settings
    s.willhaben_auto_message, s.willhaben_max_messages_per_day = True, 5
    s.willhaben_message = "Hallo {name},\nnoch verfügbar?\nvg"
    first = answer(part("cpu", "Ryzen 5 3600"), part("grafikkarte", "RTX 3070"))
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, first, messenger=Messenger())
    run(pipe, wh, wh_item(1, "Hardware Konvolut", 200), "")
    import json

    deal = json.loads(store.get("wh_deal:1"))
    assert deal["kind"] == "available" and deal["limit"] == 255  # 295 - 40
    assert pipe.messenger.sent == [(1, "Hallo Anna,\nnoch verfügbar?\nvg")]
    assert notifier.hits == []  # reported after the answer


def stat(count, p30):
    return {"count": count, "p30": p30}


def test_price_book_fallbacks(cfg):
    from flip_scout.config import Profile

    limits = b.owner_limits(
        {
            "gpu": Profile(key="gpu", max_prices={"RTX 3060 Ti": 230}),
            "ryzen": Profile(key="ryzen", max_prices={"Ryzen 3000er (außer 3900)": 30}),
            "ssd": Profile(key="ssd", max_prices={"SSD ab 960 GB": 50}),
            "konvolut": Profile(key="konvolut", bundle=True, max_prices={"x": 1}),
        }
    )
    book = b.PriceBook(
        recent={"RTX 3070": stat(4, 250), "B450": stat(3, 30)},
        whole={"B450": stat(5, 35), "Z170": stat(1, 140)},
        own={"Z170": 60},
        limits=limits,
    )
    assert book.price("RTX 3070") == (250, "")  # 4 prices in 3 weeks
    assert book.price("B450") == (35, "Log gesamt")  # < 4 in 3 weeks: the whole log
    assert book.price("Z170") == (60, "deine Liste")  # 1 price only: owner's list
    assert book.price("RTX 3060 Ti") == (230, "dein Limit")
    assert book.price("Ryzen 5 3600") == (30, "dein Limit")  # via the Ryzen group
    assert book.price("SSD NVMe 2000 GB") == (50, "dein Limit")
    assert book.price("SSD NVMe 500 GB") == (None, "")
    assert book.price("x") == (None, "")  # the bundle profile itself is no limit


def test_ryzen_groups():
    assert b.ryzen_group("Ryzen 5 5600X") == "Ryzen 5000er bis 5600X"
    assert b.ryzen_group("Ryzen 7 5800X3D") == "Ryzen X3D"
    assert b.ryzen_group("Ryzen 7 7800X3D") == "Ryzen 7 7800X3D"
    assert b.ryzen_group("Ryzen 9 3950X") == "Ryzen 9 3900 / 3900X / 3900XT / 3950X"
    assert b.ryzen_group("Ryzen 5 7600") == ""


def test_ram_only_by_total_size():
    book = b.PriceBook({"DDR4 16 GB": stat(10, 65)}, {}, ram_per_16gb={"DDR4": 30, "DDR5": 130})
    assert book.price("DDR4 16 GB") == (30, "RAM-Formel")  # the log does not count for RAM
    assert book.price("DDR4 32 GB") == (60, "RAM-Formel")
    assert book.price("DDR5 8 GB") == (65, "RAM-Formel")
    # "2x8 GB" is the total already: anzahl 2 must not double it (owner 11.12.2026)
    parts = b.ai_parts(answer(part("ram", "DDR4 16 GB (2x8 GB)", count=2)), CATALOG)
    assert b.value(parts, book, CATALOG, whole_pc=False).value == 30
    parts = b.ai_parts(answer(part("ram", "DDR4 8 GB", count=2)), CATALOG)  # two sticks
    assert b.value(parts, book, CATALOG, whole_pc=False).value == 30


def test_hdd_capacity_is_no_ssd():
    from flip_scout.components import find_ssds

    text = "Gaming PC Ryzen 5 2600, RX 580, 16 GB RAM, 240 GB SSD und 1 TB HDD"
    assert find_ssds(text, CATALOG) == ["SSD SATA 240 GB"]
    assert find_ssds("1TB Festplatte, 500GB NVMe M.2", CATALOG) == ["SSD NVMe 500 GB"]


def test_ai_list_wins_over_the_text_per_kind():
    ai = b.ai_parts(answer(part("ssd", "SSD SATA 240 GB")), CATALOG)
    text = b.text_parts("SSD 240 GB, SSD 1 TB, Ryzen 5 2600", CATALOG)
    merged = b.merge(ai, text)
    assert [p.key for p in merged if p.kind == "ssd"] == ["SSD SATA 240 GB"]
    assert any(p.key == "Ryzen 5 2600" for p in merged)  # a kind the AI did not list


def test_reported_case_is_no_hit_any_more(env, store, cfg):
    """The 'Gaming Pc' for 250 € (11.12.2026): AI parts as then, the owner's fixed prices."""
    cfg_answer = answer(
        part("cpu", "Ryzen 5 2600") | {"erscheinungsjahr": 2018},
        part("grafikkarte", "RX 580 8 GB") | {"erscheinungsjahr": 2017},
        part("ram", "DDR4 16 GB (2x8 GB)", count=2),
        part("ssd", "SSD SATA 240 GB"),
        part("hdd", "HDD 1 TB"),
        whole="ja",
    )
    pipe, wh, ai, notifier = bundle_env(env, store, cfg, cfg_answer)
    p = cfg.profiles["konvolut"]
    p.fixed_prices = {"Ryzen 5 2600": 15, "RX 580": 50, "SSD SATA 1000 GB": 60}
    p.ram_per_16gb = {"DDR4": 30}
    desc = "Gaming PC Ryzen 5 2600, RX 580, 16 GB RAM, 240 GB SSD und 1 TB HDD, siehe Fotos"
    run(pipe, wh, wh_item(1, "Gaming Pc", 250, category="5833"), desc)
    assert notifier.hits == []  # 15 + 50 + 30 (+ SSD 240) < 290
