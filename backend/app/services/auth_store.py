import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings
from app.services.admin_metrics import record_login_event


def _users_file() -> Path:
    return get_settings().temp_dir / "users.json"


def _load_users() -> dict[str, dict]:
    path = _users_file()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_users(users: dict[str, dict]) -> None:
    path = _users_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(users, indent=2), encoding="utf-8")


def _hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return salt.hex(), dk.hex()


def get_registered_user_count() -> int:
    return len(_load_users())


def register_user(email: str, password: str, full_name: str = "") -> tuple[bool, str, dict | None]:
    clean = email.strip().lower()
    if not clean or "@" not in clean:
        return False, "Please enter a valid email address.", None
    if len(password) < 6:
        return False, "Password must be at least 6 characters.", None

    users = _load_users()
    if clean in users:
        record_login_event(
            clean,
            event_type="signup",
            status="blocked",
            message="Duplicate Gmail blocked (one-time use only).",
        )
        return (
            False,
            "This Gmail has already been used. Each Gmail can only be used one time.",
            None,
        )

    salt_hex, pw_hash = _hash_password(password)
    name = full_name.strip() or clean.split("@")[0]
    users[clean] = {
        "email": clean,
        "name": name,
        "salt": salt_hex,
        "pw_hash": pw_hash,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_users(users)
    record_login_event(
        clean,
        event_type="signup",
        status="allowed",
        message="Registered on backend.",
    )
    return True, "Account created.", {"id": clean, "email": clean, "name": name}


def authenticate_user(email: str, password: str) -> tuple[bool, str, dict | None]:
    clean = email.strip().lower()
    if not clean or "@" not in clean:
        return False, "Please enter a valid email address.", None
    if len(password) < 6:
        return False, "Password must be at least 6 characters.", None

    users = _load_users()
    existing = users.get(clean)
    if not existing:
        record_login_event(
            clean,
            event_type="login",
            status="error",
            message="Login failed: account not found.",
        )
        return False, "No account found for this email. Please Sign Up first.", None

    _, check_hash = _hash_password(password, existing.get("salt"))
    if not hmac.compare_digest(check_hash, existing.get("pw_hash", "")):
        record_login_event(
            clean,
            event_type="login",
            status="error",
            message="Login failed: incorrect password.",
        )
        return False, "Incorrect password for this email.", None

    record_login_event(
        clean,
        event_type="login",
        status="allowed",
        message="Signed in on backend.",
    )
    return (
        True,
        "Signed in.",
        {"id": clean, "email": clean, "name": existing.get("name", clean.split("@")[0])},
    )
