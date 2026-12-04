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
    max_prices={"Laptop mit DDR5-CPU": 400},
)


def test_title_check_is_free_and_careful():
    assert title_cpu_problem(PROFILE, "Lenovo IdeaPad i5-8250U 8GB")
    assert title_cpu_problem(PROFILE, "MacBook Air M1 2020")
    assert not title_cpu_problem(PROFILE, "HP 250 G9 i5-1235U")
    assert not title_cpu_problem(PROFILE, "Lenovo Laptop 16GB")  # no CPU: AI checks
    assert not title_cpu_problem(Profile(key="x"), "i5-8250U")


def test_decide_ddr5_in_text_and_price():
    s = Search(1, "S")
    unknown = ai_answer(modell_key="Laptop mit DDR5-CPU", cpu="", cpu_kerne=0)
    assert not decide(PROFILE, s, 300, unknown, final=True).notify
    assert decide(PROFILE, s, 300, unknown, final=True, text="16 GB DDR5 RAM").notify
    assert not decide(PROFILE, s, 300, unknown, final=True, text="kein DDR5, nur DDR4").notify
    ok = {**unknown, "cpu": "Intel Core i5-1235U"}
    assert decide(PROFILE, s, 400, ok, final=True).notify
    assert not decide(PROFILE, s, 420, ok, final=True).notify
    old = {**unknown, "cpu": "Intel Core i5-1135G7"}
    assert not decide(PROFILE, s, 200, old, final=True, text="DDR5").notify  # CPU wins


def test_schema_asks_for_device_model():
    assert "geraet_modell" in build_schema(PROFILE)["properties"]
    assert "geraet_modell" in build_system(PROFILE)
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


def unknown_cpu(**kw):
    return ai_answer(modell_key="Laptop mit DDR5-CPU", cpu="", cpu_kerne=0, **kw)


def test_research_finds_ddr5_cpu(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-1235U"], "quelle": "https://x"}
    hits, ai, notifier, pipe, _ = run(
        env, store, cfg, unknown_cpu(geraet_modell="HP 250 G9"), research
    )
    assert hits == 1 and ai.researched == ["HP 250 G9"]
    assert "🌐 CPU recherchiert (HP 250 G9): Intel Core i5-1235U" in notifier.hits[0]
    assert store.stats(pipe.today)["web_searches"] == 1


def test_research_result_is_cached(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-1135G7"], "quelle": ""}
    hits, ai, _, pipe, sid = run(env, store, cfg, unknown_cpu(geraet_modell="HP 250 G8"), research)
    assert hits == 0 and ai.researched == ["HP 250 G8"]  # 11th gen: no DDR5
    pipe.vinted.results[""] = [make_item(2, price=300)]
    pipe.run_once()
    assert ai.researched == ["HP 250 G8"]  # second listing of the same model: no new search


def test_no_research_when_ddr5_or_cpu_in_listing(env, store, cfg):
    hits, ai, *_ = run(
        env, store, cfg, unknown_cpu(geraet_modell="HP 250 G9"), description="16GB DDR5"
    )
    assert hits == 1 and ai.researched == []
    answer = ai_answer(
        modell_key="Laptop mit DDR5-CPU", cpu="Intel Core i5-1235U", geraet_modell="HP 250 G9"
    )
    hits, ai, *_ = run(env, store, cfg, answer)
    assert hits == 1 and ai.researched == []


def test_no_research_without_exact_model(env, store, cfg):
    hits, ai, *_ = run(env, store, cfg, unknown_cpu(geraet_modell=""))
    assert hits == 0 and ai.researched == []


def test_mixed_variants_leave_it_to_the_photos(env, store, cfg):
    research = {"gefunden": True, "cpus": ["Intel Core i5-1235U", "Intel Core i5-1135G7"]}
    hits, ai, *_ = run(env, store, cfg, unknown_cpu(geraet_modell="Dell X"), research)
    assert hits == 0 and ai.researched == ["Dell X"]  # photos show no CPU either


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
