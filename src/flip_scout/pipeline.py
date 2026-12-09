"""One search run: fetch new listings and check each one in stages.

Stages per new listing (cheap first, AI only when needed):
  1. free filters on search data: age, reserved, price, exclude words in the title
  2. load the description (detail API, fallback: item page)
  3. exclude words in the description
  4. keywords (must_include / any_include) -> hit, AI only writes the briefing
  5. AI text check (profile has ai_check) -> 6. AI photo check -> script decides
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from .ai import AIChecker, AIResponse, AIRetryLater, AIUnavailable
from .config import Config, Profile
from .cpu import UNKNOWN as CPU_UNKNOWN
from .notify import Notifier, format_hit
from .rules import (
    RAM_UNKNOWN,
    UNKNOWN_PROBLEMS,
    Decision,
    capacity_problem,
    cpu_check_problem,
    cpu_variant_problem,
    deal_outcome,
    decide,
    find_phrase,
    find_word,
    fixed_price_word,
    history_verdict,
    keyword_hit,
    min_price,
    original_limit,
    price_limit,
    ram_from_text,
    ram_kind,
    seller_problem,
    size_problem,
    title_cpu_problem,
    title_model,
    title_problem,
    units_problem,
)
from .store import Search, Store
from .vinted import Item, VintedClient, VintedError
from .willhaben import WillhabenLoginExpired, haggle_offer, message_text, question_text

log = logging.getLogger(__name__)

SOURCE_NAMES = {"vinted": "Vinted", "willhaben": "willhaben", "kleinanzeigen": "Kleinanzeigen"}


class RetryItem(Exception):
    """Check this item again in the next run (forget it in 'seen')."""


@dataclass
class RunResult:
    requests_ok: int = 0
    requests_failed: int = 0
    new_items: int = 0
    hits: int = 0

    @property
    def failed(self) -> bool:
        return self.requests_failed > 0 and self.requests_ok == 0


@dataclass
class CheapestResult:
    search: Search | None = None
    error: str = ""
    requests_ok: int = 0
    listings: int = 0  # offers found in the price-sorted search
    checked: int = 0  # offers that went through the check stages
    ai_calls: int = 0
    stopped_early: bool = False  # page or AI limit reached before enough hits
    hits: list[tuple[Item, str]] = field(default_factory=list)


class Pipeline:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        vinted: VintedClient,
        ai: AIChecker | None,
        notifier: Notifier,
        sleep=time.sleep,
        now=time.time,
        rand=random.uniform,
        willhaben=None,
        messenger=None,
        kleinanzeigen=None,
    ):
        self.cfg = cfg
        self.store = store
        self.vinted = vinted
        self.willhaben = willhaben  # WillhabenClient or None
        self.kleinanzeigen = kleinanzeigen  # KleinanzeigenClient or None
        self.messenger = messenger  # WillhabenMessenger or None (automatic messages)
        self.market = None  # MarketLogger or None (willhaben hardware market log)
        self.ai = ai
        self.notifier = notifier
        self.sleep = sleep
        self.now = now
        self.rand = rand
        self.last_searched: dict[int, float] = {}  # search id -> time of last search
        self._collect: list[tuple[Item, str]] | None = None  # cheapest scan: hits go here

    # --- helpers ----------------------------------------------------------

    @property
    def today(self) -> str:
        return self.cfg.settings.day(self.now())

    def _count(self, key: str, amount: float = 1) -> None:
        self.store.incr(self.today, key, amount)

    def ai_budget_left(self) -> bool:
        if self.ai is None:
            return False
        used = self.store.stats(self.today).get("ai_calls", 0)
        return used < self.cfg.ai.max_checks_per_day

    def _pause(self, bounds: tuple[float, float]) -> None:
        self.sleep(self.rand(*bounds))

    def _still_active(self, search_id: int) -> bool:
        current = self.store.get_search(search_id)
        return current is not None and current.active

    # --- run --------------------------------------------------------------

    def source_paused(self, source: str) -> bool:
        """Vinted night pause (vinted_pause_hours, local time)."""
        hours = self.cfg.settings.vinted_pause_hours
        if source != "vinted" or len(hours) != 2:
            return False
        start, end = hours
        hour = self.cfg.settings.local_time(self.now()).hour
        return start <= hour < end if start <= end else (hour >= start or hour < end)

    def reseed_after_pause(self) -> bool:
        """Vinted no longer sends upload times, so after a long pause everything uploaded
        meanwhile would look new. After a pause longer than max_age_minutes the searches of
        that source only remember the current listings again (like a first run)."""
        active = self.store.list_searches(active_only=True)
        reseeded = False
        for source in sorted({s.source for s in active}):
            if self.source_paused(source):
                continue  # still pausing: nothing to remember yet
            last = self.store.get(f"last_search_ts:{source}") or self.store.get("last_search_ts")
            if not last:
                continue
            pause = self.now() - float(last)
            if pause <= self.cfg.settings.max_age_minutes * 60:
                continue
            for search in self.store.list_searches():
                if search.source == source:
                    self.store.reset_seeding(search.id)
            # count the pause as over, so the next run does not reseed again
            self.store.set(f"last_search_ts:{source}", str(self.now()))
            log.info(
                "%s: Pause von %.0f min – merke mir zuerst nur den aktuellen Stand",
                source,
                pause / 60,
            )
            reseeded = True
        return reseeded

    def search_interval(self, profile: Profile, search: Search | None = None) -> float:
        """Seconds between two runs of a search with this profile."""
        if search is not None and search.source == "willhaben":
            return 60 * self.cfg.settings.willhaben_interval_minutes
        if search is not None and search.source == "kleinanzeigen":
            return 60 * self.cfg.settings.kleinanzeigen_interval_minutes
        return 60 * (profile.interval_minutes or self.cfg.settings.interval_minutes)

    def is_due(self, search: Search, profile: Profile) -> bool:
        last = self.last_searched.get(search.id)
        if last is None:
            return True
        half_tick = 30 * self.cfg.tick_minutes()  # tolerate the loop's own jitter
        return self.now() - last >= self.search_interval(profile, search) - half_tick

    def client_for(self, source: str):
        return {"willhaben": self.willhaben, "kleinanzeigen": self.kleinanzeigen}.get(
            source, self.vinted
        )

    def source_view(self, profile: Profile, search: Search) -> tuple[Profile, Search]:
        """willhaben: all price limits raised by willhaben_price_factor (e.g. +20 %)."""
        factor = self.cfg.settings.willhaben_price_factor
        if search.source != "willhaben" or factor == 1:
            return profile, search
        scaled = {k: round(v * factor, 2) for k, v in profile.max_prices.items()}
        top = search.max_price * factor if search.max_price is not None else None
        return replace(profile, max_prices=scaled), replace(search, max_price=top)

    def run_once(self, only_due: bool = False) -> RunResult:
        """One pass over the active searches. only_due=True skips searches whose own
        interval has not passed yet (used by the main loop)."""
        result = RunResult()
        ok_sources: set[str] = set()
        self.reseed_after_pause()
        first_request = True
        for search in self.store.list_searches(active_only=True):
            profile = self.cfg.profile(search.profile)
            if only_due and not self.is_due(search, profile):
                continue
            if self.source_paused(search.source):
                continue  # e.g. Vinted at night
            client = self.client_for(search.source)
            if client is None:
                continue  # willhaben not set up
            self.last_searched[search.id] = self.now()
            original = (profile, search)
            profile, search = self.source_view(profile, search)
            price_from = min_price(profile, search, self.cfg.settings.min_price_everywhere)
            candidates: list[Item] = []
            for term in search.terms:
                if not self._still_active(search.id):
                    break
                if not first_request:
                    self._pause(self.cfg.settings.pause_between_searches)
                first_request = False
                try:
                    items = client.search(
                        term,
                        search.params,
                        price_from=price_from,
                        price_to=price_limit(profile, search),
                    )
                except VintedError as exc:
                    result.requests_failed += 1
                    log.warning("[%s] Suche %r fehlgeschlagen: %s", search.name, term, exc)
                    continue
                except Exception:
                    result.requests_failed += 1
                    log.exception("[%s] Unerwarteter Fehler bei Suche %r", search.name, term)
                    continue
                result.requests_ok += 1
                ok_sources.add(search.source)

                if not self.store.is_seeded(search.id, term):
                    for item in items:
                        self.store.mark_seen(search.id, item.id)
                    self.store.mark_seeded(search.id, term)
                    log.info(
                        "[%s] %r: erster Lauf – %d bestehende Anzeigen gemerkt",
                        search.name,
                        term or "(Filter)",
                        len(items),
                    )
                    continue

                for item in items:
                    if not self.store.is_seen(search.id, item.id):
                        self.store.mark_seen(search.id, item.id)
                        if search.source == "willhaben" and self.store.seen_by_sibling(
                            search, item.id
                        ):
                            continue  # already checked by the twin search (no double work)
                        candidates.append(item)

            for n, item in enumerate(candidates):
                # Paused or deleted via Telegram while this run is busy: stop right away.
                # The remaining listings stay "seen", so they are not reported later either.
                if not self._still_active(search.id):
                    log.info(
                        "[%s] pausiert/gelöscht – %d weitere Anzeigen übersprungen",
                        search.name,
                        len(candidates) - n,
                    )
                    break
                result.new_items += 1
                try:
                    if self.process(search, profile, item, original):
                        result.hits += 1
                except RetryItem as exc:
                    log.info("[%s] %s: später erneut (%s)", search.name, item.id, exc)
                    self.store.unmark_seen(search.id, item.id)
                except Exception:
                    log.exception("[%s] Fehler bei Anzeige %s", search.name, item.id)
        for source in ok_sources:
            self.store.set(f"last_search_ts:{source}", str(self.now()))
        if result.requests_ok:
            self.store.set("last_search_ts", str(self.now()))
        return result

    # --- one listing ------------------------------------------------------

    def _skip(self, search: Search, item: Item, reason: str) -> bool:
        log.info("[%s] ✗ %s (%.0f €) – %s", search.name, item.title[:60], item.price, reason)
        return False

    def process(
        self, search: Search, profile: Profile, item: Item, original: tuple | None = None
    ) -> bool:
        """Checks one new listing. Returns True when a hit was delivered.
        original: (profile, search) before willhaben's price factor, for the message."""
        self._count("checked")
        s = self.cfg.settings
        self._original = original or (profile, search)

        # 1. free filters
        age = item.age_minutes(self.now())
        # the cheapest scan wants every current offer, however old
        if age is not None and age > s.max_age_minutes and self._collect is None:
            return self._skip(search, item, f"zu alt ({age:.0f} min)")
        if item.reserved or item.closed:
            return self._skip(search, item, "reserviert/verkauft")
        if item.promoted and self._collect is None:  # the cheapest scan wants every offer
            return self._skip(search, item, "beworbene (hochgeschobene) Anzeige")
        if item.private is False and (
            (item.source == "willhaben" and s.willhaben_private_only)
            or (item.source == "kleinanzeigen" and s.kleinanzeigen_private_only)
        ):
            return self._skip(search, item, "Händleranzeige")
        lowest = min_price(profile, search, s.min_price_everywhere)
        if lowest is not None and item.price < lowest:
            return self._skip(search, item, f"unter Mindestpreis {lowest:g} €")
        max_price = price_limit(profile, search)
        if max_price is not None and item.price > max_price:
            return self._skip(search, item, f"über Höchstpreis {max_price:.0f} €")
        word = find_word(item.title, profile.exclude + profile.exclude_desc + s.exclude_everywhere)
        if word:
            return self._skip(search, item, f"Ausschlusswort im Titel: {word!r}")
        if item.source == "vinted" and (word := find_phrase(item.title, s.vinted_exclude_words)):
            return self._skip(search, item, f"Zahlung außerhalb von Vinted: {word!r}")
        problem = (
            title_problem(profile, item.title, item.price)
            or size_problem(profile, item.size)
            or units_problem(profile, item.title)
            or title_cpu_problem(profile, item.title)
            or capacity_problem(profile, item.title)
        )
        if problem:
            return self._skip(search, item, problem)

        # 2. + 3. description
        self._pause(s.pause_between_details)
        self.client_for(item.source).load_details(item)
        self._count("details")
        word = find_word(item.description, profile.exclude_desc + s.exclude_everywhere)
        if word:
            return self._skip(search, item, f"Ausschlusswort in Beschreibung: {word!r}")
        if item.source == "vinted" and (
            word := find_phrase(item.description, s.vinted_exclude_words)
        ):
            return self._skip(search, item, f"Zahlung außerhalb von Vinted: {word!r}")

        problem = seller_problem(item, s.no_feedback_max_price, profile.min_seller_feedback)
        if problem:
            return self._skip(search, item, problem)

        full_text = f"{item.title}\n{item.description}"
        if profile.cpu_check == "ddr5":
            kind, word = ram_from_text(full_text)
            if kind == "old":  # free: the listing itself names DDR4/DDR3
                return self._skip(search, item, f"kein DDR5-RAM laut Text ({word.upper()})")
        if profile.require_any and not find_word(full_text, profile.require_any):
            return self._skip(search, item, "keines der Pflichtwörter in Titel/Beschreibung")
        ai_data: dict | None = None
        warnings: list[str] = []
        sure = True  # for the automatic willhaben message: not when the AI was unsure

        if keyword_hit(profile, full_text):
            # 4. keyword hit: always report, AI only writes the briefing
            if profile.briefing:
                ai_data = self._briefing(profile, item, warnings)
            decision = Decision(True, "Stichwort")
        elif profile.ai_check:
            # 5. + 6. AI decides in two steps
            if not self.ai_budget_left():
                return self._skip(search, item, "KI nicht verfügbar oder Tageslimit erreicht")
            try:
                text_check = self._ai(profile, item, [])
            except AIUnavailable as exc:
                return self._skip(search, item, f"KI-Fehler: {exc}")
            decision = decide(
                profile, search, item.price, text_check.data, final=False, text=full_text
            )
            if not decision.notify:
                return self._skip(search, item, f"Text-Check: {decision.reason}")
            ai_data = text_check.data
            researched = self._research(profile, item, ai_data, full_text, warnings)
            if researched:
                decision = decide(profile, search, item.price, ai_data, final=False, text=full_text)
                if not decision.notify:
                    return self._skip(search, item, f"Recherche: {decision.reason}")
            if not profile.photo_check:
                decision = decide(profile, search, item.price, ai_data, final=True, text=full_text)
                if not decision.notify:
                    return self._skip(search, item, f"Text-Check: {decision.reason}")
                return self._deliver(
                    search,
                    profile,
                    item,
                    ai_data,
                    decision.warnings + warnings,
                    sure=decision.reason == "passt",
                )
            photos = self._photos(item)
            if photos and self.ai_budget_left():
                try:
                    ai_data = self._ai(profile, item, photos).data
                except AIUnavailable as exc:
                    warnings.append(f"⚠️ Foto-Check fehlgeschlagen ({exc})")
                self._keep_research(profile, ai_data, researched)  # photos showed nothing new
            decision = decide(profile, search, item.price, ai_data, final=True, text=full_text)
            if not decision.notify and self._still_unclear(profile, ai_data, full_text):
                ai_data = self._full_photo_check(
                    profile, item, ai_data, researched, full_text, warnings
                )
                decision = decide(profile, search, item.price, ai_data, final=True, text=full_text)
                if not decision.notify:
                    if self._ask_seller(search, profile, item, ai_data, full_text):
                        return self._skip(search, item, "unklar – Verkäufer gefragt")
                    return self._skip(search, item, f"alle Fotos: {decision.reason}")
            if not decision.notify:
                return self._skip(search, item, f"Foto-Check: {decision.reason}")
            sure = decision.reason == "passt"
        elif profile.must_include or profile.any_include:
            return self._skip(search, item, "Stichwörter passen nicht")
        else:
            # plain search: everything that passes the filters is a hit
            if profile.briefing:
                ai_data = self._briefing(profile, item, warnings)
                if ai_data and ai_data.get("passt") == "nein":
                    return self._skip(search, item, "KI: passt nicht (z.B. Zubehör)")
            decision = Decision(True, "Filter")

        return self._deliver(
            search, profile, item, ai_data, decision.warnings + warnings, sure=sure
        )

    def _photos(self, item: Item, count: int | None = None) -> list[tuple[bytes, str]]:
        count = self.cfg.ai.max_images if count is None else count
        for url in item.photo_urls[:count]:
            if url not in item.photo_cache:
                item.photo_cache[url] = self.client_for(item.source).download_photo(url)
        return [p for url in item.photo_urls[:count] if (p := item.photo_cache.get(url))]

    def _ai(
        self, profile: Profile, item: Item, photos: list[tuple[bytes, str]], focus: str = ""
    ) -> AIResponse:
        assert self.ai is not None
        try:
            resp = self.ai.check(profile, item, photos, focus=focus)
        except AIRetryLater as exc:
            raise RetryItem(f"KI vorübergehend nicht erreichbar: {exc}") from exc
        except AIUnavailable as exc:
            self._credit_alert(exc)
            raise
        finally:
            self._count("ai_calls")
        self._count("tokens_in", resp.input_tokens)
        self._count("tokens_out", resp.output_tokens)
        return resp

    def _research(
        self, profile: Profile, item: Item, ai_data: dict, text: str, warnings: list[str]
    ) -> dict:
        """model_research: the listing does not settle the rule (CPU, or for ddr5 the RAM
        type, unknown) but the exact device model is known -> look the model up on the web
        (cached per model). Writes the settled fields into ai_data and returns them
        ({} when nothing was researched or nothing is clear)."""
        model = " ".join(str(ai_data.get("geraet_modell") or "").split())
        if not (profile.model_research and profile.cpu_check and model):
            return {}
        if cpu_check_problem(profile, ai_data, text) not in UNKNOWN_PROBLEMS:
            return {}  # the listing already decides: save the search
        key = f"research2:{model.lower()}"
        cached = self.store.get(key)
        if cached:
            data = json.loads(cached)
        else:
            if not self.ai_budget_left() or (
                self.store.stats(self.today).get("research", 0) >= self.cfg.ai.max_research_per_day
            ):
                warnings.append(f"ℹ️ {model}: Recherche-Tageslimit erreicht")
                return {}
            assert self.ai is not None
            try:
                resp = self.ai.research(model)
            except (AIUnavailable, AIRetryLater) as exc:
                self._credit_alert(exc)
                log.info("Recherche %r fehlgeschlagen: %s", model, exc)
                return {}
            finally:
                self._count("research")
            self._count("tokens_in", resp.input_tokens)
            self._count("tokens_out", resp.output_tokens)
            self._count("web_searches", resp.web_searches)
            data = resp.data
            self.store.set(key, json.dumps(data))
        found = bool(data.get("gefunden"))
        cpus = [c for c in data.get("cpus") or [] if c.strip()] if found else []
        rams = [r for r in data.get("ram_typen") or [] if r.strip()] if found else []
        log.info(
            "Recherche %r: CPU %s · RAM %s", model, ", ".join(cpus) or "?", ", ".join(rams) or "?"
        )
        settled: dict = {}
        if cpus:
            results = [cpu_variant_problem(profile, c) for c in cpus]
            # all variants alike: all good, or all failing the rule (then rules.py rejects)
            if all(r is None for r in results) or all(
                r not in (None, *UNKNOWN_PROBLEMS) for r in results
            ):
                settled["cpu"] = cpus[0]
        if profile.cpu_check == "ddr5" and rams:
            kinds = {ram_kind(r) for r in rams}
            if kinds in ({"ddr5"}, {"old"}):
                settled["ram_typ"] = rams[0]
        if cpus or rams:
            parts = [
                f"CPU {', '.join(cpus)}" if cpus else "",
                f"RAM {', '.join(rams)}" if rams else "",
            ]
            source = f" – {data['quelle']}" if data.get("quelle") else ""
            warnings.append(f"🌐 Recherche {model}: {' · '.join(p for p in parts if p)}{source}")
        self._keep_research(profile, ai_data, settled)
        return settled

    FULL_PHOTO_FOCUS = (
        "Bisher unklar: {what}. Sieh dir JEDES Foto genau an und lies alles ab, was dazu "
        "Auskunft gibt: Aufkleber neben dem Touchpad oder auf der Unterseite (CPU-Logo, "
        "Modellnummer, Produktnummer/P/N, Seriennummer), Typenschild, RAM-Riegel mit "
        "Aufkleber ('PC5-…' = DDR5, 'PC4-…' = DDR4), geöffnete Systeminfo, Task-Manager, "
        "BIOS oder 'Über diesen Mac' auf dem Bildschirm, Verpackung/Datenblatt. "
        "geraet_modell: auch eine abgelesene Modell- oder Produktnummer eintragen."
    )

    def _still_unclear(self, profile: Profile, ai_data: dict | None, text: str) -> bool:
        return bool(
            profile.full_photo_check
            and profile.cpu_check
            and ai_data
            and ai_data.get("passt") != "nein"
            and cpu_check_problem(profile, ai_data, text) in UNKNOWN_PROBLEMS
        )

    def _full_photo_check(
        self,
        profile: Profile,
        item: Item,
        ai_data: dict,
        researched: dict,
        text: str,
        warnings: list[str],
    ) -> dict:
        """Last try before an unclear listing is dropped: the AI looks at ALL photos for
        stickers, type plates and system info; a model number found there is researched."""
        count = self.cfg.ai.max_full_photos
        if len(item.photo_urls) <= self.cfg.ai.max_images or not self.ai_budget_left():
            photos = []  # the photo check already saw every photo
        else:
            photos = self._photos(item, count=count)
        what = cpu_check_problem(profile, ai_data, text)
        if photos:
            try:
                resp = self._ai(
                    profile, item, photos, focus=self.FULL_PHOTO_FOCUS.format(what=what)
                )
            except AIUnavailable as exc:
                log.info("Prüfung aller Fotos fehlgeschlagen: %s", exc)
            else:
                ai_data = resp.data
                self._keep_research(profile, ai_data, researched)
                log.info("Alle %d Fotos geprüft: %s", len(photos), ai_data.get("cpu") or "?")
        if cpu_check_problem(profile, ai_data, text) in UNKNOWN_PROBLEMS:
            # a model or product number read from a sticker: look it up
            settled = self._research(profile, item, ai_data, text, warnings)
            if settled:
                researched.update(settled)
        if cpu_check_problem(profile, ai_data, text) not in UNKNOWN_PROBLEMS:
            warnings.append(f"📷 aus allen Fotos geklärt ({len(photos) or len(item.photo_urls)})")
        return ai_data

    @staticmethod
    def _keep_research(profile: Profile, ai_data: dict, settled: dict) -> None:
        """Fill in researched fields where the AI itself found nothing."""
        for key, value in settled.items():
            own = ai_data.get(key) or ""
            unknown = not own or own == "unbekannt"
            if key == "cpu" and not unknown:
                unknown = cpu_variant_problem(profile, own) in UNKNOWN_PROBLEMS
            if unknown:
                ai_data[key] = value

    def _credit_alert(self, exc: Exception) -> None:
        """Anthropic credit used up: tell the owner once a day (the bot is blind meanwhile)."""
        if "credit balance" not in str(exc).lower():
            return
        if self.store.get("credit_alert_day") == self.today:
            return
        self.store.set("credit_alert_day", self.today)
        log.warning("Anthropic-Guthaben aufgebraucht")
        self.notifier.send_text(
            "💳 Anthropic-Guthaben aufgebraucht – die KI-Prüfung ist aus, es kommen keine "
            "Treffer mehr.\nBitte auf console.anthropic.com → Billing aufladen."
        )

    def _briefing(self, profile: Profile, item: Item, warnings: list[str]) -> dict | None:
        if not self.ai_budget_left():
            warnings.append("ℹ️ Ohne KI-Briefing (Tageslimit/KI aus)")
            return None
        try:
            return self._ai(profile, item, self._photos(item)).data
        except AIUnavailable as exc:
            warnings.append(f"⚠️ KI-Briefing fehlgeschlagen ({exc})")
            return None

    def _deliver(
        self,
        search: Search,
        profile: Profile,
        item: Item,
        ai_data: dict | None,
        warnings: list[str],
        sure: bool = True,
        auto_message: bool = True,
    ) -> bool:
        limit = proposal = None
        if item.source == "willhaben":
            limit, proposal = self._deal_terms(item, ai_data)
            if proposal is not None:
                fixed = fixed_price_word(
                    f"{item.title}\n{item.description}",
                    self.cfg.settings.willhaben_fixed_price_words,
                )
                if fixed:
                    return self._skip(
                        search, item, f"über deinem Limit {limit:g} € und Festpreis ({fixed!r})"
                    )
        if self._collect is not None:  # cheapest scan: collect, report later in price order
            extra = [f"💬 Über deinem Limit von {limit:g} €"] if proposal is not None else []
            self._collect.append(
                (item, format_hit(search, profile, item, ai_data, warnings + extra))
            )
            return True
        verdict = ""
        if auto_message:  # a new listing (not an answer being reported)
            model, own_limit = self._price_model(item, ai_data)
            if model and item.source == "willhaben" and proposal is None:
                verdict = self._history_verdict(model, item.price)
            if model and own_limit is not None and 0 < item.price <= own_limit:
                self.store.price_log_add(
                    item.source, item.id, self._original[0].key, model, item.price, self.now()
                )
        if item.source == "willhaben" and auto_message and verdict == "mittel":
            # Owner 09.12.2026: under the limit, but not among the cheapest 30 % of the last
            # 4 weeks -> propose 10 % less and report right away (no waiting for the answer)
            offer = self._quick_haggle(item)
            if offer is not None:
                warnings = [
                    *warnings,
                    f"💬 Vorschlag {offer:g} € geschickt (−10 %): Preis liegt nicht unter den "
                    "günstigsten 30 % der letzten 4 Wochen",
                ]
            else:
                warnings = [*warnings, f"✉️ Nicht verhandelt: {self._deal_reason}"]
        elif item.source == "willhaben" and auto_message:
            # Owner's rule (09.12.2026): willhaben offers are only reported after the bot has
            # asked the seller (availability, or a price proposal above the limit) and the
            # answer fits. Without a possible message: reported right away with the reason.
            if self._start_deal(search, item, ai_data, warnings, limit, proposal, sure):
                return True
            warnings = [*warnings, f"✉️ Nicht verhandelt: {self._deal_reason}"]
            if proposal is not None:
                warnings.append(f"💬 Über deinem Limit von {limit:g} € – Vorschlag: {proposal:g} €")
        text = format_hit(search, profile, item, ai_data, warnings)
        photos = self._photos(item, count=3)
        # The link to the listing is at the end of the text; only the pause button here.
        buttons = [[{"text": "⏸ Suche pausieren", "callback_data": f"hp:{search.id}"}]]
        first_url = item.photo_urls[0] if item.photo_urls else ""
        if not self.notifier.send_hit(
            text, photos[0] if photos else None, first_url, buttons, photos=photos
        ):
            raise RetryItem("Telegram nicht erreichbar")
        self._count("hits")
        self.store.add_hit(search.id, item.id, item.title, item.price, item.url, text)
        log.info(
            "[%s] ✓ TREFFER %s (%.0f €) %s", search.name, item.title[:60], item.price, item.url
        )
        return True

    # --- one-off scan: the cheapest current listings that fit ---------------

    def find_cheapest(
        self,
        search_id: int,
        want: int = 3,
        max_pages: int | None = None,
        max_ai: int | None = None,
    ) -> CheapestResult:
        """Current listings of a search sorted by price (cheapest first), checked with the
        same stages as new listings, until `want` hits are found. Limits: at most max_pages
        item pages and max_ai AI calls. Vinted and willhaben (with its price factor). Works
        for paused searches too; nothing is marked as seen, so later new listings are not
        affected, and no message is sent to any seller."""
        result = CheapestResult()
        search = self.store.get_search(search_id)
        if search is None:
            result.error = "Diese Suche gibt es nicht mehr."
            return result
        client = self.client_for(search.source)
        if client is None:
            result.error = f"{search.source} ist nicht eingerichtet."
            return result
        if search.source == "kleinanzeigen":
            result.error = (
                "Bei Kleinanzeigen geht „Günstigste finden“ nicht: Sortieren nach Preis ist "
                "dort für Bots nicht erlaubt (robots.txt)."
            )
            return result
        result.search = search
        original = (self.cfg.profile(search.profile), search)
        profile, search = self.source_view(*original)
        max_pages = max_pages or profile.cheapest_max_checks
        max_ai = max_ai or profile.cheapest_max_checks
        price_from = min_price(profile, search, self.cfg.settings.min_price_everywhere)
        items: dict[int, Item] = {}
        first = True
        for term in search.terms:
            if search.source == "willhaben":
                if not first:
                    self._pause(self.cfg.settings.pause_between_searches)
                first = False
                try:
                    found = client.search_by_price(
                        term,
                        search.params,
                        max_pages=self.cfg.settings.willhaben_cheapest_pages,
                        price_to=price_limit(profile, search),
                        sleep=lambda: self._pause(self.cfg.settings.pause_between_searches),
                    )
                except VintedError as exc:
                    log.warning("[%s] Günstigste-Suche %r: %s", search.name, term, exc)
                    continue
                result.requests_ok += 1
                for item in found:
                    items.setdefault(item.id, item)
                continue
            for page in range(1, max(1, profile.cheapest_pages) + 1):
                if not first:
                    self._pause(self.cfg.settings.pause_between_searches)
                first = False
                try:
                    found = client.search(
                        term,
                        search.params,
                        price_from=price_from,
                        price_to=price_limit(profile, search),
                        per_page=96,
                        order="price_low_to_high",
                        page=page,
                    )
                except VintedError as exc:
                    log.warning("[%s] Günstigste-Suche %r: %s", search.name, term, exc)
                    break
                result.requests_ok += 1
                for item in found:
                    items.setdefault(item.id, item)
                if len(found) < 96:
                    break  # last page
        if not result.requests_ok:
            source = SOURCE_NAMES.get(search.source, search.source)
            result.error = f"{source} hat nicht geantwortet. Bitte später noch einmal."
            return result
        result.listings = len(items)
        if profile.require_any:
            # free: willhaben's result list already has the start of the description; a
            # listing without any required word there is not worth loading its page
            items = {
                k: i
                for k, i in items.items()
                if not i.description
                or find_word(f"{i.title}\n{i.description}", profile.require_any)
            }
        stats = self.store.stats
        start_pages = stats(self.today).get("details", 0)
        start_ai = stats(self.today).get("ai_calls", 0)
        self._collect = []
        try:
            for item in sorted(items.values(), key=lambda i: i.price):
                if len(self._collect) >= want:
                    break
                day = stats(self.today)
                if (
                    day.get("details", 0) - start_pages >= max_pages
                    or day.get("ai_calls", 0) - start_ai >= max_ai
                ):
                    result.stopped_early = True
                    break
                result.checked += 1
                try:
                    self.process(search, profile, item, original)
                except RetryItem as exc:
                    log.info("[%s] %s: übersprungen (%s)", search.name, item.id, exc)
                except Exception:
                    log.exception("[%s] Fehler bei Anzeige %s", search.name, item.id)
            result.hits = self._collect
        finally:
            self._collect = None
        day = stats(self.today)
        result.ai_calls = int(day.get("ai_calls", 0) - start_ai)
        return result

    def report_cheapest(self, search_id: int, want: int = 3) -> CheapestResult:
        """Runs find_cheapest and sends the result to Telegram (cheapest first)."""
        result = self.find_cheapest(search_id, want=want)
        if result.error:
            self.notifier.send_text(f"💰 {result.error}")
            return result
        name = result.search.name if result.search else "?"
        summary = (
            f"{result.listings} Angebote angesehen, {result.checked} geprüft, "
            f"{result.ai_calls} KI-Checks"
        )
        if not result.hits:
            more = " (Prüf-Limit erreicht)" if result.stopped_early else ""
            self.notifier.send_text(
                f"💰 „{name}“: kein passendes Angebot gefunden{more}.\n{summary}"
            )
            return result
        self.notifier.send_text(
            f"💰 „{name}“: die {len(result.hits)} günstigsten passenden Angebote "
            f"(Preis ohne Versand)\n{summary}"
        )
        for rank, (item, text) in enumerate(result.hits, start=1):
            photos = self._photos(item, count=3)
            first_url = item.photo_urls[0] if item.photo_urls else ""
            self.notifier.send_hit(
                f"💰 Platz {rank}\n{text}", photos[0] if photos else None, first_url, photos=photos
            )
        return result

    # --- willhaben: automatic message to the seller -------------------------

    def _wh_send(self, ad_id: int, url: str, text: str) -> bool:
        """Sends one willhaben message; counts it for the daily limit. Login expired:
        Telegram alert once a day. False = not sent."""
        try:
            self.messenger.send(ad_id, url, text)
        except WillhabenLoginExpired:
            log.warning("willhaben-Login abgelaufen – keine Nachricht an %s", ad_id)
            self._wh_login_alert()
            return False
        except Exception as exc:
            log.warning("willhaben-Nachricht an %s fehlgeschlagen: %s", ad_id, exc)
            self.notifier.send_text(f"⚠️ Automatische Nachricht fehlgeschlagen: {exc}"[:300])
            return False
        self._count("wh_messages")
        return True

    def _messages_allowed(self) -> bool:
        s = self.cfg.settings
        return bool(
            self.messenger
            and s.willhaben_auto_message
            and self.store.get("wh_auto_message") != "0"  # /nachrichten aus
            and self.store.stats(self.today).get("wh_messages", 0)
            < s.willhaben_max_messages_per_day
        )

    # --- willhaben: negotiate first, report after the answer -------------------

    _deal_reason = ""

    def _deal_terms(self, item: Item, ai_data: dict | None) -> tuple[float | None, float | None]:
        """(owner's limit, price proposal if the asking price is above the limit)."""
        o_profile, o_search = self._original
        limit = original_limit(o_profile, o_search, ai_data, item.title)
        if limit is None or item.price <= limit:
            return limit, None
        s = self.cfg.settings
        return limit, haggle_offer(
            item.price, limit, s.willhaben_haggle_percent, s.willhaben_haggle_max
        )

    def _start_deal(
        self,
        search: Search,
        item: Item,
        ai_data: dict | None,
        warnings: list[str],
        limit: float | None,
        proposal: float | None,
        sure: bool = True,
        followup: bool = False,
    ) -> bool:
        """Sends the availability question (price within the limit) or the price proposal
        (above it) and remembers the listing; the answer decides (check_seller_answers).
        False (reason in self._deal_reason) if no message is possible."""
        s = self.cfg.settings
        self._deal_reason = self._message_block(item, followup)
        if self._deal_reason:
            return False
        text, offer = message_text(
            s.willhaben_message,
            s.willhaben_message_offer,
            item.seller_name,
            item.price,
            limit,
            s.willhaben_haggle_percent,
            s.willhaben_haggle_max,
        )
        if followup:  # second message after an answer to our question
            text = re.sub(r"^Hallo[^\n]*\n", "Danke für die Antwort!\n", text)
        if not text or not self._wh_send(item.id, item.url, text):
            self._deal_reason = "Nachricht konnte nicht gesendet werden"
            return False
        since = datetime.fromtimestamp(self.now(), UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.store.set(f"wh_msg:{item.id}", str(self.now()))
        self.store.set(
            f"wh_deal:{item.id}",
            json.dumps(
                {
                    "search_id": search.id,
                    "kind": "offer" if offer is not None else "available",
                    "asking": item.price,
                    "proposal": offer,
                    "limit": limit,
                    "sure": sure,
                    "since": since,
                    "asked_ts": self.now(),
                    "message": text,
                    "seen": 0,
                    "ai": ai_data,
                    "warnings": warnings,
                    "item": self._item_snapshot(item),
                },
                ensure_ascii=False,
            ),
        )
        what = f"Preisvorschlag {offer:g} €" if offer is not None else "noch verfügbar?"
        log.info(
            "[%s] 🤝 %s angeschrieben (%s): %s",
            search.name,
            item.seller_name or "?",
            what,
            item.title[:60],
        )
        return True

    def _price_model(self, item: Item, ai_data: dict | None) -> tuple[str, float | None]:
        """(model key, owner's limit) for the price log; '' if the profile does not log."""
        o_profile, o_search = self._original
        if not o_profile.price_history:
            return "", None
        model = (ai_data or {}).get("modell_key") or ""
        if model not in o_profile.max_prices:
            model = title_model(o_profile, item.title) or ""
        if model not in o_profile.max_prices:
            return "", None
        return model, original_limit(o_profile, o_search, ai_data, item.title)

    def _history_verdict(self, model: str, price: float) -> str:
        s = self.cfg.settings
        since = self.now() - s.price_history_days * 86400
        prices = self.store.price_log_prices(self._original[0].key, model, since)
        verdict = history_verdict(
            prices, price, s.price_history_min_count, s.price_history_good_share
        )
        if verdict:
            log.info(
                "Preisvergleich %s: %.0f € -> %s (%d Angebote)", model, price, verdict, len(prices)
            )
        return verdict

    def _message_block(self, item: Item, followup: bool = False) -> str:
        """Why no willhaben message can be sent ('' = it can)."""
        s = self.cfg.settings
        if not (self.messenger and s.willhaben_auto_message):
            return "automatische Nachrichten sind nicht eingerichtet"
        if self.store.get("wh_auto_message") == "0":
            return "Nachrichten sind aus (/nachrichten an)"
        if item.private is not True:
            return "keine Privatanzeige"
        if not followup and self.store.get(f"wh_msg:{item.id}"):
            return "diese Anzeige wurde schon angeschrieben"
        if self.store.stats(self.today).get("wh_messages", 0) >= s.willhaben_max_messages_per_day:
            return f"Tageslimit von {s.willhaben_max_messages_per_day} Nachrichten erreicht"
        return ""

    def _quick_haggle(self, item: Item) -> float | None:
        """-10 % proposal without waiting for the answer. Returns the proposed price."""
        s = self.cfg.settings
        self._deal_reason = self._message_block(item)
        if self._deal_reason or not s.willhaben_message_offer:
            self._deal_reason = self._deal_reason or "kein Text für Preisvorschläge"
            return None
        offer = haggle_offer(item.price, item.price, s.price_history_haggle_percent, 10**9)
        shown = f"{offer:g} €"
        text = s.willhaben_message_offer.format(
            name=(item.seller_name or "").strip(), limit=shown, offer=shown
        )
        text = re.sub(r"Hallo\s+,", "Hallo,", text).strip()
        if not self._wh_send(item.id, item.url, text):
            self._deal_reason = "Nachricht konnte nicht gesendet werden"
            return None
        self.store.set(f"wh_msg:{item.id}", str(self.now()))
        log.info("💬 Vorschlag %s an %s (%s)", shown, item.seller_name or "?", item.id)
        return offer

    @staticmethod
    def _item_snapshot(item: Item) -> dict:
        return {
            "id": item.id,
            "title": item.title,
            "price": item.price,
            "url": item.url,
            "photo_urls": item.photo_urls[:12],
            "description": item.description,
            "location": item.location,
            "seller_name": item.seller_name,
            "private": item.private,
            "source": item.source,
        }

    def _handle_deal_reply(self, key: str, deal: dict, replies: list[str]) -> bool:
        """Returns True when the deal is finished (reported, declined or gone)."""
        if len(replies) <= deal.get("seen", 0):
            return False  # nothing new since the last unclear answer
        search = self.store.get_search(deal["search_id"])
        if search is None or self.ai is None:
            return True
        resp = self._ai_reply(deal["message"], replies, deal["asking"])
        if resp is None:
            return False
        reply = resp.data
        outcome, price = deal_outcome(
            deal["kind"], reply, deal["asking"], deal["proposal"], deal["limit"]
        )
        item = Item(**deal["item"])
        answer = " / ".join(replies)
        quoted = answer if len(answer) <= 300 else answer[:297] + "…"
        log.info(
            "[%s] Antwort zu %s: %s (%s)",
            search.name,
            item.id,
            outcome,
            reply.get("zusammenfassung", ""),
        )
        if outcome == "warten":
            deal["seen"] = len(replies)
            self.store.set(key, json.dumps(deal, ensure_ascii=False))
            return False
        if outcome == "absagen":
            if self.cfg.settings.willhaben_no_interest:
                self._wh_send(item.id, item.url, self.cfg.settings.willhaben_no_interest)
            return True
        if outcome == "vorbei":
            return True
        if deal["kind"] == "offer" and price == deal["proposal"]:
            result = f"🤝 Verkäufer nimmt deinen Vorschlag an: {price:g} €"
        elif deal["kind"] == "offer" or price != deal["asking"]:
            result = f"🤝 Gegenangebot des Verkäufers: {price:g} € (dein Limit {deal['limit']:g} €)"
        else:
            result = f"🤝 Noch verfügbar zum Anzeigenpreis {price:g} €"
        notes = [result, f"💬 {item.seller_name or 'Verkäufer'}: „{quoted}“", *deal["warnings"]]
        self._original = (self.cfg.profile(search.profile), search)
        profile, view = self.source_view(*self._original)
        self._deliver(
            view,
            profile,
            item,
            deal.get("ai"),
            notes,
            sure=deal.get("sure", True),
            auto_message=False,
        )
        return True

    def _ai_reply(self, message: str, replies: list[str], asking: float):
        try:
            resp = self.ai.parse_reply(message, replies, asking)
        except (AIRetryLater, AIUnavailable) as exc:
            self._credit_alert(exc)
            log.info("Antwort nicht auswertbar: %s", exc)
            return None
        finally:
            self._count("ai_calls")
        self._count("tokens_in", resp.input_tokens)
        self._count("tokens_out", resp.output_tokens)
        return resp

    # --- willhaben: ask the seller about what stayed unclear -------------------

    QUESTION_TOPICS = {CPU_UNKNOWN: ["cpu"], RAM_UNKNOWN: ["ram"]}

    def _ask_seller(
        self, search: Search, profile: Profile, item: Item, ai_data: dict | None, text: str
    ) -> bool:
        """Still unclear after all photos (CPU / RAM type): ask the seller on willhaben and
        remember the listing; the answer decides later (check_seller_answers): fits ->
        negotiate (_start_deal), unclear -> dropped, clearly not wanted -> polite no."""
        s = self.cfg.settings
        if not (profile.ask_seller and item.source == "willhaben" and ai_data):
            return False
        if ai_data.get("passt") == "nein" or item.private is not True:
            return False
        problem = cpu_check_problem(profile, ai_data, text)
        topics = self.QUESTION_TOPICS.get(problem)
        if not topics or not self._messages_allowed():
            return False
        if self.store.get(f"wh_msg:{item.id}") or self.store.get(f"wh_ask:{item.id}"):
            return False  # never twice
        question = question_text(
            s.willhaben_question, s.willhaben_questions, item.seller_name, topics
        )
        if not question or not self._wh_send(item.id, item.url, question):
            return False
        since = datetime.fromtimestamp(self.now(), UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.store.set(f"wh_msg:{item.id}", str(self.now()))
        self.store.set(
            f"wh_ask:{item.id}",
            json.dumps(
                {
                    "search_id": search.id,
                    "asked_ts": self.now(),
                    "since": since,
                    "question": question,
                    "topics": topics,
                    "ai": ai_data,
                    "item": {
                        "id": item.id,
                        "title": item.title,
                        "price": item.price,
                        "url": item.url,
                        "photo_urls": item.photo_urls[:12],
                        "description": item.description,
                        "location": item.location,
                        "seller_name": item.seller_name,
                        "private": item.private,
                        "source": item.source,
                    },
                },
                ensure_ascii=False,
            ),
        )
        log.info("[%s] ❓ Verkäufer %s gefragt (%s)", search.name, item.seller_name or "?", topics)
        return True

    def check_seller_answers(self) -> int:
        """Reads the willhaben inbox for answers to our messages (questions about unclear
        CPU/RAM and deals). No answer after willhaben_answer_wait_hours: forgotten.
        Returns the number of finished conversations."""
        pending = {**self.store.kv_prefix("wh_ask:"), **self.store.kv_prefix("wh_deal:")}
        if not pending or not self.messenger:
            return 0
        try:
            conversations = self.messenger.conversations()
        except WillhabenLoginExpired:
            self._wh_login_alert()
            return 0
        except Exception as exc:
            log.warning("willhaben-Posteingang nicht lesbar: %s", exc)
            return 0
        handled = 0
        wait = self.cfg.settings.willhaben_answer_wait_hours * 3600
        for key, raw in pending.items():
            data = json.loads(raw)
            ad_id = data["item"]["id"]
            try:
                answers = self.messenger.replies(ad_id, data["since"], conversations)
            except Exception as exc:
                log.warning("Antwort zu %s nicht lesbar: %s", ad_id, exc)
                continue
            if not answers or len(answers) <= data.get("seen", 0):
                if self.now() - data["asked_ts"] > wait:
                    self.store.delete(key)
                    log.info("Keine (klare) Antwort zu %s – vergessen", ad_id)
                continue
            try:
                if key.startswith("wh_deal:"):
                    done = self._handle_deal_reply(key, data, answers)
                else:
                    self._handle_answer(data, answers)
                    done = True
            except RetryItem as exc:
                log.info("Antwort zu %s später erneut: %s", ad_id, exc)
                continue
            if done:
                self.store.delete(key)
                handled += 1
        return handled

    def _wh_login_alert(self) -> None:
        if self.store.get("wh_login_alert_day") != self.today:
            self.store.set("wh_login_alert_day", self.today)
            self.notifier.send_text(
                "🔑 willhaben-Login abgelaufen – automatische Nachrichten gehen nicht.\n"
                "Bitte neues Cookie eintragen (wie beim ersten Mal)."
            )

    def _handle_answer(self, ask: dict, answers: list[str]) -> None:
        search = self.store.get_search(ask["search_id"])
        if search is None:
            return
        original = (self.cfg.profile(search.profile), search)
        profile, view = self.source_view(*original)
        self._original = original
        item = Item(**ask["item"])
        answer = "\n".join(answers)
        item.description = (
            f"{item.description}\n\nFrage an den Verkäufer: {ask['question']}\n"
            f"Antwort des Verkäufers: {answer}"
        )
        text = f"{item.title}\n{item.description}"
        ai_data = dict(ask.get("ai") or {})
        if self.ai_budget_left():
            try:
                ai_data = self._ai(profile, item, []).data
            except AIUnavailable as exc:
                log.info("KI-Prüfung der Antwort fehlgeschlagen: %s", exc)
        decision = decide(profile, view, item.price, ai_data, final=True, text=text)
        quoted = answer if len(answer) <= 300 else answer[:297] + "…"
        note = f"💬 Antwort von {item.seller_name or 'Verkäufer'}: „{quoted}“"
        problem = cpu_check_problem(profile, ai_data, text) if profile.cpu_check else None
        if decision.notify:
            # fits: now negotiate (availability / price proposal); reported after that answer
            log.info("[%s] Antwort passt, jetzt verhandeln: %s", search.name, item.title[:60])
            limit, proposal = self._deal_terms(item, ai_data)
            notes = [note, *decision.warnings]
            if not self._start_deal(
                view, item, ai_data, notes, limit, proposal, sure=False, followup=True
            ):
                notes.append(f"✉️ Nicht verhandelt: {self._deal_reason}")
                self._deliver(view, profile, item, ai_data, notes, sure=False, auto_message=False)
        elif problem in UNKNOWN_PROBLEMS:
            # owner 09.12.2026: unclear answers are never reported
            log.info("[%s] Antwort unklar – nicht gemeldet: %s", search.name, item.title[:60])
        else:
            log.info("[%s] Antwort: uninteressant (%s)", search.name, decision.reason)
            text_no = self.cfg.settings.willhaben_no_interest
            if text_no and self.messenger:
                self._wh_send(item.id, item.url, text_no)
