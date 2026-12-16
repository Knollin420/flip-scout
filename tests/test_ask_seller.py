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
        self.status = {}  # ad id -> willhaben ad status (default active)
        self.own_after = {}  # ad id -> True: the owner wrote in the chat himself
        self.deleted = []

    def send(self, ad_id, url, text):
        self.sent.append((ad_id, text))

    def conversations(self, limit=100):
        ads = {a for a, _ in self.sent} | set(self.answers)
        return [
            {
                "ad_info": {"id": a, "status": self.status.get(a, "active")},
                "conversation_id": str(a),
            }
            for a in ads
            if str(a) not in self.deleted
        ]

    def conversation_for(self, ad_id, conversations):
        return next((c for c in conversations if c["ad_info"]["id"] == ad_id), None)

    def delete_conversation(self, conversation_id):
        self.deleted.append(conversation_id)
        return True

    def messages(self, conversation_id, limit=20):
        ad = int(conversation_id)
        msgs = [
            {"is_mine": True, "created_at": f"2000-01-0{n + 1}T00:00:00Z", "text": t}
            for n, (a, t) in enumerate(self.sent)
            if a == ad
        ]
        msgs += [
            {"is_mine": False, "created_at": "2000-01-05T00:00:00Z", "text": t}
            for t in self.answers.get(ad, [])
        ]
        if self.own_after.get(ad):
            msgs.append({"is_mine": True, "created_at": "2999-01-01T00:00:00Z", "text": "Hi"})
        return msgs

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
    assert notifier.hits == [] and pipe.messenger.sent[-1][1].startswith("Ah okay")
    assert pipe.messenger.deleted == ["1"]  # chat closed (owner 10.12.)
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
            {  # willhaben's PayLivery card is not the seller's answer
                "text": "willhaben PayLivery - Online bezahlen",
                "type": "system_message",
                "is_mine": False,
                "created_at": "2026-12-08T09:30:00Z",
            },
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
    assert Session.urls[0].endswith("/webapi/chat-api/v1/conversations?limit=100&offset=0")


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


def test_sold_is_dropped_quietly(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    ai.answers = [reply(verfuegbar="nein")]
    pipe.messenger.answers[1] = ["leider schon verkauft"]
    pipe.check_seller_answers()
    assert notifier.hits == [] and len(pipe.messenger.sent) == 1


def test_answer_without_no_counts_as_yes(env, store, cfg):
    # owner 10.12.2026: any reply that does not decline means the price is okay
    pipe, notifier, ai = deal_env(env, store, cfg, price=115)
    ai.answers = [reply(verfuegbar="ja")]
    pipe.messenger.answers[1] = ["kannst morgen abholen, ich reserviere es dir"]
    assert pipe.check_seller_answers() == 1
    assert "Kein Nein zu deinem Vorschlag 90 €" in notifier.hits[0]
    assert store.get("wh_deal:1") is None


def test_deal_outcome_rules():
    from flip_scout.rules import deal_outcome

    assert deal_outcome("available", reply(verfuegbar="ja"), 80, None, 100) == ("melden", 80)
    assert deal_outcome("available", reply(gegen=120), 80, None, 100) == ("absagen", None)
    assert deal_outcome("offer", reply(akzeptiert="ja"), 115, 90, 100) == ("melden", 90)
    assert deal_outcome("offer", reply(akzeptiert="nein"), 115, 90, 100) == ("absagen", None)
    assert deal_outcome("offer", reply(verfuegbar="nein"), 115, 90, 100) == ("vorbei", None)
    assert deal_outcome("offer", reply(verfuegbar="ja"), 115, 90, 100) == ("melden", 90)
    assert deal_outcome("offer", reply(), 115, 90, 100) == ("melden", 90)
    assert deal_outcome("available", reply(), 80, None, 100) == ("melden", 80)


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
        ts = pipe.now() - 86400
        store.listing_upsert(
            {
                "source": "vinted",
                "ad_id": 1000 + n,
                "first_seen": ts,
                "last_seen": ts,
                "title": "RTX 3070",
                "price": p,
                "product": "RTX 3070",
                "ok": 1,
            }
        )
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


def test_every_checked_listing_is_in_the_one_price_model(env, store, cfg):
    pipe, _ = history_env(env, store, cfg, [], price=240)
    (row,) = store.listings(product="RTX 3070")
    assert (row["source"], row["price"], row["ok"], row["kind"]) == ("willhaben", 240, 1, "gpu")
    assert row["deal"] == "angefragt" and row["search"] == "GPU wh"
    again = make_item(1, price=240)
    again.source, again.private = "willhaben", True
    pipe.process(store.get_search(1), cfg.profiles["gpu"], again)
    assert len(store.listings(product="RTX 3070")) == 1  # same ad: once


def test_history_verdict():
    from flip_scout.rules import history_verdict

    ten = [180, 200, 210, 220, 230, 240, 245, 250, 255, 260]
    assert history_verdict(ten, 195, 10, 0.3) == "gut"
    assert history_verdict(ten, 210, 10, 0.3) == "gut"
    assert history_verdict(ten, 240, 10, 0.3) == "mittel"
    assert history_verdict(ten[:9], 240, 10, 0.3) == ""


# --- tidy inbox (owner 10.12.2026) -------------------------------------------------


def test_sold_deletes_the_chat_without_a_message(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    ai.answers = [reply(verfuegbar="nein")]
    pipe.messenger.answers[1] = ["schon weg"]
    pipe.check_seller_answers()
    assert len(pipe.messenger.sent) == 1 and pipe.messenger.deleted == ["1"]


def test_unanswered_question_chat_is_deleted_after_the_wait(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    clock = pipe.now()
    pipe.now = lambda: clock + 49 * 3600
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == ["1"] and len(pipe.messenger.sent) == 1


def reported(env, store, cfg, own=False, status="active"):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    ai.answers = [reply(verfuegbar="ja")]
    pipe.messenger.answers[1] = ["ja, gerne"]
    pipe.check_seller_answers()
    assert notifier.hits and store.get("wh_watch:1")
    pipe.messenger.own_after[1], pipe.messenger.status[1] = own, status
    clock = pipe.now()
    pipe.now = lambda: clock + 23 * 3600
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == [] and store.get("wh_watch:1")  # not yet 24 h
    pipe.now = lambda: clock + 25 * 3600
    pipe.check_seller_answers()
    return pipe


def test_reported_but_not_continued_gets_no_and_is_deleted(env, store, cfg):
    pipe = reported(env, store, cfg)
    assert pipe.messenger.sent[-1] == (1, "Ah okay, kein Interesse")
    assert pipe.messenger.deleted == ["1"] and store.get("wh_watch:1") is None


def test_reported_and_continued_is_checked_again_later(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    ai.answers = [reply(verfuegbar="ja")]
    pipe.messenger.answers[1] = ["ja, gerne"]
    pipe.check_seller_answers()
    pipe.messenger.own_after[1] = True
    ai.chat_answer = {"status": "offen", "grund": "Abholung nächste Woche ausgemacht"}
    clock = pipe.now()
    pipe.now = lambda: clock + 25 * 3600
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == [] and store.get("wh_watch:1")  # kept, watched on
    ai.chat_answer = {"status": "loeschen", "grund": "Käufer: doch kein Interesse"}
    pipe.now = lambda: clock + 40 * 3600
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == []  # checked at most once every 24 h
    pipe.now = lambda: clock + 50 * 3600
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == ["1"] and len(pipe.messenger.sent) == 1
    assert store.get("wh_watch:1") is None


def test_bought_is_kept_and_recorded(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    ai.answers = [reply(verfuegbar="ja")]
    pipe.messenger.answers[1] = ["ja, gerne"]
    pipe.check_seller_answers()
    pipe.messenger.own_after[1] = True
    ai.chat_answer = {"status": "gekauft", "grund": "Übergabe erledigt"}
    clock = pipe.now()
    pipe.now = lambda: clock + 25 * 3600
    pipe.check_seller_answers()
    (row,) = store.listings()
    assert row["chat"] == "gekauft" and pipe.messenger.deleted == []
    assert store.get("wh_watch:1") is None  # done


def test_reported_but_sold_meanwhile_is_deleted_without_a_message(env, store, cfg):
    pipe = reported(env, store, cfg, status="sold")
    assert pipe.messenger.deleted == ["1"] and len(pipe.messenger.sent) == 1


def test_delete_conversation_request():
    import json as _json

    from flip_scout.willhaben import WillhabenMessenger

    class Resp:
        status_code, text = 200, ""

    class Session:
        calls = []

        def delete(self, url, data=None, headers=None, timeout=None):
            Session.calls.append((url, _json.loads(data)))
            return Resp()

    m = WillhabenMessenger("x-bbx-csrf-token=t", session=Session())
    assert m.delete_conversation("abc") is True
    assert Session.calls == [
        ("https://www.willhaben.at/webapi/chat-api/v1/conversations", {"ids": ["abc"]})
    ]


def test_chat_with_an_agreement_is_kept(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    ai.answers = [reply(verfuegbar="ja")]
    pipe.messenger.answers[1] = ["Ja, ich reserviere es dir bis nächsten Samstag"]
    pipe.check_seller_answers()
    ai.chat_answer = {"status": "offen", "grund": "Reservierung bis Samstag vereinbart"}
    clock = pipe.now()
    pipe.now = lambda: clock + 25 * 3600
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == [] and len(pipe.messenger.sent) == 1  # no "kein Interesse"
    assert "reserviere es dir" in ai.chats[0] and "Käufer (Programm):" in ai.chats[0]
    (row,) = store.listings()
    assert row["chat"] == "behalten" and "Reservierung" in row["chat_reason"]


def test_ai_reads_fixed_price_no_proposal(env, store, cfg):
    s = cfg.settings
    s.willhaben_auto_message, s.willhaben_max_messages_per_day = True, 5
    s.willhaben_price_factor = 1.2
    s.willhaben_message = "Hallo {name},\nnoch verfügbar?\nvg"
    s.willhaben_message_offer = "Hallo {name},\nwären {limit} okay?\nvg"
    cfg.profiles["lap"] = Profile(
        key="lap", label="Laptop", ai_check="x", photo_check=False, max_prices={"Laptop": 100}
    )
    ai = FakeAI(ai_answer(modell_key="Laptop", passt="ja", verhandelbar="nein"))
    pipe, vinted, _, notifier = env(ai)
    pipe.willhaben, pipe.messenger = vinted, Messenger()
    store.add_search("Laptop wh", "lap", [""], source="willhaben")
    pipe.run_once()
    item = make_item(
        1, title="Laptop", price=115, description="Der Preis bleibt so, bitte nicht fragen"
    )
    item.source, item.private, item.seller_name = "willhaben", True, "Anna"
    vinted.results[""] = [item]
    pipe.run_once()
    assert pipe.messenger.sent == [] and notifier.hits == []  # above the limit + fixed: out
    assert "laut KI nicht verhandelbar" in store.listings()[0]["reason"]


def test_same_text_never_twice_to_the_same_listing(env, store, cfg):
    pipe, notifier, ai = deal_env(env, store, cfg, price=80)
    assert pipe._wh_send(1, "u", "Hallo Anna,\nnoch verfügbar?\nvg") is True
    assert len(pipe.messenger.sent) == 1  # was already sent by the deal: not again


def test_deal_is_dropped_when_the_ad_is_gone(env, store, cfg):
    # owner 11.12.2026: ad deleted or sold without an answer -> do not wait 48 h
    pipe, notifier, ai = deal_env(env, store, cfg, price=115)
    assert store.get("wh_deal:1")
    pipe.check_seller_answers()
    assert store.get("wh_deal:1")  # still active: keep waiting
    pipe.messenger.status[1] = "deleted"
    pipe.check_seller_answers()
    assert store.get("wh_deal:1") is None and pipe.messenger.deleted == ["1"]
    assert len(pipe.messenger.sent) == 1 and notifier.hits == []  # no message, no report
    assert ai.chats == []  # only the bot's own message: deleted without asking the AI


# --- after our no the chat is still watched (owner 16.12.2026) --------------------


def declined(env, store, cfg, **messenger):
    pipe, notifier, ai = deal_env(env, store, cfg, price=115)
    for k, v in messenger.items():
        getattr(pipe.messenger, k)[1] = v
    ai.answers = [reply(akzeptiert="nein", gegen=110)]
    pipe.messenger.answers[1] = ["nicht unter 110"]
    pipe.check_seller_answers()
    return pipe, notifier, ai


def time_passes(store, hours=49):
    import json

    deal = json.loads(store.get("wh_deal:1"))
    deal["asked_ts"] -= hours * 3600
    store.set("wh_deal:1", json.dumps(deal))


def test_declined_or_counter_above_limit_says_no_and_keeps_watching(env, store, cfg):
    pipe, notifier, ai = declined(env, store, cfg)
    assert notifier.hits == [] and pipe.messenger.sent[-1] == (1, "Ah okay, kein Interesse")
    assert '"after_no": true' in store.get("wh_deal:1") and pipe.messenger.deleted == []


def test_seller_gives_in_after_our_no_is_reported(env, store, cfg):
    pipe, notifier, ai = declined(env, store, cfg)
    ai.answers = [reply(akzeptiert="ja")]
    pipe.messenger.answers[1] = ["okay easy, doch 90"]
    assert pipe.check_seller_answers() == 1
    assert "Verkäufer lenkt nach deiner Absage ein: 90 €" in notifier.hits[0]
    assert store.get("wh_deal:1") is None


def test_friendly_goodbye_after_our_no_is_not_reported(env, store, cfg):
    pipe, notifier, ai = declined(env, store, cfg)
    ai.answers = [reply()]  # "schade, trotzdem danke": no clear yes
    pipe.messenger.answers[1] = ["schade, trotzdem danke"]
    pipe.check_seller_answers()
    assert notifier.hits == [] and store.get("wh_deal:1")


def test_chat_is_deleted_when_nothing_follows_the_no(env, store, cfg):
    pipe, notifier, ai = declined(env, store, cfg)
    pipe.messenger.answers[1] = []
    time_passes(store)
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == ["1"] and notifier.hits == []
    assert len([t for _, t in pipe.messenger.sent if "kein Interesse" in t]) == 1
    (row,) = store.listings()
    assert row["chat"] == "gelöscht" and row["chat_reason"].startswith("Verkäufer lehnt ab")


def test_owner_wrote_himself_no_bot_no_and_ai_decides_later(env, store, cfg):
    pipe, notifier, ai = declined(env, store, cfg, own_after=True)
    assert len(pipe.messenger.sent) == 1  # only the first question, no bot "no"
    ai.chat_answer = {"status": "offen", "grund": "Käufer verhandelt selbst"}
    pipe.messenger.answers[1] = []
    time_passes(store)
    pipe.check_seller_answers()
    assert "Käufer (selbst): Hi" in ai.chats[-1] and pipe.messenger.deleted == []


def test_owner_said_no_himself_chat_is_deleted_later(env, store, cfg):
    pipe, notifier, ai = declined(env, store, cfg, own_after=True)
    ai.chat_answer = {"status": "loeschen", "grund": "Käufer hat selbst abgesagt"}
    pipe.messenger.answers[1] = []
    time_passes(store)
    pipe.check_seller_answers()
    assert pipe.messenger.deleted == ["1"] and len(pipe.messenger.sent) == 1
