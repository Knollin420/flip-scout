from dataclasses import replace

import pytest

from flip_scout.ai import build_schema, build_system
from flip_scout.config import Profile
from flip_scout.cpu import UNKNOWN, ddr5_problem
from flip_scout.rules import decide, title_cpu_problem
from flip_scout.store import Search

from .conftest import FakeAI, ai_answer, make_item

YES = [
    "Intel Core i5-1235U",
    "Intel Core i7-12700H",
    "i5 13420H",
    "Intel Core Ultra 5 125U",
    "Intel Core 5 120U",
    "Intel N100",
    "Intel Core i3-N305",
    "Intel Pentium Gold 8505",
    "AMD Ryzen 5 6600U",
    "AMD Ryzen 7 7735HS",
    "AMD Ryzen 5 7535U",
    "AMD Ryzen 5 7520U",
    "AMD Ryzen 7 8845HS",
    "AMD Ryzen AI 9 HX 370",
    "AMD Ryzen 7 260",
    "Apple M2",
    "Apple M1 Pro",
    "Apple M1 Max",
    "Snapdragon X Elite",
    "Intel Core i5 12th Gen",
]
NO = [
    "Intel Core i5-1135G7",
    "Intel Core i7-10510U",
    "Intel Core i5-8250U",
    "AMD Ryzen 5 5500U",
    "AMD Ryzen 5 7530U",
    "AMD Ryzen 7 7730U",
    "Apple M1",
    "Intel Celeron N4020",
    "Intel Pentium Silver N5030",
    "MediaTek Kompanio 520",
    "Intel Core i5 8th Gen",
]


@pytest.mark.parametrize("cpu", YES)
def test_ddr5_yes(cpu):
    assert ddr5_problem(cpu) is None


@pytest.mark.parametrize("cpu", NO)
def test_ddr5_no(cpu):
    assert ddr5_problem(cpu) not in (None, UNKNOWN)


@pytest.mark.parametrize("cpu", ["", "Intel Core i5", "AMD Ryzen 5", "unbekannt"])
def test_ddr5_unknown(cpu):
    assert ddr5_problem(cpu) == UNKNOWN


PROFILE = Profile(
    key="ddr5",
    cpu_check="ddr5",
    model_research=True,
    ai_check="Laptop",
    max_prices={"Laptop mit DDR5": 400},
)


def test_title_check_is_free_and_careful():
    assert title_cpu_problem(PROFILE, "Lenovo IdeaPad i5-8250U 8GB")
    assert title_cpu_problem(PROFILE, "MacBook Air M1 2020")
    assert not title_cpu_problem(PROFILE, "HP 250 G9 i5-1235U")
    assert not title_cpu_problem(PROFILE, "Lenovo Laptop 16GB")  # no CPU: AI checks
    assert not title_cpu_problem(Profile(key="x"), "i5-8250U")


def test_decide_needs_ddr5_ram_not_just_cpu():
    s = Search(1, "S")
    base = ai_answer(modell_key="Laptop mit DDR5", cpu="", cpu_kerne=0, ram_typ="unbekannt")
    cpu_ok = {**base, "cpu": "Intel Core i5-1235U"}
    assert not decide(PROFILE, s, 300, cpu_ok, final=True).notify  # RAM unknown
    assert decide(PROFILE, s, 300, cpu_ok, final=False).notify  # -> photos / research
    assert not decide(PROFILE, s, 295, cpu_ok, final=True, text="8gb ram ddr4").notify
    assert decide(PROFILE, s, 300, base, final=True, text="16 GB DDR5 RAM").notify
    assert decide(PROFILE, s, 300, {**base, "ram_typ": "LPDDR5"}, final=True).notify
    assert not decide(PROFILE, s, 300, {**base, "ram_typ": "DDR4"}, final=True).notify
    assert not decide(PROFILE, s, 300, base, final=True, text="kein DDR5, nur DDR4").notify
    assert decide(PROFILE, s, 400, cpu_ok, final=True, text="DDR5").notify
    assert not decide(PROFILE, s, 420, cpu_ok, final=True, text="DDR5").notify
    old = {**base, "cpu": "Intel Core i5-1135G7"}
    assert not decide(PROFILE, s, 200, old, final=True, text="DDR5").notify  # CPU wins


def test_ram_from_text():
    from flip_scout.rules import ram_from_text

    assert ram_from_text("8gb ram ddr4 espansibile")[0] == "old"
    assert ram_from_text("16 GB LPDDR5X")[0] == "ddr5"
    assert ram_from_text("Riegel PC4-3200")[0] == "old"
    assert ram_from_text("nur DDR4, kein DDR5")[0] == "old"
    assert ram_from_text("kein DDR5, nur DDR4")[0] == "old"
    assert ram_from_text("ohne RAM, 2x DDR5-Steckplatz")[0] == "ddr5"  # RAM removed: fine
    assert ram_from_text("ohne DDR5")[0] is None
    assert ram_from_text("DDR4, aufrüstbar auf DDR5")[0] is None  # both: the AI decides
    assert ram_from_text("16 GB RAM")[0] is None


def test_schema_asks_for_device_model():
    assert "geraet_modell" in build_schema(PROFILE)["properties"]
    assert "geraet_modell" in build_system(PROFILE)
    assert "ram_typ" in build_schema(PROFILE)["properties"] and "PC5-" in build_system(PROFILE)
    assert "geraet_modell" not in build_schema(Profile(key="l", cpu_check="laptop"))["properties"]


# --- pipeline -----------------------------------------------------------------


def run(env, store, cfg, answer, research=None, description="", title="Laptop"):
    cfg.profiles["ddr5"] = PROFILE
    ai = FakeAI(answer)
    if research is not None:
        ai.research_answer = research
    pipe, vinted, _, notifier = env(ai)
    sid = store.add_search("DDR5", "ddr5", [""])
    pipe.run_once()
    item = make_item(1, title=title, price=300)
    vinted.descriptions[1] = description
    vinted.results[""] = [item]
    hits = pipe.run_once().hits
    return hits, ai, notifier, pipe, sid


def unknown(**kw):
    fields = {"modell_key": "Laptop mit DDR5", "cpu": "", "cpu_kerne": 0, "ram_typ": "unbekannt"}
    return ai_answer(**{**fields, **kw})


def test_probook_with_ddr4_in_text_is_skipped_for_free(env, store, cfg):
    hits, ai, *_ = run(
        env,
        store,
        cfg,
        unknown(cpu="Intel Core i5-1235U", geraet_modell="HP ProBook 440 G9"),
        description="Intel Core I5 1235u\n8gb ram ddr4 espansibile fino a 32",
        title="HP Probook 440 G9",
    )
    assert hits == 0 and ai.calls == [] and ai.researched == []  # not even one AI call


def test_research_finds_ddr4_model(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-1235U"], "ram_typen": ["DDR4"]}
    hits, ai, *_ = run(
        env,
        store,
        cfg,
        unknown(cpu="Intel Core i5-1235U", geraet_modell="HP ProBook 440 G9"),
        research,
    )
    assert hits == 0 and ai.researched == ["HP ProBook 440 G9"]


def test_research_finds_ddr5_model(env, store, cfg):
    research = {
        "gefunden": True,
        "cpus": ["Intel Core i5-1335U"],
        "ram_typen": ["DDR5"],
        "quelle": "https://x",
    }
    hits, ai, notifier, pipe, _ = run(
        env, store, cfg, unknown(geraet_modell="HP 240 G10"), research
    )
    assert hits == 1 and ai.researched == ["HP 240 G10"]
    assert "🌐 Recherche HP 240 G10: CPU Intel Core i5-1335U · RAM DDR5" in notifier.hits[0]
    assert "🧠 RAM-Typ: DDR5" in notifier.hits[0]
    assert store.stats(pipe.today)["web_searches"] == 1


def test_research_result_is_cached(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-1135G7"], "ram_typen": ["DDR4"]}
    hits, ai, _, pipe, sid = run(env, store, cfg, unknown(geraet_modell="HP 250 G8"), research)
    assert hits == 0 and ai.researched == ["HP 250 G8"]
    pipe.vinted.results[""] = [make_item(2, price=300)]
    pipe.run_once()
    assert ai.researched == ["HP 250 G8"]  # second listing of the same model: no new search


def test_no_research_when_listing_says_ddr5(env, store, cfg):
    hits, ai, *_ = run(env, store, cfg, unknown(geraet_modell="HP 250 G9"), description="16GB DDR5")
    assert hits == 1 and ai.researched == []
    hits, ai, *_ = run(env, store, cfg, unknown(geraet_modell="X", ram_typ="LPDDR5"))
    assert hits == 1 and ai.researched == []


def test_no_research_when_cpu_rules_it_out(env, store, cfg):
    hits, ai, *_ = run(env, store, cfg, unknown(cpu="Intel Core i5-8250U", geraet_modell="HP"))
    assert hits == 0 and ai.researched == []


def test_no_research_without_exact_model(env, store, cfg):
    hits, ai, *_ = run(env, store, cfg, unknown(geraet_modell=""))
    assert hits == 0 and ai.researched == []


def test_mixed_ram_variants_are_not_reported(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-1235U"], "ram_typen": ["DDR4", "DDR5"]}
    hits, ai, *_ = run(env, store, cfg, unknown(geraet_modell="Dell X"), research)
    assert hits == 0 and ai.researched == ["Dell X"]  # photos show no RAM type either


def test_credit_alert_once_a_day(env, store, cfg):
    from flip_scout.ai import AIUnavailable

    ai = FakeAI(ai_answer())
    ai.raise_exc = AIUnavailable("HTTP 400: Your credit balance is too low")
    pipe, vinted, _, notifier = env(ai)
    store.add_search("iPhone", "iphone", [""])
    pipe.run_once()
    vinted.results[""] = [make_item(1, price=50), make_item(2, price=50)]
    pipe.run_once()
    assert sum("Guthaben aufgebraucht" in t for t in notifier.texts) == 1


def test_invalid_api_key_alert_once_a_day(env, store, cfg):
    from flip_scout.ai import AIUnavailable

    ai = FakeAI(ai_answer())
    ai.raise_exc = AIUnavailable(
        "HTTP 401: Error code: 401 - {'type': 'error', 'error': {'type': "
        "'authentication_error', 'message': 'invalid x-api-key'}}"
    )
    pipe, vinted, _, notifier = env(ai)
    store.add_search("iPhone", "iphone", [""])
    pipe.run_once()
    vinted.results[""] = [make_item(1, price=50), make_item(2, price=50)]
    pipe.run_once()
    assert sum("API-Schlüssel ungültig" in t for t in notifier.texts) == 1


def test_ram_removed_is_fine_if_the_laptop_takes_ddr5(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-1335U"], "ram_typen": ["DDR5"]}
    hits, ai, *_ = run(
        env,
        store,
        cfg,
        unknown(geraet_modell="HP 240 G10"),
        research,
        description="RAM wurde ausgebaut, SSD fehlt",
    )
    assert hits == 1 and ai.researched == ["HP 240 G10"]
    hits, ai, *_ = run(env, store, cfg, unknown(), description="ohne RAM, 2x DDR5-Steckplatz")
    assert hits == 1 and ai.researched == []  # the listing says DDR5: no research


def test_profile_price_limit_300(repo_config):
    from flip_scout.rules import price_limit

    p = repo_config.profiles["laptop_ddr5"]
    assert p.cpu_check == "ddr5" and price_limit(p, Search(1, "S")) == 300


def run_photos(env, store, cfg, answers, photos, research=None, source="willhaben"):
    cfg.profiles["ddr5"] = replace(PROFILE, full_photo_check=True)
    ai = FakeAI(*answers)
    if research is not None:
        ai.research_answer = research
    pipe, vinted, _, notifier = env(ai)
    pipe.willhaben = vinted  # the fake serves both sources
    store.add_search("DDR5", "ddr5", [""], source=source)
    pipe.run_once()
    item = make_item(1, title="Laptop", price=250, photos=photos)
    item.source, item.private = source, True
    vinted.results[""] = [item]
    return pipe.run_once().hits, ai, notifier


def test_no_all_photo_check_on_vinted(env, store, cfg):
    still = unknown(cpu="Intel Core i5-1235U", passt="unklar")
    hits, ai, _ = run_photos(env, store, cfg, [still], photos=9, source="vinted")
    assert hits == 0 and [n for *_, n in ai.calls] == [0, 3]  # no third, expensive check


def test_all_photos_settle_an_unclear_laptop(env, store, cfg):
    still = unknown(cpu="Intel Core i5-1235U", passt="unklar")
    found = unknown(cpu="Intel Core i5-1235U", ram_typ="DDR5")  # RAM sticker on photo 7
    hits, ai, notifier = run_photos(env, store, cfg, [still, still, found], photos=9)
    assert hits == 1
    assert [n for *_, n in ai.calls] == [0, 3, 9]  # text, photo check, all photos
    assert "PC5-" in ai.focus and "RAM-Typ nicht erkennbar" in ai.focus
    assert "📷 aus allen Fotos geklärt (9)" in notifier.hits[0]


def test_no_extra_check_when_all_photos_were_already_seen(env, store, cfg):
    still = unknown(cpu="Intel Core i5-1235U")
    hits, ai, _ = run_photos(env, store, cfg, [still], photos=3)
    assert hits == 0 and [n for *_, n in ai.calls] == [0, 3]


def test_model_number_from_a_sticker_is_researched(env, store, cfg):
    still = unknown()
    sticker = unknown(geraet_modell="HP 240 G10 7N0G1EA")
    research = {"gefunden": True, "cpus": ["Intel Core i3-1315U"], "ram_typen": ["DDR5"]}
    hits, ai, _ = run_photos(env, store, cfg, [still, still, sticker], photos=6, research=research)
    assert hits == 1 and ai.researched == ["HP 240 G10 7N0G1EA"]


def test_ddr4_found_on_all_photos_is_dropped(env, store, cfg):
    still = unknown(cpu="Intel Core i5-1235U")
    ddr4 = unknown(cpu="Intel Core i5-1235U", ram_typ="DDR4")
    hits, ai, _ = run_photos(env, store, cfg, [still, still, ddr4], photos=8)
    assert hits == 0 and len(ai.calls) == 3


def test_all_photo_check_only_for_the_cpu_searches(repo_config):
    on = {k for k, p in repo_config.profiles.items() if p.full_photo_check}
    assert on == {"laptop", "minipc", "laptop_ddr5", "laptop_ddr5_touch"}


def test_free_title_cpu_check_for_laptops(repo_config):
    lap, mini = repo_config.profiles["laptop"], repo_config.profiles["minipc"]
    assert title_cpu_problem(lap, "Lenovo ThinkPad T440 i5-4300U 8GB")
    assert title_cpu_problem(lap, "HP Laptop Intel Celeron N4020")
    assert title_cpu_problem(lap, "Acer Aspire AMD A6-9220")
    assert title_cpu_problem(lap, "Dell Inspiron Ryzen 5 2500U")
    assert not title_cpu_problem(lap, "Lenovo ThinkPad T480 i5-8250U")
    assert not title_cpu_problem(lap, "ASUS ZenBook Duo i7-1165G7")  # 'Duo' is not Core 2 Duo
    assert not title_cpu_problem(lap, "HP Laptop i5 16GB")  # no model number: the AI checks
    assert not title_cpu_problem(lap, "Lenovo i3-1115G4")  # needs the core count: AI decides
    assert title_cpu_problem(mini, "Intel NUC i5-8259U") is None
    assert title_cpu_problem(mini, "Lenovo Tiny i5-6500T")  # desktop T / too old


@pytest.mark.parametrize(
    "cpu", ["AMD Quad-Core A8-4500M", "AMD PRO A10-9700E", "AMD 3020e", "AMD 3150U", "AMD E2-9000e"]
)
def test_old_amd_chips_in_every_spelling(cpu):
    from flip_scout.cpu import cpu_problem

    assert cpu_problem(cpu) not in (None, UNKNOWN)
    assert ddr5_problem(cpu) not in (None, UNKNOWN)


def test_title_check_knows_amd_3020e(repo_config):
    assert title_cpu_problem(repo_config.profiles["laptop"], "HP 14s Laptop, AMD 3020e, 4 GB")
    assert title_cpu_problem(repo_config.profiles["laptop_ddr5"], "HP 14s Laptop, AMD 3020e")


LAPTOP = Profile(
    key="lap",
    cpu_check="laptop",
    model_research=True,
    ai_check="Laptop",
    max_prices={"Laptop": 100},
)


def age_run(env, store, cfg, answers, research=None, title="Laptop"):
    cfg.profiles["lap"] = LAPTOP
    ai = FakeAI(*answers)
    if research is not None:
        ai.research_answer = research
    pipe, vinted, _, notifier = env(ai)
    store.add_search("Lap", "lap", [""])
    pipe.run_once()
    vinted.results[""] = [make_item(1, title=title, price=50)]
    hits = pipe.run_once().hits
    return hits, ai, store.listings()[0]


def lap_answer(**kw):
    base = {
        "modell_key": "Laptop",
        "cpu": "",
        "cpu_kerne": 0,
        "geraet_modell": "",
        "geraet_alter": "unklar",
        "verhandelbar": "unklar",
    }
    return ai_answer(**{**base, **kw})


def test_old_looking_laptop_is_dropped_before_research(env, store, cfg):
    hits, ai, row = age_run(
        env, store, cfg, [lap_answer(geraet_modell="HP 630", geraet_alter="vor 2015")]
    )
    assert hits == 0 and ai.researched == [] and len(ai.calls) == 1
    assert "zu alt (vor 2015)" in row["reason"]


def test_old_look_on_the_photos_saves_the_research(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i7-1265U"], "ram_typen": ["DDR4"]}
    answers = [
        lap_answer(geraet_modell="HP 630"),
        lap_answer(geraet_modell="HP 630", geraet_alter="vor 2015"),
    ]
    hits, ai, row = age_run(env, store, cfg, answers, research)
    assert hits == 0 and ai.researched == []  # photos showed the age: no web search
    assert row["reason"].startswith("Foto-Check: laut Fotos/Text zu alt")


def test_research_runs_after_the_photo_check(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-8350U"], "ram_typen": ["DDR4"]}
    answers = [lap_answer(geraet_modell="Lenovo T480"), lap_answer(geraet_modell="Lenovo T480")]
    hits, ai, row = age_run(env, store, cfg, answers, research)
    assert ai.researched == ["Lenovo T480"] and [n for *_, n in ai.calls] == [0, 3]
    assert hits == 1


def test_cpu_named_in_the_listing_beats_the_age_guess(env, store, cfg):
    answers = [lap_answer(cpu="Intel Core i5-8350U", cpu_kerne=4, geraet_alter="2015-2017")]
    hits, ai, row = age_run(env, store, cfg, answers)
    assert hits == 1


def test_shared_datasheet_one_ai_read_two_decisions(env, store, cfg):
    sheet = Profile(
        key="sheet",
        cpu_check="ddr5",
        model_research=True,
        defect_flags=True,
        hidden=True,
        ai_check="Laptop",
        max_prices={"Laptop": 9999},
    )
    cheap = Profile(
        key="cheap",
        cpu_check="laptop",
        ai_profile="sheet",
        ai_check="x",
        reject_flags=["startet_nicht", "ist_mac"],
        max_prices={"Laptop": 300},
    )
    strict = Profile(
        key="strict",
        cpu_check="ddr5",
        ai_profile="sheet",
        ai_check="x",
        reject_flags=["startet_nicht", "display_defekt"],
        max_prices={"Laptop": 300},
    )
    cfg.profiles.update(sheet=sheet, cheap=cheap, strict=strict)
    facts = lap_answer(
        cpu="Intel Core i5-1235U",
        cpu_kerne=10,
        ram_typ="DDR5",
        geraet_alter="ab 2021",
        display_defekt=True,
        startet_nicht=False,
        ist_mac=False,
    )
    ai = FakeAI(facts)
    pipe, vinted, _, notifier = env(ai)
    store.add_search("A", "cheap", [""])
    store.add_search("B", "strict", [""])
    pipe.run_once()
    item = make_item(1, title="Dell Latitude", price=200)
    vinted.results[""] = [item]
    # 1 hit: search A accepts a broken display, search B (display_defekt) rules it out
    assert pipe.run_once().hits == 1
    assert {c[0] for c in ai.calls} == {"sheet"}  # the AI always read the datasheet
    assert len(ai.calls) == 2  # text + photos once, reused by the second search
    assert notifier.hits and "Dell Latitude" in notifier.hits[0]  # only search A reported


def test_hidden_profiles_are_not_offered(cfg, store):
    from flip_scout.bot import TelegramBot

    class API:
        def call(self, *a, **k):
            self.last = (a, k)

    cfg.profiles["sheet"] = Profile(key="sheet", hidden=True)
    bot = TelegramBot(cfg, store, API(), "1")
    bot.new_search_from_link("https://www.vinted.at/catalog?search_text=laptop")
    keyboard = bot.api.last[0][1]["reply_markup"]["inline_keyboard"]
    assert not any("sheet" in b["callback_data"] for row in keyboard for b in row)


# --- DDR5 laptop with touchscreen and pen (owner 16.12.2026) ----------------------


def touch_profile():
    return replace(PROFILE, require_flags=["touchscreen", "stift"], require_any=["touch", "x360"])


def run_touch(env, store, cfg, answer, description="Touchscreen, 16GB DDR5"):
    cfg.profiles["ddr5"] = touch_profile()
    ai = FakeAI(answer)
    pipe, vinted, _, notifier = env(ai)
    store.add_search("DDR5 Touch", "ddr5", [""])
    pipe.run_once()
    vinted.results[""] = [make_item(1, title="HP Envy x360", price=300)]
    vinted.descriptions[1] = description
    return pipe.run_once().hits, ai


def test_touch_and_pen_required(env, store, cfg):
    ok = unknown(cpu="Intel Core i5-1335U", touchscreen="ja", stift="ja")
    assert run_touch(env, store, cfg, ok)[0] == 1


def test_no_pen_or_no_touch_is_skipped(env, store, cfg):
    assert run_touch(env, store, cfg, unknown(touchscreen="ja", stift="nein"))[0] == 0


def test_unclear_pen_is_not_reported():
    from flip_scout.rules import decide
    from flip_scout.store import Search

    p = touch_profile()
    data = unknown(cpu="Intel Core i5-1335U", touchscreen="ja", stift="unklar")
    assert decide(p, Search(1, "x"), 300, data, final=False, text="DDR5").notify
    d = decide(p, Search(1, "x"), 300, data, final=True, text="DDR5")
    assert not d.notify and d.reason == "Stift-Unterstützung unklar"


def test_free_prefilter_without_touch_words(env, store, cfg):
    hits, ai = run_touch(env, store, cfg, unknown(), description="16GB DDR5, normaler Laptop")
    assert hits == 0


def researched_touch(touch, pen):
    return {
        "gefunden": True,
        "cpus": ["Intel Core i5-1335U"],
        "ram_typen": ["LPDDR5"],
        "touchscreen": touch,
        "stift": pen,
        "drehbar_360": "ja",
        "quelle": "https://example.com",
    }


def run_touch_research(env, store, cfg, research):
    cfg.profiles["ddr5"] = touch_profile()
    ai = FakeAI(unknown(cpu="Intel Core i5-1335U", geraet_modell="Acme Book 14", touchscreen="ja"))
    ai.research_answer = research
    pipe, vinted, _, notifier = env(ai)
    store.add_search("DDR5 Touch", "ddr5", [""])
    pipe.run_once()
    vinted.results[""] = [make_item(1, title="Acme Book 14 touch", price=300)]
    vinted.descriptions[1] = "16GB DDR5"
    return pipe.run_once().hits, ai, notifier


def test_unclear_pen_is_looked_up_on_the_web(env, store, cfg):
    hits, ai, notifier = run_touch_research(env, store, cfg, researched_touch("ja", "ja"))
    assert hits == 1 and ai.researched == ["Acme Book 14"]
    assert "Stift-Unterstützung ja" in notifier.hits[0]


def test_pen_only_in_some_variants_is_not_reported(env, store, cfg):
    hits, ai, _ = run_touch_research(env, store, cfg, researched_touch("ja", "teils"))
    assert hits == 0 and ai.researched == ["Acme Book 14"]


def test_old_cache_entry_without_features_is_looked_up_again(env, store, cfg):
    store.set("research2:acme book 14", '{"gefunden": true, "cpus": [], "ram_typen": ["DDR5"]}')
    hits, ai, _ = run_touch_research(env, store, cfg, researched_touch("ja", "ja"))
    assert hits == 1 and ai.researched == ["Acme Book 14"]
