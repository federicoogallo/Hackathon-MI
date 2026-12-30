"""Read the public Starfield Labs hackathon calendar (formerly lablab.ai)."""

import logging
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from models import BaseCollector, HackathonEvent
from utils.collector_health import record_issue
from utils.http import safe_get

logger = logging.getLogger(__name__)

LABLAB_URL = "https://starfieldlabs.ai/ai-hackathons"
_EVENT_PATH = re.compile(r"/ai-hackathons/[a-zA-Z0-9_-]+/?")


class LablabCollector(BaseCollector):

    @property
    def name(self) -> str:
        # Keep the existing source ID for historical baselines and recovery alerts.
        return "lablab"

    def collect(self) -> list[HackathonEvent]:
        response = safe_get(LABLAB_URL)
        if response is None:
            return []
        events = self._parse_html(response.text)
        logger.info("Starfield Labs: %d eventi in corso o in programma", len(events))
        return events

    def _parse_html(self, html: str) -> list[HackathonEvent]:
        """Only active event cards contribute. The JSON-LD listing includes past editions."""
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select('article:has(a[href*="/ai-hackathons/"])')
        events = []
        seen = set()
        malformed = 0

        for card in cards:
            status = card.select_one('[data-slot="status-line"], [data-slot="status"]')
            state = status.get_text(" ", strip=True).casefold() if status else ""
            if state in {"ended", "cancelled", "canceled", "past"}:
                continue
            link = card.select_one('h2 a[href], h3 a[href], [data-slot="title"] a[href]')
            title = link.get_text(" ", strip=True) if link else ""
            if state not in {"live", "open", "upcoming", "running"} or not title:
                malformed += 1
                continue
            try:
                target = urlsplit(urljoin(LABLAB_URL, link["href"]))
            except ValueError:
                malformed += 1
                continue
            if (target.scheme != "https" or target.netloc != "starfieldlabs.ai"
                    or not _EVENT_PATH.fullmatch(target.path)):
                malformed += 1
                continue
            url = f"https://starfieldlabs.ai{target.path.rstrip('/')}"
            if url in seen:
                continue
            seen.add(url)
            description = card.select_one('[data-slot="meta"]')
            venue = card.select_one('[data-slot="pill"]')
            chip = card.select_one('[data-slot="chip"]')
            date = " ".join(chip.get_text(" ", strip=True).split()) if chip else ""
            # Short chips such as "Dec 14 – 22" do not establish an edition.
            if not re.search(r"\b20\d{2}\b", date):
                date = ""
            events.append(HackathonEvent(
                title=title, url=url, source=self.name,
                description=description.get_text(" ", strip=True)[:500] if description else "",
                date_str=date, date_source="event_card" if date else "",
                location=venue.get_text(" ", strip=True) if venue else "",
            ))

        if malformed or not cards:
            record_issue("parse_error", "Unrecognized Starfield Labs calendar or card", LABLAB_URL)
        return events
