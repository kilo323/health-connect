"""Admin settings router for LLM configuration and schedule management."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from pydantic import BaseModel
from difflib import SequenceMatcher
from typing import Optional
import json
import logging
import os
import re
from datetime import datetime, timezone

from ..config import settings
from ..database import get_db
from ..models.settings import AppSettings, ScheduleConfig
from ..schemas.auth import Token, UserResponse
from ..routers.users import get_current_user
import httpx

router = APIRouter(prefix="/admin", tags=["Admin"])
logger = logging.getLogger(__name__)


class LLMConfig(BaseModel):
    """LLM configuration settings."""
    base_url: str
    api_key: str
    model: str = "gpt-4"


class ScheduleSettings(BaseModel):
    """Schedule configuration settings."""
    is_enabled: bool = False
    cron_expression: str = "0 2 * * *"


class MetricRollupSetting(BaseModel):
    """Per-metric rollup setting."""
    enabled: bool = True
    cutoff_days: int = 7


class RollupConfig(BaseModel):
    """Global metric rollup configuration (admin-wide, no per-user override)."""
    default_cutoff_days: int = 7
    metrics: dict[str, MetricRollupSetting] = {}


class MetricLLMConfig(BaseModel):
    """Metric-library LLM configuration settings (separate from document LLM)."""
    base_url: str = ""
    api_key: str = ""
    model: str = ""


class FetchModelsRequest(BaseModel):
    """Request to fetch available models from an endpoint."""
    base_url: str
    api_key: str


class RollupRepairRequest(BaseModel):
    """Rebuild daily rows from Google's own rollups (services/rollup_repair.py)."""
    days: int = 365
    metrics: list[str] = ["steps", "distance", "move_minutes", "heart_minutes"]
    delete_raw: bool = False
    dry_run: bool = True


@router.get("/settings/llm")
async def get_llm_config(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get LLM configuration settings."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    result = await db.execute(
        select(AppSettings).where(AppSettings.key == "llm_config")
    )
    config = result.scalar_one_or_none()
    
    if not config:
        return LLMConfig(
            base_url=os.getenv("LLM_URL", ""),
            api_key=os.getenv("LLM_API_TOKEN", ""),
            model=os.getenv("LLM_MODEL", "gpt-4"),
        )
    
    import json
    try:
        return LLMConfig(**json.loads(config.value))
    except (json.JSONDecodeError, TypeError):
        return LLMConfig(base_url="", api_key="", model="gpt-4")


@router.put("/settings/llm")
async def update_llm_config(
    config: LLMConfig,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Update LLM configuration settings."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    import json
    
    # Check if config exists
    result = await db.execute(
        select(AppSettings).where(AppSettings.key == "llm_config")
    )
    existing = result.scalar_one_or_none()
    
    settings_value = json.dumps(config.model_dump())
    
    if existing:
        existing.value = settings_value
        existing.description = "LLM configuration"
    else:
        new_setting = AppSettings(
            key="llm_config",
            value=settings_value,
            description="LLM configuration"
        )
        db.add(new_setting)
    
    await db.commit()
    logger.info("LLM configuration updated")
    return {"message": "LLM configuration updated successfully"}


@router.get("/settings/metric-llm")
async def get_metric_llm_config(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get metric-library LLM configuration settings."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = await db.execute(
        select(AppSettings).where(AppSettings.key == "metric_llm_config")
    )
    config = result.scalar_one_or_none()

    if config:
        try:
            cfg = json.loads(config.value)
            if cfg.get("base_url") and cfg.get("api_key") and cfg.get("model"):
                return MetricLLMConfig(**cfg)
        except (json.JSONDecodeError, TypeError):
            pass

    # Fall back to env / .env file / normal llm_config
    env_config = await _load_metric_llm_config()
    return MetricLLMConfig(**env_config)


@router.put("/settings/metric-llm")
async def update_metric_llm_config(
    config: MetricLLMConfig,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Update metric-library LLM configuration settings."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = await db.execute(
        select(AppSettings).where(AppSettings.key == "metric_llm_config")
    )
    existing = result.scalar_one_or_none()

    settings_value = json.dumps(config.model_dump())

    if existing:
        existing.value = settings_value
        existing.description = "Metric-library LLM configuration"
    else:
        new_setting = AppSettings(
            key="metric_llm_config",
            value=settings_value,
            description="Metric-library LLM configuration"
        )
        db.add(new_setting)

    await db.commit()
    logger.info("Metric-library LLM configuration updated")
    return {"message": "Metric-library LLM configuration updated successfully"}


@router.get("/settings/schedule")
async def get_schedule_settings(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get schedule settings."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    result = await db.execute(
        select(ScheduleConfig).limit(1)
    )
    config = result.scalar_one_or_none()
    
    if not config:
        return ScheduleSettings(is_enabled=False, cron_expression="0 2 * * *")
    
    return ScheduleSettings(
        is_enabled=config.is_enabled,
        cron_expression=config.cron_expression
    )


@router.put("/settings/schedule")
async def update_schedule_settings(
    settings: ScheduleSettings,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Update schedule settings."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Check if config exists
    result = await db.execute(
        select(ScheduleConfig).limit(1)
    )
    existing = result.scalar_one_or_none()
    
    if existing:
        existing.is_enabled = settings.is_enabled
        existing.cron_expression = settings.cron_expression
    else:
        new_config = ScheduleConfig(
            is_enabled=settings.is_enabled,
            cron_expression=settings.cron_expression
        )
        db.add(new_config)
    
    await db.commit()
    
    # Restart scheduler if needed.
    # `scheduler.start()` re-reads the config row we just committed and is
    # idempotent (safe to call when already running), so branch purely on the
    # requested enabled state. The old `settings.is_enabled and not existing`
    # condition skipped start() whenever a config row already existed — which
    # is the normal case after the first save — so the enable button did
    # nothing.
    from ..services.scheduler import scheduler

    if settings.is_enabled:
        await scheduler.start()
        logger.info(f"Scheduler started with cron: {settings.cron_expression}")
    else:
        await scheduler.stop()
        logger.info("Scheduler stopped")
    
    return {"message": "Schedule settings updated successfully"}


@router.get("/settings/rollup")
async def get_rollup_settings(
    current_user: UserResponse = Depends(get_current_user),
):
    """Get the global metric rollup configuration (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.scheduler import get_rollup_config, DEFAULT_ROLLUP_CONFIG
    cfg = await get_rollup_config()
    return {"config": cfg, "defaults": DEFAULT_ROLLUP_CONFIG}


@router.put("/settings/rollup")
async def update_rollup_settings(
    config: RollupConfig,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update the global metric rollup configuration (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    if config.default_cutoff_days < 0:
        raise HTTPException(status_code=400, detail="default_cutoff_days must be >= 0")
    for name, m in config.metrics.items():
        if m.cutoff_days < 0:
            raise HTTPException(status_code=400, detail=f"cutoff_days for {name} must be >= 0")

    import json
    from ..services.scheduler import ROLLUP_CONFIG_KEY
    value = json.dumps({
        "default_cutoff_days": config.default_cutoff_days,
        "metrics": {name: {"enabled": m.enabled, "cutoff_days": m.cutoff_days}
                    for name, m in config.metrics.items()},
    })

    result = await db.execute(select(AppSettings).where(AppSettings.key == ROLLUP_CONFIG_KEY))
    existing = result.scalar_one_or_none()
    if existing:
        existing.value = value
    else:
        db.add(AppSettings(key=ROLLUP_CONFIG_KEY, value=value,
                           description="Global metric rollup configuration"))
    await db.commit()
    return {"message": "Rollup configuration updated successfully"}


@router.get("/status/scheduler")
async def get_scheduler_status(
    current_user: UserResponse = Depends(get_current_user),
):
    """Get scheduler status."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    from ..services.scheduler import scheduler
    
    return {
        "is_running": scheduler.is_running,
        "sync_in_progress": scheduler.sync_in_progress,
        "next_run": None  # Could be implemented to show next scheduled run time
    }


@router.get("/status/sync")
async def get_sync_status(
    current_user: UserResponse = Depends(get_current_user),
):
    """Return whether a health data sync is currently running."""
    from ..services.scheduler import scheduler
    return {"sync_in_progress": scheduler.sync_in_progress}


@router.post("/sync/reset")
async def reset_sync_flag(
    current_user: UserResponse = Depends(get_current_user),
):
    """Manually reset the in-progress sync flag (admin only).

    Use this if a sync task died or got stuck and the UI continues to report
    that a sync is running. This does not interrupt an actively running sync;
    it only clears the stale flag.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    import asyncio
    from ..services.scheduler import scheduler
    was_in_progress = scheduler.sync_in_progress

    # Cancel any live _run_sync task so a wedged sync doesn't linger as an
    # orphaned coroutine (and potentially re-set the flag or write late data).
    cancelled = False
    for task in asyncio.all_tasks():
        coro = getattr(task.get_coro(), "__qualname__", "")
        if "_run_sync" in coro and not task.done():
            task.cancel()
            cancelled = True

    scheduler._sync_in_progress = False
    return {"was_in_progress": was_in_progress, "cancelled_task": cancelled, "sync_in_progress": False}


@router.post("/sync/now")
async def sync_now(
    current_user: UserResponse = Depends(get_current_user),
):
    """Trigger an immediate health data sync."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.scheduler import scheduler
    import asyncio

    # Run the sync in the background so the response returns immediately
    asyncio.create_task(scheduler._run_sync())
    return {"message": "Sync started"}


@router.post("/sync/backfill")
async def backfill_sync(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Reset the sync cursors for all users and trigger a full backfill (admin only).

    Clears ``last_google_sync`` and the per-data-type ``type_cursors`` map from
    each user's ``sync_settings_<id>`` row so that the next sync run re-fetches
    the full ``sync_days_back`` window for every data type. This is useful when
    sync has advanced a cursor without saving data (e.g. account not linked on
    first run) or when a metric was misconfigured and needs re-reading.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    import asyncio
    from ..services.scheduler import scheduler

    # Clear the cursors for all users who have sync settings
    result = await db.execute(
        select(AppSettings).where(AppSettings.key.like("sync_settings_%"))
    )
    settings_rows = result.scalars().all()
    cleared = 0
    for row in settings_rows:
        try:
            data = json.loads(row.value)
        except (json.JSONDecodeError, TypeError):
            continue
        if "last_google_sync" in data or "type_cursors" in data:
            data.pop("last_google_sync", None)
            data.pop("type_cursors", None)
            row.value = json.dumps(data)
            cleared += 1
    if cleared:
        await db.commit()

    logger.info(f"Backfill: cleared sync cursors for {cleared} user(s) by admin '{current_user.username}'")

    # Trigger sync in the background
    asyncio.create_task(scheduler._run_sync())
    return {
        "message": "Backfill started",
        "users_reset": cleared,
        "note": "The next sync will fetch the full sync_days_back window for each user.",
    }


@router.get("/sync/debug")
async def debug_sync_task(
    current_user: UserResponse = Depends(get_current_user),
):
    """Return the current stack of any running _run_sync task (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    import asyncio
    import traceback
    from ..services.scheduler import scheduler

    for task in asyncio.all_tasks():
        coro = getattr(task.get_coro(), "__qualname__", "")
        if "_run_sync" in coro:
            return {
                "sync_in_progress": scheduler.sync_in_progress,
                "task_name": task.get_name(),
                "stack": traceback.format_stack(task.get_stack()[0]) if task.get_stack() else [],
            }

    return {"sync_in_progress": scheduler.sync_in_progress, "task_name": None, "stack": []}


@router.get("/sync/google-probe")
async def probe_google_data_types(
    current_user: UserResponse = Depends(get_current_user),
):
    """Probe the live Google Health API to see which data types are exposed vs.
    synced (admin only). Read-only: issues GET dataPoints requests only.

    A ``user_id`` may be supplied to probe a specific account; by default the
    first user with stored Google Health tokens is probed (there is no catalog
    endpoint, so the scan must run against a real account).
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    import asyncio
    from ..database import async_session_factory
    from ..services.google_health import GoogleHealthService

    # Resolve which user to probe.
    async with async_session_factory() as db:
        rows = (await db.execute(
            select(AppSettings.key).where(AppSettings.key.like("google_health_tokens_%")).order_by(AppSettings.key)
        )).scalars().all()
    token_user_ids = [int(r.rsplit("_", 1)[1]) for r in rows if r.rsplit("_", 1)[1].isdigit()]

    user_id = current_user.id if current_user.id in token_user_ids else (token_user_ids[0] if token_user_ids else current_user.id)
    if not token_user_ids:
        raise HTTPException(status_code=400, detail="No user has Google Health tokens stored. Connect a Google account first.")

    svc = GoogleHealthService()
    try:
        result = await asyncio.wait_for(svc.probe_data_types(user_id), timeout=120)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Google probe failed: {exc}")

    result["probed_user_id"] = user_id
    result["candidates_total"] = len(GoogleHealthService.PROBE_CANDIDATES)
    return result


@router.get("/sync/compaction")
async def get_compaction_settings(
    current_user: UserResponse = Depends(get_current_user),
):
    """Return the raw/hourly retention windows (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.compaction import (
        DEFAULT_HOURLY_RETENTION_DAYS, DEFAULT_RAW_RETENTION_DAYS,
        RAW_RETENTION_DESCRIPTION, get_hourly_retention_days, get_raw_retention_days,
    )

    days = await get_raw_retention_days()
    hourly_days = await get_hourly_retention_days()
    return {
        "raw_retention_days": days,
        "default_raw_retention_days": DEFAULT_RAW_RETENTION_DAYS,
        "hourly_retention_days": hourly_days,
        "default_hourly_retention_days": DEFAULT_HOURLY_RETENTION_DAYS,
        "description": RAW_RETENTION_DESCRIPTION,
    }


@router.put("/sync/compaction")
async def update_compaction_settings(
    payload: dict,
    current_user: UserResponse = Depends(get_current_user),
):
    """Set the raw/hourly retention windows (admin only).

    Raw samples older than ``raw_retention_days`` are compacted into daily rows
    and then deleted. Hourly rows (the intraday tier) live for
    ``hourly_retention_days``; 0 keeps them forever. Daily rows are never
    pruned. Only rollup-enabled metrics lose raw rows.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    if "raw_retention_days" not in payload:
        raise HTTPException(status_code=400, detail="raw_retention_days is required")

    def _parse(field: str) -> int:
        try:
            days = int(payload[field])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{field} must be an integer")
        if days < 0:
            raise HTTPException(status_code=400, detail=f"{field} cannot be negative")
        if days > 3650:
            raise HTTPException(status_code=400, detail=f"{field} cannot exceed 3650")
        return days

    raw_days = _parse("raw_retention_days")

    from ..services.compaction import set_hourly_retention_days, set_raw_retention_days

    saved_raw = await set_raw_retention_days(raw_days)
    saved_hourly = None
    if "hourly_retention_days" in payload:
        saved_hourly = await set_hourly_retention_days(_parse("hourly_retention_days"))
    return {
        "raw_retention_days": saved_raw,
        "hourly_retention_days": saved_hourly,
    }


@router.post("/sync/compact")
async def run_compaction(
    payload: dict | None = None,
    current_user: UserResponse = Depends(get_current_user),
):
    """Compact raw Google samples into daily rollups and prune them (admin only).

    The scheduler runs this nightly, but `scheduler.start()` returns early when
    no schedule is configured, so this endpoint is the only way to run it in a
    manual-sync setup. Pass ``{"dry_run": true}`` to preview without writing.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    dry_run = bool((payload or {}).get("dry_run", False))
    from ..services.compaction import compact_raw_metrics

    summary = await compact_raw_metrics(dry_run=dry_run)
    return summary


@router.get("/sync/rollup-repair")
async def get_rollup_repair_info(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Info for the rollup-repair tool: how far back history goes per user.

    ``history_days`` is the lookback needed to cover ALL stored data, so the UI
    can prefill the repair's days input without anyone querying the database.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from sqlalchemy import func as sa_func

    from ..models.health_data import HealthMetric
    from ..models.user import User
    from ..services.rollup_repair import REPAIRABLE_METRICS

    now = datetime.now(timezone.utc)
    token_keys = (await db.execute(
        select(AppSettings.key).where(AppSettings.key.like("google_health_tokens_%"))
    )).scalars().all()
    user_ids = sorted({int(k.rsplit("_", 1)[1]) for k in token_keys})

    users = []
    earliest_all = None
    for uid in user_ids:
        username = (await db.execute(
            select(User.username).where(User.id == uid))).scalar_one_or_none()
        earliest = (await db.execute(
            select(sa_func.min(HealthMetric.recorded_at)).where(
                HealthMetric.user_id == uid))).scalar_one_or_none()
        if earliest is not None and earliest.tzinfo is None:
            earliest = earliest.replace(tzinfo=timezone.utc)
        if earliest is not None and (earliest_all is None or earliest < earliest_all):
            earliest_all = earliest
        users.append({
            "id": uid,
            "username": username or str(uid),
            "earliest_date": earliest.date().isoformat() if earliest else None,
            # +1 so the lookback day-count always reaches the oldest data point.
            "history_days": (now - earliest).days + 1 if earliest else 0,
        })

    return {
        "users": users,
        "history_days": (now - earliest_all).days + 1 if earliest_all else 0,
        "earliest_date": earliest_all.date().isoformat() if earliest_all else None,
        "metrics": [
            {"id": mid, "label": meta["label"], "interval": meta["interval"]}
            for mid, meta in REPAIRABLE_METRICS.items()
        ],
        "default_metrics": [mid for mid, meta in REPAIRABLE_METRICS.items()
                            if meta["interval"]],
    }


@router.post("/sync/rollup-repair")
async def run_rollup_repair(
    body: RollupRepairRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Rebuild authoritative daily rows from Google's dailyRollUp values (admin).

    Writes Google's deduplicated totals as ``granularity='daily'`` rows for the
    requested lookback; the read path prefers them over the locally summed raw
    rows. ``dry_run`` (default) returns the per-day plan without writing.
    ``delete_raw`` additionally removes the superseded raw rows of each rebuilt
    local day (intraday charts then fall back to the hourly tier).
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    if not 1 <= body.days <= 3650:
        raise HTTPException(status_code=400, detail="days must be between 1 and 3650")
    if not body.metrics:
        raise HTTPException(status_code=400, detail="select at least one metric")

    from ..services.rollup_repair import REPAIRABLE_METRICS, rebuild_daily_rollups

    unknown = [m for m in body.metrics if m not in REPAIRABLE_METRICS]
    if unknown:
        raise HTTPException(status_code=400,
                            detail=f"unsupported metric(s): {', '.join(unknown)}")

    token_keys = (await db.execute(
        select(AppSettings.key).where(AppSettings.key.like("google_health_tokens_%"))
    )).scalars().all()
    user_ids = sorted({int(k.rsplit("_", 1)[1]) for k in token_keys})
    if not user_ids:
        raise HTTPException(status_code=400,
                            detail="no user has authorized Google Health")

    summaries = []
    for uid in user_ids:
        summaries.append(await rebuild_daily_rollups(
            db, user_id=uid, data_types=body.metrics, days=body.days,
            delete_raw=body.delete_raw, apply=not body.dry_run))
    logger.info(
        f"Rollup repair by admin '{current_user.username}': "
        f"dry_run={body.dry_run} days={body.days} metrics={body.metrics} "
        f"users={user_ids}")
    return {"dry_run": body.dry_run, "summaries": summaries}


@router.get("/llm/models")
async def fetch_llm_models(
    base_url: str,
    api_key: str,
    current_user: UserResponse = Depends(get_current_user),
):
    """Fetch available models from an OpenAI-compatible endpoint."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    try:
        # Normalize the base URL
        clean_url = base_url.rstrip("/")
        if not clean_url.endswith("/v1"):
            clean_url = f"{clean_url}/v1"
        
        async with httpx.AsyncClient(timeout=30.0, verify=settings.llm_ssl_verify) as client:
            response = await client.get(
                f"{clean_url}/models",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json"
                }
            )
        
        if response.status_code == 200:
            data = response.json()
            # Standard OpenAI format has "data" array with "id" field
            models = [m.get("id", "") for m in data.get("data", [])]
            return {"models": models, "error": None}
        else:
            return {"models": [], "error": f"Endpoint returned status {response.status_code}: {response.text[:200]}"}
    except httpx.TimeoutException:
        return {"models": [], "error": "Request timed out. Please check the endpoint URL."}
    except Exception as e:
        return {"models": [], "error": f"Failed to fetch models: {str(e)}"}


class GoogleOAuthConfig(BaseModel):
    """Google OAuth configuration (app-level, set by admin)."""
    client_id: str
    client_secret: str
    redirect_uri: str = ""


@router.get("/settings/google-oauth")
async def get_google_oauth_config(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get the app-level Google OAuth configuration (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = await db.execute(
        select(AppSettings).where(AppSettings.key == "google_oauth_config")
    )
    config = result.scalar_one_or_none()

    if not config:
        return GoogleOAuthConfig(client_id="", client_secret="", redirect_uri="")

    import json
    try:
        return GoogleOAuthConfig(**json.loads(config.value))
    except (json.JSONDecodeError, TypeError):
        return GoogleOAuthConfig(client_id="", client_secret="", redirect_uri="")


@router.put("/settings/google-oauth")
async def update_google_oauth_config(
    config: GoogleOAuthConfig,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Update the app-level Google OAuth configuration (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    import json

    result = await db.execute(
        select(AppSettings).where(AppSettings.key == "google_oauth_config")
    )
    existing = result.scalar_one_or_none()

    settings_value = json.dumps(config.model_dump())

    if existing:
        existing.value = settings_value
        existing.description = "Google OAuth configuration (app-level)"
    else:
        new_setting = AppSettings(
            key="google_oauth_config",
            value=settings_value,
            description="Google OAuth configuration (app-level)"
        )
        db.add(new_setting)

    await db.commit()
    logger.info("Google OAuth configuration updated")
    return {"message": "Google OAuth configuration updated successfully"}


# ─── App Settings import/export ─────────────────────────────────────────────

_SENSITIVE_KEYS = frozenset({
    "api_key", "access_token", "refresh_token", "client_secret",
    "token", "secret", "password",
})


def _obfuscate(value: str) -> str:
    """Mask a token-like string, keeping only the first/last 4 chars."""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


def _redact_value(value: str) -> str:
    """Redact sensitive fields from a JSON-encoded setting value.

    Non-JSON or plain values are returned untouched, so only token/API-key fields
    embedded inside JSON payloads (e.g. llm_config, google_health_tokens_*) are
    masked.
    """
    if not isinstance(value, str):
        return str(value)
    try:
        data = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return value
    if not isinstance(data, dict):
        return value
    redacted: dict = {}
    for k, v in data.items():
        if isinstance(v, str) and k.lower() in _SENSITIVE_KEYS:
            redacted[k] = _obfuscate(v)
        else:
            redacted[k] = v
    return json.dumps(redacted, ensure_ascii=False)


class ImportResult(BaseModel):
    """Result of an app_settings import operation."""
    imported: int = 0
    created: int = 0
    updated: int = 0
    errors: list[str] = []


@router.post("/settings/import", response_model=ImportResult)
async def import_app_settings(
    file: UploadFile = File(...),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Import app settings from a JSON file (admin only).

    Accepts an ``app_settings.json`` export and upserts each entry into the
    ``app_settings`` table by ``key``. Existing rows have their ``value``
    (and ``description``) overwritten; entries with a key not yet present are
    inserted. Accepts either the wrapped export format (an object with a
    ``rows`` key) or a bare JSON array of setting objects.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    content = await file.read()
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON file: {exc}")

    if isinstance(payload, dict) and "rows" in payload:
        rows = payload["rows"]
    elif isinstance(payload, list):
        rows = payload
    else:
        raise HTTPException(
            status_code=400,
            detail="Expected a JSON array of settings or an object with a 'rows' key",
        )

    if not isinstance(rows, list):
        raise HTTPException(status_code=400, detail="'rows' must be a list")

    result = ImportResult()

    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            result.errors.append(f"Row {idx}: expected an object, got {type(row).__name__}")
            continue
        key = row.get("key")
        value = row.get("value")
        if key is None or value is None:
            result.errors.append(f"Row {idx}: missing 'key' or 'value' field")
            continue
        description = row.get("description")

        existing_result = await db.execute(
            select(AppSettings).where(AppSettings.key == key)
        )
        existing = existing_result.scalar_one_or_none()
        if existing:
            existing.value = str(value)
            if description is not None:
                existing.description = description
            result.updated += 1
            action = "updated"
        else:
            db.add(AppSettings(key=key, value=str(value), description=description))
            result.created += 1
            action = "created"
        logger.debug(
            "app_settings import (%s): key=%s value=%s by admin '%s'",
            action, key, _redact_value(str(value)), current_user.username,
        )

    await db.commit()
    result.imported = result.created + result.updated
    logger.info(
        "Imported app_settings from %s: created=%d updated=%d errors=%d by admin '%s'",
        file.filename, result.created, result.updated, len(result.errors),
        current_user.username,
    )
    return result


@router.get("/settings/app_settings_export")
async def export_app_settings(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Export all app_settings rows as an app_settings.json file (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = await db.execute(select(AppSettings).order_by(AppSettings.key))
    rows = [
        {"id": row.id, "key": row.key, "value": row.value, "description": row.description}
        for row in result.scalars().all()
    ]

    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "table": "app_settings",
        "row_count": len(rows),
        "rows": rows,
    }
    body = json.dumps(payload, indent=2, ensure_ascii=False, default=str)
    logger.info(
        "Exported %d app_settings rows by admin '%s'", len(rows), current_user.username
    )
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": "attachment; filename=app_settings.json"},
    )


# ---------------------------------------------------------------------------
# LLM Prompt management
# ---------------------------------------------------------------------------

class PromptPayload(BaseModel):
    """Request body for saving the LLM prompt."""
    content: str


@router.get("/settings/llm-prompt")
async def get_llm_prompt(
    current_user: UserResponse = Depends(get_current_user),
):
    """Get the current LLM prompt template content."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.llm import load_prompt_template, get_prompt_file_path
    content = load_prompt_template()
    return {"content": content, "path": str(get_prompt_file_path())}


@router.put("/settings/llm-prompt")
async def update_llm_prompt(
    payload: PromptPayload,
    current_user: UserResponse = Depends(get_current_user),
):
    """Save the LLM prompt template to disk."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.llm import save_prompt_template
    save_prompt_template(payload.content)
    logger.info("LLM prompt template updated")
    return {"message": "Prompt saved successfully"}


@router.post("/settings/llm-prompt/reset")
async def reset_llm_prompt(
    current_user: UserResponse = Depends(get_current_user),
):
    """Reset the LLM prompt to the built-in default."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.llm import _DEFAULT_PROMPT, save_prompt_template
    save_prompt_template(_DEFAULT_PROMPT)
    logger.info("LLM prompt template reset to default")
    return {"message": "Prompt reset to default", "content": _DEFAULT_PROMPT}


# ─── Metric Definitions ────────────────────────────────────────────────────

from ..models.health_data import MetricDefinition, HealthMetric
from ..schemas.health_data import (
    MetricDefinitionCreate, MetricDefinitionResponse, UnmatchedMetric,
)


# ─── LLM-driven metric definition proposals ────────────────────────────────

class ProposedDefinition(BaseModel):
    """A single LLM-proposed metric definition for admin review."""
    raw_metric_type: str
    name: str
    category: Optional[str] = None
    unit: Optional[str] = None
    data_type: str = "float"
    description: Optional[str] = None
    aliases: list[str] = []
    reference_ranges: list[dict] = []
    unit_conversions: dict = {}
    similar_definition_id: Optional[int] = None
    similar_definition_name: Optional[str] = None
    similarity_score: float = 0.0


class ProposeDefinitionsResponse(BaseModel):
    """Response from the propose endpoint."""
    proposals: list[ProposedDefinition]
    unmatched_count: int


class SuggestMetricCategoryRequest(BaseModel):
    """Request body for suggesting a category for one unmatched metric."""
    metric_type: str
    unit: Optional[str] = None


class SuggestMetricCategoriesRequest(BaseModel):
    """Request body for suggesting categories for multiple unmatched metrics."""
    metrics: list[SuggestMetricCategoryRequest]


class MergeProposalRequest(BaseModel):
    """Request to accept or merge a proposed definition."""
    raw_metric_type: str
    name: str
    category: Optional[str] = None
    unit: Optional[str] = None
    data_type: str = "float"
    description: Optional[str] = None
    aliases: list[str] = []
    reference_ranges: list[dict] = []
    unit_conversions: dict = {}
    merge_into_definition_id: Optional[int] = None


class AcceptAllResult(BaseModel):
    """Result of accepting all proposals at once."""
    created: int = 0
    merged: int = 0
    skipped: int = 0
    errors: list[str] = []


class AcceptAllRequest(BaseModel):
    """Request body for bulk-accepting proposals already generated by /propose."""
    proposals: list[MergeProposalRequest] = []


async def _apply_single_proposal(
    db: AsyncSession, payload: MergeProposalRequest
) -> MetricDefinition:
    """Apply a single proposal: create new or merge into an existing definition.

    Extracted from ``merge_metric_proposal`` so the same logic can be reused by
    the bulk ``accept_all_proposals`` endpoint.
    """
    from ..services.metric_normalizer import check_definition_duplicate, metric_normalizer

    raw = payload.raw_metric_type.strip()
    aliases = [a for a in payload.aliases if a != raw]
    if raw and raw.lower() != payload.name.lower():
        aliases = [raw] + aliases

    if payload.merge_into_definition_id:
        result = await db.execute(
            select(MetricDefinition).where(MetricDefinition.id == payload.merge_into_definition_id)
        )
        definition = result.scalar_one_or_none()
        if not definition:
            raise HTTPException(status_code=404, detail="Target definition not found")

        existing_aliases = set(json.loads(definition.aliases or "[]"))
        existing_aliases.update(a for a in aliases if a)
        definition.aliases = json.dumps(sorted(existing_aliases))

        metrics_result = await db.execute(
            select(HealthMetric).where(
                HealthMetric.metric_type == raw,
                HealthMetric.definition_id.is_(None),
            )
        )
        to_update = metrics_result.scalars().all()
        conflict_keys: set[tuple] = set()
        if to_update:
            user_ids = {m.user_id for m in to_update}
            recorded_ats = {m.recorded_at for m in to_update}
            sources = {m.source for m in to_update}
            conflict_result = await db.execute(
                select(HealthMetric.user_id, HealthMetric.recorded_at, HealthMetric.source).where(
                    HealthMetric.metric_type == definition.name,
                    HealthMetric.definition_id.is_not(None),
                    HealthMetric.user_id.in_(user_ids),
                    HealthMetric.recorded_at.in_(recorded_ats),
                    HealthMetric.source.in_(sources),
                )
            )
            conflict_keys = {(r[0], r[1], r[2]) for r in conflict_result.all()}
        updated = 0
        for m in to_update:
            if (m.user_id, m.recorded_at, m.source) in conflict_keys:
                await db.delete(m)
            else:
                m.definition_id = definition.id
                if m.metric_type != definition.name:
                    m.metric_type = definition.name
                updated += 1

        await db.commit()
        await db.refresh(definition)
        metric_normalizer._loaded = False
        logger.info(f"Merged proposal '{raw}' into '{definition.name}' ({updated} metrics linked)")
        return definition

    # Creating a new definition
    dup = await check_definition_duplicate(db, payload.name, aliases)
    if dup:
        raise HTTPException(
            status_code=409,
            detail=f"Duplicate: proposal matches existing definition '{dup.name}' (id={dup.id})",
        )

    definition = MetricDefinition(
        name=payload.name,
        category=payload.category,
        unit=payload.unit,
        data_type=payload.data_type,
        description=payload.description,
        aliases=json.dumps(aliases),
        reference_ranges=json.dumps(payload.reference_ranges or []),
        unit_conversions=json.dumps(payload.unit_conversions or {}),
    )
    db.add(definition)
    await db.commit()
    await db.refresh(definition)

    metrics_result = await db.execute(
        select(HealthMetric).where(
            HealthMetric.metric_type == raw,
            HealthMetric.definition_id.is_(None),
        )
    )
    to_link = metrics_result.scalars().all()
    conflict_keys_link: set[tuple] = set()
    if to_link:
        user_ids_l = {m.user_id for m in to_link}
        recorded_ats_l = {m.recorded_at for m in to_link}
        sources_l = {m.source for m in to_link}
        conflict_result_l = await db.execute(
            select(HealthMetric.user_id, HealthMetric.recorded_at, HealthMetric.source).where(
                HealthMetric.metric_type == definition.name,
                HealthMetric.definition_id.is_not(None),
                HealthMetric.user_id.in_(user_ids_l),
                HealthMetric.recorded_at.in_(recorded_ats_l),
                HealthMetric.source.in_(sources_l),
            )
        )
        conflict_keys_link = {(r[0], r[1], r[2]) for r in conflict_result_l.all()}
    for m in to_link:
        if (m.user_id, m.recorded_at, m.source) in conflict_keys_link:
            await db.delete(m)
        else:
            m.definition_id = definition.id
            if m.metric_type != definition.name:
                m.metric_type = definition.name

    await db.commit()
    metric_normalizer._loaded = False
    logger.info(f"Created metric definition from proposal: {definition.name}")
    return definition


async def _load_metric_llm_config() -> dict[str, str]:
    """Load the metric-library LLM config.

    Priority:
      1. DB metric_llm_config (if all fields populated)
      2. DB llm_config (the normal/document LLM — so the metric LLM mirrors the
         document LLM when metric-specific config is empty)
      3. OS environment variables / .env file (METRIC_LLM_* > LLM_*)
    """
    from ..database import async_session_factory
    from pathlib import Path

    def _parse_dotenv() -> dict[str, str]:
        env_path = Path(__file__).resolve().parent.parent.parent / ".env"
        if not env_path.exists():
            return {}
        dotenv: dict[str, str] = {}
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            dotenv[key.strip()] = value.strip().strip('"').strip("'")
        return dotenv

    def _env_get(dotenv: dict[str, str], metric_key: str, fallback_key: str) -> str:
        return (
            os.getenv(metric_key)
            or os.getenv(fallback_key)
            or dotenv.get(metric_key)
            or dotenv.get(fallback_key)
            or ""
        )

    # 1. DB metric_llm_config
    try:
        async with async_session_factory() as db:
            result = await db.execute(
                select(AppSettings).where(AppSettings.key == "metric_llm_config")
            )
            row = result.scalar_one_or_none()
            if row:
                cfg = json.loads(row.value)
                if cfg.get("base_url") and cfg.get("api_key") and cfg.get("model"):
                    return {
                        "base_url": cfg["base_url"].rstrip("/"),
                        "api_key": cfg["api_key"],
                        "model": cfg["model"],
                    }
    except Exception:
        pass

    # 2. DB llm_config (normal/document LLM config — fallback so metric LLM mirrors it)
    try:
        async with async_session_factory() as db:
            result = await db.execute(
                select(AppSettings).where(AppSettings.key == "llm_config")
            )
            llm_row = result.scalar_one_or_none()
            if llm_row:
                llm_cfg = json.loads(llm_row.value)
                if llm_cfg.get("base_url") and llm_cfg.get("api_key") and llm_cfg.get("model"):
                    return {
                        "base_url": llm_cfg["base_url"].rstrip("/"),
                        "api_key": llm_cfg["api_key"],
                        "model": llm_cfg["model"],
                    }
    except Exception:
        pass

    # 3. OS env vars (METRIC_LLM_* > LLM_*), with .env file as last resort
    dotenv = _parse_dotenv()
    return {
        "base_url": _env_get(dotenv, "METRIC_LLM_URL", "LLM_URL").rstrip("/"),
        "api_key": _env_get(dotenv, "METRIC_LLM_API_TOKEN", "LLM_API_TOKEN"),
        "model": _env_get(dotenv, "METRIC_LLM_MODEL", "LLM_MODEL"),
    }


def _unit_of(unmatched: list[dict], metric_type: str) -> str:
    """The unit actually recorded for an unmatched metric type.

    The DB value is more trustworthy than the LLM's proposed unit, and it is what
    the duplicate-suggestion gate needs in order to reject pairings like kg->bpm.
    """
    for um in unmatched:
        if um.get("metric_type") == metric_type:
            return (um.get("unit") or "").strip()
    return ""


async def _generate_metric_definitions(unmatched: list[dict], definitions: list[MetricDefinition]) -> list[dict]:
    """Ask the LLM to generate definitions for unmatched metrics.

    Processes metrics in batches to avoid gateway timeouts on large sets.
    """
    import httpx
    from ..config import settings

    config = await _load_metric_llm_config()
    if not config["base_url"] or not config["api_key"] or not config["model"]:
        raise HTTPException(status_code=400, detail="Metric LLM not configured in .env")

    existing_names = [d.name for d in definitions]
    existing_aliases: set[str] = set()
    for d in definitions:
        aliases = json.loads(d.aliases or "[]")
        if isinstance(aliases, list):
            existing_aliases.update(str(a) for a in aliases)

    truly_unmatched = []
    for m in unmatched:
        mt = m["metric_type"]
        mt_lower = mt.lower()
        if mt in existing_names or mt in existing_aliases:
            continue
        if any(mt_lower == n.lower() for n in existing_names):
            continue
        if any(mt_lower == a.lower() for a in existing_aliases):
            continue
        truly_unmatched.append(m)

    if not truly_unmatched:
        return []

    existing_categories = sorted({
        d.category.strip()
        for d in definitions
        if d.category and d.category.strip()
    })

    # Process in batches to avoid gateway timeouts on large prompt/response payloads.
    BATCH_SIZE = 10
    batches = [truly_unmatched[i:i + BATCH_SIZE] for i in range(0, len(truly_unmatched), BATCH_SIZE)]
    logger.info(f"Generating metric proposals for {len(truly_unmatched)} unmatched metrics in {len(batches)} batch(es)")

    base_url = config["base_url"]
    if not base_url.endswith("/v1"):
        base_url = f"{base_url}/v1"

    all_results: list[dict] = []

    async with httpx.AsyncClient(timeout=300.0, verify=settings.llm_ssl_verify) as client:
        for batch_idx, batch in enumerate(batches, 1):
            unmatched_text = "\n".join(
                f'  - "{m["metric_type"]}" (unit: {m.get("unit") or "unknown"}, {m.get("count", 1)} record(s))'
                for m in batch
            )

            prompt = f"""You are a clinical data specialist. I have health metrics extracted from medical documents that don't yet have definitions in my metric library.

Here are the unmatched metrics:
{unmatched_text}

Existing metric categories: {json.dumps(existing_categories)}
Prefer the most relevant existing category and use its spelling exactly. Create a new category only when none of the existing categories fits.

For each unmatched metric, provide a definition in the following JSON format. Use standard medical knowledge for reference ranges and aliases. If you're unsure about a reference range, omit it (use empty array) rather than guessing.

Return ONLY a JSON array — no markdown, no explanation, no code fences.

Each entry should follow this schema:
[
  {{
    "name": "Canonical Name",
    "category": "Category (e.g. CBC, Metabolic, Lipids, Thyroid, Hormones, Liver Function, Kidney Function, Electrolytes, Urinalysis, Body Composition, Vitamins, Inflammation, Iron, Diabetes, Screening)",
    "unit": "canonical unit",
    "data_type": "float or string",
    "description": "Brief description",
    "aliases": ["alias1", "alias2"],
    "reference_ranges": [
      {{"sex": "male", "low": 0.0, "high": 1.0, "source": "common"}},
      {{"sex": "female", "low": 0.0, "high": 1.0, "source": "common"}},
      {{"sex": null, "low": 0.0, "high": 1.0, "source": "common"}}
    ],
    "unit_conversions": {{"alternate_unit": multiplier}}
  }}
]

IMPORTANT:
- sex should be "male", "female", or null (for both)
- Use the EXACT metric_type string from the unmatched list as one of the aliases
- Include common alternate spellings/names as aliases
- Use null for low/high when it's a one-sided range (e.g. "> 60" means low=60, high=null, operator=">=")
- For operator-based ranges, add "operator": "<" or "<=" or ">" or ">=" to the range object
- reference_ranges.source should be "common" for standard published ranges
- If you truly cannot determine a reference range, use an empty array
- Be precise with units (mg/dL, ng/mL, g/dL, etc.)
"""

            request_payload = {
                "model": config["model"],
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a clinical data specialist. Return valid JSON only — no markdown, no code fences, no explanation.",
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
                "max_tokens": 8192,
                "stream": True,
            }

            # Use streaming to avoid gateway timeouts — the litellm proxy may
            # 504 on a non-streaming request if the model is slow, but streaming
            # keeps the connection alive with periodic SSE chunks.
            max_attempts = 3
            content = ""
            last_empty_detail = "LLM returned empty response"

            for attempt in range(1, max_attempts + 1):
                logger.info(f"Batch {batch_idx}/{len(batches)}: requesting definitions for {len(batch)} metrics (attempt {attempt})")
                try:
                    async with client.stream(
                        "POST",
                        f"{base_url}/chat/completions",
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {config['api_key']}",
                        },
                        json=request_payload,
                    ) as response:
                        if response.status_code != 200:
                            body = await response.aread()
                            raise HTTPException(
                                status_code=502,
                                detail=f"LLM returned {response.status_code}: {body.decode()[:500]}"
                            )

                        content = ""
                        async for line in response.aiter_lines():
                            if not line.startswith("data: "):
                                continue
                            data = line[6:]
                            if data.strip() == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data)
                                delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                                token = delta.get("content") or ""
                                content += token
                            except json.JSONDecodeError:
                                continue
                except httpx.ReadTimeout:
                    logger.warning(f"Batch {batch_idx}: streaming read timeout (attempt {attempt})")
                    last_empty_detail = f"LLM streaming read timeout (attempt {attempt})"
                    continue

                if content.strip():
                    break

                last_empty_detail = f"LLM returned empty streamed response (attempt {attempt})"
                logger.warning(f"Batch {batch_idx}: {last_empty_detail}")
            else:
                raise HTTPException(status_code=502, detail=last_empty_detail)

            # Parse JSON
            try:
                parsed = json.loads(content)
                if isinstance(parsed, list):
                    all_results.extend(parsed)
                elif isinstance(parsed, dict) and "definitions" in parsed:
                    all_results.extend(parsed["definitions"])
            except json.JSONDecodeError:
                cleaned = re.sub(r"^```(?:json)?\s*", "", content.strip())
                cleaned = re.sub(r"\s*```$", "", cleaned)
                try:
                    parsed = json.loads(cleaned)
                    if isinstance(parsed, list):
                        all_results.extend(parsed)
                    else:
                        all_results.extend(parsed.get("definitions", []))
                except json.JSONDecodeError as e:
                    raise HTTPException(status_code=502, detail=f"Could not parse LLM response: {e}")

            logger.info(f"Batch {batch_idx}/{len(batches)}: got {len(all_results)} total definitions so far")

    return all_results


@router.post("/metric-definitions/suggest-category")
async def suggest_metric_category(
    payload: SuggestMetricCategoryRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Suggest a category for one unmatched metric using the metric LLM (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    metric_type = payload.metric_type.strip()
    if not metric_type:
        raise HTTPException(status_code=400, detail="metric_type is required")

    definitions = list((await db.execute(select(MetricDefinition))).scalars().all())
    generated = await _generate_metric_definitions(
        [{"metric_type": metric_type, "unit": payload.unit or "", "count": 1}],
        definitions,
    )
    category = next(
        (
            str(entry.get("category") or "").strip()
            for entry in generated
            if str(entry.get("category") or "").strip()
        ),
        None,
    )
    if not category:
        raise HTTPException(status_code=502, detail="The metric LLM did not return a category suggestion")

    return {"category": category}


@router.post("/metric-definitions/suggest-categories")
async def suggest_metric_categories(
    payload: SuggestMetricCategoriesRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Suggest categories for multiple unmatched metrics using the metric LLM."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    metrics = [
        {"metric_type": metric.metric_type.strip(), "unit": metric.unit or "", "count": 1}
        for metric in payload.metrics
        if metric.metric_type.strip()
    ]
    if not metrics:
        raise HTTPException(status_code=400, detail="At least one metric_type is required")

    definitions = list((await db.execute(select(MetricDefinition))).scalars().all())
    generated = await _generate_metric_definitions(metrics, definitions)
    requested_types = {metric["metric_type"] for metric in metrics}
    suggestions: dict[str, str] = {}
    for entry in generated:
        if not isinstance(entry, dict):
            continue
        category = str(entry.get("category") or "").strip()
        if not category:
            continue
        aliases = entry.get("aliases")
        if not isinstance(aliases, list):
            continue
        for alias in aliases:
            if isinstance(alias, str) and alias in requested_types:
                suggestions[alias] = category

    return {
        "suggestions": [
            {"metric_type": metric_type, "category": category}
            for metric_type, category in suggestions.items()
        ]
    }


@router.post("/metric-definitions/propose", response_model=ProposeDefinitionsResponse)
async def propose_metric_definitions(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generate LLM proposals for currently unmatched metrics (admin only).

    Returns proposed definitions plus the best existing similar match so the
    admin can decide whether to create new or merge into an existing definition.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.metric_normalizer import metric_normalizer
    await metric_normalizer.load(db)

    definitions = list((await db.execute(select(MetricDefinition))).scalars().all())
    unmatched = await metric_normalizer.get_unmatched_metrics(db)

    generated = await _generate_metric_definitions(unmatched, definitions)

    proposals: list[ProposedDefinition] = []
    for entry in generated:
        name = entry.get("name", "").strip()
        aliases = entry.get("aliases", [])
        if not name:
            continue

        # Find the raw metric type this proposal came from
        raw_metric_type = ""
        for alias in aliases:
            if any(alias == um["metric_type"] for um in unmatched):
                raw_metric_type = alias
                break
        if not raw_metric_type:
            # Fall back to fuzzy matching against unmatched metric types
            best_score = 0.0
            for um in unmatched:
                score = SequenceMatcher(None, name.lower(), um["metric_type"].lower()).ratio()
                if score > best_score:
                    best_score = score
                    raw_metric_type = um["metric_type"]

        similar_def, similarity_score = metric_normalizer.find_similar_definition(
            name, unit=entry.get("unit") or _unit_of(unmatched, raw_metric_type))
        if not similar_def and raw_metric_type:
            similar_def, similarity_score = metric_normalizer.find_similar_definition(
                raw_metric_type, unit=_unit_of(unmatched, raw_metric_type))

        # Include the raw name as an alias if the LLM forgot it
        if raw_metric_type and raw_metric_type not in aliases:
            aliases = [raw_metric_type] + list(aliases)

        proposals.append(ProposedDefinition(
            raw_metric_type=raw_metric_type,
            name=name,
            category=entry.get("category"),
            unit=entry.get("unit"),
            data_type=entry.get("data_type", "float"),
            description=entry.get("description"),
            aliases=aliases,
            reference_ranges=entry.get("reference_ranges", []),
            unit_conversions=entry.get("unit_conversions", {}),
            similar_definition_id=similar_def.id if similar_def else None,
            similar_definition_name=similar_def.name if similar_def else None,
            similarity_score=round(similarity_score, 2),
        ))

    return ProposeDefinitionsResponse(proposals=proposals, unmatched_count=len(unmatched))


@router.post("/metric-definitions/merge-proposal", response_model=MetricDefinitionResponse)
async def merge_metric_proposal(
    payload: MergeProposalRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Accept a proposed definition: create new or merge into existing (admin only).

    When merge_into_definition_id is provided, the raw metric type and any new
    aliases are added to the existing definition, and all matching unmatched
    health metrics are linked to it. Otherwise a new definition is created.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    definition = await _apply_single_proposal(db, payload)
    return definition


@router.post("/metric-definitions/accept-all-proposals", response_model=AcceptAllResult)
async def accept_all_proposals(
    request: AcceptAllRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Accept all previously-generated metric proposals at once (admin only).

    Accepts a list of ``MergeProposalRequest`` objects (as produced by
    ``/metric-definitions/propose``) and applies each one. Proposals whose
    ``similarity_score`` suggests an existing match are merged into that
    definition; others create a new definition. Returns a summary of
    created/merged/skipped counts and any per-proposal errors.

    The proposals should come from a prior call to ``/propose`` so the LLM is
    not invoked again.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = AcceptAllResult()

    for payload in request.proposals:
        merge_into_id = payload.merge_into_definition_id

        try:
            await _apply_single_proposal(db, payload)
            if merge_into_id:
                result.merged += 1
            else:
                result.created += 1
        except HTTPException as exc:
            if exc.status_code == 409:
                result.skipped += 1
            else:
                result.errors.append(f"'{payload.raw_metric_type}': {exc.detail}")
        except Exception as exc:
            result.errors.append(f"'{payload.raw_metric_type}': {str(exc)}")

    logger.info(
        f"Accept-all proposals: created={result.created} merged={result.merged} "
        f"skipped={result.skipped} errors={len(result.errors)} by admin '{current_user.username}'"
    )
    return result


@router.get("/metric-definitions", response_model=list[MetricDefinitionResponse])
async def list_metric_definitions(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all metric definitions (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = await db.execute(select(MetricDefinition).order_by(MetricDefinition.name))
    return result.scalars().all()


@router.post("/metric-definitions", response_model=MetricDefinitionResponse, status_code=201)
async def create_metric_definition(
    data: MetricDefinitionCreate,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new metric definition (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    # Check for duplicate name or alias (case-insensitive)
    from ..services.metric_normalizer import check_definition_duplicate
    dup = await check_definition_duplicate(db, data.name, data.aliases or [])
    if dup:
        raise HTTPException(
            status_code=409,
            detail=f"Duplicate: '{data.name}' matches existing definition '{dup.name}' (id={dup.id})"
        )

    import json as _json

    definition = MetricDefinition(
        name=data.name,
        category=data.category,
        unit=data.unit,
        data_type=data.data_type,
        description=data.description,
        aliases=_json.dumps(data.aliases or []),
        reference_ranges=_json.dumps([r.model_dump() for r in (data.reference_ranges or [])]),
        unit_conversions=_json.dumps(data.unit_conversions or {}),
        aggregation=data.aggregation,
        cadence=data.cadence,
    )
    db.add(definition)
    await db.commit()
    await db.refresh(definition)

    # Invalidate normalizer cache
    from ..services.metric_normalizer import metric_normalizer
    metric_normalizer._loaded = False

    logger.info(f"Created metric definition: {definition.name}")
    return definition


@router.put("/metric-definitions/{definition_id}", response_model=MetricDefinitionResponse)
async def update_metric_definition(
    definition_id: int,
    data: MetricDefinitionCreate,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing metric definition (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = await db.execute(
        select(MetricDefinition).where(MetricDefinition.id == definition_id)
    )
    definition = result.scalar_one_or_none()
    if not definition:
        raise HTTPException(status_code=404, detail="Definition not found")

    import json as _json

    # Check for name collision with a different definition
    from ..services.metric_normalizer import check_definition_duplicate
    dup = await check_definition_duplicate(db, data.name, data.aliases or [], exclude_id=definition_id)
    if dup:
        raise HTTPException(
            status_code=409,
            detail=f"Duplicate: '{data.name}' conflicts with existing definition '{dup.name}' (id={dup.id})"
        )

    definition.name = data.name
    definition.category = data.category
    definition.unit = data.unit
    definition.data_type = data.data_type
    definition.description = data.description
    definition.aliases = _json.dumps(data.aliases or [])
    definition.reference_ranges = _json.dumps([r.model_dump() for r in (data.reference_ranges or [])])
    definition.unit_conversions = _json.dumps(data.unit_conversions or {})
    # Only touch the cadence fields when the client actually sent them, so a
    # partial update can't silently reset an aggregation override to default.
    if "aggregation" in data.model_fields_set:
        definition.aggregation = data.aggregation
    if "cadence" in data.model_fields_set:
        definition.cadence = data.cadence

    await db.commit()
    await db.refresh(definition)

    # Invalidate normalizer cache
    from ..services.metric_normalizer import metric_normalizer
    metric_normalizer._loaded = False

    logger.info(f"Updated metric definition: {definition.name}")
    return definition


@router.delete("/metric-definitions/{definition_id}")
async def delete_metric_definition(
    definition_id: int,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a metric definition and unlink associated health metrics (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = await db.execute(
        select(MetricDefinition).where(MetricDefinition.id == definition_id)
    )
    definition = result.scalar_one_or_none()
    if not definition:
        raise HTTPException(status_code=404, detail="Definition not found")

    # Unlink health metrics that reference this definition
    metrics_result = await db.execute(
        select(HealthMetric).where(HealthMetric.definition_id == definition_id)
    )
    for m in metrics_result.scalars().all():
        m.definition_id = None

    await db.delete(definition)
    await db.commit()

    # Invalidate normalizer cache
    from ..services.metric_normalizer import metric_normalizer
    metric_normalizer._loaded = False

    logger.info(f"Deleted metric definition: {definition.name} (id={definition_id})")
    return {"message": f"Deleted '{definition.name}' and unlinked associated metrics"}


@router.get("/metric-definitions/unmatched", response_model=list[UnmatchedMetric])
async def get_unmatched_metrics(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get health metrics that have no matching metric definition (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.metric_normalizer import metric_normalizer
    return await metric_normalizer.get_unmatched_metrics(db)


@router.post("/metric-definitions/normalize")
async def run_batch_normalization(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run retroactive normalization on all unmatched health metrics (admin only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    from ..services.metric_normalizer import metric_normalizer
    await metric_normalizer.load(db)
    updated = await metric_normalizer.retroactive_normalize(db)
    return {"message": f"Normalized {updated} metrics", "updated_count": updated}


@router.post("/metric-definitions/map-unmatched")
async def map_unmatched_to_definition(
    payload: dict,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Map an unmatched metric_type to an existing definition (adds it as an alias).

    Body: { "metric_type": "Creatinine, Serum", "definition_id": 5 }
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    metric_type = payload.get("metric_type", "").strip()
    definition_id = payload.get("definition_id")

    if not metric_type or not definition_id:
        raise HTTPException(status_code=400, detail="metric_type and definition_id are required")

    import json as _json

    # Get the target definition
    result = await db.execute(
        select(MetricDefinition).where(MetricDefinition.id == definition_id)
    )
    definition = result.scalar_one_or_none()
    if not definition:
        raise HTTPException(status_code=404, detail="Definition not found")

    # Add metric_type as an alias if not already present
    aliases = []
    if definition.aliases:
        try:
            aliases = _json.loads(definition.aliases)
        except (json.JSONDecodeError, TypeError):
            aliases = []

    if metric_type not in aliases and metric_type.lower() != definition.name.lower():
        aliases.append(metric_type)
        definition.aliases = _json.dumps(aliases)

    # Update all health_metrics with this metric_type
    metrics_result = await db.execute(
        select(HealthMetric).where(
            HealthMetric.metric_type == metric_type,
            HealthMetric.definition_id.is_(None),
        )
    )
    metrics_to_update = metrics_result.scalars().all()

    # Check for unique-constraint conflicts: rows that already exist with the
    # target metric_type AND same (user_id, recorded_at, source).
    conflict_keys: set[tuple] = set()
    if metrics_to_update:
        user_ids = {m.user_id for m in metrics_to_update}
        recorded_ats = {m.recorded_at for m in metrics_to_update}
        sources = {m.source for m in metrics_to_update}
        conflict_result = await db.execute(
            select(HealthMetric.user_id, HealthMetric.recorded_at, HealthMetric.source).where(
                HealthMetric.metric_type == definition.name,
                HealthMetric.definition_id.is_not(None),
                HealthMetric.user_id.in_(user_ids),
                HealthMetric.recorded_at.in_(recorded_ats),
                HealthMetric.source.in_(sources),
            )
        )
        conflict_keys = {(r[0], r[1], r[2]) for r in conflict_result.all()}

    updated = 0
    deleted = 0
    for m in metrics_to_update:
        is_conflict = (m.user_id, m.recorded_at, m.source) in conflict_keys
        if is_conflict:
            # A row with the target metric_type already exists at this
            # (user_id, recorded_at, source) – remove the duplicate rather
            # than trying to update it (which would violate the unique index).
            await db.delete(m)
            deleted += 1
        else:
            # Safe to rename; only assign if the value actually changes to
            # avoid SQLAlchemy marking the object dirty unnecessarily.
            if m.metric_type != definition.name:
                m.metric_type = definition.name
            m.definition_id = definition.id
            updated += 1

    await db.commit()

    # Invalidate normalizer cache
    from ..services.metric_normalizer import metric_normalizer
    metric_normalizer._loaded = False

    logger.info(f"Mapped '{metric_type}' -> '{definition.name}' (alias added, {updated} metrics updated, {deleted} duplicates removed)")
    return {
        "message": f"Mapped '{metric_type}' to '{definition.name}'",
        "alias_added": True,
        "metrics_updated": updated,
        "duplicates_deleted": deleted,
    }


