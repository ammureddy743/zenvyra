from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
from pathlib import Path

from app.config import get_settings

logger = logging.getLogger("zenvyra.admin")

ALL_TOOL_IDS = [
    "background-remover",
    "upscaler",
    "object-remover",
    "photo-restorer",
    "passport-maker",
    "image-generator",
]


@dataclass
class ToolRuntimeStats:
    total_runs: int = 0
    successful_runs: int = 0
    error_count: int = 0
    total_ms: int = 0


@dataclass
class MetricsStore:
    tools: dict[str, ToolRuntimeStats] = field(
        default_factory=lambda: defaultdict(ToolRuntimeStats)
    )
    recent_errors: list[dict[str, str]] = field(default_factory=list)
    used_emails: set[str] = field(default_factory=set)
    login_events: list[dict[str, str]] = field(default_factory=list)


_RUNTIME_METRICS = MetricsStore()


def _metrics_file() -> Path:
    return get_settings().temp_dir / "admin_metrics.json"


def _save_metrics() -> None:
    try:
        path = _metrics_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "tools": {
                k: {
                    "total_runs": v.total_runs,
                    "successful_runs": v.successful_runs,
                    "error_count": v.error_count,
                    "total_ms": v.total_ms,
                }
                for k, v in _RUNTIME_METRICS.tools.items()
            },
            "recent_errors": _RUNTIME_METRICS.recent_errors,
            "used_emails": sorted(_RUNTIME_METRICS.used_emails),
            "login_events": _RUNTIME_METRICS.login_events,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
    except Exception as exc:
        logger.warning("Failed to persist admin metrics: %s", exc)


def _load_metrics() -> None:
    try:
        path = _metrics_file()
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        for tid, raw in (data.get("tools") or {}).items():
            _RUNTIME_METRICS.tools[tid] = ToolRuntimeStats(
                total_runs=int(raw.get("total_runs", 0)),
                successful_runs=int(raw.get("successful_runs", 0)),
                error_count=int(raw.get("error_count", 0)),
                total_ms=int(raw.get("total_ms", 0)),
            )
        _RUNTIME_METRICS.recent_errors = list(data.get("recent_errors") or [])[:20]
        _RUNTIME_METRICS.used_emails = set(data.get("used_emails") or [])
        _RUNTIME_METRICS.login_events = list(data.get("login_events") or [])[:50]
    except Exception as exc:
        logger.warning("Failed to load persisted admin metrics: %s", exc)


_load_metrics()


def record_login_event(
    email: str,
    event_type: str = "login",
    status: str = "allowed",
    message: str = "",
) -> None:
    clean = email.strip().lower()
    if not clean:
        return
    if status == "allowed":
        _RUNTIME_METRICS.used_emails.add(clean)
    _RUNTIME_METRICS.login_events.insert(
        0,
        {
            "email": clean,
            "event_type": event_type,
            "status": status,
            "message": message[:240],
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    if len(_RUNTIME_METRICS.login_events) > 50:
        _RUNTIME_METRICS.login_events.pop()
    _save_metrics()


def check_and_claim_email(email: str) -> dict:
    clean = email.strip().lower()
    if not clean or "@" not in clean:
        return {"allowed": False, "detail": "Please enter a valid email address."}
    if clean in _RUNTIME_METRICS.used_emails:
        record_login_event(
            clean,
            event_type="signup",
            status="blocked",
            message="Duplicate Gmail blocked (one-time use only).",
        )
        return {
            "allowed": False,
            "detail": "This Gmail has already been used. Each Gmail can only be used one time.",
        }
    _RUNTIME_METRICS.used_emails.add(clean)
    record_login_event(
        clean,
        event_type="signup",
        status="allowed",
        message="Registered with one-time Gmail check.",
    )
    return {"allowed": True, "detail": "OK"}


def record_tool_run(tool_id: str, processing_ms: int) -> None:
    stats = _RUNTIME_METRICS.tools[tool_id]
    stats.total_runs += 1
    stats.successful_runs += 1
    stats.total_ms += max(0, processing_ms)
    _save_metrics()


def record_tool_error(tool_id: str, error_message: str) -> None:
    stats = _RUNTIME_METRICS.tools[tool_id]
    stats.total_runs += 1
    stats.error_count += 1
    _RUNTIME_METRICS.recent_errors.insert(
        0,
        {
            "tool_id": tool_id,
            "error_message": error_message[:300],
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    if len(_RUNTIME_METRICS.recent_errors) > 20:
        _RUNTIME_METRICS.recent_errors.pop()
    _save_metrics()


def get_admin_metrics() -> dict:
    settings = get_settings()
    total_users: int | None = None
    credit_balances: dict[str, int] | None = None
    source = "runtime"
    tool_rows: dict[str, dict] = {
        tid: {
            "tool_id": tid,
            "total_runs": _RUNTIME_METRICS.tools[tid].total_runs,
            "successful_runs": _RUNTIME_METRICS.tools[tid].successful_runs,
            "error_count": _RUNTIME_METRICS.tools[tid].error_count,
            "avg_processing_ms": (
                round(
                    _RUNTIME_METRICS.tools[tid].total_ms
                    / _RUNTIME_METRICS.tools[tid].successful_runs
                )
                if _RUNTIME_METRICS.tools[tid].successful_runs > 0
                else 0
            ),
        }
        for tid in ALL_TOOL_IDS
    }
    recent_errors = list(_RUNTIME_METRICS.recent_errors)

    if settings.supabase_url and settings.supabase_service_role_key:
        try:
            from postgrest.types import CountMethod
            from supabase import create_client

            sb = create_client(settings.supabase_url, settings.supabase_service_role_key)
            users_res = sb.table("profiles").select("id", count=CountMethod.exact).execute()
            total_users = users_res.count if users_res.count is not None else len(users_res.data or [])
            credit_res = sb.table("admin_credit_metrics").select("*").single().execute()
            credit_row = credit_res.data or {}
            credit_balances = {
                "remaining": int(credit_row.get("credits_remaining") or 0),
                "users_at_zero": int(credit_row.get("users_at_zero") or 0),
                "users_counted": int(credit_row.get("users_counted") or 0),
            }

            jobs_res = sb.table("admin_tool_metrics").select("*").execute()
            for row in jobs_res.data or []:
                if not isinstance(row, dict):
                    continue
                tid = row.get("tool_id")
                if isinstance(tid, str) and tid in tool_rows:
                    tool_rows[tid] = {
                        "tool_id": tid,
                        "total_runs": int(row.get("total_runs") or 0) if isinstance(row.get("total_runs"), (int, float, str)) else 0,
                        "successful_runs": int(row.get("successful_runs") or 0) if isinstance(row.get("successful_runs"), (int, float, str)) else 0,
                        "error_count": int(row.get("error_count") or 0) if isinstance(row.get("error_count"), (int, float, str)) else 0,
                        "avg_processing_ms": int(row.get("avg_processing_ms") or 0) if isinstance(row.get("avg_processing_ms"), (int, float, str)) else 0,
                    }
            err_res = (
                sb.table("edit_jobs")
                .select("tool_id, error_message, created_at")
                .eq("status", "failed")
                .order("created_at", desc=True)
                .limit(10)
                .execute()
            )
            if err_res.data:
                recent_errors = err_res.data
            source = "supabase+runtime"
        except Exception as exc:
            logger.warning("Supabase admin query fallback to runtime: %s", exc)

    total_runs = sum(r["total_runs"] for r in tool_rows.values())
    total_errors = sum(r["error_count"] for r in tool_rows.values())

    from app.services.bg_jobs import get_queue_metrics as get_removal_queue_metrics
    from app.services.background_generation_jobs import get_queue_metrics as get_generation_queue_metrics

    return {
        "source": source,
        "total_users": total_users if total_users is not None else len(_RUNTIME_METRICS.used_emails),
        "total_runs": total_runs,
        "total_errors": total_errors,
        "tools": list(tool_rows.values()),
        "recent_errors": recent_errors,
        "recent_logins": list(_RUNTIME_METRICS.login_events),
        "queue_depths": {
            "background_removal": get_removal_queue_metrics(),
            "background_generation": get_generation_queue_metrics(),
        },
        "credit_balances": credit_balances,
    }
