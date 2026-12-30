"""
Pre-filtro keyword per ridurre le chiamate al LLM.

Logica:
1. Applica esclusioni e keyword negative, distinguendo premi/workshop accessori
2. Se il testo contiene SOLO anni passati (es. 2024, 2023) → SCARTA (evento passato)
3. Se il testo contiene una keyword positiva → PASSA al LLM (probabile hackathon)
4. Se nessun match → SCARTA (risparmia le limitate chiamate LLM free tier)

Le keyword usano regex con word boundary (\b) per evitare falsi positivi.
"""

import re
import logging
from datetime import datetime

import config
from filters.event_exclusions import event_exclusion_reason
from models import HackathonEvent

logger = logging.getLogger(__name__)

# Carica blacklist manuale (file di testo con una voce per riga, commenti con #)
try:
    _BLACKLIST = []
    _blacklist_path = getattr(config, "BLACKLIST_FILE", None)
    if _blacklist_path and _blacklist_path.exists():
        with open(_blacklist_path, encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if not _line or _line.startswith("#"):
                    continue
                _BLACKLIST.append(_line.lower())
except Exception:
    _BLACKLIST = []

# Compila i pattern una sola volta
_positive_patterns = [re.compile(p, re.IGNORECASE) for p in config.POSITIVE_KEYWORDS]
_negative_patterns = [re.compile(p, re.IGNORECASE) for p in config.NEGATIVE_KEYWORDS]
_year_pattern = re.compile(r'\b(20[0-9]{2})\b')

# Segnali linguistici di annuncio evento (IT/EN).
_announcement_patterns = [
    re.compile(r"\bsi\s+svolger\w*\b", re.I),
    re.compile(r"\bsi\s+terr\w*\b", re.I),
    re.compile(r"\bin\s+programma\b", re.I),
    re.compile(r"\bavra\s+luogo\b", re.I),
    re.compile(r"\b(?:will|is\s+going\s+to)\s+(?:take\s+place|be\s+held)\b", re.I),
]

# Date in forma naturale usate spesso nei teaser/news (es. "9-10 maggio 2026").
_month_names = (
    "gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|"
    "settembre|ottobre|novembre|dicembre|"
    "january|february|march|april|may|june|july|august|september|"
    "october|november|december"
)
_natural_date_pattern = re.compile(
    rf"\b\d{{1,2}}(?:\s*[-/]\s*\d{{1,2}})?\s+(?:{_month_names})\s+20\d{{2}}\b",
    re.I,
)
_milan_pattern = re.compile(r"\bmilan(?:o)?\b", re.I)
_building_event_pattern = re.compile(r"\b(?:hackathon|datathon|makeathon|buildathon|code\s*jam|game\s+jam)\b", re.I)
_contextual_negative_patterns = {
    r"\bvincitor[ei]\b",
    r"\bworkshop\s+(?:gratuito|formativo|introduttivo)\b",
}
_past_event_context = re.compile(
    r"\b(?:si\s+è\s+(?:svolt[oa]|tenut[oa])|(?:è|has)\s+(?:terminat[oa]|conclus[oa]|ended)|"
    r"was\s+held|took\s+place|vincitor[ei]\s+(?:annunciat[oi]|premiat[oi])|"
    r"(?:annunciat[oi]|premiat[oi])\s+(?:i\s+)?vincitor[ei])\b", re.I,
)
_month_numbers = {
    name: index % 12 + 1
    for index, name in enumerate(_month_names.split("|"))
}


def _has_future_building_event(event: HackathonEvent, text: str) -> bool:
    """Allow incidental prizes/workshops through to classification, never publication."""
    if not _building_event_pattern.search(text) or _past_event_context.search(text):
        return False
    today = datetime.now().date()
    if event.has_event_date:
        event_date = event.parsed_date()
        if event_date is not None:
            return event_date >= today

    for match in _natural_date_pattern.finditer(text):
        value = match.group(0)
        day = re.match(r"\d{1,2}", value).group(0)
        month = re.search(rf"\b({_month_names})\b", value, re.I).group(0).lower()
        year = re.search(r"20\d{2}$", value).group(0)
        try:
            if datetime(int(year), _month_numbers[month], int(day)).date() >= today:
                return True
        except ValueError:
            continue
    for year, month, day in re.findall(r"\b(20\d{2})-(\d{2})-(\d{2})\b", text):
        try:
            if datetime(int(year), int(month), int(day)).date() >= today:
                return True
        except ValueError:
            continue
    return False

# URL che sicuramente NON sono pagine evento
_JUNK_URL_PATTERNS = [
    # Profili utente (Devpost, GitHub, ecc.)
    re.compile(r"devpost\.com/[A-Za-z0-9_-]+(/[a-z]+)?/?$", re.I),  # profili e sotto-pagine
    re.compile(r"/users?/[^/]+/?$", re.I),
    # Pagine di listing/ricerca/directory (non evento singolo)
    re.compile(r"eventbrite\.[a-z]+/d/", re.I),
    re.compile(r"eventbrite\.[a-z]+/b/", re.I),          # browse categories
    re.compile(r"eventbrite\.[a-z]+/organizer/", re.I),   # organizer pages
    re.compile(r"allhackathons\.com/", re.I),
    re.compile(r"hackathon\.com/city/", re.I),            # listing per città
    re.compile(r"allevents\.in/", re.I),
    re.compile(r"stayhappening\.com/", re.I),
    re.compile(r"eventitech\.it/events/", re.I),           # aggregatore tech, non fonte primaria
    re.compile(r"itch\.io/jams", re.I),                   # listing game jams
    re.compile(r"ctftime\.org/?$", re.I),                 # homepage CTF
    re.compile(r"hackthedate\.com/?$", re.I),             # homepage calendar
    # Pagine tag/categoria/archivio (non evento singolo)
    re.compile(r"/tag/[^/]+", re.I),                      # qualsiasi /tag/xxx
    re.compile(r"/event-category/", re.I),                # categorie eventi
    re.compile(r"/category/", re.I),                      # categorie generiche
    # Homepage organizzazioni (non evento singolo)
    re.compile(r"fondazionetriulza\.org/?$", re.I),
    re.compile(r"techstars\.com/communities/", re.I),
    re.compile(r"fi\.co/insight/", re.I),
    re.compile(r"smau\.it/.*/Events$", re.I),
    re.compile(r"iniziativa\.cc/", re.I),
    re.compile(r"cyberchallenge\.it/(en/)?(students|workshop)", re.I),
    # Wiki
    re.compile(r"wiki.*/Main_Page", re.I),
    re.compile(r"wiki.*/Pagina_principale", re.I),
    re.compile(r"wikipedia\.org/wiki/", re.I),
    re.compile(r"mediawiki\.org/wiki/", re.I),
    re.compile(r"/wiki/.+/(zh|nl|es|fr|de|ja|ko|pt|ru|ar|hi|he|pl|sv|da|ca|fi|no|cs|sk|hu|ro|tr|uk|vi|id|th|bn|ms)$", re.I),
    re.compile(r"/wiki/.+/Participants", re.I),
    re.compile(r"wiki\.wikimedia\.it/wiki/(Diario|Wikimedia_news)", re.I),
    re.compile(r"planet\.wikimedia\.org", re.I),
    re.compile(r"foss\.events/", re.I),
    # NON blocchiamo news/blog/articoli — possono contenere annunci di
    # hackathon reali (es. polihub.it/news-it/). Il LLM valuta il contenuto.
    # Forum / community / Q&A
    re.compile(r"forum\.freecodecamp\.org/", re.I),
    re.compile(r"meetup\.com/[^/]+/?$", re.I),            # meetup group pages (non eventi)
    # Documenti
    re.compile(r"\.(pdf|doc|docx|ppt|pptx)(\?|$)", re.I),
    # Siti generici non-evento
    re.compile(r"welcometothejungle\.com/", re.I),
    re.compile(r"makerbot\.com/", re.I),
    re.compile(r"citadel\.com/careers/", re.I),
    re.compile(r"yourinspirationweb\.com/", re.I),
    re.compile(r"daryo\.uz/", re.I),
    re.compile(r"gazeta\.uz/", re.I),
    re.compile(r"centralasian\.uz/", re.I),
    # Homepage/listing siti globali
    re.compile(r"globalgamejam\.org/?$", re.I),
    re.compile(r"globalgamejam\.org/jam-sites/\d{4}/?$", re.I),  # listing sedi (non sede singola)
    re.compile(r"globalgamejam\.it/?$", re.I),                     # homepage IGDA Italy
    re.compile(r"meetup\.com/topics/", re.I),                      # topic listing
    re.compile(r"pretix\.eu/", re.I),                              # ticketing (non pagina evento)
    re.compile(r"itch\.io/jam/", re.I),                             # game jam online, non fisica a Milano
    # Aggregatori / piattaforme con dati inaffidabili
    re.compile(r"hackathon\.com/event/", re.I),                    # aggregatore con date sbagliate/stale
    re.compile(r"devfolio\.co/", re.I),                             # quasi esclusivamente hackathon indiani
    re.compile(r"devpost\.com/[A-Za-z0-9_-]+/?$", re.I),           # profili utente devpost
    # CTF / competizioni non milanesi
    re.compile(r"\d{4}\.lac\.tf", re.I),                            # LA CTF (Los Angeles)
    re.compile(r"platform\..*\.lac\.tf", re.I),                     # piattaforma LA CTF
    re.compile(r"foss\.events/", re.I),                             # conferenze FOSS (non hackathon)
    # Aggregatori indiani — generano molti falsi positivi
    re.compile(r"10times\.com/", re.I),                              # aggregatore indiano conferenze/hackathon
    re.compile(r"townscript\.com/", re.I),                           # ticketing/eventi indiani
    re.compile(r"konfhub\.com/", re.I),                              # piattaforma eventi tech India
    # False positive noti (verificati manualmente)
    re.compile(r"eventbrite\.it/e/biglietti-hack-the-agriculture-hackathon-1984749196274", re.I),
    re.compile(r"polihub\.it/news-it/assosoftware-organizza-il-primo-hackathon-su-scala-nazionale", re.I),
    re.compile(r"bo-om\.it/eb_aziende/?$", re.I),
    re.compile(r"issapulire\.com/it/eventi/hackathon\.html", re.I),
    re.compile(r"lu\.ma/wow6yhnn", re.I),
    re.compile(r"lu\.ma/AiCreativeHackathon", re.I),
    re.compile(r"civilweek-vivere\.it/eventi/ideathon-2/?$", re.I),
    re.compile(r"globalgamejam\.it/milano/?$", re.I),
    re.compile(r"globalgamejam\.org/jam-sites/2026/milan-global-game-jam-2026-igda-milan-sae-institute/?$", re.I),
    re.compile(r"esp\.unimi\.it/it/eventi/ecohackathon-2026/?$", re.I),
    re.compile(r"zero\.eu/en/eventi/136252-global-game-jam-4,milano/?$", re.I),
    re.compile(r"levillagebyca\.it/it/community-hackathon-by-ca/?$", re.I),
    re.compile(r"fastweb\.it/fastwebai-hackathon/?$", re.I),
    re.compile(r"instagram\.com/reel/DNne53iIqc2", re.I),
    re.compile(r"events\.raspberrypi\.com/community/6f41b7d6-d731-4376-acf5-c5b5dddb038c", re.I),
    re.compile(r"meta\.wikimedia\.org/wiki/Event:Hardware_tools_for_Wiki/Raspberry_JAM_at_Wikimedia_Hackathon_Milan_2026", re.I),
]


def _is_junk_url(url: str) -> bool:
    """URL chiaramente non una pagina evento."""
    return any(p.search(url) for p in _JUNK_URL_PATTERNS)


def _is_past_event(text: str) -> bool:
    """Verifica se l'evento è chiaramente nel passato.

    Regole:
    - Se il testo contiene almeno un anno e TUTTI gli anni trovati sono < anno corrente → passato
    - Se il testo contiene l'anno corrente o futuro → NON passato (anche se ha anni vecchi)
    - Se il testo non contiene nessun anno → NON passato (lascio decidere al LLM)
    """
    current_year = datetime.now().year
    years = [int(m) for m in _year_pattern.findall(text)]

    if not years:
        return False  # Nessun anno → non posso giudicare, passa al LLM

    # Se c'è almeno un anno >= corrente, non è passato
    if any(y >= current_year for y in years):
        return False

    # Tutti gli anni trovati sono passati
    return True


def _is_event_announcement_teaser(text: str) -> bool:
    """Rileva teaser/news di annuncio evento con data futura e Milano.

    Serve a non scartare subito articoli brevi senza keyword esplicite
    (es. "il 9-10 maggio 2026 a Milano si svolgeranno...").
    """
    if not text:
        return False

    has_announcement = any(p.search(text) for p in _announcement_patterns)
    has_natural_date = bool(_natural_date_pattern.search(text))
    has_milan = bool(_milan_pattern.search(text))

    if not (has_announcement and has_natural_date and has_milan):
        return False

    # Evita teaser chiaramente su eventi passati.
    return not _is_past_event(text)


def keyword_filter(event: HackathonEvent) -> bool:
    """Applica il pre-filtro keyword a un evento.

    Returns:
        True → l'evento deve passare al LLM (o potrebbe essere un hackathon).
        False → candidato escluso dalle regole del pre-filtro.
    """
    text = f"{event.title} {event.description}".strip()
    text_lower = text.lower()

    exclusion_reason = event_exclusion_reason(event.url)
    if exclusion_reason:
        logger.info("Scartato evento verificato: %s — %s", event.title[:80], exclusion_reason)
        return False

    # Starfield's format badge distinguishes online-only events from hybrid ones.
    if event.source == "lablab" and event.location.strip().casefold() == "online":
        return False

    # Step 0b: blacklist manuale → scarta subito se titolo/descrizione combaciano
    for b in _BLACKLIST:
        if b in text_lower:
            logger.info("Scartato per blacklist manuale: %s — blacklist='%s'", event.title[:80], b)
            return False

    # Step 0: URL rumorosi → scarta subito
    if event.url and _is_junk_url(event.url):
        logger.info("Scartato per URL non-evento: %s — %s", event.title[:60], event.url[:80])
        return False

    # Prizes and introductory workshops can be part of a future hackathon.
    # Only these incidental terms are contextual: explicit exclusions stay hard.
    for pattern in _negative_patterns:
        if pattern.search(text):
            if pattern.pattern in _contextual_negative_patterns and _has_future_building_event(event, text):
                continue
            logger.debug("Keyword negativa matchata per: %s", event.title)
            return False

    # Step 2: anno passato → scarta (es. "Hackathon Milano 2024" a febbraio 2026)
    # Una data editoriale non prova che l'evento annunciato sia passato.
    text_with_date = f"{text} {event.date_str}" if event.has_event_date else text
    if _is_past_event(text_with_date):
        logger.info("Scartato evento passato: %s", event.title)
        return False

    # Step 3: keyword positive → passa al LLM
    for pattern in _positive_patterns:
        if pattern.search(text):
            logger.debug("Keyword positiva matchata per: %s", event.title)
            return True

    # Step 3b: teaser annuncio con data futura + Milano → passa al LLM
    # (il LLM deciderà se è davvero un hackathon)
    if _is_event_announcement_teaser(text_with_date):
        logger.debug("Teaser evento matchato per: %s", event.title)
        return True

    # Step 4: nessun match → SCARTA
    logger.debug("Nessuna keyword matchata per: %s (scartato)", event.title)
    return False


def keyword_filter_batch(events: list[HackathonEvent]) -> tuple[list[HackathonEvent], int]:
    """Applica il filtro a una lista di eventi.

    Returns:
        Tupla (eventi_che_passano, conteggio_scartati).
    """
    passed = []
    discarded = 0

    for event in events:
        if keyword_filter(event):
            passed.append(event)
        else:
            discarded += 1
            logger.info("Scartato da keyword filter: %s", event.title)

    return passed, discarded
