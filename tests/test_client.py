from __future__ import annotations

import json
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

import requests

from toku_erpnext.client import (
    CONTRACTOR_INVOICES_URL,
    TokuAPIError,
    TokuAuthError,
    TokuClient,
    parse_retry_after,
    redact_secret,
    validate_api_key_format,
)

FAKE_KEY = "toku_sk_" + "unit_test_placeholder_key_not_secret"


def _mock_response(status: int, body: dict | str, headers: dict[str, str] | None = None) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status
    resp.text = body if isinstance(body, str) else json.dumps(body)
    resp.headers = headers or {}
    return resp


class TestTokuClient(unittest.TestCase):
    def test_api_key_validation_and_redaction(self) -> None:
        self.assertEqual(validate_api_key_format(f"  {FAKE_KEY}  "), FAKE_KEY)
        for bad in ("", "   ", "bad_key", "toku_sk_short", f"{FAKE_KEY}\nX-Evil: 1"):
            with self.assertRaises(TokuAuthError) as ctx:
                validate_api_key_format(bad)
            self.assertNotIn(FAKE_KEY, str(ctx.exception))

        client = TokuClient(FAKE_KEY, session=MagicMock())
        self.assertNotIn(FAKE_KEY, repr(client))
        self.assertEqual(redact_secret(f"leak {FAKE_KEY} here", FAKE_KEY), "leak [REDACTED] here")

    def test_parse_retry_after(self) -> None:
        self.assertEqual(parse_retry_after("5"), 5.0)
        self.assertEqual(parse_retry_after("999"), 60.0)
        self.assertEqual(parse_retry_after("Wed, 25 Dec 2026 16:00:10 GMT", now=1798214400.0), 10.0)
        self.assertIsNone(parse_retry_after("invalid"))

    def test_paging_and_decimal_parsing_and_fixed_url(self) -> None:
        session = MagicMock()
        session.get.side_effect = [
            _mock_response(
                200,
                {
                    "items": [{"invoiceId": "inv-1", "total": "100.50", "num": 12.34}],
                    "nextCursor": "cur-2",
                },
            ),
            _mock_response(
                200,
                {
                    "items": [{"invoiceId": "inv-2", "total": "200.00"}],
                    "nextCursor": None,
                },
            ),
        ]
        client = TokuClient(FAKE_KEY, session=session, sleep_fn=lambda _: None)
        items = list(client.iter_contractor_invoices(from_date="2026-12-01", limit=50))
        self.assertEqual([i["invoiceId"] for i in items], ["inv-1", "inv-2"])
        self.assertIsInstance(items[0]["num"], Decimal)

        first_call = session.get.call_args_list[0]
        self.assertEqual(first_call.args[0], CONTRACTOR_INVOICES_URL)
        self.assertFalse(first_call.kwargs["allow_redirects"])
        self.assertTrue(first_call.kwargs["verify"])
        self.assertEqual(
            first_call.kwargs["params"],
            {"limit": 50, "documentNumberMax": 140, "fromDate": "2026-12-01"},
        )
        self.assertEqual(first_call.kwargs["headers"]["Authorization"], f"Bearer {FAKE_KEY}")

        second_call = session.get.call_args_list[1]
        self.assertEqual(second_call.kwargs["params"]["cursor"], "cur-2")

    def test_retries_on_429_and_5xx(self) -> None:
        session = MagicMock()
        sleeps: list[float] = []
        session.get.side_effect = [
            _mock_response(429, {"message": "rate limited"}, headers={"Retry-After": "3"}),
            _mock_response(503, {"message": "unavailable"}),
            _mock_response(200, {"items": [{"invoiceId": "inv-ok"}], "nextCursor": None}),
        ]
        client = TokuClient(FAKE_KEY, session=session, sleep_fn=sleeps.append)
        items = list(client.iter_contractor_invoices())
        self.assertEqual(len(items), 1)
        self.assertEqual(sleeps, [3.0, 2.0])

    def test_retries_on_timeout_then_raises_clean_error(self) -> None:
        session = MagicMock()
        sleeps: list[float] = []
        session.get.side_effect = requests.Timeout(f"timeout with {FAKE_KEY}")
        client = TokuClient(FAKE_KEY, session=session, max_retries=2, sleep_fn=sleeps.append)
        with self.assertRaises(TokuAPIError) as ctx:
            client.test_connection()
        self.assertNotIn(FAKE_KEY, str(ctx.exception))
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_auth_errors_do_not_retry(self) -> None:
        for code in (401, 403):
            session = MagicMock()
            session.get.return_value = _mock_response(code, {"message": "denied"})
            client = TokuClient(FAKE_KEY, session=session, sleep_fn=lambda _: None)
            with self.assertRaises(TokuAuthError):
                client.test_connection()
            self.assertEqual(session.get.call_count, 1)

    def test_redirect_refused(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(302, "", headers={"Location": "https://evil.example/"})
        client = TokuClient(FAKE_KEY, session=session, sleep_fn=lambda _: None)
        with self.assertRaises(TokuAPIError) as ctx:
            client.test_connection()
        self.assertIn("redirect", str(ctx.exception).lower())

    def test_repeated_cursor_stops_loop(self) -> None:
        session = MagicMock()
        session.get.side_effect = [
            _mock_response(200, {"items": [], "nextCursor": "same"}),
            _mock_response(200, {"items": [], "nextCursor": "same"}),
        ]
        client = TokuClient(FAKE_KEY, session=session, sleep_fn=lambda _: None)
        with self.assertRaises(TokuAPIError) as ctx:
            list(client.iter_contractor_invoices())
        self.assertIn("repeated a cursor", str(ctx.exception))


    def test_sends_document_number_max_140_and_since(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"items": [], "nextCursor": None})
        client = TokuClient(FAKE_KEY, session=session, sleep_fn=lambda _: None)
        list(client.iter_contractor_invoices(from_date="2026-01-01", since="2026-02-01T00:00:00Z"))
        self.assertEqual(session.get.call_count, 1)
        params = session.get.call_args.kwargs["params"]
        self.assertEqual(params["documentNumberMax"], 140)
        self.assertEqual(params["fromDate"], "2026-01-01")
        self.assertEqual(params["since"], "2026-02-01T00:00:00Z")

    def test_malformed_item_raises_api_error(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"items": ["not-a-dict"], "nextCursor": None})
        client = TokuClient(FAKE_KEY, session=session, sleep_fn=lambda _: None)
        with self.assertRaises(TokuAPIError):
            list(client.iter_contractor_invoices())

    def test_non_string_cursor_raises_api_error(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"items": [], "nextCursor": 12345})
        client = TokuClient(FAKE_KEY, session=session, sleep_fn=lambda _: None)
        with self.assertRaises(TokuAPIError):
            list(client.iter_contractor_invoices())


if __name__ == "__main__":
    unittest.main()
