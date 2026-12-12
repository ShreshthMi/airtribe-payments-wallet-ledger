"""Background worker: runs the nightly job at RECON_DAILY_AT (Asia/Kolkata).

Nightly job = reconciliation -> LLM explanations for unexplained flags (last 7 days) ->
delete idempotency keys older than 24 hours. Each step runs even if an earlier one fails. Running two workers is safe: the
reconciliation's job_locks row (FOR UPDATE NOWAIT) lets only one run at a time.
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app import config, db, flag_explainer, reconciliation

log = logging.getLogger("worker")


def seconds_until(hhmm: str, now: datetime) -> float:
    hour, minute = map(int, hhmm.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def nightly() -> None:
    """Each step runs even if an earlier one fails, and logs its own outcome."""
    try:
        result = await reconciliation.run("system:nightly")
        log.info("reconciliation run %s: %s, %s mismatches", result["id"], result["status"], result["mismatch_count"])
    except reconciliation.JobAlreadyRunning:
        log.info("reconciliation already running elsewhere; skipping")
    except Exception:
        log.exception("reconciliation failed")
    try:
        log.info("flag explanations: %s", await flag_explainer.explain_pending())
    except flag_explainer.AlreadyRunning:
        log.info("flag explanations already running; skipping")
    except Exception:
        log.exception("flag explanations failed")
    try:
        log.info("idempotency keys deleted: %s", await reconciliation.cleanup_idempotency_keys())
    except Exception:
        log.exception("idempotency key cleanup failed")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    await db.init_pool()
    tz = ZoneInfo(config.LOCAL_TZ)
    interval = os.environ.get("WORKER_INTERVAL_SECONDS")  # demo mode: run every N seconds
    log.info("worker started; nightly job at %s %s%s", config.RECON_DAILY_AT, config.LOCAL_TZ,
             f" (demo interval {interval}s)" if interval else "")
    while True:
        wait = float(interval) if interval else seconds_until(config.RECON_DAILY_AT, datetime.now(tz))
        await asyncio.sleep(wait)
        try:
            await nightly()
        except Exception:
            log.exception("nightly job failed")


if __name__ == "__main__":
    asyncio.run(main())
