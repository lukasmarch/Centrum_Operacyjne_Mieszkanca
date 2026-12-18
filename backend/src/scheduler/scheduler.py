"""
Main scheduler using APScheduler
Manages all periodic tasks
"""
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_ERROR, EVENT_JOB_MISSED, EVENT_JOB_SUBMITTED
import atexit
import traceback
import threading
from datetime import datetime, timedelta

from src.scheduler.weather_job import run_weather_job
from src.scheduler.article_job import (
    run_article_job,
    run_energa_job,
    run_imgw_job,
    run_midday_article_job,
    run_storm_watch_job,
)
from src.scheduler.ai_jobs import run_ai_job, run_categorization_catchup_job
from src.scheduler.summary_job import run_summary_job, run_summary_refresh_job
from src.scheduler.gus_job import run_gus_job
from src.scheduler.cinema_job import run_cinema_job
from src.scheduler.traffic_job import run_traffic_job
from src.scheduler.newsletter_job import run_weekly_newsletter, run_daily_newsletter
from src.scheduler.air_quality_job import run_air_quality_job
from src.scheduler.ceidg_job import run_ceidg_job
from src.scheduler.bip_knowledge_job import run_bip_knowledge_job
from src.scheduler.legal_acts_job import run_legal_acts_job
from src.scheduler.council_job import run_council_job
from src.scheduler.openai_credit_job import run_openai_credit_job
from src.scheduler.embedding_job import run_embedding_job
from src.scheduler.places_job import run_places_job
from src.scheduler.health_job import run_health_job
from src.scheduler.proactive_alerts_job import run_proactive_alerts
from src.scheduler.alert_push_job import run_alert_push
from src.scheduler.trial_expiry_job import run_trial_expiry
from src.scheduler.business_report_job import run_business_reports
from src.scheduler.retention_job import run_retention_job
from src.scheduler import job_runs
from src.utils.logger import setup_logger

logger = setup_logger("Scheduler")

# Initialize scheduler with Polish timezone
# misfire_grace_time: domyślnie 1 s — job, który wystartowałby kilka minut później
# (zajęta pula wątków, wolny start kontenera), był po cichu pomijany. coalesce:
# po przerwie jeden przebieg zamiast serii zaległych (F-033)
scheduler = BackgroundScheduler(
    timezone='Europe/Warsaw',
    job_defaults={'misfire_grace_time': 300, 'coalesce': True},
)

# Rate limit state: {job_id: datetime_last_sent}
# Moduł-poziomowy singleton — przeżywa wszystkie wywołania listenerów w procesie
_alert_last_sent: dict = {}
_alert_lock = threading.Lock()


def _send_admin_alert(job_id: str, exception: Exception, traceback_str: str) -> None:
    """
    Alarm do admina, gdy job schedulera crasha: Telegram, potem e-mail.

    SYNC — wywoływana z wątku APScheduler (nie może używać async/await).
    Rate limit: max 1 email/job/ADMIN_ALERT_RATE_LIMIT_HOURS godzin.
    Połyka wszystkie wyjątki — awaria alertu nie może wpłynąć na scheduler.
    """
    try:
        from src.config import settings

        now = datetime.now()
        rate_limit = timedelta(hours=settings.ADMIN_ALERT_RATE_LIMIT_HOURS)

        with _alert_lock:
            last_sent = _alert_last_sent.get(job_id)
            if last_sent and (now - last_sent) < rate_limit:
                logger.debug(
                    f"Alert rate-limited dla '{job_id}' "
                    f"(następny po {(last_sent + rate_limit).strftime('%H:%M:%S')})"
                )
                return
            # Zapisz PRZED wysyłką — ochrona przy Resend timeout (nie zalewa API przy awarii Resend)
            _alert_last_sent[job_id] = now

        exc_type = type(exception).__name__
        from src.utils.redact import redact
        exc_message = redact(exception)
        traceback_str = redact(traceback_str)

        # Telegram NIEZALEŻNIE od poczty (audyt 11.10.2026, F-020): alarm szedł
        # wyłącznie przez Resend, więc awaria poczty (31.08) albo jobu wysyłki
        # newslettera nie dawała sygnału żadnym kanałem.
        from src.services.admin_telegram import send_admin_telegram
        send_admin_telegram(f"🔴 Job „{job_id}” padł: {exc_type}: {exc_message[:300]}")

        if not settings.ADMIN_ALERT_EMAIL:
            return
        if not settings.RESEND_API_KEY:
            logger.warning("ADMIN_ALERT_EMAIL ustawiony ale brak RESEND_API_KEY — alert pominięty")
            return
        tb_snippet = traceback_str[-2000:] if len(traceback_str) > 2000 else traceback_str
        timestamp = now.strftime("%Y-%m-%d %H:%M:%S")

        subject = f"[ALERT] Scheduler job '{job_id}' crashed — {exc_type}"
        html_body = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{ font-family: monospace; background: #f5f5f5; padding: 20px; color: #222; }}
    .card {{ background: #fff; border-left: 4px solid #d32f2f; padding: 20px;
             border-radius: 4px; max-width: 700px; }}
    h2 {{ color: #d32f2f; margin-top: 0; font-size: 18px; }}
    .label {{ color: #666; font-size: 12px; text-transform: uppercase; margin: 12px 0 4px; }}
    .value {{ background: #f0f0f0; padding: 8px 12px; border-radius: 3px; word-break: break-all; }}
    pre {{ background: #1e1e1e; color: #f8f8f2; padding: 16px; border-radius: 4px;
           font-size: 12px; white-space: pre-wrap; word-break: break-word; }}
    .footer {{ margin-top: 20px; font-size: 11px; color: #999; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>Scheduler Job Failed</h2>
    <div class="label">Job ID</div>
    <div class="value">{job_id}</div>
    <div class="label">Exception Type</div>
    <div class="value">{exc_type}</div>
    <div class="label">Message</div>
    <div class="value">{exc_message}</div>
    <div class="label">Timestamp</div>
    <div class="value">{timestamp}</div>
    <div class="label">Traceback (ostatnie 2000 znaków)</div>
    <pre>{tb_snippet}</pre>
    <div class="footer">
      Centrum Operacyjne Mieszkańca — Automated Alert<br>
      Rate limit: 1 alert / {settings.ADMIN_ALERT_RATE_LIMIT_HOURS}h per job
    </div>
  </div>
</body>
</html>"""

        import resend as resend_lib
        resend_lib.api_key = settings.RESEND_API_KEY
        resend_lib.Emails.send({
            "from": f"{settings.NEWSLETTER_FROM_NAME} <{settings.NEWSLETTER_FROM_EMAIL}>",
            "to": [settings.ADMIN_ALERT_EMAIL],
            "subject": subject,
            "html": html_body,
        })
        logger.info(
            f"Admin alert wysłany dla '{job_id}' ({exc_type}) → {settings.ADMIN_ALERT_EMAIL}"
        )

    except Exception as alert_exc:
        # CRITICAL: nigdy nie propaguj błędu alertu — log i połknij
        logger.error(f"Błąd wysyłki alertu admina dla '{job_id}': {alert_exc}")


def _is_internal(job_id: str) -> bool:
    """Joby techniczne (`__catch_up__`) zapisują przebiegi same, z terminem oryginału."""
    return job_id.startswith("__")


def _job_submitted_listener(event):
    if not _is_internal(event.job_id):
        times = getattr(event, "scheduled_run_times", None) or [None]
        job_runs.record_started(event.job_id, times[-1])


def _job_executed_listener(event):
    """Log successful job executions"""
    logger.info(f"✓ Job '{event.job_id}' executed successfully")
    if not _is_internal(event.job_id):
        job_runs.record_finished(event.job_id, event.scheduled_run_time)


def _job_error_listener(event):
    """Log job errors with traceback and send admin alert"""
    if not event.traceback:
        tb_str = "(brak traceback)"
    elif isinstance(event.traceback, str):
        tb_str = event.traceback
    else:
        try:
            tb_str = "".join(traceback.format_tb(event.traceback))
        except TypeError:
            tb_str = str(event.traceback)
    logger.error(
        f"✗ Job '{event.job_id}' raised {type(event.exception).__name__}: {event.exception}\n{tb_str}"
    )
    if not _is_internal(event.job_id):
        job_runs.record_finished(
            event.job_id, event.scheduled_run_time,
            error=f"{type(event.exception).__name__}: {event.exception}",
        )
    _send_admin_alert(
        job_id=event.job_id,
        exception=event.exception,
        traceback_str=tb_str,
    )


def _job_missed_listener(event):
    """Log missed job executions"""
    logger.warning(f"⚠ Job '{event.job_id}' missed its scheduled run time")
    if not _is_internal(event.job_id):
        job_runs.record_missed(event.job_id, event.scheduled_run_time)


def _run_catch_up(plan: list) -> None:
    """Zaległe joby PO KOLEI, w kolejności terminów — jeden wątek, więc łańcuch
    scraping → AI → osadzanie → briefing → mail nie nachodzi na siebie.
    Przebieg zapisany z terminem ORYGINAŁU: następny restart go nie powtórzy."""
    for fire, job_id in plan:
        job = scheduler.get_job(job_id)
        if job is None:
            continue
        logger.info(f"↻ Nadrabiam '{job_id}' (termin {fire:%Y-%m-%d %H:%M} UTC)")
        job_runs.record_started(job_id, fire, catch_up=True)
        try:
            job.func(*job.args, **job.kwargs)
            job_runs.record_finished(job_id, fire)
        except Exception as exc:  # noqa: BLE001 — jeden zaległy job nie blokuje reszty
            logger.error(f"✗ Nadrabianie '{job_id}' padło: {exc}")
            job_runs.record_finished(job_id, fire, error=f"{type(exc).__name__}: {exc}")
            _send_admin_alert(job_id=job_id, exception=exc, traceback_str=traceback.format_exc())


def _schedule_catch_up() -> None:
    """Po starcie: co przepadło przez restart — patrz `job_runs.plan_catch_up`."""
    from apscheduler.triggers.interval import IntervalTrigger as _Interval

    now = datetime.utcnow()
    memory_start = job_runs.mark_scheduler_start()
    specs = []
    for job in scheduler.get_jobs():
        if _is_internal(job.id):
            continue
        if isinstance(job.trigger, _Interval):
            specs.append(job_runs.JobSpec(job.id, lambda _n: None, interval=job.trigger.interval))
        else:
            specs.append(job_runs.JobSpec(
                job.id, lambda n, t=job.trigger: job_runs.cron_previous_fire(t, n),
            ))
    plan = job_runs.plan_catch_up(
        specs, job_runs.load_history(now - timedelta(days=1)), memory_start, now,
    )
    if not plan:
        logger.info("Nadrabianie po restarcie: nic nie przepadło")
        return

    interval_ids = {s.job_id for s in specs if s.interval is not None}
    cron_plan = [(f, j) for f, j in plan if j not in interval_ids]
    start_at = datetime.now(scheduler.timezone) + timedelta(seconds=30)
    for _fire, job_id in plan:
        if job_id in interval_ids:
            # Cykliczne: zwykły przebieg za 30 s zamiast pełnego interwału od startu
            scheduler.modify_job(job_id, next_run_time=start_at)
    if cron_plan:
        logger.warning(f"Nadrabianie po restarcie: {[j for _f, j in cron_plan]}")
        scheduler.add_job(
            func=_run_catch_up, args=[cron_plan], trigger='date', run_date=start_at,
            id='__catch_up__', name='Nadrabianie po restarcie', replace_existing=True,
        )


def start_scheduler():
    """
    Start all scheduled jobs

    DAILY PIPELINE (1x per day at 6:00 AM):
    1. Article Scraping (6:00) - fetch new articles from sources
    2. AI Processing (6:15) - categorize up to 100 articles (processed=True, ~32 min)
    3. Daily Summary (7:00) - generate summary for yesterday (requires processed articles)

    This sequence ensures articles are scraped AND fully processed before summary generation.
    Summary runs at 7:00 to allow AI processing to complete (batch=100 takes ~32 minutes).
    """

    # Weather update every hour
    scheduler.add_job(
        func=run_weather_job,
        trigger=IntervalTrigger(hours=1),
        id='weather_update',
        name='Update weather data',
        replace_existing=True
    )

    # Air Quality update every 4 hours (Airly API limits)
    scheduler.add_job(
        func=run_air_quality_job,
        trigger=IntervalTrigger(hours=4),
        id='air_quality_update',
        name='Update Air Quality (Airly)',
        replace_existing=True
    )

    # Traffic cache update every 4 hours (Gemini API - kosztowne)
    # Runs at: 2:00, 6:00, 10:00, 14:00, 18:00, 22:00 (6 calls/day)
    scheduler.add_job(
        func=run_traffic_job,
        trigger=CronTrigger(hour='2,6,10,14,18,22', minute=0),
        id='traffic_update',
        name='Update Traffic Cache (Gemini)',
        replace_existing=True
    )

    # Article scraping once daily at 6:00 AM PL time (STEP 1 of daily pipeline)
    scheduler.add_job(
        func=run_article_job,
        trigger=CronTrigger(hour=6, minute=0),
        id='article_update',
        name='Update articles',
        replace_existing=True
    )

    # Energa (wyłączenia prądu) — dodatkowo w ciągu dnia co 3h (poranny run
    # pokrywa 6:00); komunikaty o awariach tracą wartość po fakcie
    scheduler.add_job(
        func=run_energa_job,
        trigger=CronTrigger(hour='9,12,15,18,21', minute=5),
        id='energa_update',
        name='Update Energa outages (RSS, co 3h)',
        replace_existing=True
    )

    # Kategoryzacja wpisów, które przyszły MIĘDZY pełnymi przebiegami.
    # Dziesięć minut po Enerdze, bo to jedyne źródło chodzące poza rozkładem
    # 6:00/13:00 — a jego komunikaty są dokładnie tym rodzajem materiału,
    # który traci wartość, czekając do rana (`run_categorization_catchup`).
    # Sama kategoryzacja: bez wydarzeń, bez briefingu, bez newslettera.
    scheduler.add_job(
        func=run_categorization_catchup_job,
        trigger=CronTrigger(hour='9,12,15,18,21', minute=15),
        id='ai_categorization_catchup',
        name='Kategoryzacja uzupełniająca (po Enerdze)',
        replace_existing=True
    )

    # ── Wartownik sztormowy ────────────────────────────────────────────────
    # 22.08.2026: przez gminę przeszła nawałnica, Energa zgłosiła wyłączenia
    # w trzech sołectwach, mieszkaniec zgłosił brak wody — a strona milczała,
    # bo Facebooka poza profilem gminy czytamy raz na dobę (Apify kosztuje).
    # Ten job sprawdza, czy dzień jest zwyczajny (IMGW, Energa, wypadek w gminie),
    # a gdy nie jest — PYTA redakcję na Telegramie. Płatne źródła dopiero po
    # zgodzie (`services/storm_alerts.py`); odstęp i godziny — `storm_policy.py`.
    scheduler.add_job(
        func=run_storm_watch_job,
        trigger=IntervalTrigger(minutes=10),
        id='storm_watch',
        name='Wartownik sztormowy (pyta na Telegramie, FB po zgodzie)',
        replace_existing=True
    )

    # Ostrzeżenia meteo wprost z API IMGW (od 14.12.2026). Wcześniej docierały
    # tylko przepisane przez gminę lub profile FB — `scrapers/imgw_warnings.py`.
    # Minuta 7 i 37: poza :00/:30, kiedy chodzą pogoda, ruch i wartownik.
    scheduler.add_job(
        func=run_imgw_job,
        trigger=CronTrigger(minute='7,37'),
        id='imgw_update',
        name='Ostrzeżenia meteo IMGW (API, co 30 min)',
        replace_existing=True
    )

    # ── Popołudniowy przebieg (13:00–13:45) ────────────────────────────────
    # Poranny pipeline o 6:00 zastaje urząd, BIP, ZGK i Powiat przed publikacją:
    # briefing z 7:00 składał się w całości z materiału wczorajszego, a strona
    # do następnego ranka nie pokazywała nic z bieżącego dnia. Tylko źródła
    # darmowe (RSS/HTML) — Facebook chodzi przez płatne Apify i publikuje rano.
    scheduler.add_job(
        func=run_midday_article_job,
        trigger=CronTrigger(hour=13, minute=0),
        id='article_update_midday',
        name='Update articles — midday (bez Apify)',
        replace_existing=True
    )

    scheduler.add_job(
        func=run_ai_job,
        trigger=CronTrigger(hour=13, minute=15),
        id='ai_processing_midday',
        name='AI article processing — midday',
        replace_existing=True
    )

    scheduler.add_job(
        func=run_summary_refresh_job,
        trigger=CronTrigger(hour=13, minute=30),
        id='daily_summary_refresh',
        name='Refresh daily summary (nadpisuje poranny, bez pusha)',
        replace_existing=True
    )

    scheduler.add_job(
        func=run_embedding_job,
        trigger=CronTrigger(hour=13, minute=45),
        id='embedding_update_midday',
        name='Embed midday articles for RAG',
        replace_existing=True
    )

    # AI processing once daily at 6:15 AM PL time (STEP 2 of daily pipeline)
    # Processes up to 100 articles (batch_size=100), takes ~32 minutes
    scheduler.add_job(
        func=run_ai_job,
        trigger=CronTrigger(hour=6, minute=15),
        id='ai_processing',
        name='AI article processing (batch=100)',
        replace_existing=True
    )

    # Embedding job at 6:50 AM PL time (STEP 2.5 - po AI processing)
    scheduler.add_job(
        func=run_embedding_job,
        trigger=CronTrigger(hour=6, minute=50),
        id='embedding_update',
        name='Embed new articles for RAG (text-embedding-3-small)',
        replace_existing=True
    )

    # Daily summary generation at 7:00 AM PL time (STEP 3 of daily pipeline)
    # Runs 45 minutes after AI processing to ensure all articles are categorized
    scheduler.add_job(
        func=run_summary_job,
        trigger=CronTrigger(hour=7, minute=0),
        id='daily_summary',
        name='Generate daily summary',
        replace_existing=True
    )

    # GUS statistics update quarterly (Jan, Apr, Jul, Oct) at 4:00 AM
    # Data publikowane raz na rok, quarterly refresh wystarczy
    scheduler.add_job(
        func=run_gus_job,
        trigger=CronTrigger(month='1,4,7,10', day=1, hour=4, minute=0),
        id='gus_update',
        name='Update GUS statistics (quarterly)',
        replace_existing=True
    )

    # Cinema Repertoire update daily at 8:00 AM
    scheduler.add_job(
        func=run_cinema_job,
        trigger=CronTrigger(hour=8, minute=0),
        id='cinema_update',
        name='Update Cinema Repertoire',
        replace_existing=True
    )

    # CEIDG Business sync - weekly on Sunday at 3:00 AM
    # Data doesn't change often, weekly sync is sufficient
    scheduler.add_job(
        func=run_ceidg_job,
        trigger=CronTrigger(day_of_week='sun', hour=3, minute=0),
        id='ceidg_sync',
        name='Sync CEIDG businesses',
        replace_existing=True
    )

    # Wiedza stała z BIP — co niedzielę 4:00, ale za każdym razem ĆWIERĆ działów
    # (`bip_knowledge.sections_for_week`) i wyłącznie NOWE dokumenty — tych z bazy
    # nie pobieramy ponownie (ani stron, ani PDF-ów).
    # Do 12.11.2026 cała wiedza szła jedną serią w pierwszą niedzielę miesiąca
    # (razem z pełnym skanem aktów ~425 żądań) — po niej przyszła trzecia blokada
    # BIP. Typowy przebieg dziś: 4–5 stron działów.
    scheduler.add_job(
        func=run_bip_knowledge_job,
        trigger=CronTrigger(day_of_week='sun', hour=4, minute=0),
        id='bip_knowledge',
        name='Wiedza stała z BIP (statut, procedury, podatki)',
        replace_existing=True
    )

    # Akty prawne (uchwały Rady, zarządzenia Wójta) — niedziela 5:30.
    # Godzinę PO wiedzy stałej, bo oba biją w ten sam mały serwer gminy i nie ma
    # powodu, żeby robiły to jednocześnie. Tygodniowo wystarcza: sesja Rady jest
    # raz w miesiącu, a akt prawny raz podjęty nie zmienia treści — przebieg
    # dokłada nowe pozycje i odświeża STATUS (uchylona/zmieniona).
    # Wyłącznie przyrostowo: 2–3 strony listy + szczegóły NOWYCH aktów. Pełny skan
    # statusów raz w miesiącu usunięty 12.11.2026 — znanych aktów nie pobieramy.
    # 5:30, nie 5:00: limit godzinowy w `polite` jest kroczący, przebieg wiedzy
    # stałej z 4:00 musi z niego wypaść.
    scheduler.add_job(
        func=run_legal_acts_job,
        trigger=CronTrigger(day_of_week='sun', hour=5, minute=30),
        id='legal_acts',
        name='Akty prawne z BIP (uchwały Rady, zarządzenia Wójta)',
        replace_existing=True
    )

    # Sesje Rady Gminy — 14:00 i 20:00, tego samego dnia co obrady (2026-08-27).
    #
    # **Do 27.08 job chodził o 4:30 i to była zła godzina.** Uzasadniała ją troska
    # o CPU — transkrypcja nie miała konkurować z pipeline'em 6:00 — czyli argument
    # o zasobach, nie o mieszkańcu. Sesja zaczyna się o 10:00 i trwa 1,5–3 h
    # (XXIII: 86 min), więc przy przebiegu nad ranem skrót z wtorkowych obrad
    # trafiał na stronę w środę. Cała wartość tej funkcji leży w tym, że powstaje
    # w dniu obrad — BIP publikuje protokoły PDF-em tygodnie później.
    #
    # 14:00 bierze typowy przypadek (koniec ~11:30–13:00 + kwadrans, aż YouTube
    # domknie VOD), 20:00 jest dogrywką na obrady przeciągnięte i sesje
    # nadzwyczajne popołudniowe. Od 26.10.2026 przebieg w dzień bez sesji
    # w kalendarzu kończy się na zapytaniu do NASZEJ bazy
    # (`council_job.session_window_open`); kanał YouTube gminy (jedno żądanie RSS)
    # pytamy od dnia obrad do dwóch dni po nich + w poniedziałek o 14:00.
    # `MAX_SESSIONS_PER_RUN` pilnuje rachunku za Whisper.
    # Skrót kończy w stanie `pending` — publikuje człowiek, patrz council_job.
    scheduler.add_job(
        func=run_council_job,
        trigger=CronTrigger(hour='14,20', minute=0),
        id='council_sessions',
        name='Skróty sesji Rady Gminy (do akceptacji)',
        replace_existing=True
    )

    # Local Places update — weekly on Monday at 5:00 AM (Gemini Maps grounding)
    scheduler.add_job(
        func=run_places_job,
        trigger=CronTrigger(day_of_week='mon', hour=5, minute=0),
        id='places_update',
        name='Update local places (Gemini Maps)',
        replace_existing=True
    )

    # Strażnik kredytów OpenAI — co godzinę o :40, więc wyczerpanie wychodzi
    # najpóźniej o 4:40, przed briefingiem (5:00) i kategoryzacją (6:15).
    # Alert na Telegram tylko przy zmianie stanu — patrz openai_credit_job.
    scheduler.add_job(
        func=run_openai_credit_job,
        trigger=CronTrigger(minute=40),
        id='openai_credit_probe',
        name='Strażnik kredytów OpenAI (alert Telegram)',
        replace_existing=True
    )

    # Health schedules update — weekly on Monday at 6:30 AM
    scheduler.add_job(
        func=run_health_job,
        trigger=CronTrigger(day_of_week='mon', hour=6, minute=30),
        id='health_update',
        name='Update health schedules (clinics + pharmacies)',
        replace_existing=True
    )

    # Tygodniowy raport dla firm z wizytówkami — poniedziałek 8:30
    #
    # Było raz na miesiąc. Raport docierał wtedy, gdy właściciel firmy dawno
    # zapomniał, co w tym czasie robił, a przyrost z 30 dni nie mówi, która
    # okazja zadziałała. Poniedziałek rano: właściciel planuje tydzień i ma
    # świeżo w pamięci poprzedni.
    #
    # ⚠️ Identyfikator zmieniony, więc APScheduler doda nowe zadanie zamiast
    # nadpisać stare. Po wdrożeniu skasować `business_monthly_report` z tabeli
    # zadań, inaczej 1. dnia miesiąca wyjdzie drugi raport z tym samym oknem.
    scheduler.add_job(
        func=run_business_reports,
        trigger=CronTrigger(day_of_week='mon', hour=8, minute=30),
        id='business_weekly_report',
        name='Send weekly business reports',
        replace_existing=True
    )

    # Weekly Newsletter - Saturday at 10:00 AM (Sprint 2)
    scheduler.add_job(
        func=run_weekly_newsletter,
        trigger=CronTrigger(day_of_week='sat', hour=10, minute=0),
        id='newsletter_weekly',
        name='Send weekly newsletter',
        replace_existing=True
    )

    # Daily Newsletter (Premium) - Mon-Fri at 7:15 AM (Sprint 2)
    # Runs AFTER daily summary (7:00) to ensure AI processing is complete
    # Timeline: scraping (6:00) → AI (6:15, ~32min) → summary (7:00) → newsletter (7:15)
    scheduler.add_job(
        func=run_daily_newsletter,
        trigger=CronTrigger(day_of_week='mon-fri', hour=7, minute=15),
        id='newsletter_daily',
        name='Send daily newsletter (Premium)',
        replace_existing=True
    )

    # Wieczorne powiadomienia proaktywne — codziennie o 18:00.
    # Push o tym, co trzeba zrobić PRZED jutrem: wystawić pojemnik, przygotować się
    # na mróz. Do 21.08.2026 job chodził o 6:50 — przypomnienie o wywozie przychodziło
    # rano tego samego dnia, czyli po przejeździe śmieciarki, a mail powitalny
    # obiecywał je „wieczorem dzień wcześniej".
    scheduler.add_job(
        func=run_proactive_alerts,
        trigger=CronTrigger(hour=18, minute=0),
        id='proactive_alerts',
        name='Wieczorne przypomnienia (Premium push): wywóz jutro, mróz',
        replace_existing=True
    )

    # Alerty o awariach — co 15 minut, całą dobę, do WSZYSTKICH subskrybentów.
    # Awaria nie czeka na okno pipeline'u: wyłączenie prądu ogłoszone o 15:05
    # dotyczy dzisiejszego wieczoru, a najbliższy przebieg AI jest nazajutrz.
    scheduler.add_job(
        func=run_alert_push,
        trigger=IntervalTrigger(minutes=15),
        id='alert_push',
        name='Alerty push o awariach (prąd, woda, pożar, wypadek)',
        replace_existing=True
    )

    # Trial Expiry — codziennie o 5:00, downgrade wygasłych triali do Free
    scheduler.add_job(
        func=run_trial_expiry,
        trigger=CronTrigger(hour=5, minute=0),
        id='trial_expiry',
        name='Trial Expiry (downgrade to Free)',
        replace_existing=True
    )

    # Retencja danych osobowych (RODO art. 5) — codziennie o 3:30
    scheduler.add_job(
        func=run_retention_job,
        trigger=CronTrigger(hour=3, minute=30),
        id='data_retention',
        name='Data Retention (RODO cleanup)',
        replace_existing=True
    )

    # Add event listeners for job monitoring
    scheduler.add_listener(_job_executed_listener, EVENT_JOB_EXECUTED)
    scheduler.add_listener(_job_error_listener, EVENT_JOB_ERROR)
    scheduler.add_listener(_job_missed_listener, EVENT_JOB_MISSED)
    scheduler.add_listener(_job_submitted_listener, EVENT_JOB_SUBMITTED)

    logger.info("Scheduler started with jobs:")
    for job in scheduler.get_jobs():
        logger.info(f"  - {job.name} ({job.id}): {job.trigger}")

    scheduler.start()

    try:
        _schedule_catch_up()
    except Exception as exc:  # noqa: BLE001 — nadrabianie nie może zatrzymać startu
        logger.error(f"Nadrabianie po restarcie nie ruszyło: {exc}")

    # Ensure scheduler shuts down on exit
    atexit.register(lambda: scheduler.shutdown())


def stop_scheduler():
    """Stop scheduler"""
    scheduler.shutdown()
    logger.info("Scheduler stopped")


if __name__ == "__main__":
    # Test scheduler
    import time

    print("Starting scheduler (test mode - will run for 2 minutes)...")
    start_scheduler()

    try:
        time.sleep(120)  # Run for 2 minutes
    except KeyboardInterrupt:
        print("\nStopping scheduler...")
    finally:
        stop_scheduler()
