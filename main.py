"""
Hackathon Milano Monitor — Orchestratore principale.

Pipeline:
1. Carica storico eventi
2. Esegue tutti i collector in parallelo (con error handling per ciascuno)
3. Deduplicazione a due livelli (URL esatto + fuzzy titolo)
4. Pre-filtro keyword (+ filtro eventi passati)
5. Filtro LLM (Groq — GPT-OSS 120B, fallback Qwen 3.8 27B)
6. Notifica nuovi hackathon via Telegram
7. Salvataggio storico e ultimo report

Usage:
    python main.py              # Run completo con notifiche
    python main.py --dry-run    # Run senza notifiche (test locale)
"""

import argparse
import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from time import perf_counter
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import config
from models import BaseCollector, HackathonEvent
from collectors.eventbrite import EventbriteCollector
from collectors.web_search import WebSearchCollector
from collectors.innovup import InnovUpCollector
from collectors.luma import LumaCollector
from collectors.devpost import DevpostCollector
from collectors.polihub import PoliHubCollector
from collectors.universities import UniversitiesCollector
from collectors.reddit import RedditCollector
from collectors.eventbrite_web import EventbriteWebCollector
from collectors.taikai import TaikaiCollector
from collectors.meetup import MeetupCollector
from collectors.hackathon_com import HackathonComCollector
from collectors.mlh import MLHCollector
from collectors.codemotion import CodemotionCollector
from collectors.talent_garden import TalentGardenCollector
from collectors.cariplo_factory import CariploFactoryCollector
from collectors.startup_italia import StartupItaliaCollector
from collectors.dorahacks import DoraHacksCollector
from collectors.hackerearth import HackerEarthCollector
from collectors.devfolio import DevfolioCollector
from collectors.challengerocket import ChallengeRocketCollector
from collectors.unstop import UnstopCollector
from collectors.lablab import LablabCollector
from collectors.comune_milano import ComuneMilanoCollector
from collectors.camera_commercio import CameraCommercioCollector
from collectors.regione_lombardia import RegioneLombardiaCollector
from collectors.gdg import GDGCollector
from collectors.telespazio import TelespazioCollector
from filters.event_exclusions import alias_exclusion_reason, event_exclusion_reason
from filters.keyword_filter import keyword_filter_batch
from filters.llm_filter import llm_filter, llm_dedup, reset_usage, usage_summary
from storage.files import CorruptDataFile, publication_transaction, recover_publication, write_json
from storage.json_store import EventStore
from notifiers.telegram import notify_run_summary
from utils.html_export import generate_html
from utils.readme_export import generate_readme_table
from utils.review_queue import (
    build_review_queue,
    load_review_decisions,
    save_review_queue,
    load_review_queue,
)
from utils.collector_health import CollectorHealth, record_issue, track_collector
from utils.event_identity import deduplicate_events, deduplicate_event_dicts
from utils.candidate_audit import CandidateAudit
from utils.event_dates import event_temporal_status
from utils.event_urls import is_event_url
from utils import data_contracts, scan_metrics
from utils.data_contracts import DataContractError
from utils.provenance import pipeline_commit, scan_id

# ─── Logging ────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("hackathon-monitor")
LOCAL_TZ = ZoneInfo("Europe/Rome")


@dataclass
class CollectorRun:
    """Esito diagnostico di un singolo collector."""

    name: str
    ok: bool
    event_count: int
    duration_seconds: float
    error: str = ""
    status: str = "healthy"
    requests_ok: int = 0
    issues: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ok": self.ok,
            "event_count": self.event_count,
            "duration_seconds": round(self.duration_seconds, 2),
            "error": self.error,
            "status": self.status,
            "requests_ok": self.requests_ok,
            "issues": self.issues,
        }

_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_MILAN_RE = re.compile(r"\bmilan(?:o)?\b", re.I)
_NON_MILAN_CITY_RE = re.compile(
    r"\b("
    r"lecco|trento|trentino|bari|roma|rome|torino|napoli|genova|venezia|bologna|"
    r"firenze|bergamo|brescia|udine|padova|verona|palermo|catania|parma|pisa|"
    r"munich|münchen|monaco\s+di\s+baviera|germany|deutschland|barcelona|madrid|"
    r"paris|berlin|london|new\s+york|san\s+francisco|los\s+angeles"
    r")\b",
    re.I,
)
_FOREIGN_MEETUP_SIGNAL_RE = re.compile(
    r"(meetup\.com/[^/\s]*(?:nyc|new-?york)[^/\s]*/events/|"
    r"\bgdg\s+nyc\b|\bnew\s+york\b|\b(?:edt|est)\b)",
    re.I,
)
_KNOWN_FALSE_POSITIVE_URL_RE = re.compile(
    r"(eventbrite\.it/e/biglietti-hack-the-agriculture-hackathon-1984749196274|"
    r"polihub\.it/news-it/assosoftware-organizza-il-primo-hackathon-su-scala-nazionale|"
    r"eventitech\.it/events/|"
    r"bo-om\.it/eb_aziende/?$|"
    r"issapulire\.com/it/eventi/hackathon\.html|"
    r"lu\.ma/wow6yhnn|"
    r"lu\.ma/AiCreativeHackathon|"
    r"civilweek-vivere\.it/eventi/ideathon-2/?$|"
    r"globalgamejam\.it/milano/?$|"
    r"globalgamejam\.org/jam-sites/2026/milan-global-game-jam-2026-igda-milan-sae-institute/?$|"
    r"esp\.unimi\.it/it/eventi/ecohackathon-2026/?$|"
    r"zero\.eu/en/eventi/136252-global-game-jam-4,milano/?$|"
    r"levillagebyca\.it/it/community-hackathon-by-ca/?$|"
    r"fastweb\.it/fastwebai-hackathon/?$|"
    r"instagram\.com/reel/DNne53iIqc2|"
    r"instagram\.com/p/DVskHCnDZO4|"
    r"events\.raspberrypi\.com/community/6f41b7d6-d731-4376-acf5-c5b5dddb038c|"
    r"meta\.wikimedia\.org/wiki/Event:Hardware_tools_for_Wiki/Raspberry_JAM_at_Wikimedia_Hackathon_Milan_2026)",
    re.I,
)
_KNOWN_UNDATED_STALE_WEB_RESULT_RE = re.compile(
    r"(hackingthecity\.today/?$|"
    r"hacktheboot\.it/?(?:#.*)?$|"
    r"luma\.com/k73gcr0t|"
    r"lu\.ma/ayybpg05|"
    r"healthmanagement\.org/c/icu/event/milan-critical-care-datathon-and-esicm-s-big-datatalk)",
    re.I,
)
_ONLINE_ONLY_URL_RE = re.compile(
    r"(itch\.io/jam/|lablab\.ai/ai-hackathons/(?!milan-ai-week-hackathon))",
    re.I,
)
_ONLINE_ONLY_HINT_RE = re.compile(
    r"\b(online|remot[eoai]|remote|virtual(?:e|ly)?|web\s+builds?|discord)\b",
    re.I,
)
_PHYSICAL_MILAN_HINT_RE = re.compile(
    r"\b("
    r"milano|milan|rho|mind|fiera\s+milano|politecnico|polimi|201\d{2}"
    r")\b",
    re.I,
)
_TENTATIVE_EVENT_HINT_RE = re.compile(
    r"\b("
    r"tbd|very\s+soon|check\s+back|pre-?register|pre-?registration|"
    r"be\s+the\s+first\s+to\s+know|applications?\s+open"
    r")\b",
    re.I,
)
_PAST_TENSE_HINT_RE = re.compile(
    r"(\b(?:e'|è)\s+stato\b|\bsi\s+e'\s+svolt[oa]\b|\bsi\s+è\s+svolt[oa]\b|"
    r"\bsi\s+e'\s+tenut[oa]\b|\bsi\s+è\s+tenut[oa]\b|\bwas\s+held\b|"
    r"\btook\s+place\b|\bhas\s+ended\b|\bended\b)",
    re.I,
)


def _load_blacklist_terms() -> list[str]:
    """Carica blacklist manuale (case-insensitive) da file config."""
    path = getattr(config, "BLACKLIST_FILE", None)
    if not path:
        return []
    try:
        if not path.exists():
            return []
        terms: list[str] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip().lower()
            if not line or line.startswith("#"):
                continue
            terms.append(line)
        return terms
    except Exception as e:
        logger.warning("Impossibile leggere blacklist (%s): %s", path, e)
        return []


def _is_blacklisted_event(event: HackathonEvent) -> bool:
    """True se titolo/descrizione matchano blacklist manuale."""
    haystack = f"{event.title} {event.description}".lower()
    return any(term in haystack for term in _load_blacklist_terms())


def _text_has_milan(text: str) -> bool:
    return bool(_MILAN_RE.search(text or ""))


def _extract_years(*parts: str) -> list[int]:
    years: list[int] = []
    for p in parts:
        if not p:
            continue
        years.extend(int(y) for y in _YEAR_RE.findall(p))
    return years


def _now() -> datetime:
    """Ora locale usata nei report pubblicati."""
    return datetime.now(LOCAL_TZ)


def _is_clearly_past(event: HackathonEvent, ref_date: date | None = None) -> bool:
    """Regola deterministica anti-falsi positivi su eventi vecchi."""
    current_year = (ref_date or _now().date()).year
    years = _extract_years(event.title, event.description, event.date_str, event.url)
    if not years:
        return False
    return all(y < current_year for y in years)


def _is_clearly_non_milan(event: HackathonEvent) -> bool:
    """Regola deterministica anti-falsi positivi fuori Milano."""
    full_text = f"{event.title} {event.description} {event.organizer} {event.url}"
    location = event.location or ""
    location_has_milan = _text_has_milan(location)

    # Una venue esplicitamente fuori Milano è più affidabile di un titolo/query con "Milan".
    if _NON_MILAN_CITY_RE.search(location) and not location_has_milan:
        return True

    # Se troviamo Milano esplicitamente nel testo o nella venue, non scartiamo qui.
    if _text_has_milan(full_text) or location_has_milan:
        return False

    # Se non c'è Milano ma compare una città non milanese, scarta.
    if _NON_MILAN_CITY_RE.search(full_text):
        return True

    return False


def _has_conflicting_meetup_location(event: HackathonEvent) -> bool:
    """Scarta eventi Meetup dove la location Milano deriva dalla ricerca, ma l'evento è estero."""
    url = event.url or ""
    if event.source != "meetup" and "meetup.com" not in url.lower():
        return False

    location = event.location or ""
    if not _text_has_milan(location):
        return False

    full_text = f"{event.title} {event.description} {event.organizer} {url}"
    if _text_has_milan(full_text):
        return False

    return bool(_FOREIGN_MEETUP_SIGNAL_RE.search(full_text))


def _is_online_only_event(event: HackathonEvent) -> bool:
    """Scarta jam/hackathon online senza venue fisica milanese verificabile."""
    url = event.url or ""
    full_text = f"{event.title} {event.description} {event.location} {url}"
    has_physical_milan = bool(_PHYSICAL_MILAN_HINT_RE.search(event.location or ""))

    if _ONLINE_ONLY_URL_RE.search(url):
        return not has_physical_milan

    if _ONLINE_ONLY_HINT_RE.search(full_text) and not has_physical_milan:
        return True

    return False


def _is_tentative_without_concrete_details(event: HackathonEvent) -> bool:
    """Scarta landing page con preregistrazione/TBD senza data concreta."""
    if event.parsed_date() is not None:
        return False

    text = f"{event.title} {event.description} {event.location} {event.url}"
    if not _TENTATIVE_EVENT_HINT_RE.search(text):
        return False

    return True


def _is_undated_likely_stale_web_result(event: HackathonEvent) -> bool:
    """Scarta risultati web_search senza data verificabile.

    I risultati web generici senza data tendono a essere pagine stale o snippet
    incompleti: meglio non pubblicarli automaticamente.
    """
    if event.source != "web_search":
        return False
    if event.parsed_date() is not None:
        return False

    url = event.url or ""
    if _KNOWN_UNDATED_STALE_WEB_RESULT_RE.search(url):
        return True

    # Per home page senza data, usa solo un indizio lessicale forte (passato).
    path = ""
    try:
        path = urlparse(url).path or ""
    except Exception:
        path = ""

    if path not in ("", "/"):
        return False

    text = f"{event.title} {event.description}"
    if _TENTATIVE_EVENT_HINT_RE.search(text):
        return True
    if _PAST_TENSE_HINT_RE.search(text):
        return True

    return True


_UNCERTAIN_EVENT_DATE = "data evento ambigua o priva di anno: verifica necessaria"
# Automatic publication needs an event date the code reads as current or future;
# a model's confirmation alone does not establish the event schedule.
_UNVERIFIED_EVENT_DATE = "data evento non verificata dal codice: verifica necessaria"


def _passes_quality_gate(
    event: HackathonEvent, ref_date: date | None = None, *, reviewed_end_date: date | None = None,
) -> tuple[bool, str]:
    """Vincoli hard prima del salvataggio finale."""
    # An excluded event stays excluded when its page survives only as an alias;
    # a duplicate page among the aliases does not exclude the official event.
    exclusion_reason = event_exclusion_reason(event.url) or next(
        filter(None, (alias_exclusion_reason(url) for url in event.alternate_urls)), None,
    )
    if exclusion_reason:
        return False, exclusion_reason
    if _KNOWN_FALSE_POSITIVE_URL_RE.search(event.url or ""):
        return False, "false positive noto"
    if _is_blacklisted_event(event):
        return False, "evento in blacklist manuale"
    if _has_conflicting_meetup_location(event):
        return False, "evento Meetup con segnali geografici non milanesi"
    if _is_online_only_event(event):
        return False, "evento online/non fisico a Milano"
    if _is_clearly_non_milan(event):
        return False, "evento chiaramente non a Milano"
    today = ref_date or _now().date()
    temporal = event_temporal_status(event, today)
    # Reviewed multi-day events remain eligible through their documented end.
    if reviewed_end_date is not None:
        temporal = "past" if reviewed_end_date < today else "future"
    if temporal == "past" or (temporal == "unknown" and _is_clearly_past(event, today)):
        return False, "evento chiaramente passato"
    if temporal == "uncertain":
        return False, _UNCERTAIN_EVENT_DATE
    if _is_tentative_without_concrete_details(event):
        return False, "evento senza data/venue concreta"
    if _is_undated_likely_stale_web_result(event):
        return False, "evento web senza data verificabile"
    return True, "ok"


def _deterministic_semantic_dedup(events: list[HackathonEvent]) -> list[HackathonEvent]:
    """Consolidate compatible identities, not generic shared description keywords."""
    return deduplicate_events(events)


def _deterministic_semantic_dedup_dicts(events: list[dict]) -> list[dict]:
    """Preserve reviewed facts while consolidating compatible stored identities."""
    return deduplicate_event_dicts(events)


def _event_from_dict(item: dict) -> HackathonEvent:
    """Ricostruisce un HackathonEvent dal JSON storico."""
    return HackathonEvent(
        title=item.get("title", ""),
        url=item.get("url", ""),
        source=item.get("source", ""),
        description=item.get("description", ""),
        date_str=item.get("date_str", ""),
        date_source=item.get("date_source", ""),
        published_at=item.get("published_at", ""),
        location=item.get("location", ""),
        organizer=item.get("organizer", ""),
        alternate_urls=list(item.get("alternate_urls") or []),
    )


def _reviewed_event_end_dates() -> dict[str, date]:
    """Date di fine documentate, condivise con il calendario del sito."""
    try:
        records = json.loads((Path(config.DATA_DIR) / "event_details.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(records, list):
        return {}

    result: dict[str, date] = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str) or not record["id"]:
            continue
        start, end = record.get("startDate"), record.get("endDate")
        if any(not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) for value in (start, end)):
            continue
        try:
            start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            continue
        if start_date <= end_date:
            result[record["id"]] = end_date
    return result


def _cleanup_existing_event_dicts(events: list[dict], ref_date: date | None = None) -> list[dict]:
    """Rimuove dallo storico eventi scaduti, falsi positivi e duplicati legacy."""
    today = ref_date or _now().date()
    reviewed_end_dates = _reviewed_event_end_dates()
    kept: list[dict] = []

    for item in events:
        if item.get("review_status") in {"rejected", "manual_rejected"}:
            continue
        event = _event_from_dict(item)
        end_date = reviewed_end_dates.get(item.get("id"))
        if end_date is not None and end_date < today:
            logger.info("Cleanup storico: rimosso '%s' (evento scaduto)", event.title[:70])
            continue

        ok, reason = _passes_quality_gate(event, today, reviewed_end_date=end_date)
        if ok:
            kept.append(item)
        else:
            logger.info("Cleanup storico: rimosso '%s' (%s)", event.title[:70], reason)

    return _deterministic_semantic_dedup_dicts(kept)


# ─── Collector registry ────────────────────────────────────────────────────

def get_collectors() -> list[BaseCollector]:
    """Istanzia tutti i collector registrati."""
    return [
        # ── Tier 0: Original collectors ──
        EventbriteCollector(),
        WebSearchCollector(),
        InnovUpCollector(),
        LumaCollector(),
        DevpostCollector(),
        PoliHubCollector(),
        UniversitiesCollector(),
        RedditCollector(),
        EventbriteWebCollector(),
        TaikaiCollector(),
        # ── Tier 1: High-impact new sources ──
        MeetupCollector(),
        HackathonComCollector(),
        MLHCollector(),
        CodemotionCollector(),
        TalentGardenCollector(),
        CariploFactoryCollector(),
        StartupItaliaCollector(),
        # ── Tier 2: International platforms ──
        DoraHacksCollector(),
        HackerEarthCollector(),
        DevfolioCollector(),
        ChallengeRocketCollector(),
        UnstopCollector(),
        LablabCollector(),
        # ── Tier 3: Institutional sources ──
        ComuneMilanoCollector(),
        CameraCommercioCollector(),
        RegioneLombardiaCollector(),
        # ── Tier 4: Community platforms ──
        GDGCollector(),
        # ── Tier 5: Focus sources ──
        TelespazioCollector(),
    ]


# ─── Pipeline ──────────────────────────────────────────────────────────────

def run_collectors(
    collectors: list[BaseCollector],
) -> tuple[list[HackathonEvent], list[str], list[str], list[dict]]:
    """Esegue tutti i collector in parallelo.

    Returns:
        (all_events, ok_collectors, failed_collectors, collector_runs)
    """
    all_events: list[HackathonEvent] = []
    ok_collectors: list[str] = []
    failed_collectors: list[str] = []
    collector_runs: list[dict] = []

    with ThreadPoolExecutor(max_workers=config.MAX_COLLECTOR_WORKERS) as executor:
        future_to_collector = {
            executor.submit(_safe_collect, c): c for c in collectors
        }

        for future in as_completed(future_to_collector):
            collector = future_to_collector[future]
            try:
                events, health, duration = future.result()
                status = health.outcome(len(events))
                ok = status in {"healthy", "empty"}
                error = "; ".join(item["detail"] or item["kind"] for item in health.issues)
                all_events.extend(events)
                if ok:
                    ok_collectors.append(collector.name)
                elif status != "disabled":
                    failed_collectors.append(f"{collector.name}: {error}")
                collector_runs.append(CollectorRun(
                    name=collector.name, ok=ok, event_count=len(events),
                    duration_seconds=duration, error=error, status=status,
                    requests_ok=health.requests_ok, issues=health.issues,
                ).to_dict())
                logger.info("Collector %s: %s, %d eventi", collector.name, status, len(events))
            except Exception as e:
                failed_collectors.append(f"{collector.name}: {e}")
                collector_runs.append(CollectorRun(
                    name=collector.name,
                    ok=False,
                    event_count=0,
                    duration_seconds=0.0,
                    error=str(e),
                    status="failed",
                ).to_dict())
                logger.error("Collector %s eccezione: %s", collector.name, e)

    collector_runs.sort(key=lambda item: item["name"])
    return all_events, ok_collectors, failed_collectors, collector_runs


def _safe_collect(
    collector: BaseCollector,
) -> tuple[list[HackathonEvent], CollectorHealth, float]:
    """Wrapper per esecuzione sicura di un collector."""
    started = perf_counter()
    with track_collector() as health:
        try:
            events = _validate_collected_links(collector.collect() or [])
        except Exception as e:
            record_issue("exception", type(e).__name__)
            events = []
    return events, health, perf_counter() - started


def _validate_collected_links(events: list[HackathonEvent]) -> list[HackathonEvent]:
    """Only filter fresh input. Even a duplicate can add an alias to the archive."""
    valid = []
    bad_aliases = 0
    for event in events:
        if not is_event_url(event.url):
            continue
        aliases = [url for url in event.alternate_urls if is_event_url(url)]
        bad_aliases += len(event.alternate_urls) - len(aliases)
        event.alternate_urls = aliases
        valid.append(event)
    rejected = len(events) - len(valid)
    if rejected or bad_aliases:
        record_issue("invalid_url", f"Skipped {rejected} records and {bad_aliases} invalid aliases")
    return valid


def _event_is_upcoming_dict(e: dict) -> bool:
    """Verifica se un evento (dict) è futuro o senza data."""
    try:
        ev = HackathonEvent(
            title=e.get("title", ""),
            url=e.get("url", ""),
            source=e.get("source", ""),
            date_str=e.get("date_str", ""),
            date_source=e.get("date_source", ""),
        )
        return ev.is_upcoming()
    except Exception:
        return True


def _all_llm_results_failed(events: list[HackathonEvent]) -> bool:
    """True se il LLM sembra fallito tecnicamente per tutti i candidati."""
    return bool(events) and all(getattr(e, "confidence", 1.0) == 0.0 for e in events)


def _manually_rejected(event: HackathonEvent, decisions: dict) -> bool:
    identities = {event.id} | {HackathonEvent(title="", source="", url=url).id
                               for url in event.alternate_urls}
    return any(decisions.get(key, {}).get("decision") == "rejected" for key in identities)


def _failed_collector_names(failed_collectors: list[str]) -> list[str]:
    """Estrae solo il nome collector da stringhe 'nome: errore'."""
    return [f.split(":", 1)[0] for f in failed_collectors]


# Every alias is an identity key; unusually large sets may hide unrelated events.
ALIAS_WARNING_LIMIT = 10


def _alias_warnings(events: list[dict], limit: int = ALIAS_WARNING_LIMIT) -> list[dict]:
    """Archived events whose alias count suggests unrelated pages were merged into them."""
    warnings = [
        {"id": item.get("id", ""), "aliases": len(item.get("alternate_urls") or [])}
        for item in events if len(item.get("alternate_urls") or []) > limit
    ]
    for warning in warnings:
        logger.warning("Evento %s con %d URL alternativi (soglia %d)",
                       warning["id"][:12], warning["aliases"], limit)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # Shown on the workflow run page, not only in the raw log.
            print(f"::warning title=URL alternativi sospetti::{warning['id'][:12]}: "
                  f"{warning['aliases']} URL alternativi (soglia {limit})")
    return warnings


def _write_report(report: dict, *, persist_metrics: bool = True) -> Path:
    """Scrive il report dell'ultima run, aggiunge la riga delle metriche e ritorna il path.

    The metrics line (data/metrics/scans.jsonl) holds counts and statuses only;
    alerts compare this scan with the earlier lines. A dry run computes them
    without appending.
    """
    statuses = [item.get("status", "healthy" if item.get("ok") else "failed")
                for item in report.get("collector_runs", [])]
    report["collector_status_counts"] = {status: statuses.count(status) for status in sorted(set(statuses))}
    report["disabled_collectors"] = [item["name"] for item in report.get("collector_runs", [])
                                     if item.get("status") == "disabled"]
    started = None
    try:
        started = datetime.fromisoformat(report.get("attempted_at", ""))
        report.setdefault("duration_seconds", round((_now() - started).total_seconds(), 1))
    except (TypeError, ValueError):
        pass
    report["scan_id"] = scan_id(started)
    report["pipeline_commit"] = pipeline_commit()
    report["classifier"] = {**usage_summary(), "errors": report.get("classification_errors", 0)}
    _, alerts = scan_metrics.record_scan(
        report, scan_id=report["scan_id"], commit=report["pipeline_commit"],
        classifier=report["classifier"], persist=persist_metrics,
    )
    report["alerts"] = alerts
    scan_metrics.emit_alerts(alerts)
    report_path = write_json(Path(config.DATA_DIR) / "last_report.json", report)
    logger.info("Report salvato in %s", report_path)
    return report_path


def _save_candidate_audit(audit: CandidateAudit) -> None:
    try:
        audit.save(config.CANDIDATE_AUDIT_DIR)
    except OSError as exc:
        logger.warning("Candidate audit could not be saved: %s", type(exc).__name__)


def _contract_violations(
    *, today: date, archive: list[dict] | None = None, queue: list[dict] | None = None,
    published: list[HackathonEvent] | None = None, decisions: dict | None = None,
    last_check: str | None = None,
) -> list[str]:
    """Data contracts on what this scan is about to write (see utils/data_contracts.py)."""
    violations: list[str] = []
    if archive is not None:
        violations += data_contracts.check_archive(
            {"last_check": last_check, "events": archive}, today,
            reviewed_end_dates=_reviewed_event_end_dates(),
        )
    if queue is not None:
        violations += data_contracts.check_review_queue(
            queue, today, decisions=decisions,
            published_ids={item.get("id") for item in archive or [] if item.get("is_hackathon")},
        )
    if published is not None:
        violations += data_contracts.check_publications(published, today)
    return violations


_SHORT_ID = re.compile(r"\b[0-9a-f]{12}\b")


def _with_titles(violations: list[str], records: list[dict]) -> list[str]:
    """Violations name records by short id; private outputs add the title back."""
    titles = {str(item.get("id", ""))[:12]: str(item.get("title", ""))[:60]
              for item in records if isinstance(item, dict) and item.get("title")}
    return [_SHORT_ID.sub(lambda match: f"{match[0]} '{titles[match[0]]}'"
                          if match[0] in titles else match[0], violation)
            for violation in violations]


def _stop_on_contract_violations(violations: list[str], report: dict, *, dry_run: bool,
                                 store: EventStore, queue: list[dict], on_disk: dict,
                                 collector_runs: list[dict], failed_collectors: list[str],
                                 start_time: datetime) -> None:
    """Report the violations and stop before events.json or review_queue.json are replaced.

    The report and the Actions annotations are public: they name records by
    short id only. Telegram and local logs add titles.
    """
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    titled = _with_titles(violations, [*store.all_events(), *queue])
    for violation, described in list(zip(violations, titled))[:data_contracts.MAX_REPORTED]:
        logger.error("Contratto sui dati violato: %s", violation if in_actions else described)
        if in_actions:
            print(f"::error title=Contratto sui dati violato::{violation}")
    # Counts describe the files left on disk; what the scan would have written is apart.
    report["proposed"] = {key: report.get(key) for key in ("new_events", "total_stored", "review_queue")}
    report.update({
        "status": "contract_failed_preserved",
        "contract_violations": violations[:data_contracts.MAX_REPORTED],
        "contract_violation_count": len(violations),
        "new_events": 0,
        **on_disk,
    })
    _write_report(report, persist_metrics=not dry_run)
    if not dry_run:
        notify_run_summary(
            new_events=0,
            total_upcoming=on_disk["total_upcoming"],
            elapsed_seconds=(_now() - start_time).total_seconds(),
            failed_collectors=_failed_collector_names(failed_collectors),
            page_url=config.PUBLIC_SITE_URL,
            collector_runs=collector_runs,
            scan_status="contract_failed_preserved",
            alerts=report.get("alerts"),
            contract_violations=titled,
        )
    raise DataContractError(violations)


def deduplicate_against_store(
    events: list[HackathonEvent], store: EventStore
) -> list[HackathonEvent]:
    """Merge cross-source evidence before filtering and comparing against the archive."""
    return [event for event in deduplicate_events(events) if not store.is_duplicate(event)]


def deduplicate_post_llm_against_store(
    events: list[HackathonEvent], store: EventStore
) -> list[HackathonEvent]:
    """Seconda passata di dedup dello stesso evento dopo la classificazione."""
    unique: list[HackathonEvent] = []
    for event in events:
        if store.is_duplicate(event):
            logger.info(
                "Post-LLM dedup vs store: scartato duplicato '%s'",
                event.title[:70],
            )
            continue
        unique.append(event)
    return unique


def _error_fields(exc: BaseException) -> dict:
    """Error type for the public report; the detail only for messages this code writes."""
    fields = {"error": type(exc).__name__}
    if isinstance(exc, CorruptDataFile):
        fields["error_detail"] = str(exc)
    return fields


def _record_crash(start_time: datetime, exc: BaseException, *, dry_run: bool) -> None:
    """Report and metrics line with status `crashed` for a scan stopped by an error."""
    try:
        if not dry_run:
            last = scan_metrics.load_history(limit=1)
            if last and last[-1].get("scan_id") == scan_id(start_time):
                return  # the scan had already recorded its outcome
        _write_report({
            "date": start_time.strftime("%Y-%m-%d %H:%M"), "attempted_at": start_time.isoformat(),
            "status": "crashed", "classification_completed": False, "new_events": 0,
            **_error_fields(exc),
        }, persist_metrics=not dry_run)
    except Exception as nested:  # never hide the original error
        logger.error("Report dell'errore non salvato: %s", type(nested).__name__)


def run_pipeline(dry_run: bool = False) -> None:
    """Pipeline completa di raccolta, filtro e notifica.

    An unexpected error still leaves a report and a metrics line (status
    `crashed`) before propagating; contract violations record their own.
    """
    start_time = _now()
    try:
        _run_pipeline(start_time, dry_run)
    except DataContractError:
        raise
    except Exception as exc:
        _record_crash(start_time, exc, dry_run=dry_run)
        raise


def _run_pipeline(start_time: datetime, dry_run: bool) -> None:
    audit = CandidateAudit()
    reset_usage()
    logger.info("=" * 60)
    logger.info("Hackathon Monitor — run iniziata: %s", start_time.isoformat())
    logger.info("=" * 60)

    # 1. Carica storico, coda e decisioni manuali prima di raccogliere: un file
    # illeggibile ferma la scansione (CorruptDataFile) prima di qualunque scrittura.
    publication_paths = [config.EVENTS_FILE, config.REVIEW_QUEUE_FILE]
    publication_journal = Path(config.DATA_DIR) / ".publication-transaction.json"
    if recover_publication(publication_paths, publication_journal):
        logger.warning("Ripristinati archivio e coda dopo una pubblicazione interrotta")
    store = EventStore()
    review_decisions = load_review_decisions()
    previous_queue = load_review_queue()
    # What stays on disk if a contract stops the scan.
    on_disk = {
        "total_stored": store.count, "review_queue": len(previous_queue),
        "total_upcoming": sum(1 for ev in store.all_events()
                              if ev.get("is_hackathon") and _event_is_upcoming_dict(ev)),
    }
    # Cleanup deterministico dello storico per rimuovere duplicati/falsi positivi legacy
    existing_events = _cleanup_existing_event_dicts(
        store.all_events(),
        ref_date=start_time.date(),
    )
    store.replace_events(existing_events)
    logger.info("Storico caricato: %d eventi", store.count)

    # 2. Esegui collector
    collectors = get_collectors()
    all_events, ok_collectors, failed_collectors, collector_runs = run_collectors(
        collectors
    )
    raw_count = len(all_events)
    logger.info("Totale eventi raw: %d (da %d collector)", raw_count, len(ok_collectors))
    if not all_events and collector_runs and not ok_collectors:
        report = {
            "date": start_time.strftime("%Y-%m-%d %H:%M"), "attempted_at": start_time.isoformat(),
            "status": "collection_failed_preserved", "classification_completed": False,
            "collectors_ok": 0, "collectors_total": len(collectors), "collector_runs": collector_runs,
            "failed_collectors": _failed_collector_names(failed_collectors),
            "raw_events": 0, "new_events": 0, "total_stored": store.count,
        }
        _write_report(report, persist_metrics=not dry_run)
        logger.error("No source completed successfully; preserving the archive and its timestamp")
        if not dry_run:
            notify_run_summary(
                new_events=0,
                total_upcoming=sum(1 for ev in store.all_events()
                                   if ev.get("is_hackathon") and _event_is_upcoming_dict(ev)),
                elapsed_seconds=(_now() - start_time).total_seconds(),
                failed_collectors=_failed_collector_names(failed_collectors),
                page_url=config.PUBLIC_SITE_URL,
                collector_runs=collector_runs,
                scan_status="collection_failed_preserved",
                alerts=report.get("alerts"),
            )
        return

    # 3. Deduplicazione vs storico
    new_events = deduplicate_against_store(all_events, store)
    audit.stage("deduplication", all_events, new_events)
    before_manual_decisions = new_events
    new_events = [event for event in new_events if not _manually_rejected(event, review_decisions)]
    audit.stage("manual_decisions", before_manual_decisions, new_events)
    post_dedup_count = len(new_events)
    logger.info("Post dedup: %d nuovi candidati", post_dedup_count)

    # 4. Pre-filtro keyword
    keyword_passed, keyword_discarded = keyword_filter_batch(new_events)
    audit.stage("keyword", new_events, keyword_passed)
    post_keyword_count = len(keyword_passed)
    logger.info(
        "Post keyword filter: %d passati, %d scartati",
        post_keyword_count, keyword_discarded,
    )

    # 4b. Filtra eventi passati rispetto alla data corrente
    pre_date_filter = len(keyword_passed)
    before_date_filter = keyword_passed
    keyword_passed = [
        e for e in keyword_passed if event_temporal_status(e, start_time.date()) != "past"
    ]
    audit.stage("event_date", before_date_filter, keyword_passed)
    post_date_filter = len(keyword_passed)
    logger.info(
        "Post date filter: %d → %d (rimosse %d eventi passati)",
        pre_date_filter, post_date_filter, pre_date_filter - post_date_filter,
    )

    # 5. Filtro LLM
    llm_confirmed, llm_discarded = llm_filter(keyword_passed)
    audit.stage("classification", keyword_passed, llm_confirmed)
    classification_errors = sum(event.classification_status == "error" for event in keyword_passed)
    post_llm_count = len(llm_confirmed)
    review_queue = build_review_queue(
        keyword_passed, llm_confirmed, review_decisions,
        previous=previous_queue, ref_date=start_time.date(),
        published_ids={item.get("id") for item in store.all_events() if item.get("is_hackathon")},
    )
    logger.info(
        "Post LLM filter: %d confermati, %d scartati",
        post_llm_count, llm_discarded,
    )
    logger.info("Review queue: %d candidati dubbi", len(review_queue))

    # ── Protezione anti-sovrascrittura ──
    # Se c'erano candidati keyword ma l'LLM li ha scartati TUTTI con
    # confidence=0.0, è quasi certamente un errore API/parsing invece di
    # una classificazione legittima. Preserva quindi lo storico su disco.
    if post_keyword_count > 0 and post_llm_count == 0:
        if _all_llm_results_failed(keyword_passed):
            logger.warning(
                "⚠️  LLM ha fallito su tutti i %d candidati (probabili errori API) — "
                "storico NON sovrascritto per preservare i dati precedenti.",
                post_keyword_count,
            )

            # A failed attempt must not advance the archive's last successful check.
            report = {
                "date": start_time.strftime("%Y-%m-%d %H:%M"),
                "status": "llm_failed_preserved",
                "collectors_ok": len(ok_collectors),
                "collectors_total": len(collectors),
                "failed_collectors": _failed_collector_names(failed_collectors),
                "collector_runs": collector_runs,
                "raw_events": raw_count,
                "post_dedup": post_dedup_count,
                "post_keyword": post_keyword_count,
                "post_llm": post_llm_count,
                "new_events": 0,
                "total_stored": store.count,
                "review_queue": len(review_queue),
                "attempted_at": start_time.isoformat(),
                "classification_completed": False,
                "classification_errors": len(keyword_passed),
                "candidate_stages": audit.summary(),
            }
            violations = _contract_violations(
                today=start_time.date(), queue=review_queue, decisions=review_decisions,
                archive=store.all_events(),
            )
            if violations:
                _save_candidate_audit(audit)
                _stop_on_contract_violations(
                    violations, report, dry_run=dry_run, store=store, queue=review_queue,
                    on_disk=on_disk, collector_runs=collector_runs,
                    failed_collectors=failed_collectors, start_time=start_time,
                )
            save_review_queue(review_queue)
            _save_candidate_audit(audit)

            # Rigenera comunque HTML e README (con dati dello storico esistente).
            try:
                generate_html()
                logger.info("HTML page rigenerata (storico preservato)")
            except Exception as e:
                logger.warning("Impossibile rigenerare HTML page: %s", e)
            try:
                generate_readme_table()
                logger.info("README.md aggiornato (storico preservato)")
            except Exception as e:
                logger.warning("Impossibile aggiornare README.md: %s", e)

            elapsed = (_now() - start_time).total_seconds()
            _write_report(report, persist_metrics=not dry_run)
            if not dry_run:
                total_upcoming = sum(
                    1 for ev in store.all_events()
                    if ev.get("is_hackathon") and _event_is_upcoming_dict(ev)
                )
                notify_run_summary(
                    new_events=0,
                    total_upcoming=total_upcoming,
                    elapsed_seconds=elapsed,
                    failed_collectors=_failed_collector_names(failed_collectors),
                    page_url=config.PUBLIC_SITE_URL,
                    events=[],
                    collectors_ok=len(ok_collectors),
                    collectors_total=len(collectors),
                    collector_runs=collector_runs,
                    scan_status="llm_failed_preserved",
                    alerts=report.get("alerts"),
                )
            logger.info("=" * 60)
            logger.info("Run completata in %.1f secondi (storico preservato)", elapsed)
            logger.info("=" * 60)
            return

    # 5b. Dedup semantica con LLM (rimuove duplicati con titoli/URL diversi)
    before_llm_dedup = list(llm_confirmed)
    llm_confirmed = llm_dedup(llm_confirmed)
    audit.stage("llm_deduplication", before_llm_dedup, llm_confirmed)
    post_llm_dedup_count = len(llm_confirmed)
    if post_llm_dedup_count < post_llm_count:
        logger.info(
            "Post LLM dedup: %d -> %d unici",
            post_llm_count, post_llm_dedup_count,
        )

    # 5c. Ricontrolla le date della fonte dopo la classificazione.
    pre_date_filter2 = len(llm_confirmed)
    before_date_filter2 = llm_confirmed
    llm_confirmed = [
        e for e in llm_confirmed if event_temporal_status(e, start_time.date()) != "past"
    ]
    audit.stage("post_classification_date", before_date_filter2, llm_confirmed)
    post_date_filter2 = len(llm_confirmed)
    if pre_date_filter2 > post_date_filter2:
        logger.info(
            "Post LLM date filter: %d → %d (rimossi %d eventi passati)",
            pre_date_filter2, post_date_filter2, pre_date_filter2 - post_date_filter2,
        )

    # 5d. Quality gate deterministico (non-Milano / chiaramente passato)
    quality_passed: list[HackathonEvent] = []
    quality_reasons: dict[str, str] = {}
    for event in llm_confirmed:
        ok, reason = _passes_quality_gate(event, start_time.date())
        # Only at publication: archived and manually approved events keep their place.
        if ok and event_temporal_status(event, start_time.date()) != "future":
            ok, reason = False, _UNVERIFIED_EVENT_DATE
        quality_reasons[event.id] = reason
        if ok:
            quality_passed.append(event)
        else:
            if reason in {_UNCERTAIN_EVENT_DATE, _UNVERIFIED_EVENT_DATE}:
                event.is_hackathon = False
                event.classification_status = "insufficient_evidence"
                event.review_status = "needs_review"
                event.review_reason = reason
            logger.info("Quality gate: scartato '%s' (%s)", event.title[:70], reason)
    audit.stage("quality", llm_confirmed, quality_passed, quality_reasons)
    llm_confirmed = quality_passed
    # The final gate can overrule an LLM approval; retain these candidates for
    # review instead of silently losing them after the initial queue was built.
    review_queue = build_review_queue(
        keyword_passed, llm_confirmed, review_decisions,
        previous=review_queue, ref_date=start_time.date(),
        published_ids={item.get("id") for item in store.all_events() if item.get("is_hackathon")},
    )

    # 5e. Dedup fallback deterministico (anche se llm_dedup fallisce parsing)
    pre_fallback_dedup = len(llm_confirmed)
    before_fallback_dedup = llm_confirmed
    llm_confirmed = _deterministic_semantic_dedup(llm_confirmed)
    audit.stage("identity_deduplication", before_fallback_dedup, llm_confirmed)
    if len(llm_confirmed) < pre_fallback_dedup:
        logger.info(
            "Post fallback dedup: %d -> %d unici",
            pre_fallback_dedup,
            len(llm_confirmed),
        )

    # 5f. Dedup finale contro storico, conservando i fatti delle fonti.
    pre_store_dedup = len(llm_confirmed)
    before_store_dedup = llm_confirmed
    llm_confirmed = deduplicate_post_llm_against_store(llm_confirmed, store)
    audit.stage("archive_deduplication", before_store_dedup, llm_confirmed)
    if len(llm_confirmed) < pre_store_dedup:
        logger.info(
            "Post-LLM dedup vs store: %d -> %d unici",
            pre_store_dedup,
            len(llm_confirmed),
        )

    # 6. Salva nuovi hackathon nello storico
    notified_count = len(llm_confirmed)
    audit.stage("publication", keyword_passed, llm_confirmed)
    _save_candidate_audit(audit)
    for event in llm_confirmed:
        event.is_hackathon = True
        store.add_event(event)
        logger.info("%sNuovo hackathon: %s", "[DRY RUN] " if dry_run else "", event.title)

    # 7. Salva report su file (accessibile via /report dal bot)
    report = {
        "date": start_time.strftime("%Y-%m-%d %H:%M"),
        "status": "degraded" if failed_collectors or classification_errors else "completed",
        "collectors_ok": len(ok_collectors),
        "collectors_total": len(collectors),
        "failed_collectors": _failed_collector_names(failed_collectors),
        "collector_runs": collector_runs,
        "raw_events": raw_count,
        "post_dedup": post_dedup_count,
        "post_keyword": post_keyword_count,
        "post_llm": post_llm_count,
        "new_events": notified_count,
        "total_stored": store.count,
        "review_queue": len(review_queue),
        "attempted_at": start_time.isoformat(),
        "classification_completed": classification_errors == 0,
        "classification_errors": classification_errors,
        "candidate_stages": audit.summary(),
        "alias_warnings": _alias_warnings(store.all_events()),
    }

    # 7b. Data contracts: nothing is replaced on disk unless they hold.
    violations = _contract_violations(
        today=start_time.date(), archive=store.all_events(), queue=review_queue,
        published=llm_confirmed, decisions=review_decisions, last_check=start_time.isoformat(),
    )
    if violations:
        _stop_on_contract_violations(
            violations, report, dry_run=dry_run, store=store, queue=review_queue,
            on_disk=on_disk, collector_runs=collector_runs,
            failed_collectors=failed_collectors, start_time=start_time,
        )
    # 8. Salva storico e coda, poi report e metriche: la riga della scansione
    # descrive file già scritti, non un salvataggio che può ancora fallire.
    with publication_transaction(publication_paths, publication_journal):
        store.save_with_timestamp(start_time.isoformat())
        save_review_queue(review_queue)
    _write_report(report, persist_metrics=not dry_run)

    if dry_run:
        logger.info("[DRY RUN] Report: %s", report)

    # 9. Genera pagina HTML statica (docs/index.html → GitHub Pages)
    try:
        generate_html()
        logger.info("HTML page generata: docs/index.html")
    except Exception as e:
        logger.warning("Impossibile generare HTML page: %s", e)

    # 9b. Aggiorna tabella hackathon nel README.md
    try:
        generate_readme_table()
        logger.info("README.md aggiornato con tabella hackathon")
    except Exception as e:
        logger.warning("Impossibile aggiornare README.md: %s", e)

    # 10. Conta hackathon futuri confermati nello storico (per summary)
    total_upcoming = sum(
        1 for ev in store.all_events()
        if ev.get("is_hackathon") and _event_is_upcoming_dict(ev)
    )

    # 11. Invia sempre il summary Telegram (anche se 0 nuovi eventi)
    elapsed = (_now() - start_time).total_seconds()
    if not dry_run:
        notify_run_summary(
            new_events=notified_count,
            total_upcoming=total_upcoming,
            elapsed_seconds=elapsed,
            failed_collectors=_failed_collector_names(failed_collectors),
            page_url=config.PUBLIC_SITE_URL,
            events=llm_confirmed,
            collectors_ok=len(ok_collectors),
            collectors_total=len(collectors),
            collector_runs=collector_runs,
            scan_status=report["status"],
            alerts=report.get("alerts"),
        )

    # Riepilogo finale nei log
    logger.info("=" * 60)
    logger.info("Run completata in %.1f secondi", elapsed)
    logger.info(
        "Risultato: %d raw → %d post-dedup → %d post-kw → %d confermati",
        raw_count, post_dedup_count, post_keyword_count, post_llm_count,
    )
    logger.info("Nuovi hackathon notificati: %d", notified_count)
    logger.info("Hackathon futuri in storico: %d", total_upcoming)
    logger.info("Storico totale: %d eventi", store.count)
    logger.info("=" * 60)


# ─── CLI ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Hackathon Milano Monitor — Aggrega hackathon da fonti multiple"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Esegui senza inviare notifiche Telegram (per test locale)",
    )
    args = parser.parse_args()

    try:
        run_pipeline(dry_run=args.dry_run)
    except DataContractError as exc:
        # Files on disk are the previous scan's; a non-zero exit skips the auto-commit.
        logger.error("Scansione interrotta: %s", exc)
        sys.exit(1)
    except CorruptDataFile as exc:
        # Raised while loading, before any file is written.
        logger.error("Scansione interrotta: %s", exc)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error title=File di dati non leggibile::{exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
