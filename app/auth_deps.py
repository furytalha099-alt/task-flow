from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AuthSession, Company, User

import hashlib
import hmac
import os
from datetime import datetime, timezone
from fastapi import Request
from jose import JWTError, jwt

ACCESS_COOKIE = "access_token"
CSRF_COOKIE = "csrf_token"
JWT_SECRET = os.getenv("JWT_SECRET", "dev-secret")
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
ALLOWED_ORIGINS = {
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000").split(",")
    if origin.strip()
}


def datetime_is_expired(value: datetime | None) -> bool:
    if value is None:
        return True
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value <= datetime.now(timezone.utc)


def decode_access_token_for_refresh(token: str) -> tuple[dict, datetime | None]:
    from app import main as app_main

    return app_main.decode_access_token_for_refresh(token)


def validate_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin not in ALLOWED_ORIGINS:
        raise HTTPException(status_code=403, detail="Invalid request origin.")


def validate_csrf(request: Request, session: AuthSession) -> None:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    header_token = request.headers.get("x-csrf-token") or request.headers.get("x-csrftoken")
    cookie_token = request.cookies.get(CSRF_COOKIE)
    expected = getattr(session, "csrf_token", None) or cookie_token
    if not header_token or not expected or not hmac.compare_digest(str(header_token), str(expected)):
        raise HTTPException(status_code=403, detail="CSRF token validation failed.")


def get_principal(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> tuple[dict, User | Company]:
    access_token = request.cookies.get(ACCESS_COOKIE)
    if not access_token:
        raise HTTPException(
            status_code=401,
            detail="Not authenticated.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload, access_expires_at = decode_access_token_for_refresh(access_token)

    auth_session = db.get(AuthSession, payload["sid"])
    if (
        auth_session is None
        or auth_session.revoked_at is not None
        or datetime_is_expired(auth_session.expires_at)
        or auth_session.company_id != payload["company_id"]
    ):
        raise HTTPException(status_code=401, detail="Session expired or revoked.")

    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        validate_origin(request)
    validate_csrf(request, auth_session)

    company = db.get(Company, payload["company_id"])
    if company is None:
        raise HTTPException(status_code=401, detail="Invalid session.")

    principal_type = payload.get("principal_type")
    if principal_type == "company_admin":
        if (
            auth_session.principal_type != "company_admin"
            or auth_session.principal_id != company.id
            or payload.get("role") != "admin"
            or str(company.id) != str(payload.get("sub"))
        ):
            raise HTTPException(status_code=401, detail="Invalid session.")
        return payload, company

    if principal_type == "user":
        try:
            user_id = int(payload["sub"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=401, detail="Invalid user session.")
        if auth_session.principal_type != "user" or auth_session.principal_id != user_id:
            raise HTTPException(status_code=401, detail="Invalid session.")
        user = (
            db.query(User)
            .filter(User.id == user_id, User.company_id == company.id)
            .first()
        )
        if user is None or not user.is_active:
            raise HTTPException(status_code=401, detail="Invalid user session.")
        return payload, user

    raise HTTPException(status_code=401, detail="Invalid session.")


def require_company_member(principal=Depends(get_principal)) -> tuple[dict, User | Company]:
    return principal