import os
from pathlib import Path
from typing import Any, Dict

import jwt
from dotenv import load_dotenv
from fastapi import HTTPException, Request
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientError, PyJWTError


# Always load the backend's own environment file, regardless of
# the directory from which the application is started.
load_dotenv(
    dotenv_path=Path(__file__).resolve().parent / ".env",
    override=False
)

CLERK_ISSUER = os.getenv(
    "CLERK_ISSUER",
    "https://clerk.vmeet.ng"
).rstrip("/")

CLERK_JWKS_URL = os.getenv(
    "CLERK_JWKS_URL",
    f"{CLERK_ISSUER}/.well-known/jwks.json"
)

AUTHORIZED_PARTIES = {
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "CLERK_AUTHORIZED_PARTIES",
        "https://vmeet.ng,https://www.vmeet.ng"
    ).split(",")
    if origin.strip()
}

# PyJWKClient caches signing keys and refreshes them when necessary.
# This supports Clerk signing-key rotation without hardcoding keys.
jwks_client = PyJWKClient(
    CLERK_JWKS_URL,
    cache_keys=True,
    max_cached_keys=16,
    cache_jwk_set=True,
    lifespan=300,
    timeout=10
)


def verify_clerk_token(token: str) -> Dict[str, Any]:
    """Verify a Clerk session JWT and return its verified claims."""

    try:
        signing_key = jwks_client.get_signing_key_from_jwt(token)

    except PyJWKClientError:
        raise HTTPException(
            status_code=503,
            detail="Authentication service temporarily unavailable"
        )

    except PyJWTError:
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"}
        )

    try:
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=CLERK_ISSUER,
            options={
                "require": ["exp", "nbf", "sub", "azp"],
                "verify_aud": False,
            },
            leeway=5
        )

    except PyJWTError:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication token",
            headers={"WWW-Authenticate": "Bearer"}
        )

    user_id = claims.get("sub")
    authorized_party = claims.get("azp")

    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(
            status_code=401,
            detail="Invalid user identity in authentication token"
        )

    if (
        not isinstance(authorized_party, str)
        or authorized_party.rstrip("/") not in AUTHORIZED_PARTIES
    ):
        raise HTTPException(
            status_code=403,
            detail="Unauthorized application origin"
        )

    return claims


def get_current_user(request: Request) -> Dict[str, Any]:
    """FastAPI dependency that authenticates a Clerk Bearer token."""

    authorization = request.headers.get("Authorization", "")

    scheme, separator, token = authorization.partition(" ")

    if (
        not separator
        or scheme.lower() != "bearer"
        or not token.strip()
    ):
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"}
        )

    return verify_clerk_token(token.strip())


def get_current_user_id(request: Request) -> str:
    """Return the user ID from a verified Clerk session."""

    return get_current_user(request)["sub"]
