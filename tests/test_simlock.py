"""SIM / network lock on phones rules out (owner 12.12.2026)."""

import pytest

from flip_scout.config import Profile
from flip_scout.rules import deal_outcome, decide, simlock_problem
from flip_scout.store import Search

from .conftest import ai_answer


@pytest.mark.parametrize(
    "text",
    [
        "iPhone 16 Pro, A1-Sperre",
        "leider mit A1 Sperre",
        "Simlock Magenta",
        "Das Handy hat einen SIM-Lock auf Drei",
        "funktioniert nur mit A1",
        "gesperrt auf Magenta",
        "Netzsperre vorhanden",
    ],
)
def test_lock_mentions(text):
    assert simlock_problem(text)


@pytest.mark.parametrize(
    "text",
    [
        "Frei für alle Netze und ohne iCloud.",
        "ohne Simlock",
        "kein SIM-Lock, kein iCloud",
        "Simlockfrei",
        "SIM-Lock: frei",
        "Simlock entfernt",
        "gekauft bei A1, entsperrt",
        "Apple iPhone SE (2020) 64GB schwarz / TOP Zustand/ Simlockfrei",
    ],
)
def test_no_lock(text):
    assert simlock_problem(text) is None


def test_ai_reads_a_lock():
    p = Profile(key="p", ai_check="x", check_simlock=True, max_prices={"iPhone 13 Pro": 200})
    d = decide(p, Search(1, "x"), 100, ai_answer(simlock="gesperrt"), final=True)
    assert not d.notify and d.reason == "SIM-Lock / Netzsperre"
    assert decide(p, Search(1, "x"), 100, ai_answer(simlock="unklar"), final=True).notify


def test_seller_says_it_is_locked():
    reply = {"verfuegbar": "ja", "preis_akzeptiert": "ja", "gegenangebot_eur": 0, "simlock": "ja"}
    assert deal_outcome("offer", reply, 120, 100, 110) == ("absagen", None)


def test_pipeline_skips_locked_phone_without_ai(env, store, cfg):
    from .conftest import FakeAI, make_item

    cfg.profiles["iphone"].check_simlock = True
    ai = FakeAI(ai_answer())
    pipe, vinted, _, notifier = env(ai)
    store.add_search("iPhone", "iphone", [""])
    pipe.run_once()
    vinted.results[""] = [make_item(1, title="iPhone 13 Pro", price=100)]
    vinted.descriptions[1] = "Display kaputt, A1-Sperre"
    pipe.run_once()
    assert ai.calls == [] and notifier.hits == []
