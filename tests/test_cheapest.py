import queue
import threading

from flip_scout.__main__ import wait_for_jobs

from .conftest import FakeAI, ai_answer, make_item


def setup(env, store, answers):
    pipe, vinted, ai, notifier = env(FakeAI(*answers))
    sid = store.add_search("iPhone", "iphone", ["a", "b"])
    store.update_search(sid, active=False)  # works for paused searches too
    return pipe, vinted, ai, notifier, sid


def test_cheapest_first_and_only_fitting(env, store):
    no = ai_answer(passt="nein")
    yes = ai_answer(modell_key="iPhone 12")
    # sorted by price: 30 (AI: no), 40, 50, 60 -> 40, 50, 60 are hits (one AI answer each)
    pipe, vinted, ai, notifier, sid = setup(env, store, [no, yes])
    vinted.results["a"] = [make_item(1, price=60), make_item(2, price=30)]
    vinted.results["b"] = [make_item(3, price=50), make_item(4, price=40), make_item(2, price=30)]
    result = pipe.report_cheapest(sid)
    assert vinted.options["order"] == "price_low_to_high"
    assert [i.id for i, _ in result.hits] == [4, 3, 1]
    assert result.listings == 4 and result.checked == 4  # item 2 only once
    assert "die 3 günstigsten" in notifier.texts[0]
    assert notifier.hits[0].startswith("💰 Platz 1\n") and "items/4" in notifier.hits[0]
    assert store.stats(pipe.today).get("hits", 0) == 0  # not counted as normal hits
    assert not store.is_seen(sid, 4)  # later new listings are not affected


def test_cheapest_stops_at_ai_limit(env, store):
    pipe, vinted, ai, notifier, sid = setup(env, store, [ai_answer(passt="nein")])
    vinted.results["a"] = [make_item(n, price=10 + n) for n in range(1, 20)]
    result = pipe.find_cheapest(sid, max_ai=4)
    assert result.stopped_early and result.hits == [] and result.ai_calls == 4
    pipe.report_cheapest(sid)
    assert "kein passendes Angebot" in notifier.texts[-1]


def test_cheapest_on_willhaben_with_price_factor(env, store, cfg):
    from flip_scout.config import Settings

    cfg.settings.willhaben_price_factor = 1.2
    pipe, _, ai, notifier, _ = setup(env, store, [ai_answer(modell_key="iPhone 12")])

    class WH:
        calls = []

        def search_by_price(self, term, params, max_pages, price_to, sleep):
            WH.calls.append((term, params, max_pages, price_to))
            items = [make_item(n, price=p, age_min=9000) for n, p in ((1, 40), (2, 100), (3, 105))]
            for i in items:
                i.source, i.private = "willhaben", True
            return items

        def load_details(self, item):
            pass

        def download_photo(self, url):
            return None

    pipe.willhaben = WH()
    wid = store.add_search("wh", "iphone", [""], params={"path": "x"}, source="willhaben")
    result = pipe.report_cheapest(wid)
    assert WH.calls == [("", {"path": "x"}, Settings().willhaben_cheapest_pages, 216)]  # 180 × 1.2
    assert [i.id for i, _ in result.hits] == [1, 2, 3]  # 105 <= 90 € × 1.2
    assert "Über deinem Limit von 90 €" in notifier.hits[2]
    assert notifier.hits[0].startswith("💰 Platz 1")


def test_willhaben_pages_by_price_and_stops_above_the_limit():
    import json

    from flip_scout.willhaben import WillhabenClient

    def page(prices):
        ads = [
            {
                "id": str(p * 1000 + n),
                "attributes": {
                    "attribute": [
                        {"name": "ADID", "values": [str(p * 1000 + n)]},
                        {"name": "HEADING", "values": [f"OLED Monitor {n}"]},
                        {"name": "PRICE", "values": [str(p)]},
                    ]
                },
            }
            for n, p in enumerate(prices)
        ]
        data = {
            "props": {"pageProps": {"searchResult": {"advertSummaryList": {"advertSummary": ads}}}}
        }
        return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'

    pages = {1: page([10] * 100), 2: page([150] * 100), 3: page([300] * 100), 4: page([400] * 5)}
    urls = []

    class Resp:
        status_code = 200

        def __init__(self, text):
            self.text = text

    class Session:
        def get(self, url, timeout=None):
            urls.append(url)
            n = int(url.split("page=")[1]) if "page=" in url else 1
            return Resp(pages[n])

    c = WillhabenClient(session=Session())
    found = c.search_by_price("oled", {"path": "m-5849"}, max_pages=40, price_to=200)
    assert len(urls) == 3  # page 3 already costs more than 200 €: no page 4
    assert "sort=3" in urls[0] and "rows=100" in urls[0] and "page=" not in urls[0]
    assert urls[1].endswith("&page=2") and len(found) == 300


def test_normal_runs_still_report_after_a_scan(env, store):
    pipe, vinted, _, notifier, sid = setup(env, store, [ai_answer(modell_key="iPhone 12")])
    vinted.results["a"] = [make_item(1, price=50)]
    pipe.find_cheapest(sid)
    assert pipe._collect is None
    store.update_search(sid, active=True)
    pipe.run_once()  # first run remembers the stock
    vinted.results["a"].append(make_item(5, price=50))
    assert pipe.run_once().hits == 1 and len(notifier.hits) == 1


def test_wait_for_jobs_runs_requests_while_waiting():
    jobs, done = queue.Queue(), []
    jobs.put(7)
    wait_for_jobs(threading.Event(), jobs, 0.3, done.append, poll=0.05)
    assert done == [7]


def test_menu_button_queues_scan(cfg, store):
    from flip_scout.bot import TelegramBot

    class API:
        def __init__(self):
            self.calls = []

        def call(self, method, params=None, **kw):
            self.calls.append((method, params))

    jobs = queue.Queue()
    bot = TelegramBot(cfg, store, API(), "1", jobs=jobs)
    sid = store.add_search("Steckdosen", "standard", ["wlan"])
    _, buttons = bot.search_view(sid)
    assert any(b["callback_data"] == f"ch:{sid}" for row in buttons for b in row)
    assert bot.on_callback(f"ch:{sid}", None) == "Suche läuft"
    assert jobs.get_nowait() == sid


def test_units_in_title():
    from flip_scout.config import Profile
    from flip_scout.rules import units_problem

    p = Profile(key="sp", min_units=3)
    assert units_problem(p, "2er Set Tapo P110")
    assert units_problem(p, "Prise connectée x2")
    assert units_problem(p, "Lot de 2 prises Shelly")
    assert units_problem(p, "1x Shelly Plug S")
    assert not units_problem(p, "4er-Set Tapo P110")
    assert not units_problem(p, "2x 4er Pack Tapo")  # several counts: the AI decides
    assert not units_problem(p, "WOOX Smart WLAN Steckdose 16A 3500W")  # no count
    assert not units_problem(Profile(key="x"), "2er Set")  # option off


def test_min_units_decision():
    from flip_scout.config import Profile
    from flip_scout.rules import decide
    from flip_scout.store import Search

    p = Profile(key="sp", min_units=3, ai_check="x")
    s = Search(1, "S")
    assert decide(p, s, 10, ai_answer(stueckzahl=4), final=True).notify
    assert not decide(p, s, 3, ai_answer(stueckzahl=1), final=False).notify
    assert decide(p, s, 10, ai_answer(stueckzahl=0), final=False).notify  # photos count
    assert decide(p, s, 10, ai_answer(stueckzahl=0), final=True).reason == "Stückzahl unklar"


def test_schema_and_message_show_units(env, store, cfg):
    from flip_scout.ai import build_schema, build_system

    p = cfg.profiles["iphone"]
    p.min_units = 3
    assert "stueckzahl" in build_schema(p)["required"] and "stueckzahl" in build_system(p)
    pipe, vinted, _, notifier, sid = setup(
        env, store, [ai_answer(modell_key="iPhone 12", stueckzahl=4)]
    )
    vinted.results["a"] = [make_item(1, price=20)]
    pipe.report_cheapest(sid)
    assert "📦 4 Stück · 5.00 € pro Stück" in notifier.hits[0]


def test_units_must_be_in_title():
    from flip_scout.config import Profile
    from flip_scout.rules import units_problem

    p = Profile(key="sp", min_units=3, min_units_in_title=True)
    assert units_problem(p, "Tapo P100 WLAN Steckdose") == "keine Stückzahl/kein Set im Titel"
    assert not units_problem(p, "Lot prises connectées Tapo")
    assert not units_problem(p, "Tapo P100 4er")
    assert units_problem(p, "Tapo P100 2 pack")


def test_cheapest_reads_several_pages(env, store, cfg):
    cfg.profiles["iphone"].cheapest_pages = 3
    pipe, vinted, _, _, sid = setup(env, store, [ai_answer(passt="nein")])
    vinted.results["a"] = [make_item(n, price=10) for n in range(96)]
    pipe.find_cheapest(sid, max_ai=1)
    assert len(vinted.calls) == 3 + 1  # term a: 3 full pages, term b: 1 (empty) page


def test_required_words_filter_the_list_for_free(env, store, cfg):
    cfg.profiles["iphone"].require_any = ["oled"]
    pipe, vinted, _, _, sid = setup(env, store, [ai_answer(modell_key="iPhone 12")])
    lcd = make_item(1, price=20, description="IPS Monitor")
    oled = make_item(2, price=50, description="OLED Monitor")
    unknown = make_item(3, price=60)  # no short text (Vinted): keep, checked on its page
    vinted.results["a"] = [lcd, oled, unknown]
    vinted.descriptions[3] = "OLED"
    result = pipe.find_cheapest(sid)
    assert result.listings == 3 and result.checked == 2
    assert [i.id for i, _ in result.hits] == [2, 3]
