"""Read-only HTTP client for Toku's contractor invoice API.

Requests always go to Toku's fixed HTTPS origin (https://api.toku.com) with
explicit timeouts, disabled redirects, cursor paging, retries on 429/5xx,
strict Decimal JSON parsing, and zero API key logging.
"""

from __future__ import annotations

import datetime
import email.utils
import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal
from typing import Any

import requests

from toku_erpnext import __version__
from toku_erpnext.bills import ERPNEXT_BILL_NO_MAX_LEN

TOKU_API_BASE_URL = "https://api.toku.com"
CONTRACTOR_INVOICES_PATH = "/accounting/contractor-invoices"
CONTRACTOR_INVOICES_URL = f"{TOKU_API_BASE_URL}{CONTRACTOR_INVOICES_PATH}"

DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_READ_TIMEOUT = 30
DEFAULT_PAGE_LIMIT = 100
MAX_PAGES = 200
MAX_RETRIES = 3
MAX_RETRY_AFTER_SECONDS = 60

_API_KEY_RE = re.compile(r"^toku_sk_[A-Za-z0-9_]{16,256}$")
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class TokuAPIError(Exception):
    """Raised when the Toku API returns an error or an unreadable response."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TokuAuthError(TokuAPIError):
    """Raised when Toku rejects the API key or its permissions."""


def validate_api_key_format(api_key: str) -> str:
    """Validate Toku API key shape without echoing the key on failure."""
    if not isinstance(api_key, str):
        raise TokuAuthError("Toku API key is missing.")
    trimmed = api_key.strip()
    if not trimmed:
        raise TokuAuthError("Toku API key is missing.")
    if not _API_KEY_RE.match(trimmed):
        raise TokuAuthError(
            "Toku API key format is invalid. Paste a Toku organization API key starting with toku_sk_."
        )
    return trimmed


def redact_secret(text: str, secret: str | None) -> str:
    """Remove any occurrence of the API key or toku_sk_* tokens from text."""
    result = text or ""
    if secret:
        result = result.replace(secret, "[REDACTED]")
    result = re.sub(r"toku_sk_[A-Za-z0-9_]+", "[REDACTED]", result, flags=re.IGNORECASE)
    return result


def parse_retry_after(header_value: str | None, *, now: float | None = None) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date), capped safely."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = int(raw)
        return float(max(0, min(seconds, MAX_RETRY_AFTER_SECONDS)))
    except ValueError:
        pass
    try:
        parsed_dt = email.utils.parsedate_to_datetime(raw)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=datetime.timezone.utc)
        ref = now if now is not None else time.time()
        delta = parsed_dt.timestamp() - ref
        return float(max(0.0, min(delta, float(MAX_RETRY_AFTER_SECONDS))))
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_json_decimal(raw_text: str) -> Any:
    """Parse JSON keeping all numbers as exact Decimal (never Python float)."""
    return json.loads(raw_text, parse_float=Decimal, parse_int=Decimal)


class TokuClient:
    """Fixed-origin read-only client for Toku's GET /accounting/contractor-invoices."""

    def __init__(
        self,
        api_key: str,
        *,
        session: requests.Session | None = None,
        timeout: tuple[int, int] = (DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT),
        max_retries: int = MAX_RETRIES,
        max_pages: int = MAX_PAGES,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = validate_api_key_format(api_key)
        self._session = session if session is not None else requests.Session()
        self._owns_session = session is None
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._max_pages = max(1, max_pages)
        self._sleep = sleep_fn

    def __repr__(self) -> str:
        return f"TokuClient(base_url={TOKU_API_BASE_URL!r}, api_key='[REDACTED]')"

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> TokuClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        # Send only standard headers: Toku refuses unknown custom headers on API key calls.
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "User-Agent": f"toku-erpnext/{__version__}",
        }

    def _request_page(self, params: Mapping[str, str | int]) -> dict[str, Any]:
        url = CONTRACTOR_INVOICES_URL
        if not url.startswith("https://api.toku.com/"):
            raise TokuAPIError("Refused request outside Toku's fixed HTTPS API origin.")

        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = self._session.get(
                    url,
                    headers=self._headers(),
                    params=dict(params),
                    timeout=self._timeout,
                    allow_redirects=False,
                    verify=True,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    self._sleep(float(2**attempt))
                    continue
                raise TokuAPIError(
                    redact_secret(
                        "Could not reach Toku's API after retries. "
                        "Check outbound HTTPS access to api.toku.com.",
                        self._api_key,
                    )
                ) from None
            except requests.RequestException as exc:
                raise TokuAPIError(
                    redact_secret(f"Toku API request failed: {exc.__class__.__name__}.", self._api_key)
                ) from None

            status = response.status_code

            if 300 <= status < 400:
                raise TokuAPIError(
                    f"Toku API returned an unexpected redirect (HTTP {status}).",
                    status_code=status,
                )

            if status in _RETRYABLE_STATUS_CODES:
                if attempt < self._max_retries:
                    retry_after = parse_retry_after(response.headers.get("Retry-After"))
                    delay = retry_after if retry_after is not None else float(2**attempt)
                    self._sleep(delay)
                    continue
                raise TokuAPIError(
                    f"Toku API is temporarily unavailable (HTTP {status}) after retries.",
                    status_code=status,
                )

            if status == 401:
                raise TokuAuthError(
                    "Toku rejected the API key (HTTP 401). "
                    "Check that the key is valid, active, and not expired.",
                    status_code=status,
                )

            if status == 403:
                raise TokuAuthError(
                    "Toku refused access (HTTP 403). Check that the API key has the "
                    "invoices:read permission and Developer settings are enabled.",
                    status_code=status,
                )

            if status < 200 or status >= 300:
                raise TokuAPIError(
                    f"Toku API returned HTTP {status}.",
                    status_code=status,
                )

            try:
                payload = _parse_json_decimal(response.text)
            except ValueError:
                raise TokuAPIError("Toku API returned invalid JSON.", status_code=status) from None

            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                raise TokuAPIError(
                    "Toku API returned an unexpected response format.",
                    status_code=status,
                )
            return payload

        raise TokuAPIError(
            redact_secret(f"Toku API request failed: {last_error}", self._api_key)
        )

    def test_connection(self) -> int:
        """Verify API key and invoices:read access by requesting at most 1 invoice."""
        payload = self._request_page({"limit": 1, "documentNumberMax": ERPNEXT_BILL_NO_MAX_LEN})
        return len(payload["items"])

    def iter_contractor_invoices(
        self,
        *,
        from_date: str | None = None,
        to_date: str | None = None,
        since: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Iterator[dict[str, Any]]:
        """Yield approved contractor invoice records across all pages."""
        page_limit = max(1, min(int(limit), 100))
        base_params: dict[str, str | int] = {
            "limit": page_limit,
            "documentNumberMax": ERPNEXT_BILL_NO_MAX_LEN,
        }
        if from_date:
            base_params["fromDate"] = from_date
        if to_date:
            base_params["toDate"] = to_date
        if since:
            base_params["since"] = since

        cursor: str | None = None
        seen_cursors: set[str] = set()

        for _ in range(self._max_pages):
            params = dict(base_params)
            if cursor:
                params["cursor"] = cursor

            payload = self._request_page(params)
            items = payload["items"]
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    raise TokuAPIError(
                        f"Toku API returned a malformed invoice entry at position {idx + 1}."
                    )
                yield item

            next_cursor = payload.get("nextCursor")
            if next_cursor is None or next_cursor == "":
                return
            if not isinstance(next_cursor, str):
                raise TokuAPIError("Toku API returned a malformed pagination cursor.")
            if next_cursor in seen_cursors:
                raise TokuAPIError("Toku API pagination repeated a cursor; stopping to prevent a loop.")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        raise TokuAPIError(
            f"Toku API returned more than {self._max_pages} pages in one sync; "
            "run Sync Now again to continue from the saved checkpoint or set Import Invoices From Date."
        )
