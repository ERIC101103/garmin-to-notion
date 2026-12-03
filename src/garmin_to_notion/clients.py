"""Garmin and Notion client initialization."""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import wraps
from dataclasses import dataclass
from pathlib import Path

from garminconnect import Garmin as GarminClient
from notion_client import Client as BaseNotionClient
from notion_client.errors import HTTPResponseError

from garmin_to_notion.config import Settings

logger = logging.getLogger(__name__)
# The upstream library logs full login URLs, which can contain one-time tickets.
# Report failures ourselves without emitting those URLs in GitHub Actions logs.
logging.getLogger("garminconnect").setLevel(logging.CRITICAL)

TOKENSTORE_DIR = Path(os.getenv("GARMIN_TOKENSTORE", "~/.garmin_tokens")).expanduser()


def is_rate_limited(error: Exception) -> bool:
    """Recognize HTTP 429 even when a client library wraps the original error."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        response = getattr(error, "response", None)
        if getattr(response, "status_code", None) == 429 or getattr(error, "status", None) == 429:
            return True
        if "TooManyRequests" in type(error).__name__ or "rate limit" in str(error).lower() or "429" in str(error):
            return True
        error = error.__cause__ or error.__context__
    return False


def _retry_delay(error: Exception, attempt: int) -> float:
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        headers = getattr(error, "headers", None)
    header = headers.get("Retry-After") if headers is not None else None
    if header:
        try:
            delay = float(header)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                delay = 0
        # Never retry sooner than Garmin requests; fail instead of waiting indefinitely.
        if delay > 300:
            return -1
        return max(delay, 1)
    return 60 * (2 ** attempt)


class NotionClient(BaseNotionClient):
    """Retry requests that Notion explicitly rejects with HTTP 429."""

    def request(self, *args, **kwargs):
        for attempt in range(3):
            try:
                return super().request(*args, **kwargs)
            except HTTPResponseError as error:
                if error.status != 429 or attempt == 2:
                    raise
                delay = _retry_delay(error, attempt)
                if delay < 0:
                    raise
                logger.warning("Notion rate limit reached; retrying in %.0f seconds", delay)
                time.sleep(delay)


def _install_rate_limit_retry(garmin: GarminClient) -> None:
    original = garmin.garth.connectapi

    @wraps(original)
    def request(*args, **kwargs):
        for attempt in range(3):
            try:
                return original(*args, **kwargs)
            except Exception as error:
                if not is_rate_limited(error) or attempt == 2:
                    raise
                delay = _retry_delay(error, attempt)
                if delay < 0:
                    raise
                logger.warning("Garmin rate limit reached; retrying in %.0f seconds", delay)
                time.sleep(delay)
    garmin.garth.connectapi = request


def save_garmin_tokens(garmin: GarminClient) -> None:
    """Persist current tokens, including any OAuth2 refresh during the run."""
    TOKENSTORE_DIR.mkdir(parents=True, exist_ok=True)
    garmin.garth.dump(str(TOKENSTORE_DIR))


@dataclass
class Clients:
    garmin: GarminClient
    notion: NotionClient


def _load_tokens_from_env() -> dict | None:
    """Load the OAuth1/OAuth2 bundle supplied as GARMIN_TOKENS."""
    raw = os.getenv("GARMIN_TOKENS", "").strip()
    if not raw:
        return None

    # Accept both the base64 line and the labeled block from browser_login.py.
    _, label, output = raw.partition("GARMIN_TOKENS for GitHub secret:")
    if label:
        lines = output.lstrip().splitlines()
        if lines and lines[0].strip() == "=" * 50:
            lines = lines[1:]
        bundle_lines = []
        for line in lines:
            if line.strip() == "=" * 50:
                break
            bundle_lines.append(line)
        raw = "".join(bundle_lines)

    try:
        if not raw.startswith("{"):
            raw = base64.b64decode("".join(raw.split()), validate=True).decode("utf-8")
        data = json.loads(raw)
        if (
            isinstance(data, dict)
            and isinstance(data.get("oauth1"), dict)
            and isinstance(data.get("oauth2"), dict)
            and data["oauth1"].get("oauth_token")
            and data["oauth1"].get("oauth_token_secret")
            and data["oauth2"].get("access_token")
            and data["oauth2"].get("refresh_token")
        ):
            return data
    except ValueError:
        pass

    raise SystemExit(
        "GARMIN_TOKENS is invalid. Set the GitHub Actions secret to the base64 "
        "OAuth1/OAuth2 bundle printed by scripts/browser_login.py."
    )


def _load_tokens_from_disk() -> dict | None:
    """Load OAuth tokens from disk (saved by browser_login.py or previous runs)."""
    oauth1_path = TOKENSTORE_DIR / "oauth1_token.json"
    oauth2_path = TOKENSTORE_DIR / "oauth2_token.json"
    if not oauth1_path.exists() or not oauth2_path.exists():
        return None
    try:
        oauth1 = json.loads(oauth1_path.read_text())
        oauth2 = json.loads(oauth2_path.read_text())
        return {"oauth1": oauth1, "oauth2": oauth2}
    except Exception as e:
        logger.warning("Failed to load tokens from disk: %s", e)
    return None


def _save_tokens_to_disk(tokens: dict) -> None:
    """Save OAuth tokens to disk for reuse across runs."""
    try:
        TOKENSTORE_DIR.mkdir(parents=True, exist_ok=True)
        (TOKENSTORE_DIR / "oauth1_token.json").write_text(json.dumps(tokens["oauth1"], indent=2))
        (TOKENSTORE_DIR / "oauth2_token.json").write_text(json.dumps(tokens["oauth2"], indent=2))
        logger.info("Tokens saved to %s", TOKENSTORE_DIR)
    except Exception as e:
        logger.warning("Failed to save tokens: %s", e)


def _init_garmin_with_tokens(tokens: dict) -> GarminClient:
    """Initialize GarminClient using pre-obtained OAuth tokens (no SSO login)."""
    import garth

    # Use __init__ so all class-level URL attributes are set
    garmin = GarminClient()
    garmin.garth = garth.Client(domain=tokens["oauth1"].get("domain", "garmin.com"))

    # Load OAuth1 token
    oauth1 = tokens["oauth1"]
    garmin.garth.oauth1_token = garth.sso.OAuth1Token(
        oauth_token=oauth1["oauth_token"],
        oauth_token_secret=oauth1["oauth_token_secret"],
        mfa_token=oauth1.get("mfa_token"),
        mfa_expiration_timestamp=oauth1.get("mfa_expiration_timestamp"),
        domain=oauth1.get("domain", "garmin.com"),
    )

    # Load OAuth2 token
    oauth2 = tokens["oauth2"]
    garmin.garth.oauth2_token = garth.sso.OAuth2Token(
        **{k: v for k, v in oauth2.items() if k in garth.sso.OAuth2Token.__dataclass_fields__}
    )
    _install_rate_limit_retry(garmin)

    # Load profile (socialProfile works with OAuth2 bearer tokens)
    try:
        profile = garmin.garth.connectapi("/userprofile-service/socialProfile")
        if profile and isinstance(profile, dict):
            garmin.display_name = profile.get("displayName")
            garmin.full_name = profile.get("fullName", profile.get("displayName"))
    except Exception:
        # A failed profile request does not prove that cached tokens are valid.
        raise

    # Load settings
    try:
        settings = garmin.garth.connectapi("/userprofile-service/usersettings")
        if settings and isinstance(settings, dict) and "userData" in settings:
            garmin.unit_system = settings["userData"].get("measurementSystem")
        else:
            garmin.unit_system = None
    except Exception as e:
        if is_rate_limited(e):
            raise
        garmin.unit_system = None

    return garmin


def init_clients(settings: Settings) -> Clients:
    """Initialize and authenticate both Garmin and Notion clients.

    Auth priority:
    1. Cached tokens on disk (~/.garmin_tokens)
    2. GARMIN_TOKENS env var (base64 JSON bundle from browser_login.py)
    3. Fresh credential login with retry + backoff (last resort)
    """
    logger.info("Authenticating with Garmin Connect...")

    # Prefer the last refreshed disk cache over the original secret.
    tokens = _load_tokens_from_disk()
    if tokens:
        try:
            garmin = _init_garmin_with_tokens(tokens)
            logger.info("Garmin auth successful (cached tokens)")
            save_garmin_tokens(garmin)
            return Clients(garmin=garmin, notion=NotionClient(auth=settings.notion_token))
        except Exception as e:
            if is_rate_limited(e):
                raise
            logger.warning("Cached tokens failed; trying configured credentials")

    # 2. Try GARMIN_TOKENS env var
    tokens = _load_tokens_from_env()
    if tokens:
        try:
            garmin = _init_garmin_with_tokens(tokens)
            logger.info("Garmin auth successful (GARMIN_TOKENS secret)")
            save_garmin_tokens(garmin)
            return Clients(garmin=garmin, notion=NotionClient(auth=settings.notion_token))
        except Exception as e:
            if is_rate_limited(e):
                raise
            logger.warning("GARMIN_TOKENS failed; trying credential login")

    # 3. Fresh login with retry (last resort)
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            garmin = GarminClient(settings.garmin_email, settings.garmin_password)
            garmin.login()
            _install_rate_limit_retry(garmin)
            logger.info("Garmin auth successful (fresh login)")
            # Save garth tokens for next time
            try:
                TOKENSTORE_DIR.mkdir(parents=True, exist_ok=True)
                garmin.garth.dump(str(TOKENSTORE_DIR))
            except Exception:
                pass
            return Clients(garmin=garmin, notion=NotionClient(auth=settings.notion_token))
        except Exception as e:
            if attempt < max_retries and "429" in str(e):
                wait = 30 * attempt
                logger.warning("Rate limited (attempt %d/%d), waiting %ds...", attempt, max_retries, wait)
                time.sleep(wait)
            else:
                logger.error("Failed to authenticate (attempt %d/%d)", attempt, max_retries)
                raise SystemExit(1) from e


def init_notion_only(settings: Settings) -> NotionClient:
    """Initialize only the Notion client (for tools that don't need Garmin)."""
    return NotionClient(auth=settings.notion_token)
