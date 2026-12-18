from typing import List, Dict, Optional
from datetime import datetime, timezone
import httpx
import re

from src.config import settings
from src.scrapers.base import BaseScraper
from src.services import time_span

# Model "pointer" dla treści z social mediów (prawo autorskie + RODO):
# przechowujemy nagłówek + snippet i odsyłamy do oryginału.
SOCIAL_SNIPPET_LIMIT = 300


def event_span_from_full_text(
    title: str,
    text: str,
    published_at: Optional[datetime],
) -> tuple[Optional[datetime], Optional[datetime]]:
    """
    Termin zdarzenia wyłuskany z PEŁNEGO tekstu posta — zanim `make_social_snippet`
    utnie go do 300 znaków.

    7.09.2026 briefing napisał „Dziś odbędzie się zebranie wiejskie" o zebraniu,
    które jest 17 września. Ten sam post Syli stał w bazie dwa razy: wersja
    z 21.08 miała datę w TYTULE („📅 17 września 2026 roku…") i dostała
    `event_at` poprawnie, a przedruk z 6.09 zaczynał się od innego leadu —
    data wypadła poza limit 300 znaków. Model nie zgubił terminu; on go nigdy
    nie zobaczył, bo do bazy trafia sam wypis. Bez `event_at` jedyną datą przy
    wpisie zostaje data publikacji i briefing czyta ją jako datę zdarzenia.

    ⚠️ Limit 300 znaków ZOSTAJE — to decyzja prawna (prawo cytatu + RODO),
    a nie parametr do podkręcenia. Zapisujemy tu FAKT wyczytany z tekstu
    (dzień i godzina), nie cudzy tekst: sama data nie jest utworem. To jedyne
    miejsce w projekcie, gdzie widać pełną treść posta, więc jedyne, gdzie
    ten odczyt jest w ogóle możliwy.

    Kod, nie model — ta sama zasada i ta sama funkcja, co
    `article_processor.parse_date_span`: data stojąca w tekście wprost jest
    zadaniem dla kodu. Kategoryzacja nadpisze to tylko wtedy, gdy pole jest
    puste (warunek `event_at is None`), więc odczyt ze scrapera ma pierwszeństwo
    nad zgadywaniem z wypisu.
    """
    if not published_at:
        return None, None
    return time_span.parse_date_span(f"{title}\n{text}", published_at)


def make_social_snippet(text: str, source_url: str) -> str:
    """Skróć treść posta do snippetu ≤300 znaków (na granicy słowa) + link do oryginału."""
    text = (text or "").strip()
    if len(text) > SOCIAL_SNIPPET_LIMIT:
        cut = text[:SOCIAL_SNIPPET_LIMIT]
        # nie ucinaj w środku słowa
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        text = cut.rstrip(" ,;:.") + "…"
    return f"{text}\n\nPełna treść u źródła: {source_url}"


# Apify oddaje ZNACZNIK zamiast posta, gdy nic nie pobrał (pomiar 30.11.2026):
#   `no_items`      — profil nic nie opublikował w oknie `onlyPostsNewerThan`: poprawna cisza,
#   `not_available` — właściciel pokazuje posty tylko znajomym / zmienił widoczność.
# Do 30.11 każdy znacznik szedł jako „post bez ID” → pusty wynik → `last_success_at`.
# Profil „Sołtys Żabiny” był prywatny od dnia dodania (16.09) i przez 2,5 miesiąca
# nie dał ani jednego wpisu bez żadnego alarmu. Każdy znacznik spoza `QUIET_MARKERS`
# to błąd źródła: `fetch` rzuca, `source_health` wysyła alarm przy zmianie stanu.
QUIET_MARKERS = {"no_items"}


def dataset_error(items) -> Optional[str]:
    """Opis błędu, gdy dataset to WYŁĄCZNIE znaczniki, a któryś nie oznacza ciszy."""
    if not isinstance(items, list):
        return None
    dicts = [i for i in items if isinstance(i, dict)]
    if any(not i.get("error") for i in dicts):
        return None  # są prawdziwe posty — znacznik obok nich nic nie znaczy
    bad = [i for i in dicts if i.get("error") and i.get("error") not in QUIET_MARKERS]
    if not bad:
        return None
    first = bad[0]
    desc = (first.get("errorDescription") or "").strip()[:160]
    return f"Apify: {first.get('error')} — {desc}" if desc else f"Apify: {first.get('error')}"


class ApifyFacebookScraper(BaseScraper):
    """
    Scraper dla postów z Facebooka wykorzystujący Apify API.
    Actor: apify/facebook-posts-scraper

    KONFIGURACJA WYMAGANA:

    1. Załóż konto na Apify: https://apify.com
    2. Pobierz API token z: https://console.apify.com/account/integrations
    3. Wybierz Facebook Posts Scraper actor:
       https://apify.com/apify/facebook-posts-scraper

    4. Dodaj do .env (JEDYNE miejsce na token — do bazy NIE trafia):
       APIFY_API_KEY=apify_api_***********

    5. Utwórz source w bazie z konfiguracją — bez sekretu, same parametry:
       {
         "facebook_page_url": "https://www.facebook.com/serwis.informacyjny.syla",
         "results_limit": 20,
         "caption_text": false,
         "actor_id": "apify/facebook-posts-scraper"
       }

    UŻYCIE:

    source = Source(
        name="Facebook - Syla",
        type="social_media",
        url="https://www.facebook.com/serwis.informacyjny.syla",
        scraping_config={
            "facebook_page_url": "https://www.facebook.com/serwis.informacyjny.syla",
            "results_limit": 20,
            "caption_text": false
        }
    )

    scraper = ApifyFacebookScraper(source_id=source.id, config=source.scraping_config)
    async with scraper:
        articles = await scraper.scrape([source.url], session)

    UWAGA:
    - Koszt: ~$0.25 za 1000 postów (sprawdź pricing Apify)
    - Rate limit: zgodnie z planem Apify
    - Facebook może blokować - używaj odpowiednich actor settings
    - Wspiera ~10+ kont FB (każde jako osobne source w bazie)
    """

    def __init__(self, source_id: int, config: Optional[Dict] = None):
        super().__init__(source_id, config)

        # Sprawdź czy mamy wymagane klucze konfiguracji.
        #
        # Token bierzemy ze ŚRODOWISKA, nie z bazy (24.08.2026). Do tej pory leżał
        # jawnym tekstem w `sources.scraping_config` — w pięciu wierszach, ten sam —
        # więc wypływał przy każdym `select * from sources`, w zrzucie bazy i w każdym
        # podglądzie tabeli przez Adminera. Sekret ma jedno miejsce: `.env`.
        #
        # Odczyt z bazy zostaje jako zejście awaryjne, żeby wdrożenie kodu nie musiało
        # być zsynchronizowane co do minuty z migracją czyszczącą. Po przebiegu
        # `scripts.migrations.strip_apify_key_from_sources` ta gałąź nie ma już danych.
        self.apify_api_key = settings.APIFY_API_KEY or self.config.get('apify_api_key')
        self.facebook_page_url = self.config.get('facebook_page_url')
        self.results_limit = self.config.get('results_limit', 20)
        self.caption_text = self.config.get('caption_text', False)
        # UWAGA: Apify API wymaga ~ zamiast / w nazwie actora
        self.actor_id = self.config.get('actor_id', 'apify~facebook-posts-scraper')
        # Pobieraj tylko posty nowsze niż N dni (domyślnie 2 dni)
        self.only_newer_than_days = self.config.get('only_newer_than_days', 2)
        # Posty zawierające którekolwiek ze słów są pomijane (np. autoreklamy strony)
        self.exclude_keywords = [k.lower() for k in self.config.get('exclude_keywords', [])]

        if not self.apify_api_key:
            raise ValueError(
                "Brak tokenu Apify — ustaw APIFY_API_KEY w backend/.env "
                "(na produkcji: backend/.env.production, potem "
                "`docker compose -f docker-compose.prod.yml up -d --force-recreate backend`, "
                "bo samo `up -d` nie przeładowuje środowiska)"
            )
        if not self.facebook_page_url:
            raise ValueError("Missing 'facebook_page_url' in scraper config")

    async def fetch(self, url: str) -> str:
        """
        Override fetch - zamiast HTML pobieramy JSON z Apify API.

        1. Uruchamiamy Apify actor (task)
        2. Czekamy na zakończenie
        3. Pobieramy wyniki jako JSON
        """
        self.logger.info(f"Starting Apify actor for Facebook page: {self.facebook_page_url}")

        try:
            # Data graniczna - pobieraj tylko posty nowsze niż N dni
            from datetime import timedelta
            since_date = (datetime.now() - timedelta(days=self.only_newer_than_days)).strftime("%Y-%m-%d")

            # Konfiguracja Apify actor run dla facebook-posts-scraper
            actor_input = {
                "startUrls": [{"url": self.facebook_page_url}],
                "resultsLimit": self.results_limit,
                "captionText": self.caption_text,
                "onlyPostsNewerThan": since_date,  # filtruj po dacie - brak duplikatów
            }
            self.logger.info(f"Fetching posts newer than: {since_date}")

            # Uruchom actor
            # Klucz w NAGŁÓWKU, nigdy w adresie: httpx wkleja adres do treści wyjątku,
            # a ta idzie do logu, `sources.last_error` i na Telegram (18.12.2026)
            headers = {"Authorization": f"Bearer {self.apify_api_key}"}
            async with httpx.AsyncClient(timeout=300, headers=headers) as client:
                # POST /v2/acts/{actorId}/runs
                run_url = f"https://api.apify.com/v2/acts/{self.actor_id}/runs"

                self.logger.info(f"Running Apify actor: {self.actor_id}")
                response = await client.post(
                    run_url,
                    json=actor_input,
                )
                response.raise_for_status()
                run_data = response.json()

                run_id = run_data['data']['id']
                self.logger.info(f"Actor run started: {run_id}")

                # Czekaj na zakończenie (polling)
                # W produkcji: użyj webhooks zamiast pollingu
                import asyncio
                max_wait = 300  # 5 minut
                check_interval = 5  # co 5 sekund
                elapsed = 0

                while elapsed < max_wait:
                    await asyncio.sleep(check_interval)
                    elapsed += check_interval

                    # GET /v2/actor-runs/{runId}
                    status_url = f"https://api.apify.com/v2/actor-runs/{run_id}"
                    status_response = await client.get(status_url)
                    status_response.raise_for_status()
                    status_data = status_response.json()

                    status = status_data['data']['status']
                    self.logger.info(f"Actor status: {status} (waited {elapsed}s)")

                    if status in ['SUCCEEDED', 'FAILED', 'ABORTED', 'TIMED-OUT']:
                        break

                if status != 'SUCCEEDED':
                    raise Exception(f"Actor run failed with status: {status}")

                # Pobierz wyniki
                # GET /v2/actor-runs/{runId}/dataset/items
                dataset_url = f"https://api.apify.com/v2/actor-runs/{run_id}/dataset/items"
                dataset_response = await client.get(dataset_url)
                dataset_response.raise_for_status()
                items = dataset_response.json()

                err = dataset_error(items)
                if err:
                    raise RuntimeError(f"{err} ({self.facebook_page_url})")

                # Zwróć JSON jako string (parse() oczekuje str)
                import json
                return json.dumps(items)

        except Exception as e:
            self.logger.error(f"Apify API error: {e}")
            raise

    async def parse(self, html: str, url: str) -> List[Dict]:
        """
        Parse JSON response z Apify do formatu Article.

        Apify Facebook scraper zwraca:
        {
          "posts": [
            {
              "postId": "123456789",
              "text": "Post content...",
              "url": "https://facebook.com/...",
              "timestamp": "2024-01-10T12:00:00Z",
              "imageUrl": "https://...",
              "likes": 42,
              "comments": 5,
              "shares": 2
            }
          ]
        }
        """
        import json

        articles = []

        try:
            data = json.loads(html)  # html jest JSON string

            # Apify zwraca listę bezpośrednio lub w kluczu 'posts'
            posts = data if isinstance(data, list) else data.get('posts', [])

            self.logger.info(f"Parsing {len(posts)} Facebook posts from Apify")

            for post in posts:
                try:
                    # Post ID - unique identifier
                    if post.get('error'):
                        # znacznik Apify (patrz `dataset_error`), nie post
                        self.logger.info(f"Apify: {post.get('error')} — brak postów w oknie")
                        continue
                    post_id = post.get('postId') or post.get('id')
                    if not post_id:
                        self.logger.warning("Post bez ID, pomijam")
                        continue

                    # Tekst posta
                    text = post.get('text') or post.get('message') or post.get('content')
                    if not text:
                        self.logger.warning(f"Post {post_id} bez tekstu, pomijam")
                        continue

                    if self.exclude_keywords:
                        text_lower = text.lower()
                        matched = next((k for k in self.exclude_keywords if k in text_lower), None)
                        if matched:
                            self.logger.info(f"Post {post_id} odfiltrowany (keyword: '{matched}')")
                            continue

                    # Tytuł - pierwsze 100 znaków tekstu lub pierwsze zdanie
                    title = text[:100]
                    if '. ' in title:
                        title = title.split('. ')[0] + '.'
                    if len(text) > 100:
                        title += '...'

                    # URL posta
                    post_url = post.get('url') or post.get('postUrl')
                    if not post_url:
                        # Fallback: generuj URL z post ID
                        post_url = f"https://facebook.com/{post_id}"

                    # Zdjęć z postów FB nie przechowujemy (wizerunek osób — RODO);
                    # image_url pozostaje None, oryginał dostępny pod linkiem posta.

                    # Data publikacji
                    published_at = None
                    timestamp = post.get('timestamp') or post.get('time') or post.get('createdTime')
                    if timestamp:
                        try:
                            # Apify zwraca Unix timestamp (integer)
                            # Bez strefy `fromtimestamp` dawał czas lokalny kontenera:
                            # posty stały w bazie +2 h latem (audyt 11.10.2026, H-3)
                            if isinstance(timestamp, (int, float)):
                                published_at = time_span.from_epoch(timestamp)
                            # Lub ISO string — sprowadzony do naiwnego UTC jak reszta bazy
                            elif isinstance(timestamp, str):
                                parsed = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                                if parsed.tzinfo is not None:
                                    parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
                                published_at = parsed
                        except Exception as e:
                            self.logger.warning(f"Nieprawidłowy timestamp: {timestamp} ({type(timestamp)})")

                    # Model "pointer" (snippet + link) — prawo autorskie / RODO:
                    # nie przechowujemy pełnych tekstów cudzych postów ani zdjęć
                    # (wizerunek osób); pełna treść wyłącznie u źródła.
                    content = make_social_snippet(text, post_url)

                    article_data = {
                        'title': title,
                        'url': post_url,
                        'content': content,
                        'image_url': None,
                        'external_id': f"fb_{post_id}",
                        'author': 'Facebook',  # lub post.get('from', {}).get('name')
                    }

                    if published_at:
                        article_data['published_at'] = published_at

                        # Termin czytamy z PEŁNEGO tekstu, póki go widzimy —
                        # po `make_social_snippet` zostaje 300 znaków i data
                        # zapowiedzianego zdarzenia bywa poza nimi.
                        event_at, event_until = event_span_from_full_text(
                            title, text, published_at
                        )
                        if event_at:
                            article_data['event_at'] = event_at
                            if event_until:
                                article_data['event_until'] = event_until
                            self.logger.info(
                                f"Post {post_id}: termin z pełnej treści {event_at} (UTC)"
                                + (f" do {event_until}" if event_until else "")
                            )

                    articles.append(article_data)
                    self.logger.debug(f"Sparsowano post: {title[:50]}...")

                except (KeyError, TypeError, ValueError) as e:
                    self.logger.warning(f"Parse error dla posta: {e}")
                    continue

            self.logger.info(f"Znaleziono {len(articles)} postów z Facebooka")
            return articles

        except json.JSONDecodeError as e:
            self.logger.error(f"Invalid JSON response from Apify: {e}")
            return []
        except Exception as e:
            self.logger.error(f"Parse error: {e}")
            return []

    async def scrape(self, urls: List[str], session) -> List[int]:
        """
        Override scrape - dla Apify nie iterujemy po URLs,
        tylko wywołujemy raz dla skonfigurowanej strony FB.
        """
        try:
            # Dla Facebook scraper ignorujemy urls parametr,
            # używamy self.facebook_page_url z config
            self.logger.info(f"Scraping Facebook page: {self.facebook_page_url}")

            # Fetch JSON z Apify
            json_data = await self.fetch(self.facebook_page_url)

            # Parse JSON do articles
            articles = await self.parse(json_data, self.facebook_page_url)

            # Save to DB
            saved_ids = await self.save_to_db(articles, session)

            return saved_ids

        except Exception as e:
            self.logger.error(f"Error scraping Facebook via Apify: {e}")
            return []
