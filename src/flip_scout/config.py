"""Loads settings and profiles (profiles.toml) and secrets (.env / environment)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# Lower limit for the search interval (Vinted bot protection). 3 minutes since 2026-11-18.
MIN_INTERVAL_MINUTES = 3.0
# Single searches (profile.interval_minutes) may run more often, but never below this.
MIN_PROFILE_INTERVAL_MINUTES = 1.0


@dataclass
class Settings:
    domain: str = "at"
    interval_minutes: float = 5.0
    jitter_seconds: float = 30.0
    pause_between_searches: tuple[float, float] = (2.0, 5.0)
    pause_between_details: tuple[float, float] = (1.0, 2.0)
    max_age_minutes: float = 60.0
    heartbeat_hour: int = 9
    alarm_after_failed_runs: int = 3
    timezone: str = "Europe/Vienna"
    seen_retention_days: int = 30
    # Lowest price for every search (listings below are bait offers); None = no limit
    min_price_everywhere: float | None = None
    # Vinted night pause: no Vinted requests from start to end hour (local time), e.g. [0, 8].
    # Afterwards Vinted searches only remember the current listings first (no flood).
    vinted_pause_hours: list[int] = field(default_factory=list)
    # willhaben.at (Vienna by default). Searches with source "willhaben" use these.
    willhaben_enabled: bool = False
    # kleinanzeigen.de: searches with source "kleinanzeigen" (radius/price filtered locally)
    kleinanzeigen_enabled: bool = False
    kleinanzeigen_interval_minutes: float = 3.0
    kleinanzeigen_private_only: bool = True  # skip shops ("PRO") and commercial sellers
    # Market log: every new willhaben PC / PC part listing (no AI, see market.py)
    market_log: bool = False
    market_paths: list[str] = field(
        default_factory=lambda: [
            "computer-tablets/pc-komponenten-5878",
            "computer-tablets/pcs-5833",
            # SSDs are not in PC-Komponenten but in "Festplatten / Speicherkarten"
            "computer-tablets/festplatten-speicherkarten/interne-festplatten-5869",
        ]
    )
    market_rows: int = 100  # newest listings per path and scan
    market_interval_minutes: float = 3.0
    catalog_file: str = "components.toml"
    willhaben_area_id: int = 900
    willhaben_interval_minutes: float = 3.0
    willhaben_rows: int = 30
    willhaben_cheapest_pages: int = 40  # "Günstigste finden": up to 40 × 100 listings
    willhaben_private_only: bool = True
    # Price limits on willhaben are multiplied by this (1.2 = up to 20 % above the limit;
    # above the real limit the automatic message proposes the real limit as price).
    willhaben_price_factor: float = 1.0
    willhaben_auto_message: bool = False
    # Above the real limit the message proposes the asking price minus this percentage,
    # at most willhaben_haggle_max € less, never more than the limit (rounded down to 5 €).
    willhaben_haggle_percent: float = 20.0
    willhaben_haggle_max: float = 50.0
    willhaben_max_messages_per_day: int = 20
    willhaben_message: str = ""  # {name}
    # Above the owner's own limit only report listings whose text does not say the price is
    # fixed ("Festpreis", "nicht verhandelbar", ...). "kein Festpreis" does not count.
    willhaben_fixed_price_words: list[str] = field(
        default_factory=lambda: [
            "festpreis",
            "fixpreis",
            "nicht vb",
            "fix preis",
            "preis ist fix",
            "preis fix",
            "preis fest",
            "nicht verhandelbar",
            "unverhandelbar",
            "keine verhandlung",
            "nicht verhandeln",
            "kein handeln",
            "keine preisverhandlung",
            "keine preisvorschläge",
            "keine angebote",
            "letzter preis",
            "preis ist final",
            "endpreis",
            "kein vb",
        ]
    )
    willhaben_message_offer: str = ""  # {name}, {limit}
    # Prepared for seller questions (not sent yet: reading answers needs a valid cookie).
    # {name}, {fragen}; one question per unclear point (keys: cpu, ram, gpu, modell)
    willhaben_question: str = ""
    willhaben_questions: dict[str, str] = field(default_factory=dict)
    willhaben_no_interest: str = ""  # after an answer that makes the listing uninteresting
    willhaben_answer_check_minutes: float = 5.0  # how often the inbox is read for answers
    willhaben_answer_wait_hours: float = 48.0  # no answer by then: forget the question
    # Owner 10.12.2026: keep the willhaben inbox tidy. Chats of listings that are not
    # reported are deleted right away; a reported listing whose chat the owner has not
    # continued within willhaben_followup_hours gets the no-interest text (if still for
    # sale) and the chat is deleted.
    willhaben_delete_chats: bool = True
    willhaben_followup_hours: float = 24.0
    # Owner 09.12.2026: offer under the limit, but not among the cheapest 30 % of the offers
    # under the limit of the last 4 weeks (same model, Vinted + willhaben, at least 15)
    # -> propose 10 % less and report right away without waiting for the answer.
    price_history_days: float = 28.0
    price_history_min_count: int = 15
    price_history_good_share: float = 0.30
    price_history_haggle_percent: float = 10.0
    # Vinted only: payment or contact outside Vinted (no buyer protection) -> skip for free.
    # Negated phrases ("nicht über WhatsApp") do not count.
    vinted_exclude_words: list[str] = field(default_factory=list)
    # Words that exclude a listing in every search (title and description, before the AI)
    exclude_everywhere: list[str] = field(default_factory=list)
    # Sellers without any rating: only listings up to this price (None = no limit)
    no_feedback_max_price: float | None = None

    @property
    def base_url(self) -> str:
        return f"https://www.vinted.{self.domain}"

    def local_time(self, ts: float) -> datetime:
        return datetime.fromtimestamp(ts, ZoneInfo(self.timezone))

    def day(self, ts: float) -> str:
        """Calendar day in local time, e.g. '2026-11-12' (key for daily counters)."""
        return self.local_time(ts).date().isoformat()


@dataclass
class AISettings:
    enabled: bool = True
    model: str = "claude-haiku-5-5"
    max_images: int = 3
    max_checks_per_day: int = 3000
    max_full_photos: int = 12  # full_photo_check: photos per listing
    max_research_per_day: int = 40  # web research of device models (cost brake)
    price_per_web_search: float = 0.01  # USD, only for /status
    price_input_per_mtok: float = 0.10
    price_output_per_mtok: float = 0.50


@dataclass
class Profile:
    key: str
    label: str = ""
    emoji: str = "🛍"
    exclude: list[str] = field(default_factory=list)
    exclude_desc: list[str] = field(default_factory=list)
    must_include: list[str] = field(default_factory=list)
    any_include: list[str] = field(default_factory=list)
    require_any: list[str] = field(default_factory=list)
    min_price: float | None = None
    ai_check: str = ""
    briefing: bool = True
    ok_defects: list[str] = field(default_factory=list)
    no_go: list[str] = field(default_factory=list)
    check_icloud: bool = False
    # Phones (owner 12.12.2026): a SIM lock / network lock ("A1-Sperre") rules out
    check_simlock: bool = False
    max_prices: dict[str, float] = field(default_factory=dict)
    # Free model check in the title (before page load and AI): price keys are looked up
    # by name, title_skip_models are models that are never reported.
    title_models: bool = False
    title_skip_models: list[str] = field(default_factory=list)
    # Minimum number of seller ratings, regardless of price (unknown ratings never block)
    min_seller_feedback: int = 0
    # Only these sizes (as Vinted shows them, e.g. "44"); free check before the item page.
    # Listings without a size pass. Empty = any size.
    sizes: list[str] = field(default_factory=list)
    # False: the AI decides from title and description only, no photo check
    photo_check: bool = True
    # CPU check by fixed rules (cpu.py): "laptop" or "minipc" (mobile suffix required); "" = off
    cpu_check: str = ""
    # Optional price tiers for cpu_check: max_prices key for modern CPUs (Intel Core from the
    # 11th gen, Core Ultra, Ryzen from 5000, Apple M) and the key for all other good CPUs.
    cpu_modern_key: str = ""
    cpu_other_key: str = ""
    # Own search interval for searches with this profile (None = settings.interval_minutes)
    interval_minutes: float | None = None
    # Only offers with at least this many pieces (sets/lots); the AI counts, rules.py decides
    min_units: int = 0
    # True: the title must name a count >= min_units or a set word ("Set", "Lot", "Pack")
    min_units_in_title: bool = False
    # "Günstigste finden": item pages / AI calls per scan (more for rare finds like sets)
    cheapest_max_checks: int = 40
    # "Günstigste finden": result pages (96 listings each) per search term
    cheapest_pages: int = 1
    # cpu_check profiles: if the CPU is not in the listing but the exact device model is,
    # the AI looks the model up on the web (Claude web search, ~1 cent per search)
    model_research: bool = False
    # Still unclear after the photo check (CPU/RAM type unknown): one more AI check with ALL
    # photos (up to ai.max_full_photos), looking for stickers, type plates, system info
    full_photo_check: bool = False
    # willhaben: still unclear after all photos -> ask the seller (willhaben_question) and
    # decide on the answer (Telegram or willhaben_no_interest)
    ask_seller: bool = False
    # Storage: free title check, every capacity named in the title below this -> skip
    min_capacity_gb: int = 0
    # "Standardized" searches (one price per model): every offer under the limit is logged;
    # on willhaben a price that is not among the cheapest 30 % gets a -10 % proposal
    price_history: bool = False
    # Shared AI datasheet (owner 10.12.2026): profiles with the same ai_profile let the AI read
    # a listing once with that (neutral) profile; each profile then decides by its own rules.
    ai_profile: str = ""
    reject_flags: list[str] = field(default_factory=list)  # datasheet yes/no fields that rule out
    require_flags: list[str] = field(default_factory=list)  # datasheet features that must be 'ja'
    defect_flags: bool = False  # this profile's AI answer has the yes/no defect fields
    hidden: bool = False  # not offered in Telegram (e.g. a datasheet profile)
    # Bundles / whole PCs (owner 11.12.2026, willhaben only, see bundle.py): valued by
    # their parts; a hit if the parts are worth at least bundle_margin more than the price
    bundle: bool = False
    bundle_max_price: float = 300.0
    bundle_margin: float = 40.0
    bundle_days: float = 21.0  # part prices: cheapest 30 % mark of the last 3 weeks
    bundle_first_photos: int = 3
    bundle_more_photos_share: float = 0.4  # first photos reach 40 % of the price -> all photos
    part_prices: dict[str, float] = field(default_factory=dict)  # owner's prices, thin logs
    ram_per_16gb: dict[str, float] = field(default_factory=dict)  # bundle RAM: € per 16 GB
    fixed_prices: dict[str, float] = field(default_factory=dict)  # bundle: always, before the log

    def __post_init__(self) -> None:
        if not self.label:
            self.label = self.key


@dataclass
class Secrets:
    telegram_token: str = ""
    telegram_chat_id: str = ""
    anthropic_api_key: str = ""
    willhaben_cookie: str = ""


@dataclass
class Config:
    settings: Settings = field(default_factory=Settings)
    ai: AISettings = field(default_factory=AISettings)
    profiles: dict[str, Profile] = field(default_factory=dict)
    secrets: Secrets = field(default_factory=Secrets)
    data_dir: Path = Path("data")

    def tick_minutes(self) -> float:
        """How often the main loop looks for searches that are due."""
        own = [p.interval_minutes for p in self.profiles.values() if p.interval_minutes]
        return min([self.settings.interval_minutes, *own])

    def profile(self, key: str) -> Profile:
        return self.profiles.get(key) or self.profiles["standard"]

    @property
    def ai_available(self) -> bool:
        return self.ai.enabled and bool(self.secrets.anthropic_api_key)


def _pick(cls, raw: dict, **extra):
    names = set(cls.__dataclass_fields__)
    unknown = set(raw) - names
    if unknown:
        raise ValueError(f"Unbekannte Felder in [{cls.__name__}]: {', '.join(sorted(unknown))}")
    return cls(**{**raw, **extra})


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_config(
    profiles_path: Path, env_path: Path | None = None, data_dir: Path | None = None
) -> Config:
    raw = tomllib.loads(profiles_path.read_text(encoding="utf-8")) if profiles_path.exists() else {}

    settings_raw = dict(raw.get("settings", {}))
    for key in ("pause_between_searches", "pause_between_details"):
        if key in settings_raw:
            settings_raw[key] = tuple(settings_raw[key])
    settings = _pick(Settings, settings_raw)
    if settings.interval_minutes < MIN_INTERVAL_MINUTES:
        raise ValueError(
            f"interval_minutes muss mindestens {MIN_INTERVAL_MINUTES:g} sein "
            "(Bot-Schutz von Vinted)."
        )

    ai = _pick(AISettings, raw.get("ai", {}))

    profiles: dict[str, Profile] = {}
    for key, praw in raw.get("profile", {}).items():
        praw = dict(praw)
        praw["max_prices"] = {str(k): float(v) for k, v in praw.get("max_prices", {}).items()}
        praw["part_prices"] = {str(k): float(v) for k, v in praw.get("part_prices", {}).items()}
        praw["ram_per_16gb"] = {str(k): float(v) for k, v in praw.get("ram_per_16gb", {}).items()}
        praw["fixed_prices"] = {str(k): float(v) for k, v in praw.get("fixed_prices", {}).items()}
        profiles[key] = _pick(Profile, praw, key=key)
    for p in profiles.values():
        if p.interval_minutes is not None and p.interval_minutes < MIN_PROFILE_INTERVAL_MINUTES:
            raise ValueError(
                f"Profil {p.key!r}: interval_minutes muss mindestens "
                f"{MIN_PROFILE_INTERVAL_MINUTES:g} sein (Bot-Schutz von Vinted)."
            )
    profiles.setdefault("standard", Profile(key="standard", label="Normal"))

    env = parse_env_file(env_path) if env_path else {}

    def secret(name: str) -> str:
        return os.environ.get(name) or env.get(name, "")

    secrets = Secrets(
        telegram_token=secret("TELEGRAM_TOKEN"),
        telegram_chat_id=secret("TELEGRAM_CHAT_ID"),
        anthropic_api_key=secret("ANTHROPIC_API_KEY"),
        willhaben_cookie=secret("WILLHABEN_COOKIE"),
    )
    data = data_dir or Path(os.environ.get("FLIP_SCOUT_DATA", "data"))
    return Config(
        settings=settings,
        ai=ai,
        profiles=profiles,
        secrets=secrets,
        data_dir=data,
    )
