"""
Notifiche Telegram via Bot API.

Invia un riepilogo mobile a fine run con nuovi eventi, stato e link al sito.
"""

import logging
from datetime import datetime
from html import escape
from typing import Any

import requests

import config
from utils.event_urls import is_event_url
from utils.scan_metrics import alert_message, alert_subject, is_notable

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/sendMessage"
MAX_EVENT_PREVIEWS = 4
MAX_ALERTS = 6
MAX_CONTRACT_VIOLATIONS = 3

_MONTHS_IT = (
    "gen", "feb", "mar", "apr", "mag", "giu",
    "lug", "ago", "set", "ott", "nov", "dic",
)


def _send_message(
    text: str,
    parse_mode: str = "HTML",
    button_url: str = "",
    button_text: str = "Apri il calendario",
) -> bool:
    """Invia un messaggio Telegram. Ritorna True se successo, False altrimenti."""
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        logger.warning("Telegram non configurato (manca BOT_TOKEN o CHAT_ID)")
        return False

    url = TELEGRAM_API_BASE.format(token=config.TELEGRAM_BOT_TOKEN)
    payload = {
        "chat_id": config.TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    safe_button_url = _safe_http_url(button_url)
    if safe_button_url:
        payload["reply_markup"] = {
            "inline_keyboard": [[{
                "text": button_text,
                "url": safe_button_url,
            }]],
        }

    try:
        response = requests.post(url, json=payload, timeout=15)
        if response.status_code == 200:
            return True
        else:
            logger.error(
                "Telegram API errore %d",
                response.status_code,
            )
            return False
    except requests.exceptions.RequestException as e:
        # Le eccezioni HTTP possono includere l'URL contenente il token del bot.
        logger.error("Errore invio Telegram: %s", type(e).__name__)
        return False


def notify_run_summary(
    new_events: int,
    total_upcoming: int,
    elapsed_seconds: float,
    failed_collectors: list[str],
    page_url: str = "",
    events: list[Any] | None = None,
    collectors_ok: int | None = None,
    collectors_total: int | None = None,
    is_test: bool = False,
    collector_runs: list[dict] | None = None,
    scan_status: str = "completed",
    alerts: list[dict] | None = None,
    contract_violations: list[str] | None = None,
) -> bool:
    """Invia sempre un riepilogo a fine run, anche quando non ci sono novità."""
    text = _format_run_summary(
        new_events=new_events,
        total_upcoming=total_upcoming,
        elapsed_seconds=elapsed_seconds,
        failed_collectors=failed_collectors,
        events=events or [],
        collectors_ok=collectors_ok,
        collectors_total=collectors_total,
        is_test=is_test,
        collector_runs=collector_runs,
        scan_status=scan_status,
        alerts=alerts,
        contract_violations=contract_violations,
    )
    return _send_message(
        text,
        button_url=page_url,
        button_text="🗓 Apri il calendario",
    )


def _format_run_summary(
    new_events: int,
    total_upcoming: int,
    elapsed_seconds: float,
    failed_collectors: list[str],
    events: list[Any],
    collectors_ok: int | None = None,
    collectors_total: int | None = None,
    is_test: bool = False,
    collector_runs: list[dict] | None = None,
    scan_status: str = "completed",
    alerts: list[dict] | None = None,
    contract_violations: list[str] | None = None,
) -> str:
    """Costruisce il testo HTML del riepilogo senza effettuare chiamate di rete.

    Mostra al massimo MAX_EVENT_PREVIEWS eventi per restare leggibile su mobile.
    """
    lines = [
        "🧪 <b>Anteprima · Hackathon Milano</b>"
        if is_test else "🔎 <b>Hackathon Milano · aggiornamento</b>",
        "",
    ]

    interrupted = scan_status in {
        "collection_failed_preserved", "llm_failed_preserved", "contract_failed_preserved",
    }
    limited = scan_status == "degraded" or bool(failed_collectors)
    if interrupted:
        stage = {
            "collection_failed_preserved": "Problema nella raccolta delle fonti.",
            "llm_failed_preserved": "Problema nella classificazione.",
            "contract_failed_preserved": "I dati prodotti violano i contratti sui dati.",
        }[scan_status]
        lines.extend([
            "⚠️ <b>Scansione non completata</b>",
            f"{stage} Archivio precedente preservato.",
        ])
        for violation in (contract_violations or [])[:MAX_CONTRACT_VIOLATIONS]:
            lines.append(f"• {_escape_html(_short_text(violation, 160))}")
        hidden = len(contract_violations or []) - MAX_CONTRACT_VIOLATIONS
        if hidden > 0:
            lines.append(f"<i>+{hidden} nel report della run</i>")
    elif new_events > 0:
        noun = "nuovo evento" if new_events == 1 else "nuovi eventi"
        verb = "trovato" if new_events == 1 else "trovati"
        lines.append(f"✨ <b>{new_events} {noun} {verb}</b>")
    else:
        lines.extend([
            "🟠 <b>Scansione con limitazioni</b>" if limited else "✅ <b>Scansione completata</b>",
            "<i>Nessun nuovo evento confermato nelle fonti raccolte.</i>" if limited
            else "<i>Nessun nuovo evento trovato questa volta.</i>",
        ])

    previews = events[:MAX_EVENT_PREVIEWS]
    if previews:
        lines.extend(["", "<b>Nuovi hackathon</b>"])
        for index, event in enumerate(previews, start=1):
            lines.append(_format_event_preview(event, index))
        hidden = max(0, new_events - len(previews))
        if hidden:
            lines.append(f"<i>+{hidden} altr{'o' if hidden == 1 else 'i'} nel calendario</i>")

    lines.extend(["", "<b>Situazione</b>"])
    event_label = "evento futuro confermato" if total_upcoming == 1 else "eventi futuri confermati"
    lines.append(f"📌 <b>{total_upcoming}</b> {event_label}")

    if collector_runs is not None:
        lines.extend(_format_source_health(collector_runs))
    elif collectors_ok is not None and collectors_total is not None:
        status_icon = "🟢" if not failed_collectors else "🟠"
        lines.append(
            f"{status_icon} <b>{collectors_ok}/{collectors_total}</b> fonti senza errori segnalati"
        )

    if failed_collectors and collector_runs is None:
        lines.append(f"⚠️ Da verificare: {_escape_html(', '.join(failed_collectors))}")

    if alerts:
        lines.extend(_format_alerts(alerts))

    lines.append(f"⏱ {_format_duration(elapsed_seconds)}")

    if is_test:
        lines.extend(["", "<i>Messaggio di prova · nessun dato è stato modificato.</i>"])

    return "\n".join(lines)


def _format_alerts(alerts: list[dict]) -> list[str]:
    """New problems, recoveries and reminders in full; problems already reported in one line."""
    notable = [alert for alert in alerts if is_notable(alert)]
    known = [alert for alert in alerts if not is_notable(alert)]
    lines = ["", "<b>Avvisi</b>"]
    for alert in notable[:MAX_ALERTS]:
        marker = ("✅" if alert.get("kind") == "source_recovered"
                  else "🆕" if alert.get("new") else "🔁")
        lines.append(f"{marker} {_escape_html(alert_message(alert))}")
    if len(notable) > MAX_ALERTS:
        lines.append(f"<i>+{len(notable) - MAX_ALERTS} nel report della run</i>")
    if known:
        names = ", ".join(dict.fromkeys(alert_subject(alert) for alert in known))
        lines.append(f"<i>Ancora attivi, già segnalati: {_escape_html(names)}</i>")
    return lines


def _format_source_health(runs: list[dict]) -> list[str]:
    """Keep partial coverage separate from unavailable and disabled integrations."""
    groups: dict[str, list[str]] = {}
    for run in runs:
        groups.setdefault(run.get("status", "failed"), []).append(str(run.get("name", "?")))
    healthy = len(groups.get("healthy", []))
    empty = len(groups.get("empty", []))
    lines = [f"📡 <b>{len(runs)} integrazioni</b> · {healthy} con risultati · {empty} senza risultati"]
    for status, label in (
        ("degraded", "🟠 Parziali / da verificare"),
        ("blocked", "🔒 Accesso bloccato"),
        ("failed", "⚠️ In errore"),
        ("disabled", "⏸ Disattivate"),
    ):
        names = groups.get(status, [])
        if names:
            lines.append(f"{label} ({len(names)}): {_escape_html(', '.join(sorted(names)))}")
    invalid_links = sorted(str(run["name"]) for run in runs
                           if any(issue.get("kind") == "invalid_url" for issue in run.get("issues", [])))
    if invalid_links:
        lines.append(f"<i>Link non validi esclusi da {_escape_html(', '.join(invalid_links))}.</i>")
    return lines


def _format_event_preview(event: Any, index: int) -> str:
    title = _escape_html(_short_text(_event_value(event, "title") or "Evento senza titolo", 180))
    url = _safe_http_url(str(_event_value(event, "url") or ""))
    date_text = _format_event_date(str(_event_value(event, "date_str") or ""))
    location = _escape_html(_short_text(_event_value(event, "location") or "", 100))

    linked_title = f'<a href="{escape(url, quote=True)}">{title}</a>' if url else title
    lines = [f"{index}. <b>{linked_title}</b>"]

    details = []
    if date_text:
        details.append(f"🗓 {date_text}")
    if location:
        details.append(f"📍 {location}")
    if details:
        lines.append("   " + "  ·  ".join(details))

    return "\n".join(lines)


def _event_value(event: Any, key: str) -> Any:
    if isinstance(event, dict):
        return event.get(key, "")
    return getattr(event, key, "")


def _format_event_date(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value).date()
        return f"{parsed.day} {_MONTHS_IT[parsed.month - 1]} {parsed.year}"
    except ValueError:
        return _escape_html(_short_text(value, 40))


def _short_text(value: Any, limit: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    minutes, remaining = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {remaining} s"
    return f"{remaining} s"


def _safe_http_url(value: str) -> str:
    value = value.strip()
    return value if is_event_url(value) else ""


def _escape_html(text: str) -> str:
    """Escape caratteri speciali HTML per Telegram."""
    return escape(text, quote=False)
