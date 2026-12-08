from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from flip_scout.geo import distance_km, plz_from_text
from flip_scout.kleinanzeigen import (
    KleinanzeigenClient,
    KleinanzeigenError,
    apply_item_page,
    parse_price,
    parse_search_page,
)
from flip_scout.vinted import Item

from .conftest import FakeAI, ai_answer, make_item

NOW = datetime(2026, 12, 7, 17, 0, tzinfo=ZoneInfo("Europe/Berlin"))


def article(ad_id, title, price, place, when="Heute, 16:33", pro=False, short="Kurztext"):
    time_span = f'<div><span class="x">{when}</span></div>' if when else ""
    shop = '<div><a href="/pro/shop" title="Zum shop">PRO</a></div>' if pro else ""
    return (
        f'<li><article class="flex" data-adid="{ad_id}" data-href="/s-anzeige/x/{ad_id}-278-1">'
        '<div><script type="application/ld+json">{"title":"t","contentUrl":'
        f'"https://img.kleinanzeigen.de/api/v1/prod-ads/images/aa/{ad_id}?rule=$_59.AUTO"'
        '}</script></div><div><div><div><span class="y">'
        f"{place}</span></div>{time_span}</div><div><h3>"
        f'<a href="/s-anzeige/x/{ad_id}-278-1" name="{ad_id}">{title}</a></h3>'
        f'<p class="z">{short}</p><div><p class="p">{price}</p></div></div>{shop}</div>'
        "</article></li>"
    )


PAGE = "<html>" + "".join(
    [
        article(1, "MacBook Air M1 8/256", "450 € VB", "38118 Braunschweig"),
        article(2, "MacBook Pro M2", "800 €", "38440 Wolfsburg", when="Gestern, 09:05"),
        article(3, "MacBook Air M1", "300 €", "80331 München"),
        article(4, "MacBook Shop", "1.199 €", "30451 Linden-Limmer", when="", pro=True),
        article(5, "MacBook &amp; Hülle", "VB", "38100 Braunschweig", short="Zu&nbsp;verkaufen"),
    ]
)


def test_parse_search_page():
    items = parse_search_page(PAGE, NOW)
    assert [i.id for i in items] == [1, 2, 3, 4, 5]
    a, b, _, top, vb = items
    assert (a.title, a.price, a.location, a.source) == (
        "MacBook Air M1 8/256",
        450,
        "38118 Braunschweig",
        "kleinanzeigen",
    )
    assert a.url == "https://www.kleinanzeigen.de/s-anzeige/x/1-278-1"
    assert a.created_ts == datetime(2026, 12, 7, 16, 33, tzinfo=NOW.tzinfo).timestamp()
    assert b.created_ts == datetime(2026, 12, 6, 9, 5, tzinfo=NOW.tzinfo).timestamp()
    assert a.photo_urls[0].endswith("/1?rule=$_59.AUTO") and a.description == "Kurztext"
    assert top.promoted and top.private is False  # top ad without time, shop
    assert vb.price == 0 and vb.title == "MacBook & Hülle"


def test_prices():
    assert parse_price("1.199 €") == 1199
    assert parse_price("280 € VB") == 280
    assert parse_price("12,50 €") == 12.5
    assert parse_price("Zu verschenken") == 0


def test_geo():
    assert plz_from_text("38118 Braunschweig") == "38118"
    assert distance_km("38118", "38118") == 0
    assert 20 < distance_km("38118", "38440") < 35  # Wolfsburg
    assert distance_km("38118", "80331") > 400  # München
    assert distance_km("38118", "00000") is None


class Resp:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status
        self.content = text.encode()


class Session:
    def __init__(self, text):
        self.text = text
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        return Resp(self.text)


def test_client_filters_radius_and_words():
    session = Session(PAGE)
    c = KleinanzeigenClient(session=session, now=lambda: NOW)
    params = {"path": "s-notebooks/macbook/k0c278", "plz": "38118", "radius_km": "40"}
    assert [i.id for i in c.search("", params)] == [1, 2, 5]  # not München, not Hannover
    assert [i.id for i in c.search("pro", params)] == [2]
    assert session.urls == ["https://www.kleinanzeigen.de/s-notebooks/macbook/k0c278"]  # cached
    assert [i.id for i in c.search("", {"path": "s-notebooks/c278"})] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    "path",
    [
        "s-notebooks/braunschweig/macbook/k0c278l2441r40",
        "s-notebooks/preis:100:500/c278",
        "s-notebooks/sortierung:preis/c278",
    ],
)
def test_paths_excluded_by_robots_txt_are_refused(path):
    with pytest.raises(KleinanzeigenError):
        KleinanzeigenClient.search_url({"path": path})


def test_bot_protection_page_is_an_error():
    c = KleinanzeigenClient(session=Session("<html>Bitte bestätigen</html>"), now=lambda: NOW)
    with pytest.raises(KleinanzeigenError):
        c.search("", {"path": "s-notebooks/c278"})


ITEM_PAGE = (
    '<div class="galleryimage-element current"\n data-ix="0">\n'
    '<script type="application/ld+json">{"contentUrl":"https://img/a.JPG"}</script></div>'
    '<div class="galleryimage-element" data-ix="1"><script type="application/ld+json">'
    '{"contentUrl":"https://img/b.JPG"}</script></div>'
    '<p id="viewad-description-text" class="d">MacBook Air M1<br/>Akku 90 %</p>'
    '"ad_seller_type":"Private","ad_attributes":"model_s:macbook_air_m1|versand_s:t|ram_s:8gb"'
    '<div id="viewad-contact" itemprop="seller"><span class="userprofile-vip">'
    '<a href="/s-bestandsliste">Anna</a></span></div>'
)


def test_item_page():
    item = Item(id=1, title="MacBook", price=400, url="u", source="kleinanzeigen")
    apply_item_page(item, ITEM_PAGE)
    assert item.photo_urls == ["https://img/a.JPG", "https://img/b.JPG"]
    assert item.description.startswith("MacBook Air M1\nAkku 90 %")
    assert "model=macbook_air_m1, ram=8gb" in item.description and "versand" not in item.description
    assert item.private is True and item.seller_name == "Anna"


# --- pipeline -----------------------------------------------------------------


def ka_env(env, store, cfg):
    pipe, vinted, _, notifier = env(FakeAI(ai_answer(modell_key="iPhone 12")))
    pipe.kleinanzeigen = vinted  # the fake serves every source
    sid = store.add_search("KA", "iphone", [""], params={"path": "x"}, source="kleinanzeigen")
    return pipe, vinted, notifier, sid


def ka_item(n, price=50, private=True):
    item = make_item(n, price=price)
    item.source, item.private, item.location = "kleinanzeigen", private, "38118 Braunschweig"
    item.seller_name = "Anna"
    return item


def test_pipeline_reports_kleinanzeigen_and_skips_shops(env, store, cfg):
    pipe, vinted, notifier, sid = ka_env(env, store, cfg)
    pipe.run_once()  # remembers the stock
    vinted.results[""] = [ka_item(1), ka_item(2, private=False)]
    assert pipe.run_once().hits == 1
    text = notifier.hits[0]
    assert text.startswith("🟠 KLEINANZEIGEN") and "Anna (Privatperson) · 📍 38118" in text


def test_no_cheapest_scan_on_kleinanzeigen(env, store, cfg):
    pipe, _, notifier, sid = ka_env(env, store, cfg)
    pipe.report_cheapest(sid)
    assert "Sortieren nach Preis" in notifier.texts[0]


def test_kleinanzeigen_interval(env, store, cfg):
    pipe, _, _, sid = ka_env(env, store, cfg)
    cfg.settings.kleinanzeigen_interval_minutes = 5
    assert pipe.search_interval(cfg.profiles["iphone"], store.get_search(sid)) == 300
