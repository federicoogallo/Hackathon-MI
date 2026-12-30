"""Regression tests for the Starfield Labs calendar and its former lablab source ID."""

from datetime import date
from unittest.mock import patch

import pytest

from collectors.lablab import LABLAB_URL, LablabCollector
from filters.keyword_filter import keyword_filter
from utils.collector_health import track_collector
from utils.event_dates import event_temporal_status


def _card(slug="aurora", state="Open", venue="Milano", date_chip="Mar 6, 2030"):
    return f"""
        <article>
          <h2><a href="/ai-hackathons/{slug}">Aurora Hackathon</a></h2>
          <p data-slot="meta">Build in Milan</p>
          <span data-slot="chip">{date_chip}</span>
          <span data-slot="status"><span data-slot="status-line">{state}</span></span>
          <span data-slot="pill">{venue}</span>
        </article>"""


def test_current_calendar_counts_active_cards_only_and_keeps_remote_events_out_of_classifier():
    html = (_card() + _card("aurora/?utm_source=duplicate") + _card("old", "Ended")
            + _card("remote", "Live", "Online", "Nov 30, 2029 – Jan 31, 2030"))
    with patch("collectors.lablab.safe_get") as fetch, track_collector() as health:
        fetch.return_value.text = html
        onsite, remote = LablabCollector().collect()
    fetch.assert_called_once_with(LABLAB_URL)
    assert not health.issues
    assert onsite.source == "lablab"
    assert onsite.url == "https://starfieldlabs.ai/ai-hackathons/aurora"
    assert (onsite.title, onsite.description, onsite.location) == ("Aurora Hackathon", "Build in Milan", "Milano")
    assert onsite.date_source == "event_card" and keyword_filter(onsite)
    assert event_temporal_status(remote, date(2030, 1, 21)) == "future"
    assert remote.location == "Online" and not keyword_filter(remote)


def test_past_only_is_distinct_from_broken_markup():
    with track_collector() as health:
        assert not LablabCollector()._parse_html(_card(state="Ended"))
    assert not health.issues
    with track_collector() as health:
        assert not LablabCollector()._parse_html("<h1>New calendar</h1>")
    assert health.issues[0]["kind"] == "parse_error"


@pytest.mark.parametrize("date_chip", ["Dates to be announced", "Dec 14 – 22"])
def test_keeps_unknown_dates_unverified_and_flags_bad_cards(date_chip):
    bad = _card().replace('href="/', 'href="https://elsewhere.test/')
    with track_collector() as health:
        [valid] = LablabCollector()._parse_html(bad + _card(state="Unknown") + _card(date_chip=date_chip))
    assert valid.date_str == valid.date_source == ""
    assert health.outcome(1) == "degraded"
