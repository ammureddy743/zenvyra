import hmac

from fastapi import APIRouter, Body, Header, HTTPException

from app.config import get_settings
from app.services.admin_metrics import (
    check_and_claim_email,
    get_admin_metrics,
    record_login_event,
)
from bg_engines.engines import ENGINES
from app.services.auth_store import authenticate_user, register_user

router = APIRouter(tags=["Health & Discovery"])
settings = get_settings()


@router.get("/")
async def root():
    return {
        "service": settings.app_name,
        "status": "ok",
        "docs": "/docs",
        "health": "/health",
        "frontend_url": "http://localhost:3000",
    }


@router.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    return {
        "status": "ok",
        "service": settings.app_name,
        "retention_hours": settings.file_retention_hours,
    }


@router.get(f"{settings.api_v1_prefix}/tools")
async def list_tools():
    return {
        "tools": [
            {
                "id": "background-remover",
                "name": "Background Remover",
                "status": "active",
                "models": {tier: engine.label for tier, engine in ENGINES.items()},
                "tiers": {tier: engine.label for tier, engine in ENGINES.items()},
            },
            {"id": "upscaler", "name": "Image Upscaler", "status": "active"},
            {"id": "object-remover", "name": "Object Remover", "status": "active"},
            {"id": "photo-restorer", "name": "Old Photo Restorer", "status": "active"},
            {"id": "passport-maker", "name": "Passport Photo Maker", "status": "active"},
            {"id": "image-generator", "name": "AI Image & Video Generator", "status": "active"},
        ]
    }


def _is_authorized_admin(admin_key: str | None, admin_email: str | None) -> bool:
    """Admin access requires the secret key; an email alone is never enough.

    A header or request body stating an email is not proof of identity: the
    caller chooses it freely and nothing here verifies they own that address.
    The email allow-list is kept, but only to narrow access further when it is
    configured, never to grant it.
    """
    configured = settings.admin_access_key.strip()
    if not configured:
        # An unset key must deny everyone rather than admit anyone.
        return False
    if not admin_key or not hmac.compare_digest(admin_key.strip(), configured):
        return False
    allowed = {
        e.strip().lower() for e in settings.admin_emails.split(",") if e.strip()
    }
    if allowed:
        return bool(admin_email) and admin_email.strip().lower() in allowed
    return True


@router.post(f"{settings.api_v1_prefix}/admin/verify")
async def verify_admin_access(
    admin_key: str = Body("", embed=True),
    admin_email: str = Body("", embed=True),
):
    if not _is_authorized_admin(admin_key, admin_email):
        raise HTTPException(
            status_code=403,
            detail="Developer / Admin access only.",
        )
    return {"authorized": True}


@router.get(f"{settings.api_v1_prefix}/admin/metrics")
async def admin_metrics(
    x_admin_key: str | None = Header(default=None),
    x_admin_email: str | None = Header(default=None),
):
    if not _is_authorized_admin(x_admin_key, x_admin_email):
        raise HTTPException(
            status_code=403,
            detail="Developer / Admin access only.",
        )
    return get_admin_metrics()


@router.post(f"{settings.api_v1_prefix}/admin/login-event")
async def log_login_event(
    email: str = Body(..., embed=True),
    event_type: str = Body("login", embed=True),
    status: str = Body("allowed", embed=True),
    message: str = Body("", embed=True),
):
    record_login_event(email=email, event_type=event_type, status=status, message=message)
    return {"ok": True}


@router.post(f"{settings.api_v1_prefix}/auth/check-one-time-email")
async def verify_one_time_email(email: str = Body(..., embed=True)):
    return check_and_claim_email(email)


@router.post(f"{settings.api_v1_prefix}/auth/register")
async def auth_register(
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
    full_name: str = Body("", embed=True),
):
    ok, detail, user = register_user(email=email, password=password, full_name=full_name)
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    return {"user": user, "message": detail}


@router.post(f"{settings.api_v1_prefix}/auth/login")
async def auth_login(
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
):
    ok, detail, user = authenticate_user(email=email, password=password)
    if not ok:
        raise HTTPException(status_code=401, detail=detail)
    return {"user": user, "message": detail}
