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

from . import bundle as bundles
from .ai import AIChecker, AIResponse, AIRetryLater, AIUnavailable
from .config import Config, Profile
from .cpu import UNKNOWN as CPU_UNKNOWN
from .notify import Notifier, format_hit
from .rules import (
    FEATURE_LABELS,
    RAM_UNKNOWN,
    UNKNOWN_PROBLEMS,
    Decision,
    age_problem,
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
    simlock_problem,
    size_problem,
    title_cpu_problem,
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
        self.catalog = None  # components.Catalog: product names for the price model
        self._last_ai: dict | None = None
        self._convs: list[dict] = []  # willhaben conversations of the current inbox check
        self._sheet_cache: dict = {}  # shared AI datasheets: key -> (time, AIResponse)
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
        self._observe(search, item, reason, ok=False)
        return False

    def _observe(
        self, search: Search, item: Item, reason: str, ok: bool, hit: bool = False, ai=None
    ) -> None:
        """Every listing a search has checked goes into the one price model (store.listings)
        with its product name and the result of the checks. Never raises."""
        if self._collect is not None:
            return  # cheapest scans see old listings: not part of the market history
        try:
            from .market import listing_row, product_for

            profile = self.cfg.profile(search.profile)
            ai = ai if ai is not None else self._last_ai
            kind, product, source = product_for(
                item, profile.key, ai, self.catalog, profile.max_prices
            )
            self.store.listing_upsert(
                listing_row(
                    item,
                    self.now(),
                    kind=kind,
                    product=product,
                    product_from=source,
                    search=search.name,
                    stage=reason.split(":")[0][:40],
                    reason=reason[:200],
                    ok=int(ok),
                    hit=int(hit),
                )
            )
        except Exception:
            log.exception("Anzeige %s nicht ins Preismodell geschrieben", item.id)

    def process(
        self, search: Search, profile: Profile, item: Item, original: tuple | None = None
    ) -> bool:
        """Checks one new listing. Returns True when a hit was delivered.
        original: (profile, search) before willhaben's price factor, for the message."""
        self._count("checked")
        self._last_ai = None  # the latest AI answer for this listing (for the price model)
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
        if profile.check_simlock and (lock := simlock_problem(item.title)):
            return self._skip(search, item, lock)
        if profile.bundle:
            if item.source != "willhaben":
                return self._skip(search, item, "Konvolut-Suche nur auf willhaben")
            problem = bundles.bundle_problem(item, self.catalog, profile.bundle_max_price)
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
        if profile.check_simlock and (lock := simlock_problem(item.description)):
            return self._skip(search, item, lock)
        if profile.bundle:
            return self._process_bundle(search, profile, item, full_text)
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
                # the photo check follows anyway: the first check is slim (no alert texts)
                text_check = self._ai(profile, item, [], slim=profile.photo_check)
            except AIUnavailable as exc:
                return self._skip(search, item, f"KI-Fehler: {exc}")
            decision = decide(
                profile, search, item.price, text_check.data, final=False, text=full_text
            )
            if not decision.notify:
                return self._skip(search, item, f"Text-Check: {decision.reason}")
            ai_data = text_check.data
            if old := self._old_device(profile, ai_data, {}, full_text):
                return self._skip(search, item, f"Text-Check: {old}")  # before any research
            researched: dict = {}
            if not profile.photo_check:
                researched = self._research(profile, item, ai_data, full_text, warnings)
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
            if old := self._old_device(profile, ai_data, {}, full_text):
                return self._skip(search, item, f"Foto-Check: {old}")
            # web research only now (owner 10.12.2026): the photos often show the CPU, the
            # model number or the age already, so many searches are not needed any more
            researched = self._research(profile, item, ai_data, full_text, warnings)
            if old := self._old_device(profile, ai_data, researched, full_text):
                return self._skip(search, item, f"Recherche: {old}")
            decision = decide(profile, search, item.price, ai_data, final=True, text=full_text)
            # all photos only on willhaben (owner 09.12.2026): only there the bot can ask the
            # seller afterwards; on Vinted an unclear CPU/RAM type is simply not reported
            if (
                not decision.notify
                and item.source == "willhaben"
                and self._still_unclear(profile, ai_data, full_text)
            ):
                ai_data = self._full_photo_check(
                    profile, item, ai_data, researched, full_text, warnings
                )
                decision = decide(profile, search, item.price, ai_data, final=True, text=full_text)
                if old := self._old_device(profile, ai_data, researched, full_text):
                    return self._skip(search, item, f"alle Fotos: {old}")  # never ask then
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

    def _process_bundle(self, search: Search, profile: Profile, item: Item, text: str) -> bool:
        """Bundle / whole PC (owner 11.12.2026, bundle.py): valued by its parts. The text
        first (free); the AI only when the text does not decide: first 3 photos, all photos
        if those already reach 40 % of the price. A hit if the parts are worth at least
        bundle_margin more than the asking price."""
        if self.catalog is None:
            return self._skip(search, item, "Komponenten-Katalog fehlt")
        from .market import price_stats

        book = bundles.PriceBook(
            price_stats(self.store, days=profile.bundle_days, now=self.now()),
            price_stats(self.store, days=3650, now=self.now()),
            profile.part_prices,
            bundles.owner_limits(self.cfg.profiles),
            days=profile.bundle_days,
            ram_per_16gb=profile.ram_per_16gb,
            fixed=profile.fixed_prices,
        )
        whole = bundles.is_whole_pc(item)
        need = item.price + profile.bundle_margin
        in_text = bundles.text_parts(text, self.catalog)
        val = bundles.value(in_text, book, self.catalog, whole)
        if val.value < need and bundles.text_decides(text):
            return self._skip(
                search,
                item,
                f"laut Text Teilewert {val.value:.0f} € < Preis + {profile.bundle_margin:g} €",
            )
        if not self.ai_budget_left():
            return self._skip(search, item, "KI nicht verfügbar oder Tageslimit erreicht")
        warnings: list[str] = []
        photos = self._photos(item, count=profile.bundle_first_photos)
        try:
            data = self._ai_bundle(item, photos).data
        except AIUnavailable as exc:
            return self._skip(search, item, f"KI-Fehler: {exc}")
        if data.get("ist_paket") == "nein":
            return self._skip(search, item, "KI: kein Konvolut/PC")
        whole = whole or data.get("komplett_pc") == "ja"
        found = bundles.ai_parts(data, self.catalog)
        if old := bundles.age_problem(bundles.merge(found, in_text), self.catalog):
            return self._skip(search, item, f"{len(photos)} Fotos: {old}")
        val = bundles.value(bundles.merge(found, in_text), book, self.catalog, whole)
        stage = f"{len(photos)} Fotos"
        more = item.photo_urls[len(photos) : self.cfg.ai.max_full_photos]
        if (
            val.value < need
            and val.value >= profile.bundle_more_photos_share * item.price
            and more
            and self.ai_budget_left()
        ):
            # the first photos already show a good part of the price: look at all of them
            rest = self._photos(item, count=self.cfg.ai.max_full_photos)[len(photos) :]
            known = "\n".join(
                f"- {p.count}× {p.name} ({p.kind}, defekt: {p.defect})" for p in found
            )
            if rest:
                try:
                    data = self._ai_bundle(
                        item, rest, first_photo=len(photos) + 1, known=known or "(keine)"
                    ).data
                    found = bundles.ai_parts(data, self.catalog)
                    if old := bundles.age_problem(bundles.merge(found, in_text), self.catalog):
                        return self._skip(search, item, f"alle Fotos: {old}")
                    val = bundles.value(bundles.merge(found, in_text), book, self.catalog, whole)
                    stage = f"{len(photos) + len(rest)} Fotos"
                except AIUnavailable as exc:
                    warnings.append(f"⚠️ Restliche Fotos nicht geprüft ({exc})")
        if val.value < need:
            return self._skip(
                search,
                item,
                f"{stage}: Teilewert {val.value:.0f} € < Preis + {profile.bundle_margin:g} €",
            )
        ai_data = {
            "modell": "Komplett-PC" if whole else "Konvolut",
            "zustand": data.get("zusammenfassung", ""),
            "verhandelbar": data.get("verhandelbar", "unklar"),
            "bundle_limit": round(val.value - profile.bundle_margin),
            "teile": data.get("teile", []),
        }
        warnings = [
            f"💰 Teilewert ≈ {val.value:.0f} € · Preis {item.price:.0f} € · "
            f"Spanne +{val.value - item.price:.0f} €",
            f"🧩 Teile (günstigste 30 % der letzten {profile.bundle_days:g} Tage, {stage}):",
            *val.lines(),
            *warnings,
        ]
        return self._deliver(search, profile, item, ai_data, warnings)

    def _ai_bundle(self, item: Item, photos, first_photo: int = 1, known: str = "") -> AIResponse:
        assert self.ai is not None
        try:
            resp = self.ai.bundle(item, photos, first_photo=first_photo, known=known)
        except AIRetryLater as exc:
            raise RetryItem(f"KI vorübergehend nicht erreichbar: {exc}") from exc
        except AIUnavailable as exc:
            self._credit_alert(exc)
            raise
        finally:
            self._count("ai_calls")
        self._count("tokens_in", resp.input_tokens)
        self._count("tokens_out", resp.output_tokens)
        self._count("tokens_cache_read", resp.cache_read_tokens)
        self._count("tokens_cache_write", resp.cache_write_tokens)
        self._last_ai = resp.data
        return resp

    def _photos(self, item: Item, count: int | None = None) -> list[tuple[bytes, str]]:
        count = self.cfg.ai.max_images if count is None else count
        for url in item.photo_urls[:count]:
            if url not in item.photo_cache:
                item.photo_cache[url] = self.client_for(item.source).download_photo(url)
        return [p for url in item.photo_urls[:count] if (p := item.photo_cache.get(url))]

    def _ai(
        self,
        profile: Profile,
        item: Item,
        photos: list[tuple[bytes, str]],
        focus: str = "",
        slim: bool = False,
    ) -> AIResponse:
        assert self.ai is not None
        cache_key = None
        if profile.ai_profile:
            # shared datasheet: read once per listing, reused by every profile of the group
            cache_key = (item.source, item.id, profile.ai_profile, len(photos), focus, slim)
            cached = self._sheet_cache.get(cache_key)
            if cached and self.now() - cached[0] < 86400:
                self._last_ai = dict(cached[1].data)
                return AIResponse(dict(cached[1].data), 0, 0)
            profile = self.cfg.profile(profile.ai_profile)
        try:
            resp = (
                self.ai.check(profile, item, photos, focus=focus, slim=True)
                if slim
                else self.ai.check(profile, item, photos, focus=focus)
            )
        except AIRetryLater as exc:
            raise RetryItem(f"KI vorübergehend nicht erreichbar: {exc}") from exc
        except AIUnavailable as exc:
            self._credit_alert(exc)
            raise
        finally:
            self._count("ai_calls")
        self._count("tokens_in", resp.input_tokens)
        self._count("tokens_out", resp.output_tokens)
        self._count("tokens_cache_read", resp.cache_read_tokens)
        self._count("tokens_cache_write", resp.cache_write_tokens)
        self._last_ai = resp.data
        if cache_key is not None:
            if len(self._sheet_cache) > 2000:
                self._sheet_cache.clear()
            self._sheet_cache[cache_key] = (self.now(), resp)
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
        # owner 16.12.2026: also when touchscreen / pen are still unclear after the photos
        open_flags = [f for f in profile.require_flags if ai_data.get(f) not in ("ja", "nein")]
        if cpu_check_problem(profile, ai_data, text) not in UNKNOWN_PROBLEMS and not open_flags:
            return {}  # the listing already decides: save the search
        key = f"research2:{model.lower()}"
        cached = self.store.get(key)
        if cached and open_flags and "touchscreen" not in json.loads(cached):
            cached = None  # older entry without the features: look it up again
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
                hint = f"{item.title} – {' '.join((item.description or '').split())[:400]}"
                resp = self.ai.research(model, hint)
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
        features = {}
        if found:
            for flag in open_flags:
                if data.get(flag) in ("ja", "nein"):
                    settled[flag] = features[flag] = data[flag]
        if cpus or rams or features:
            parts = [
                f"CPU {', '.join(cpus)}" if cpus else "",
                f"RAM {', '.join(rams)}" if rams else "",
                *(
                    f"{FEATURE_LABELS.get(k, k)} {data.get(k)}"
                    for k in ("touchscreen", "stift", "drehbar_360")
                    if open_flags and data.get(k) not in (None, "", "unklar")
                ),
            ]
            source = f" – {data['quelle']}" if data.get("quelle") else ""
            warnings.append(f"🌐 Recherche {model}: {' · '.join(p for p in parts if p)}{source}")
        self._keep_research(profile, ai_data, settled)
        return settled

    def _old_device(
        self, profile: Profile, ai_data: dict | None, researched: dict, text: str
    ) -> str | None:
        """Owner 10.12.2026: clearly too old on the photos/in the text -> out, without asking
        or researching. A CPU the listing itself names (text, sticker, screenshot) still
        decides; a CPU that only comes from the web research does not (research can pick a
        newer model of the same name, e.g. 'HP 630' -> ProBook 630 G9)."""
        problem = age_problem(profile, ai_data)
        if not problem:
            return None
        researched_cpu = researched.get("cpu")
        if researched_cpu and (ai_data or {}).get("cpu") == researched_cpu:
            return f"{problem}; recherchierte CPU {researched_cpu} passt nicht dazu"
        if cpu_check_problem(profile, ai_data or {}, text) in UNKNOWN_PROBLEMS:
            return problem
        return None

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
            unknown = not own or own in ("unbekannt", "unklar")
            if key == "cpu" and not unknown:
                unknown = cpu_variant_problem(profile, own) in UNKNOWN_PROBLEMS
            if unknown:
                ai_data[key] = value

    def _credit_alert(self, exc: Exception) -> None:
        """Anthropic credit used up or API key rejected: tell the owner once a day (the bot
        is blind meanwhile)."""
        text = str(exc).lower()
        if "credit balance" in text:
            msg = (
                "💳 Anthropic-Guthaben aufgebraucht – die KI-Prüfung ist aus, es kommen keine "
                "Treffer mehr.\nBitte auf console.anthropic.com → Billing aufladen."
            )
        elif "x-api-key" in text or "authentication_error" in text or "http 401" in text:
            msg = (
                "🔑 Anthropic-API-Schlüssel ungültig – die KI-Prüfung ist aus, es kommen keine "
                "Treffer mehr.\nBitte auf console.anthropic.com → API Keys einen neuen Schlüssel "
                "erstellen und in .env (ANTHROPIC_API_KEY) eintragen."
            )
        else:
            return
        if self.store.get("credit_alert_day") == self.today:
            return
        self.store.set("credit_alert_day", self.today)
        log.warning("KI nicht nutzbar: %s", msg.splitlines()[0])
        self.notifier.send_text(msg)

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
        fixed = None
        if (
            auto_message
            and self._collect is None
            and item.source == "willhaben"
            and self.store.get(f"wh_msg:{item.id}")
        ):
            # another search (e.g. Laptop DDR5 and DDR5 Touch) has written to it already
            return self._skip(search, item, "schon von einer anderen Suche angeschrieben")
        if item.source == "willhaben":
            limit, proposal = self._deal_terms(item, ai_data)
            # fixed price: the word list, or the AI read it ("Der Preis ist nicht VB")
            fixed = fixed_price_word(
                f"{item.title}\n{item.description}",
                self.cfg.settings.willhaben_fixed_price_words,
            ) or (
                "laut KI nicht verhandelbar"
                if (ai_data or {}).get("verhandelbar") == "nein"
                else None
            )
            if proposal is not None and auto_message:  # not when reporting an answer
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
                verdict = self._history_verdict(model, item.price, own_limit, item)
            self._observe(search, item, "Prüfungen bestanden", ok=True, ai=ai_data)
        if verdict == "mittel" and fixed:
            verdict = ""  # fixed price: no -10 % proposal, ask for availability instead
        if item.source == "willhaben" and auto_message and verdict == "mittel":
            # Owner 09.12.2026: under the limit, but not among the cheapest 30 % of the last
            # 4 weeks -> propose 10 % less and report right away (no waiting for the answer)
            offer = self._quick_haggle(item)
            if offer is not None:
                self._watch_after_delivery = True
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
        self.store.listing_set(item.source, item.id, hit=1)
        if getattr(self, "_watch_after_delivery", False):
            self._watch_after_delivery = False
            self._watch(item)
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
        Telegram alert once a day. False = not sent. The same text never goes twice to the
        same listing."""
        if " ".join(text.split()) in json.loads(self.store.get(f"wh_sent:{ad_id}") or "[]"):
            log.info("Nachricht an %s wurde schon gesendet – nicht doppelt", ad_id)
            return True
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
        key = f"wh_sent:{ad_id}"
        sent = json.loads(self.store.get(key) or "[]")
        self.store.set(key, json.dumps([*sent, " ".join(text.split())], ensure_ascii=False))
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
        if (ai_data or {}).get("bundle_limit") is not None:
            limit = float(ai_data["bundle_limit"])  # bundle: parts value minus the margin
        else:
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
        self.store.listing_set(item.source, item.id, deal="angefragt", deal_price=offer)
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
        """(product, owner's limit) for the 30 % rule; '' if the profile does not use it."""
        from .market import product_for

        o_profile, o_search = self._original
        if not o_profile.price_history:
            return "", None
        _, product, _ = product_for(
            item, o_profile.key, ai_data, self.catalog, o_profile.max_prices
        )
        if not product:
            return "", None
        return product, original_limit(o_profile, o_search, ai_data, item.title)

    def _history_verdict(self, model: str, price: float, limit: float | None, item: Item) -> str:
        """Compares with the genuine offers of the same product under the owner's limit in
        the last 4 weeks (one price model: Vinted + willhaben)."""
        s = self.cfg.settings
        since = self.now() - s.price_history_days * 86400
        prices = [
            r["price"]
            for r in self.store.listings(
                since=since, product=model, source=("vinted", "willhaben"), ok=True
            )
            if r["price"]
            and (limit is None or r["price"] <= limit)
            and r["condition"] != "defekt"
            and not (r["source"] == item.source and r["ad_id"] == item.id)
        ]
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
        self.store.listing_set(item.source, item.id, deal="Vorschlag −10 %", deal_price=offer)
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
            "description_source": item.description_source,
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
        self.store.listing_set(item.source, item.id, deal=outcome, deal_price=price)
        if deal.get("after_no") and outcome == "melden":
            # after our no only a clear yes counts (not "schade, trotzdem danke")
            counter = float(reply.get("gegenangebot_eur") or 0)
            limit = deal.get("limit")
            if not (
                reply.get("preis_akzeptiert") == "ja"
                or (counter > 0 and limit is not None and counter <= limit)
            ):
                outcome = "warten"
        if outcome == "warten" or (outcome == "absagen" and deal.get("after_no")):
            deal["seen"] = len(replies)
            self.store.set(key, json.dumps(deal, ensure_ascii=False))
            return False
        if outcome == "absagen":
            # owner 16.12.2026: say no, but keep listening – sellers often give in right after
            # (RX 6900 XT: 450 € refused, then "okay, doch 400 €"). No answer within
            # willhaben_answer_wait_hours: the chat is tidied away as before.
            self._say_no(item)
            deal.update(
                after_no=True,
                seen=0,
                asked_ts=self.now(),
                since=datetime.fromtimestamp(self.now(), UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            )
            self.store.set(key, json.dumps(deal, ensure_ascii=False))
            log.info(
                "[%s] Absage an %s geschickt – Chat wird weiter beobachtet", search.name, item.id
            )
            return False
        if outcome == "vorbei":
            self._close_chat(item.id, item.url, say_no=False, why="nicht mehr verfügbar")
            return True
        if deal.get("after_no"):
            result = f"🤝 Verkäufer lenkt nach deiner Absage ein: {price:g} €"
        elif (
            deal["kind"] == "offer"
            and price == deal["proposal"]
            and reply.get("preis_akzeptiert") != "ja"
        ):
            result = f"🤝 Kein Nein zu deinem Vorschlag {price:g} € (nicht ausdrücklich bestätigt)"
        elif deal["kind"] == "offer" and price == deal["proposal"]:
            result = f"🤝 Verkäufer nimmt deinen Vorschlag an: {price:g} €"
        elif deal["kind"] == "offer" or price != deal["asking"]:
            result = f"🤝 Gegenangebot des Verkäufers: {price:g} € (dein Limit {deal['limit']:g} €)"
        elif reply.get("verfuegbar") != "ja":
            result = f"🤝 Verkäufer hat geantwortet, kein Nein – Anzeigenpreis {price:g} €"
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
        self._watch(item)
        return True

    def _say_no(self, item: Item) -> None:
        """The polite no (willhaben_no_interest), unless the owner wrote in the chat himself
        or the ad is gone. The chat stays (it is still watched)."""
        s = self.cfg.settings
        if not (self.messenger and s.willhaben_no_interest):
            return
        conv = self.messenger.conversation_for(item.id, self._convs) or {}
        if (conv.get("ad_info") or {}).get("status", "active") != "active":
            return
        if conv:
            bot_texts = set(json.loads(self.store.get(f"wh_sent:{item.id}") or "[]"))
            try:
                messages = self.messenger.messages(conv["conversation_id"], limit=30)
            except Exception:
                messages = []
            if any(
                m.get("is_mine") and " ".join((m.get("text") or "").split()) not in bot_texts
                for m in messages
            ):
                return  # the owner talks to the seller himself
        self._wh_send(item.id, item.url, s.willhaben_no_interest)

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
        self._count("tokens_cache_read", resp.cache_read_tokens)
        self._count("tokens_cache_write", resp.cache_write_tokens)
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
        watches = self.store.kv_prefix("wh_watch:")
        if not (pending or watches) or not self.messenger:
            return 0
        try:
            conversations = self.messenger.conversations()
        except WillhabenLoginExpired:
            self._wh_login_alert()
            return 0
        except Exception as exc:
            log.warning("willhaben-Posteingang nicht lesbar: %s", exc)
            return 0
        self._convs = conversations
        self._check_watches()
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
                conv = self.messenger.conversation_for(ad_id, conversations) or {}
                status = (conv.get("ad_info") or {}).get("status", "active")
                if status in ("deleted", "sold"):  # ad gone: no need to wait (11.12.2026)
                    self.store.delete(key)
                    log.info("Anzeige %s nicht mehr verfügbar (%s) – vergessen", ad_id, status)
                    why = "Anzeige nicht mehr verfügbar"
                    self._close_chat(ad_id, data["item"]["url"], say_no=False, why=why)
                elif self.now() - data["asked_ts"] > wait:
                    self.store.delete(key)
                    log.info("Keine (klare) Antwort zu %s – vergessen", ad_id)
                    why = (
                        "Verkäufer lehnt ab / über Limit, danach keine Einigung"
                        if data.get("after_no")
                        else "keine Antwort"
                    )
                    self._close_chat(ad_id, data["item"]["url"], say_no=False, why=why)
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
                self._watch(item)
        elif problem in UNKNOWN_PROBLEMS:
            # owner 09.12.2026: unclear answers are never reported (chat closed, 10.12.)
            log.info("[%s] Antwort unklar – nicht gemeldet: %s", search.name, item.title[:60])
            self._close_chat(item.id, item.url, say_no=True, why="Antwort auf Frage unklar")
        else:
            log.info("[%s] Antwort: uninteressant (%s)", search.name, decision.reason)
            self._close_chat(item.id, item.url, say_no=True, why=f"passt nicht: {decision.reason}")

    # --- willhaben: tidy inbox (owner 10.12.2026) -----------------------------

    def _close_chat(self, ad_id: int, url: str, say_no: bool, why: str = "") -> str:
        """Tidies a chat away if the AI, reading the whole chat, finds it is no longer needed
        (_chat_status). The bot only sends its polite no if the owner has not written in the
        chat himself (then he talks to the seller). Returns 'loeschen' (deleted), 'gekauft',
        'offen' (kept) or '' (no chat). The result is kept in the listing."""
        s = self.cfg.settings
        conv = self.messenger.conversation_for(ad_id, self._convs) if self.messenger else None
        status = ((conv or {}).get("ad_info") or {}).get("status", "active")
        if not (s.willhaben_delete_chats and conv):
            if say_no and status == "active" and s.willhaben_no_interest:
                self._wh_send(ad_id, url, s.willhaben_no_interest)
            return ""
        pending = s.willhaben_no_interest if say_no and status == "active" else ""
        verdict, reason, owner_wrote = self._chat_status(conv, why, pending)
        if verdict != "loeschen":
            log.info("Chat zu %s bleibt (%s): %s – %s", ad_id, why, verdict, reason)
            label = "gekauft" if verdict == "gekauft" else "behalten"
            self._chat_result(ad_id, label, f"{why}; {reason}")
            return verdict
        if say_no and not owner_wrote and status == "active" and s.willhaben_no_interest:
            self._wh_send(ad_id, url, s.willhaben_no_interest)
        try:
            deleted = self.messenger.delete_conversation(conv["conversation_id"])
        except Exception as exc:
            log.warning("willhaben-Chat zu %s nicht gelöscht: %s", ad_id, exc)
            deleted = False
        if deleted:
            log.info("🗑 willhaben-Chat zu %s gelöscht (%s, Anzeige %s)", ad_id, why, status)
            self._chat_result(ad_id, "gelöscht", f"{why}; Anzeige {status}; {reason}")
        return "loeschen" if deleted else "offen"

    def _chat_status(self, conv: dict, why: str = "", pending: str = "") -> tuple[str, str, bool]:
        """(loeschen|gekauft|offen, reason, owner wrote himself). The AI reads the whole chat,
        the owner's own messages included ('doch kein Interesse' ends it). `pending` = the
        bot's no that will be sent if the owner has not written himself (shown to the AI as
        the last message). Any doubt or error: 'offen' (kept)."""
        ad_id = (conv.get("ad_info") or {}).get("id")
        ad_state = {"active": "online", "deleted": "gelöscht", "sold": "verkauft"}.get(
            (conv.get("ad_info") or {}).get("status", "active"), "unbekannt"
        )
        try:
            messages = self.messenger.messages(conv["conversation_id"], limit=30)
        except Exception as exc:
            return "offen", f"Chat nicht lesbar ({exc})", False
        bot_texts = set(json.loads(self.store.get(f"wh_sent:{ad_id}") or "[]"))
        lines, owner_wrote, seller_wrote = [], False, False
        for m in sorted(messages, key=lambda m: m.get("created_at") or ""):
            text = " ".join((m.get("text") or "").split())
            if m.get("type") == "system_message" or not text:
                continue  # willhaben's own cards (PayLivery …), not a person
            if m.get("is_mine") and text in bot_texts:
                who = "Käufer (Programm)"
            elif m.get("is_mine"):
                who, owner_wrote = "Käufer (selbst)", True
            else:
                who, seller_wrote = "Verkäufer", True
            lines.append(f"{who}: {text}")
        if lines and not (owner_wrote or seller_wrote):
            # only the bot's own messages: nothing can have been agreed (owner 11.12.2026)
            return "loeschen", "nur automatische Nachricht(en), keine Antwort", False
        if pending and not owner_wrote:
            lines.append(f"Käufer (Programm, wird jetzt gesendet): {' '.join(pending.split())}")
        if self.ai is None or not self.ai_budget_left():
            return "offen", "keine KI-Prüfung möglich", owner_wrote
        try:
            resp = self.ai.check_chat(
                f"Anlass: {why or 'aufräumen'}\nAnzeige: {ad_state}\n\nChat:\n"
                + ("\n".join(lines) or "(leer)")
            )
        except (AIRetryLater, AIUnavailable) as exc:
            self._credit_alert(exc)
            return "offen", f"KI-Prüfung fehlgeschlagen ({exc})", owner_wrote
        finally:
            self._count("ai_calls")
        self._count("tokens_in", resp.input_tokens)
        self._count("tokens_out", resp.output_tokens)
        verdict = resp.data.get("status")
        if verdict not in ("loeschen", "gekauft", "offen"):
            verdict = "offen"
        return verdict, resp.data.get("grund", ""), owner_wrote

    def _chat_result(self, ad_id: int, result: str, reason: str) -> None:
        """For the owner's later analysis: which chats were deleted, which kept (and why)."""
        self.store.listing_set(
            "willhaben", ad_id, chat=result, chat_reason=reason[:300], chat_ts=self.now()
        )

    def _watch(self, item: Item) -> None:
        """A reported listing with a chat: after willhaben_followup_hours without a message
        from the owner, the bot says no and deletes the chat."""
        if item.source != "willhaben" or not self.messenger:
            return
        since = datetime.fromtimestamp(self.now(), UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.store.set(
            f"wh_watch:{item.id}",
            json.dumps({"id": item.id, "url": item.url, "reported_ts": self.now(), "since": since}),
        )

    def _check_watches(self) -> None:
        """Reported listings: every willhaben_followup_hours the chat is looked at again.
        The AI decides whether it can go (also after the owner wrote, e.g. 'doch kein
        Interesse'); kept chats are looked at again later, for at most 30 days."""
        wait = self.cfg.settings.willhaben_followup_hours * 3600
        for key, raw in self.store.kv_prefix("wh_watch:").items():
            watch = json.loads(raw)
            if self.now() - watch.get("checked_ts", watch["reported_ts"]) < wait:
                continue
            if not self.messenger.conversation_for(watch["id"], self._convs):
                self.store.delete(key)  # chat gone (deleted by the owner)
                continue
            result = self._close_chat(
                watch["id"], watch["url"], say_no=True, why="nach der Meldung aufräumen"
            )
            if result == "offen" and self.now() - watch["reported_ts"] < 30 * 86400:
                watch["checked_ts"] = self.now()
                self.store.set(key, json.dumps(watch))
            else:
                self.store.delete(key)
