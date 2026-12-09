import json

from flip_scout.config import Profile

from .conftest import FakeAI, ai_answer, make_item

PROFILE = Profile(
    key="lap",
    label="Laptop",
    cpu_check="laptop",
    full_photo_check=True,
    ask_seller=True,
    ai_check="Laptop",
    max_prices={"Laptop": 100},
)
QUESTION = "Hallo {name},\nkurze Frage:\n{fragen}\nvg"


class Messenger:
    def __init__(self):
        self.sent = []
        self.answers = {}  # ad id -> list of texts

    def send(self, ad_id, url, text):
        self.sent.append((ad_id, text))

    def conversations(self, limit=50):
        return [{"ad_info": {"id": a}, "conversation_id": str(a)} for a in self.answers]

    def replies(self, ad_id, since, conversations=None):
        return self.answers.get(ad_id, [])


def unclear(**kw):
    return ai_answer(modell_key="Laptop", cpu="", cpu_kerne=0, passt="unklar", **kw)


def setup(env, store, cfg, answers):
    s = cfg.settings
    s.willhaben_auto_message, s.willhaben_max_messages_per_day = True, 5
    s.willhaben_question = QUESTION
    s.willhaben_message = "Hallo {name},\nnoch verfügbar?\nvg"
    s.willhaben_questions = {"cpu": "Welcher Prozessor?", "ram": "DDR4 oder DDR5?"}
    s.willhaben_no_interest = (
        "Ah okay, vielen dank für die Antwort dann habe ich leider doch kein Interesse"
    )
    cfg.profiles["lap"] = PROFILE
    ai = FakeAI(*answers)
    pipe, vinted, _, notifier = env(ai)
    pipe.willhaben, pipe.messenger = vinted, Messenger()
    sid = store.add_search("Laptop wh", "lap", [""], source="willhaben")
    pipe.run_once()
    item = make_item(1, title="Lenovo Laptop", price=80, photos=6)
    item.source, item.private, item.seller_name = "willhaben", True, "Anna"
    vinted.results[""] = [item]
    pipe.run_once()
    return pipe, notifier, ai, sid


def test_unclear_laptop_asks_the_seller(env, store, cfg):
    pipe, notifier, ai, _ = setup(env, store, cfg, [unclear()])
    assert pipe.messenger.sent == [(1, "Hallo Anna,\nkurze Frage:\nWelcher Prozessor?\nvg")]
    ask = json.loads(store.get("wh_ask:1"))
    assert ask["topics"] == ["cpu"] and ask["item"]["seller_name"] == "Anna"
    assert notifier.hits == []  # nothing to Telegram yet
    assert pipe.check_seller_answers() == 0  # no answer yet: keeps waiting
    assert store.get("wh_ask:1")


def test_good_answer_starts_the_negotiation(env, store, cfg):
    pipe, notifier, ai, _ = setup(env, store, cfg, [unclear(), unclear(), unclear()])
    ai.answers = [ai_answer(modell_key="Laptop", cpu="Intel Core i5-1135G7", cpu_kerne=4)]
    pipe.messenger.answers[1] = ["Ist ein i5-1135G7"]
    assert pipe.check_seller_answers() == 1
    assert notifier.hits == []  # not yet: first the price / availability
    assert len(pipe.messenger.sent) == 2
    assert pipe.messenger.sent[1][1].startswith("Danke für die Antwort!")
    deal = json.loads(store.get("wh_deal:1"))
    assert deal["kind"] == "available" and "💬 Antwort von Anna" in deal["warnings"][0]


def test_vague_answer_is_not_reported(env, store, cfg):
    pipe, notifier, ai, _ = setup(env, store, cfg, [unclear(), unclear(), unclear()])
    ai.answers = [unclear()]
    pipe.messenger.answers[1] = ["weiß ich nicht genau, steht eh online"]
    pipe.check_seller_answers()
    assert notifier.hits == [] and len(pipe.messenger.sent) == 1
    assert store.get("wh_ask:1") is None


def test_no_answer_is_forgotten_after_the_wait(env, store, cfg):
    pipe, notifier, ai, _ = setup(env, store, cfg, [unclear()])
    clock = pipe.now()
    pipe.now = lambda: clock + 49 * 3600
    pipe.check_seller_answers()
    assert store.get("wh_ask:1") is None and notifier.hits == []


def test_no_question_when_messages_are_off_or_not_private(env, store, cfg):
    store.set("wh_auto_message", "0")
    pipe, *_ = setup(env, store, cfg, [unclear()])
    assert pipe.messenger.sent == [] and store.get("wh_ask:1") is None


def test_inbox_reading_finds_only_new_seller_messages():
    from flip_scout.willhaben import WillhabenMessenger

    class Resp:
        status_code = 200

        def __init__(self, data):
            self.data, self.text = data, ""

        def json(self):
            return self.data

    convs = {
        "conversations": [
            {"conversation_id": "c1", "ad_info": {"id": 7}, "updated_at": "2026-12-08T10:00:00Z"}
        ]
    }
    msgs = {
        "messages": [
            {"text": "Ja, i5-1135G7", "is_mine": False, "created_at": "2026-12-08T10:00:00Z"},
            {"text": "Welcher Prozessor?", "is_mine": True, "created_at": "2026-12-08T09:00:00Z"},
            {"text": "alte Nachricht", "is_mine": False, "created_at": "2026-12-01T09:00:00Z"},
        ]
    }

    class Session:
        urls = []

        def get(self, url, headers=None, timeout=None):
            Session.urls.append(url)
            return Resp(msgs if "/messages" in url else convs)

    m = WillhabenMessenger("x-bbx-csrf-token=t", session=Session())
    assert m.replies(7, "2026-12-08T09:00:00.000000Z") == ["Ja, i5-1135G7"]
    assert m.replies(8, "2026-12-08T09:00:00.000000Z") == []
    assert Session.urls[0].endswith("/webapi/chat-api/v1/conversations?limit=50&offset=0")


# --- negotiation (owner's rule 09.12.2026) -------------------------------------


def deal_env(env, store, cfg, price):
    s = cfg.settings
    s.willhaben_auto_message, s.willhaben_max_messages_per_day = True, 5
    s.willhaben_price_factor = 1.2
    s.willhaben_message = "Hallo {name},\nnoch verfügbar?\nvg"
    s.willhaben_message_offer = "Hallo {name},\nwären {limit} okay?\nvg"
    s.willhaben_no_interest = "Ah okay, kein Interesse"
    cfg.profiles["lap"] = Profile(
        key="lap", label="Laptop", ai_check="x", photo_check=False, max_prices={"Laptop": 100}
    )
    ai = FakeAI(ai_answer(modell_key="Laptop", passt="ja"))
    pipe, vinted, _, notifier = env(ai)
    pipe.willhaben, pipe.messenger = vinted, Messenger()
    store.add_search("Laptop wh", "lap", [""], source="willhaben")
    pipe.run_once()
    item = make_item(1, title="Laptop", price=price)
    item.source, item.private, item.seller_name = "willhaben", True, "Anna"
    vinted.results[""] = [item]
    pipe.run_once()
    return pipe, notifier, ai


def reply(verfuegbar="unklar", akzeptiert="unklar", gegen=0):
    return {
        "verfuegbar": verfuegbar,
        "preis_akzeptiert": akzeptiert,
        "gegenangebot_eur": gegen,
        "zusammenfassung": "x",
    }


def test_available_under_limit_is_reported(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    assert pipe.messenger.sent == [(1, "Hallo Anna,\nnoch verfügbar?\nvg")]
    ai.answers = [reply(verfuegbar="ja")]
    pipe.messenger.answers[1] = ["Ja, heute ab 18 Uhr"]
    assert pipe.check_seller_answers() == 1
    assert "🤝 Noch verfügbar zum Anzeigenpreis 80 €" in notifier.hits[0]
    assert "💬 Anna: „Ja, heute ab 18 Uhr“" in notifier.hits[0]


def test_accepted_proposal_is_reported(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=115)  # 115 -> -20 % = 92 -> 90
    assert pipe.messenger.sent[0][1] == "Hallo Anna,\nwären 90 € okay?\nvg"
    ai.answers = [reply(verfuegbar="ja", akzeptiert="ja")]
    pipe.messenger.answers[1] = ["passt, 90 ist ok"]
    pipe.check_seller_answers()
    assert "🤝 Verkäufer nimmt deinen Vorschlag an: 90 €" in notifier.hits[0]


def test_counter_offer_within_limit_is_reported(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=115)
    ai.answers = [reply(akzeptiert="nein", gegen=100)]
    pipe.messenger.answers[1] = ["100 und es gehört dir"]
    pipe.check_seller_answers()
    assert "🤝 Gegenangebot des Verkäufers: 100 € (dein Limit 100 €)" in notifier.hits[0]


def test_declined_or_counter_above_limit_is_not_reported(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=115)
    ai.answers = [reply(akzeptiert="nein", gegen=110)]
    pipe.messenger.answers[1] = ["nicht unter 110"]
    pipe.check_seller_answers()
    assert notifier.hits == [] and pipe.messenger.sent[-1] == (1, "Ah okay, kein Interesse")
    assert store.get("wh_deal:1") is None


def test_sold_is_dropped_quietly(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    ai.answers = [reply(verfuegbar="nein")]
    pipe.messenger.answers[1] = ["leider schon verkauft"]
    pipe.check_seller_answers()
    assert notifier.hits == [] and len(pipe.messenger.sent) == 1


def test_unclear_answer_waits_for_more(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=115)
    ai.answers = [reply(), reply(akzeptiert="ja")]
    pipe.messenger.answers[1] = ["wann könntest du kommen?"]
    assert pipe.check_seller_answers() == 0 and notifier.hits == []
    calls = len(ai.calls)
    pipe.check_seller_answers()  # same answer again: no new AI call
    assert len(ai.calls) == calls
    pipe.messenger.answers[1] = ["wann könntest du kommen?", "90 passt übrigens"]
    assert pipe.check_seller_answers() == 1 and "nimmt deinen Vorschlag an" in notifier.hits[0]


def test_deal_outcome_rules():
    from flip_scout.rules import deal_outcome

    assert deal_outcome("available", reply(verfuegbar="ja"), 80, None, 100) == ("melden", 80)
    assert deal_outcome("available", reply(gegen=120), 80, None, 100) == ("absagen", None)
    assert deal_outcome("offer", reply(akzeptiert="ja"), 115, 90, 100) == ("melden", 90)
    assert deal_outcome("offer", reply(akzeptiert="nein"), 115, 90, 100) == ("absagen", None)
    assert deal_outcome("offer", reply(verfuegbar="nein"), 115, 90, 100) == ("vorbei", None)
    assert deal_outcome("offer", reply(verfuegbar="ja"), 115, 90, 100) == ("warten", None)


# --- 30 % rule (owner 09.12.2026) ------------------------------------------------


def history_env(env, store, cfg, logged, price, history=True):
    pipe, notifier, ai = None, None, None
    s = cfg.settings
    s.willhaben_auto_message, s.willhaben_max_messages_per_day = True, 50
    s.willhaben_price_factor = 1.2
    s.willhaben_message = "Hallo {name},\nnoch verfügbar?\nvg"
    s.willhaben_message_offer = "Hallo {name},\nwären {limit} okay?\nvg"
    cfg.profiles["gpu"] = Profile(
        key="gpu",
        label="GPU",
        ai_check="x",
        photo_check=False,
        price_history=history,
        max_prices={"RTX 3070": 260},
    )
    ai = FakeAI(ai_answer(modell_key="RTX 3070", passt="ja"))
    pipe, vinted, _, notifier = env(ai)
    pipe.willhaben, pipe.messenger = vinted, Messenger()
    for n, p in enumerate(logged):
        store.price_log_add("vinted", 1000 + n, "gpu", "RTX 3070", p, pipe.now() - 86400)
    store.add_search("GPU wh", "gpu", [""], source="willhaben")
    pipe.run_once()
    item = make_item(1, title="RTX 3070", price=price)
    item.source, item.private, item.seller_name = "willhaben", True, "Anna"
    vinted.results[""] = [item]
    pipe.run_once()
    return pipe, notifier


FIFTEEN = [180, 190, 200, 205, 210, 220, 225, 230, 235, 240, 245, 250, 252, 255, 260]


def test_middle_price_gets_minus_ten_percent_and_is_reported_at_once(env, store, cfg):
    pipe, notifier = history_env(env, store, cfg, FIFTEEN, price=240)
    assert pipe.messenger.sent == [(1, "Hallo Anna,\nwären 215 € okay?\nvg")]  # 216 -> 215
    assert "💬 Vorschlag 215 € geschickt (−10 %)" in notifier.hits[0]
    assert store.get("wh_deal:1") is None  # no waiting for the answer


def test_cheap_price_asks_availability_and_waits(env, store, cfg):
    pipe, notifier = history_env(env, store, cfg, FIFTEEN, price=195)  # cheapest 30 % <= 205
    assert pipe.messenger.sent[0][1] == "Hallo Anna,\nnoch verfügbar?\nvg"
    assert notifier.hits == [] and store.get("wh_deal:1")


def test_fewer_than_fifteen_offers_keeps_the_old_flow(env, store, cfg):
    pipe, notifier = history_env(env, store, cfg, FIFTEEN[:14], price=240)
    assert pipe.messenger.sent[0][1] == "Hallo Anna,\nnoch verfügbar?\nvg"
    assert notifier.hits == []


def test_rule_off_for_profiles_without_price_history(env, store, cfg):
    pipe, notifier = history_env(env, store, cfg, FIFTEEN, price=240, history=False)
    assert pipe.messenger.sent[0][1] == "Hallo Anna,\nnoch verfügbar?\nvg"


def test_offers_under_the_limit_are_logged_once(env, store, cfg):
    pipe, _ = history_env(env, store, cfg, [], price=240)
    since = pipe.now() - 10
    assert store.price_log_prices("gpu", "RTX 3070", since) == [240]
    again = make_item(1, price=240)
    again.source, again.private = "willhaben", True
    pipe.process(store.get_search(1), cfg.profiles["gpu"], again)
    assert store.price_log_prices("gpu", "RTX 3070", since) == [240]  # same ad: once


def test_history_verdict():
    from flip_scout.rules import history_verdict

    ten = [180, 200, 210, 220, 230, 240, 245, 250, 255, 260]
    assert history_verdict(ten, 195, 10, 0.3) == "gut"
    assert history_verdict(ten, 210, 10, 0.3) == "gut"
    assert history_verdict(ten, 240, 10, 0.3) == "mittel"
    assert history_verdict(ten[:9], 240, 10, 0.3) == ""
