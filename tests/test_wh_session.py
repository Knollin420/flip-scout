"""The bot keeps willhaben's renewed session cookies like a browser (owner 15.12.2026)."""

import json

from flip_scout.willhaben import WillhabenMessenger, parse_cookie


class Headers:
    def __init__(self, lines):
        self.lines = lines

    def get_list(self, name):
        return self.lines if name == "set-cookie" else []


class Resp:
    def __init__(self, set_cookies=(), status=200, data=None):
        self.headers = Headers(list(set_cookies))
        self.status_code, self.data, self.text = status, data or {"conversations": []}, ""

    def json(self):
        return self.data


class Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.sent = []

    def get(self, url, headers=None, timeout=None):
        self.sent.append(headers["Cookie"])
        return self.responses.pop(0)


ENV = "BBX_JSESSIONID=old; x-bbx-csrf-token=t; other=1"


def test_parse_cookie_later_name_counts():
    assert parse_cookie("a=1; BBX_JSESSIONID=x; BBX_JSESSIONID=y")["BBX_JSESSIONID"] == "y"


def test_renewed_session_is_used_and_kept(tmp_path):
    store = tmp_path / "wh.json"
    session = Session(
        Resp(["BBX_JSESSIONID=new; Path=/; HttpOnly", "other=; Max-Age=0"]),
        Resp(),
    )
    m = WillhabenMessenger(ENV, session=session, store=store)
    m.remember(ENV)
    m.conversations()
    m.conversations()
    assert "BBX_JSESSIONID=old" in session.sent[0]
    assert session.sent[1] == "BBX_JSESSIONID=new; x-bbx-csrf-token=t"  # renewed, 'other' gone
    assert oct(store.stat().st_mode & 0o777) == "0o600"

    # restart: the stored session counts, not the stale .env copy
    again = WillhabenMessenger(ENV, session=Session(Resp()), store=store)
    again.remember(ENV)
    assert again.jar["BBX_JSESSIONID"] == "new"


def test_new_env_cookie_wins(tmp_path):
    store = tmp_path / "wh.json"
    store.write_text(
        json.dumps({"env": WillhabenMessenger._fingerprint(ENV), "cookie": "BBX_JSESSIONID=x"})
    )
    fresh = "BBX_JSESSIONID=pasted; x-bbx-csrf-token=u"
    m = WillhabenMessenger(fresh, session=Session(Resp()), store=store)
    m.remember(fresh)
    assert m.jar["BBX_JSESSIONID"] == "pasted"
    again = WillhabenMessenger(fresh, session=Session(Resp()), store=store)
    assert again.jar["BBX_JSESSIONID"] == "pasted"  # linked to the new .env cookie now
