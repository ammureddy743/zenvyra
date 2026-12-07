"""Server-side daily credit reservation for authenticated Supabase users."""
from __future__ import annotations

import logging
from functools import lru_cache

from app.config import get_settings

logger = logging.getLogger("zenvyra.credits")


class CreditAuthError(RuntimeError):
    pass


class CreditLimitReached(RuntimeError):
    pass


class CreditServiceUnavailable(RuntimeError):
    pass


@lru_cache(maxsize=1)
def _client():
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        return None
    from supabase import create_client

    return create_client(settings.supabase_url, settings.supabase_service_role_key)


def credit_enforcement_configured() -> bool:
    settings = get_settings()
    return bool(settings.supabase_url and settings.supabase_service_role_key)


def reserve_credit(access_token: str) -> tuple[str, int]:
    client = _client()
    if client is None:
        raise CreditServiceUnavailable("Daily credit enforcement is not configured.")
    try:
        user_response = client.auth.get_user(access_token)
        user = getattr(user_response, "user", None)
        if user is None:
            raise CreditAuthError("A valid Supabase sign-in is required to generate a background.")
        response = client.rpc("consume_credit", {"p_user_id": str(user.id)}).execute()
        remaining = int(response.data)
        return str(user.id), remaining
    except CreditAuthError:
        raise
    except Exception as exc:
        message = str(exc).lower()
        if "daily free credits exhausted" in message:
            raise CreditLimitReached("You have used all daily free credits. They reset tomorrow.") from exc
        if "invalid" in message or "jwt" in message or "token" in message:
            raise CreditAuthError("Your sign-in has expired. Sign in again to generate a background.") from exc
        logger.exception("Could not reserve a daily generation credit")
        raise CreditServiceUnavailable("Could not verify credits right now. Please retry shortly.") from exc


def refund_credit(user_id: str) -> None:
    client = _client()
    if client is None:
        return
    try:
        client.rpc("refund_credit", {"p_user_id": user_id}).execute()
    except Exception:
        logger.exception("Could not refund failed background generation credit for user %s", user_id)
