"""Excerpt from Rex's scheduler (services/scheduler.py): how the 30-second
ticker splits jobs between the web process and the worker process.
The worker half (about 20 more interval jobs) is elided."""

def _ticker_loop():
    global _last_news_check_at, _last_health_check_at, _last_backtest_check_at, _last_archive_check_at, _last_security_scan_at, _last_niche_rescan_at, _last_tiktok_pipeline_at, _last_task_sweep_at, _last_folio_scan_at, _last_youtube_short_pipeline_at, _last_gmail_poll_at, _last_bible_votd_at, _last_infra_monitor_at, _last_network_maintenance_at, _last_family_daily_at
    import rex_role
    # REX-483: on the VPS the web process (REX_ROLE=web) and rex-worker
    # (REX_ROLE=worker) each run this loop with their own half of the jobs;
    # locally (REX_ROLE unset = "all") one process runs both halves.
    #   web    — jobs whose state is shared in memory with HTTP routes:
    #            health sweep (ICT scanner thread), task-execution sweep
    #            (_ACTIVE_TASK_IDS), career apply queue (_process_lock),
    #            phone calls (live call state from Twilio webhooks).
    #   worker — everything else; it coordinates through SQLite only.
    web = rex_role.runs_web_jobs()
    worker = rex_role.runs_worker_jobs()
    logger.info("scheduler: ticker loop started (role=%s)", rex_role.get_role())
    while not _STOP_EVENT.is_set():
        if worker:
            try:
                tick_once()
            except Exception:
                logger.exception("scheduler tick failed")

        # REX-480: external dead-man's switch. Pings HEALTHCHECK_PING_URL
        # every 5 min (no-op when unset); the outside monitor alerts the owner
        # when pings stop. maybe_ping() never raises.
        if worker:
            try:
                from services import heartbeat_service
                heartbeat_service.maybe_ping()
            except Exception:
                logger.exception("scheduler: heartbeat ping failed")

        # REX-334: internal jobs relocated from trading_alert_service.py —
        # see the "Internal jobs" section above for why these aren't
        # schedules/*.json entries.
        if web:
            _run_web_jobs()
        if not worker:
            _sleep_tick()
            continue

        # ... ~20 worker-only interval jobs (briefs, pipelines, scans, Gmail, backups of state) ...
        _sleep_tick()


def _sleep_tick() -> None:
    # Sleep in small chunks so stop() responds quickly.
    for _ in range(_TICK_SECONDS):
        if _STOP_EVENT.is_set():
            break
        time.sleep(1)


def _run_web_jobs() -> None:
    """REX-483: the jobs that must run in the web process (see _ticker_loop)."""
    global _last_health_check_at, _last_task_sweep_at
    # REX-342: periodic self-diagnostic sweep — see _check_rex_health()'s
    # docstring. Web side because check_ict_scanner reads that thread's state.
    if time.time() - _last_health_check_at >= _HEALTH_CHECK_INTERVAL_SECONDS:
        _last_health_check_at = time.time()
        _check_rex_health()
    # REX-396: task-execution restart-recovery sweep; relies on
    # task_execution_service._ACTIVE_TASK_IDS, which routes fill.
    if time.time() - _last_task_sweep_at >= _TASK_SWEEP_INTERVAL_SECONDS:
        _last_task_sweep_at = time.time()
        _run_task_execution_sweep()
    # REX-479: Apply Queue — daily prepared batch + submitting approved
    # items; its _process_lock is shared with the approve route.
    try:
        from services import career_apply_queue
        career_apply_queue.tick()
    except Exception:
        logger.exception("scheduler: career apply queue tick failed")
    # Phone alerts: first pick up any the worker queued, then dial if due
    # (quiet hours / cooldown) — services/phone_calls.py.
    try:
        from services import phone_calls
        phone_calls.drain_queued_requests()
        phone_calls.dial_if_due()
    except Exception:
        logger.exception("scheduler: phone_calls web job failed")
