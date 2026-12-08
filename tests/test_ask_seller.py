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


def test_good_answer_goes_to_telegram_without_more_messages(env, store, cfg):
    pipe, notifier, ai, _ = setup(env, store, cfg, [unclear(), unclear(), unclear()])
    ai.answers = [ai_answer(modell_key="Laptop", cpu="Intel Core i5-1135G7", cpu_kerne=4)]
    pipe.messenger.answers[1] = ["Ist ein i5-1135G7"]
    assert pipe.check_seller_answers() == 1
    assert len(pipe.messenger.sent) == 1  # only the question, no further message
    text = notifier.hits[0]
    assert "💬 Antwort von Anna: „Ist ein i5-1135G7“" in text
    assert store.get("wh_ask:1") is None


def test_bad_answer_sends_no_interest(env, store, cfg):
    pipe, notifier, ai, _ = setup(env, store, cfg, [unclear(), unclear(), unclear()])
    ai.answers = [ai_answer(modell_key="Laptop", cpu="Intel Celeron N4020", cpu_kerne=2)]
    pipe.messenger.answers[1] = ["Celeron N4020"]
    assert pipe.check_seller_answers() == 1
    assert notifier.hits == []
    assert pipe.messenger.sent[-1][1].startswith("Ah okay, vielen dank für die Antwort")


def test_vague_answer_goes_to_telegram_with_a_hint(env, store, cfg):
    pipe, notifier, ai, _ = setup(env, store, cfg, [unclear(), unclear(), unclear()])
    ai.answers = [unclear()]
    pipe.messenger.answers[1] = ["weiß ich nicht genau"]
    pipe.check_seller_answers()
    assert "❓ Antwort unklar – bitte selbst nachfragen" in notifier.hits[0]
    assert len(pipe.messenger.sent) == 1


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
