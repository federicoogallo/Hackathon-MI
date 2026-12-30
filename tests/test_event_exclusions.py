"""Previously reported events stay excluded across their known URL aliases."""

from datetime import date

import pytest

from filters.event_exclusions import event_exclusion_reason
from filters.keyword_filter import keyword_filter
from main import _cleanup_existing_event_dicts, _passes_quality_gate
from models import HackathonEvent


EXCLUDED_URLS = [
    ("https://www.gsom.polimi.it/knowledge/harvard-hsil-hackathon-2026", "passato"),
    ("https://gsom.polimi.it/en/knowledge/harvard-hsil-hackathon-2026/?utm_source=mail#details", "passato"),
    ("https://luma.com/5fxlxfl5", "passato"),
    ("https://www.lu.ma/5fxlxfl5/?ref=calendar#details", "passato"),
    ("https://lablab.ai/ai-hackathons/milan-ai-week-hackathon/?utm_source=search", "passato"),
    ("https://starfieldlabs.ai/ai-hackathons/milan-ai-week-hackathon", "passato"),
    ("https://www.lablab.ai/ai-hackathons/milan-ai-week-hackathon/project/demo#details", "passato"),
    ("https://www.eventbrite.com/e/ai-agent-olympics-milan-ai-week-hackathon-tickets-1987936520647?aff=search", "passato"),
    ("https://eventbrite.it/e/biglietti-ai-agent-olympics-1987936520647/#tickets", "passato"),
    ("https://gdg.community.dev/events/details/google-gdg-on-campus-polytechnic-university-of-milan-presents-gdg-ai-hack-2026/", "passato"),
    ("https://www.gdg.community.dev/events/details/google-gdg-on-campus-polytechnic-university-of-milan-presents-gdg-ai-hack-2026/?utm_source=mail#details", "passato"),
    ("https://bcg.eightfold.ai/events/candidate/landing?plannedEventId=aQnm026Vg", "duplicato"),
    ("https://bcg.eightfold.ai/events/candidate/registration/?utm_source=mail&plannedEventId=aQnm026Vg#details", "duplicato"),
    ("https://experiencedtalent.bcg.com/events/candidate/registration?plannedEventId=aQnm026Vg", "duplicato"),
    ("https://www.experiencedtalent.bcg.com/events/candidate/landing/?ref=email&plannedEventId=aQnm026Vg#details", "duplicato"),
    ("https://polimi.it/il-politecnico/eventi/dettaglio-evento/innovation-challenge-2026-soluzioni-per-evitare-la-disillusione-dellai", "convegno"),
    ("https://www.polimi.it/il-politecnico/eventi/dettaglio-evento/innovation-challenge-2026-soluzioni-per-evitare-la-disillusione-dellai/?utm_source=mail#details", "convegno"),
    ("https://www.meetup.com/master-the-vibe-milan/events/315691626/?eventOrigin=group_upcoming_events", "talk"),
    ("https://www.meetup.com/it-IT/master-the-vibe-milan/events/315691626/?recId=17b7", "talk"),
    ("https://meta.wikimedia.org/wiki/GLAM_Tool_Hospital/Wikimedia_Hackathon,_Milan_2026", "passato"),
    ("https://meta.wikimedia.org/wiki/GLAM_Tool_Hospital/Wikimedia_Hackathon%2C_Milan_2026#Survey", "passato"),
]


def _candidate(url: str, date_str: str = "") -> HackathonEvent:
    return HackathonEvent(
        title="Hackathon Milano 2026",
        url=url,
        source="web_search",
        description="Hackathon in presenza a Milano con sviluppo di prototipi.",
        location="Milano",
        date_str=date_str,
    )


@pytest.mark.parametrize("url,reason_fragment", EXCLUDED_URLS)
@pytest.mark.parametrize("date_str", ["", "2026-12-01"])
def test_verified_exclusions_override_missing_or_incorrect_future_dates(url, reason_fragment, date_str):
    event = _candidate(url, date_str)

    assert keyword_filter(event) is False
    quality_ok, reason = _passes_quality_gate(event)
    assert quality_ok is False
    assert reason_fragment in reason


@pytest.mark.parametrize("url", [
    "https://www.bcgplatinion.com/hackathon",
    "https://bcg.eightfold.ai/events/candidate/landing?plannedEventId=lj5b3dmvQ",
    "https://experiencedtalent.bcg.com/events/candidate/registration?plannedEventId=aQnm026Vg-new",
    "https://www.gsom.polimi.it/knowledge/harvard-hsil-hackathon-2027",
    "https://gdg.community.dev/events/details/google-gdg-on-campus-polytechnic-university-of-milan-presents-gdg-ai-hack-2027/",
    "https://www.polimi.it/il-politecnico/eventi/dettaglio-evento/innovation-challenge-2027-soluzioni-per-evitare-la-disillusione-dellai",
    "https://luma.com/another-event",
    "https://lablab.ai/ai-hackathons/milan-ai-week-hackathon-2027",
    "https://starfieldlabs.ai/ai-hackathons/milan-ai-week-hackathon-2027",
    "https://www.eventbrite.it/e/biglietti-ai-agent-olympics-1987936520648",
    "https://www.meetup.com/master-the-vibe-milan/events/315691522/",
    "https://www.meetup.com/master-the-vibe-milan/events/3156916260/",
    "https://meta.wikimedia.org/wiki/Wikimedia_Hackathon_2027",
])
def test_other_editions_and_canonical_bcg_remain_eligible(url):
    event = _candidate(url, "2026-10-16")

    assert event_exclusion_reason(url) is None
    assert keyword_filter(event) is True
    assert _passes_quality_gate(event, ref_date=date(2026, 10, 15)) == (True, "ok")


def test_exclusions_match_the_host_and_event_id_not_an_embedded_url():
    assert event_exclusion_reason(
        "https://example.com/?url=https://luma.com/5fxlxfl5"
    ) is None
    assert event_exclusion_reason(
        "https://gsom.polimi.it.example.com/knowledge/harvard-hsil-hackathon-2026"
    ) is None
    assert event_exclusion_reason(
        "https://bcg.eightfold.ai/events/candidate/landing?other=plannedEventId=aQnm026Vg"
    ) is None


def test_cleanup_removes_reported_aliases_and_keeps_official_bcg():
    excluded = [_candidate(url).to_dict() for url, _ in EXCLUDED_URLS]
    canonical = HackathonEvent(
        title="BCG Platinion Hackathon 2026",
        url="https://www.bcgplatinion.com/hackathon",
        source="web_search",
        description="Hackathon BCG Platinion in presenza a Milano il 16–17 ottobre 2026.",
        date_str="2026-10-16",
        location="Milano",
    ).to_dict()

    cleaned = _cleanup_existing_event_dicts(
        [*excluded, canonical], ref_date=date(2026, 9, 19)
    )

    assert cleaned == [canonical]


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/p/DdW5fHmKP63/",
    "https://instagram.com/p/DdZILhLiqVC?utm_source=share",
    "https://www.linkedin.com/posts/bainsa_applications-for-bainsa-accessibility-hackathon-activity-7506341576797929472-pTsQ",
    "https://it.linkedin.com/posts/bainsa_activity-7506341576797929472-pTsQ?trk=share",
    "https://www.linkedin.com/feed/update/urn:li:activity:7506341576797929472/",
])
def test_finished_bainsa_edition_cannot_return_via_social_aliases(url):
    assert "26 settembre 2026" in event_exclusion_reason(url)


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/bainsa_bocconi/",
    "https://www.instagram.com/p/NewEdition2027/",
    "https://www.linkedin.com/posts/bainsa_activity-7506341576797929473-new",
    "https://www.linkedin.com/posts/bainsa_activity-75063415767979294720-other",
    "https://notlinkedin.com/posts/bainsa_activity-7506341576797929472-pTsQ",
])
def test_bainsa_exclusion_does_not_block_organizer_or_other_editions(url):
    assert event_exclusion_reason(url) is None


def test_an_excluded_page_kept_only_as_alias_still_removes_the_stored_event():
    # Innovation Challenge 2026 was archived under a Politecnico listing URL, with
    # the excluded event page among its aliases.
    stored = _candidate(
        "https://polimi.it/il-politecnico/eventi?tx_filterevent_newsfilterevent%5BcurrentPage%5D=2",
        "2026-12-01",
    ).to_dict()
    stored["alternate_urls"] = [
        "https://polimi.it/il-politecnico/eventi/dettaglio-evento/"
        "innovation-challenge-2026-soluzioni-per-evitare-la-disillusione-dellai"
    ]

    assert _cleanup_existing_event_dicts([stored], ref_date=date(2026, 10, 24)) == []


def test_a_duplicate_page_among_aliases_keeps_the_official_event():
    official = HackathonEvent(
        title="BCG Platinion Hackathon 2026",
        url="https://www.bcgplatinion.com/hackathon",
        source="web_search",
        description="Hackathon BCG Platinion in presenza a Milano il 16–17 ottobre 2026.",
        date_str="2026-10-16",
        location="Milano",
        alternate_urls=["https://bcg.eightfold.ai/events/candidate/landing?plannedEventId=aQnm026Vg"],
    )

    assert _passes_quality_gate(official, ref_date=date(2026, 10, 1)) == (True, "ok")
    assert _cleanup_existing_event_dicts([official.to_dict()], ref_date=date(2026, 10, 1)) == [official.to_dict()]
    # The duplicate page itself is still rejected when it arrives as a candidate.
    assert "duplicato" in _passes_quality_gate(_candidate(official.alternate_urls[0]))[1]
