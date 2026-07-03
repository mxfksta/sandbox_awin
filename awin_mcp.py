"""
Awin MCP Server
================

Exposes the Awin Affiliate API (publisher side) as MCP tools so an LLM agent
can answer reporting questions ("How was Otto's revenue last month?").

Runs in streamable-HTTP mode so it can be deployed on Google Cloud Run.

Environment variables
----------------------
AWIN_TOKEN       Awin OAuth2 bearer token (required). Never hardcode.
MCP_AUTH_TOKEN   Shared secret required on incoming requests as
                 "Authorization: Bearer <token>". If unset, the server logs a
                 loud warning and runs without auth (NOT recommended).
PORT             Port to listen on (Cloud Run sets this). Defaults to 8080.
AWIN_CACHE_TTL   Seconds to cache Awin report responses. Defaults to 300 (5m).
AWIN_RATE_LIMIT  Max Awin API calls per 60s window. Defaults to 20 (Awin's limit).

Design notes / assumptions
---------------------------
- We are a *publisher* in Awin, so all report/transaction endpoints are
  scoped under /publishers/{publisherId}/...
- Dates are passed as "YYYY-MM-DD" strings; Awin interprets them in the
  account's configured timezone (we assume Europe/Berlin per the brief).
- The transactions endpoint is chunked into calendar-month windows to stay
  under Awin's ~31 day per-request limit, then results are concatenated.
- Rate limiting is a simple sliding-window token bucket shared process-wide
  (fine for a single Cloud Run instance; Cloud Run scales instances, not
  threads within an instance sharing memory, but it errs safe by being
  conservative per-instance).
- Caching is a simple in-memory dict with TTL, keyed by tool + arguments.
  This is per-instance only (Cloud Run may scale to multiple instances),
  which is an acceptable tradeoff for "schone das Rate-Limit" rather than a
  strict cross-instance cache (would require Redis/Memorystore).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("awin_mcp")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

AWIN_BASE_URL = "https://api.awin.com"
AWIN_TOKEN = os.environ.get("AWIN_TOKEN", "")
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")
PORT = int(os.environ.get("PORT", "8080"))
CACHE_TTL_SECONDS = int(os.environ.get("AWIN_CACHE_TTL", "300"))
RATE_LIMIT_PER_MINUTE = int(os.environ.get("AWIN_RATE_LIMIT", "20"))

if not AWIN_TOKEN:
    logger.warning(
        "AWIN_TOKEN is not set. Calls to the Awin API will fail with 401."
    )

if not MCP_AUTH_TOKEN:
    logger.warning(
        "MCP_AUTH_TOKEN is not set! This MCP server endpoint is UNPROTECTED "
        "and reachable by anyone who can reach the URL. Set MCP_AUTH_TOKEN "
        "before deploying to a public environment."
    )

MAX_RETRIES = 3
RETRY_BACKOFF_BASE_SECONDS = 2.0


# --------------------------------------------------------------------------
# Rate limiter: sliding-window token bucket (max N calls / 60s)
# --------------------------------------------------------------------------


class RateLimiter:
    """Async sliding-window limiter: allows at most `limit` calls per `period` seconds."""

    def __init__(self, limit: int, period: float = 60.0) -> None:
        self.limit = limit
        self.period = period
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                # Drop timestamps outside the sliding window.
                while self._timestamps and now - self._timestamps[0] >= self.period:
                    self._timestamps.popleft()

                if len(self._timestamps) < self.limit:
                    self._timestamps.append(now)
                    return

                wait_for = self.period - (now - self._timestamps[0])
                logger.info(
                    "Rate limit reached (%d/%d in %.0fs window), waiting %.2fs",
                    len(self._timestamps),
                    self.limit,
                    self.period,
                    wait_for,
                )
                await asyncio.sleep(max(wait_for, 0.01))


_rate_limiter = RateLimiter(limit=RATE_LIMIT_PER_MINUTE, period=60.0)


# --------------------------------------------------------------------------
# Simple in-memory TTL cache
# --------------------------------------------------------------------------


class TTLCache:
    def __init__(self, ttl_seconds: int) -> None:
        self.ttl_seconds = ttl_seconds
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> Any | None:
        async with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if time.monotonic() >= expires_at:
                del self._store[key]
                return None
            return value

    async def set(self, key: str, value: Any) -> None:
        async with self._lock:
            self._store[key] = (time.monotonic() + self.ttl_seconds, value)


_cache = TTLCache(ttl_seconds=CACHE_TTL_SECONDS)


def _cache_key(name: str, **params: Any) -> str:
    parts = ",".join(f"{k}={v}" for k, v in sorted(params.items()))
    return f"{name}({parts})"


# --------------------------------------------------------------------------
# Awin API error
# --------------------------------------------------------------------------


class AwinAPIError(Exception):
    """Raised when the Awin API returns an error response."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"Awin API error {status_code}: {message}")


# --------------------------------------------------------------------------
# Awin HTTP client (rate-limited, retrying)
# --------------------------------------------------------------------------


async def awin_request(
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
) -> Any:
    """Make a rate-limited, retrying HTTP request to the Awin API.

    Raises AwinAPIError on non-recoverable failures.
    """
    if not AWIN_TOKEN:
        raise AwinAPIError(401, "AWIN_TOKEN is not configured on the server.")

    url = f"{AWIN_BASE_URL}{path}"
    headers = {
        "Authorization": f"Bearer {AWIN_TOKEN}",
        "Accept": "application/json",
    }

    last_error: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        await _rate_limiter.acquire()

        logger.info("Awin API call: %s %s params=%s (attempt %d)", method, path, params, attempt)

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.request(method, url, headers=headers, params=params)
        except httpx.RequestError as exc:
            last_error = exc
            logger.warning("Network error calling Awin: %s (attempt %d)", exc, attempt)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_BACKOFF_BASE_SECONDS * attempt)
                continue
            raise AwinAPIError(0, f"Network error contacting Awin API: {exc}") from exc

        if response.status_code == 429:
            retry_after = float(response.headers.get("Retry-After", RETRY_BACKOFF_BASE_SECONDS * attempt))
            logger.warning("Awin rate limit hit (429). Backing off %.2fs (attempt %d)", retry_after, attempt)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(retry_after)
                continue
            raise AwinAPIError(429, "Awin API rate limit exceeded after retries.")

        if response.status_code == 401:
            raise AwinAPIError(401, "Awin API rejected the token (401 Unauthorized). Check AWIN_TOKEN.")

        if response.status_code >= 500:
            logger.warning("Awin server error %d (attempt %d)", response.status_code, attempt)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_BACKOFF_BASE_SECONDS * attempt)
                continue
            raise AwinAPIError(response.status_code, f"Awin API server error: {response.text[:500]}")

        if response.status_code >= 400:
            raise AwinAPIError(response.status_code, f"Awin API client error: {response.text[:500]}")

        if not response.content:
            return None

        return response.json()

    raise AwinAPIError(0, f"Awin API request failed after {MAX_RETRIES} attempts: {last_error}")


# --------------------------------------------------------------------------
# Date helpers — month chunking for the transactions endpoint
# --------------------------------------------------------------------------


def _parse_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid date '{value}', expected YYYY-MM-DD") from exc


def _month_chunks(start: date, end: date, max_days: int = 31) -> list[tuple[date, date]]:
    """Split [start, end] into chunks no longer than max_days, aligned to month boundaries."""
    if start > end:
        raise ValueError("start date must not be after end date")

    chunks: list[tuple[date, date]] = []
    cursor = start

    while cursor <= end:
        # End of current month.
        if cursor.month == 12:
            next_month_start = date(cursor.year + 1, 1, 1)
        else:
            next_month_start = date(cursor.year, cursor.month + 1, 1)
        month_end = next_month_start - timedelta(days=1)

        chunk_end = min(month_end, end, cursor + timedelta(days=max_days - 1))
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)

    return chunks


# --------------------------------------------------------------------------
# MCP server + tools
# --------------------------------------------------------------------------

mcp = FastMCP(
    name="awin-mcp",
    host="0.0.0.0",
    port=PORT,
    stateless_http=True,
)


@mcp.tool()
async def awin_get_accounts() -> dict[str, Any]:
    """List the Awin accounts (publisher/advertiser IDs) accessible with the configured token.

    Returns the raw Awin account list, which includes each account's
    accountId, accountName and accountType (e.g. "publisher").
    """
    cache_key = _cache_key("awin_get_accounts")
    cached = await _cache.get(cache_key)
    if cached is not None:
        logger.info("Cache hit: %s", cache_key)
        return cached

    data = await awin_request("GET", "/accounts")
    result = {"accounts": data}
    await _cache.set(cache_key, result)
    return result


@mcp.tool()
async def awin_advertiser_report(publisher_id: int, start: str, end: str) -> dict[str, Any]:
    """Get aggregated performance per advertiser for a publisher over a date range.

    Args:
        publisher_id: The Awin publisher (account) ID.
        start: Start date, format YYYY-MM-DD (Europe/Berlin timezone).
        end: End date, format YYYY-MM-DD (Europe/Berlin timezone), inclusive.

    Returns a dict with the list of per-advertiser report rows (clicks,
    impressions, transactions, commission, sale amount, etc.) as returned by
    Awin's GET /publishers/{publisherId}/reports/advertiser endpoint.
    """
    start_date = _parse_date(start)
    end_date = _parse_date(end)
    if start_date > end_date:
        raise ValueError("start must not be after end")

    cache_key = _cache_key("awin_advertiser_report", publisher_id=publisher_id, start=start, end=end)
    cached = await _cache.get(cache_key)
    if cached is not None:
        logger.info("Cache hit: %s", cache_key)
        return cached

    params = {
        "startDate": start,
        "endDate": end,
        "timezone": "Europe/Berlin",
    }
    data = await awin_request(
        "GET", f"/publishers/{publisher_id}/reports/advertiser", params=params
    )

    result = {"rows": data or [], "row_count": len(data) if data else 0}
    await _cache.set(cache_key, result)
    return result


@mcp.tool()
async def awin_transactions(
    publisher_id: int,
    start: str,
    end: str,
    date_type: str = "transaction",
) -> dict[str, Any]:
    """List individual Awin transactions for a publisher over a date range.

    Awin's transaction endpoint only accepts windows of roughly 31 days, so
    longer ranges are automatically split into monthly chunks and the
    results are merged.

    Args:
        publisher_id: The Awin publisher (account) ID.
        start: Start date, format YYYY-MM-DD.
        end: End date, format YYYY-MM-DD, inclusive.
        date_type: Which date Awin filters on: "transaction" or "validation".

    Returns a dict with the combined list of transactions and a count.
    """
    start_date = _parse_date(start)
    end_date = _parse_date(end)
    if start_date > end_date:
        raise ValueError("start must not be after end")
    if date_type not in ("transaction", "validation"):
        raise ValueError("date_type must be 'transaction' or 'validation'")

    cache_key = _cache_key(
        "awin_transactions", publisher_id=publisher_id, start=start, end=end, date_type=date_type
    )
    cached = await _cache.get(cache_key)
    if cached is not None:
        logger.info("Cache hit: %s", cache_key)
        return cached

    all_transactions: list[Any] = []
    for chunk_start, chunk_end in _month_chunks(start_date, end_date):
        params = {
            "startDate": chunk_start.isoformat() + "T00:00:00",
            "endDate": chunk_end.isoformat() + "T23:59:59",
            "dateType": date_type,
        }
        chunk_data = await awin_request(
            "GET", f"/publishers/{publisher_id}/transactions/", params=params
        )
        if chunk_data:
            all_transactions.extend(chunk_data)

    result = {"transactions": all_transactions, "transaction_count": len(all_transactions)}
    await _cache.set(cache_key, result)
    return result


@mcp.tool()
async def awin_programmes(publisher_id: int) -> dict[str, Any]:
    """List the advertiser programmes a publisher is joined to, including commission groups.

    Args:
        publisher_id: The Awin publisher (account) ID.

    Returns the raw list of programmes via
    GET /publishers/{publisherId}/programmes.
    """
    cache_key = _cache_key("awin_programmes", publisher_id=publisher_id)
    cached = await _cache.get(cache_key)
    if cached is not None:
        logger.info("Cache hit: %s", cache_key)
        return cached

    data = await awin_request("GET", f"/publishers/{publisher_id}/programmes")
    result = {"programmes": data or [], "programme_count": len(data) if data else 0}
    await _cache.set(cache_key, result)
    return result


# --------------------------------------------------------------------------
# Auth middleware for streamable-HTTP mode
# --------------------------------------------------------------------------


def _build_app():
    """Build the FastMCP streamable-HTTP Starlette app, wrapped with bearer auth."""
    app = mcp.streamable_http_app()

    if not MCP_AUTH_TOKEN:
        # Warning already logged above at startup.
        return app

    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    class BearerAuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            auth_header = request.headers.get("authorization", "")
            expected = f"Bearer {MCP_AUTH_TOKEN}"
            if auth_header != expected:
                logger.warning(
                    "Rejected request to %s: missing/invalid MCP auth token", request.url.path
                )
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)

    app.add_middleware(BearerAuthMiddleware)
    return app


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    logger.info(
        "Starting Awin MCP server on 0.0.0.0:%d (rate_limit=%d/min, cache_ttl=%ds)",
        PORT,
        RATE_LIMIT_PER_MINUTE,
        CACHE_TTL_SECONDS,
    )
    uvicorn.run(_build_app(), host="0.0.0.0", port=PORT)
