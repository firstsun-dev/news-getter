import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src import summarizer
from src.summarizer import (
    QwenAuthError,
    QwenCircuitBreaker,
    QwenFatalError,
    QwenRateLimitError,
    _compute_retry_delay,
    process_category,
    run_qwen,
    run_qwen_async,
    summarize_all,
)


class _FakeAsyncResponse:
    def __init__(self, status: int, text: str = "", headers: dict | None = None):
        self.status = status
        self._text = text
        self.headers = headers or {}

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAsyncSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.call_count = 0

    def post(self, *args, **kwargs):
        self.call_count += 1
        idx = min(self.call_count - 1, len(self._responses) - 1)
        resp = self._responses[idx]
        if callable(resp):
            return resp(self.call_count)
        return resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _qualifying_article(idx: int, source: str = "Reuters"):
    return {
        "title": f"Breaking AI Story {idx}",
        "link": f"https://example.com/story-{idx}",
        "source": source,
        "tier": 1,
        "role": "wire",
        "seen_count": 3,
        "fingerprint": f"fp-{idx}",
        "content": "Detailed verified article content about industry developments.",
        "sources": [
            {"name": source, "tier": 1, "role": "wire"},
            {"name": f"{source}-2", "tier": 1, "role": "wire"},
        ],
    }


def _valid_chat_payload(url: str):
    digest = {
        "fact_summary": "這是一段長度足夠的事實摘要內容，完整描述輸入新聞中的核心事件與數據。",
        "judgment": "這是一段長度足夠的產業判斷內容，深入分析該事件對市場與供應鏈的具體影響。",
        "used_source_urls": [url],
    }
    return json.dumps({"choices": [{"message": {"content": json.dumps(digest, ensure_ascii=False)}}]})


class TestCircuitBreakerUnit(unittest.TestCase):
    def test_auth_threshold_trips_and_stays_open(self):
        breaker = QwenCircuitBreaker(auth_fail_threshold=2, rate_limit_fail_threshold=3)
        self.assertFalse(breaker.is_open)

        breaker.record_auth_failure(401, "Invalid API key")
        self.assertFalse(breaker.is_open)
        self.assertEqual(breaker.consecutive_auth_failures, 1)

        with self.assertRaises(QwenAuthError) as ctx:
            breaker.record_auth_failure(401, "Invalid API key")
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertIn("QWEN_API_KEY", str(ctx.exception))
        self.assertTrue(breaker.is_open)

        with self.assertRaises(QwenAuthError):
            breaker.check()

    def test_success_resets_consecutive_counters(self):
        breaker = QwenCircuitBreaker(auth_fail_threshold=2, rate_limit_fail_threshold=2)
        breaker.record_auth_failure(401, "transient")
        breaker.record_rate_limit_failure("429")
        breaker.record_success()
        self.assertEqual(breaker.consecutive_auth_failures, 0)
        self.assertEqual(breaker.consecutive_rate_limit_failures, 0)

        # Should not trip on a single failure after reset
        breaker.record_auth_failure(401, "again")
        self.assertFalse(breaker.is_open)

    def test_rate_limit_threshold_trips(self):
        breaker = QwenCircuitBreaker(auth_fail_threshold=2, rate_limit_fail_threshold=2)
        breaker.record_rate_limit_failure("HTTP 429")
        self.assertFalse(breaker.is_open)
        with self.assertRaises(QwenRateLimitError) as ctx:
            breaker.record_rate_limit_failure("HTTP 429")
        self.assertIn("HTTP 429", str(ctx.exception))
        self.assertTrue(breaker.is_open)

    def test_compute_retry_delay_respects_cap_and_retry_after(self):
        with patch.object(summarizer, "QWEN_RETRY_BACKOFF", 2.0), patch.object(
            summarizer, "QWEN_RETRY_MAX_BACKOFF", 10.0
        ):
            self.assertEqual(_compute_retry_delay(1), 2.0)
            self.assertEqual(_compute_retry_delay(2), 4.0)
            self.assertEqual(_compute_retry_delay(5), 10.0)
            self.assertEqual(_compute_retry_delay(1, retry_after="6"), 6.0)
            self.assertEqual(_compute_retry_delay(1, retry_after="3600"), 10.0)
            self.assertEqual(_compute_retry_delay(1, retry_after="not-a-number"), 2.0)


class TestRunQwenAsyncFailFast(unittest.TestCase):
    def test_401_does_not_retry_and_trips_breaker(self):
        session = _FakeAsyncSession([_FakeAsyncResponse(401, '{"error":"invalid_api_key"}')])
        breaker = QwenCircuitBreaker(auth_fail_threshold=2)
        sem = asyncio.Semaphore(3)

        async def run():
            with patch("src.summarizer.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                res1 = await run_qwen_async(session, "p1", "Story 1", sem, breaker=breaker)
                self.assertEqual(res1, "")
                self.assertEqual(session.call_count, 1)
                mock_sleep.assert_not_called()

                with self.assertRaises(QwenAuthError):
                    await run_qwen_async(session, "p2", "Story 2", sem, breaker=breaker)
                self.assertEqual(session.call_count, 2)
                mock_sleep.assert_not_called()

                # Third call must abort before issuing any HTTP request
                with self.assertRaises(QwenAuthError):
                    await run_qwen_async(session, "p3", "Story 3", sem, breaker=breaker)
                self.assertEqual(session.call_count, 2)

        asyncio.run(run())

    def test_403_treated_as_fatal_auth_error(self):
        session = _FakeAsyncSession([_FakeAsyncResponse(403, "Forbidden")])
        breaker = QwenCircuitBreaker(auth_fail_threshold=1)
        sem = asyncio.Semaphore(1)

        async def run():
            with patch("src.summarizer.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                with self.assertRaises(QwenAuthError) as ctx:
                    await run_qwen_async(session, "p1", "Story 1", sem, breaker=breaker)
                self.assertIn("HTTP 403", str(ctx.exception))
                self.assertEqual(session.call_count, 1)
                mock_sleep.assert_not_called()

        asyncio.run(run())

    def test_429_respects_retry_limit_and_backoff_cap(self):
        session = _FakeAsyncSession(
            [_FakeAsyncResponse(429, "rate limited", headers={"Retry-After": "999"})]
        )
        breaker = QwenCircuitBreaker(rate_limit_fail_threshold=2)
        sem = asyncio.Semaphore(1)

        async def run():
            with patch.object(summarizer, "QWEN_MAX_RETRIES", 5), patch.object(
                summarizer, "QWEN_RATE_LIMIT_MAX_RETRIES", 2
            ), patch.object(summarizer, "QWEN_RETRY_MAX_BACKOFF", 8.0), patch(
                "src.summarizer.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep:
                res = await run_qwen_async(session, "p1", "Story 1", sem, breaker=breaker)
                self.assertEqual(res, "")
                # 1 initial attempt + 2 rate-limit retries = 3 total calls
                self.assertEqual(session.call_count, 3)
                self.assertEqual(mock_sleep.await_count, 2)
                for call in mock_sleep.await_args_list:
                    self.assertLessEqual(call.args[0], 8.0)
                self.assertEqual(breaker.consecutive_rate_limit_failures, 1)

                # Second consecutive exhausted 429 trips the circuit breaker
                with self.assertRaises(QwenRateLimitError):
                    await run_qwen_async(session, "p2", "Story 2", sem, breaker=breaker)
                self.assertTrue(breaker.is_open)

        asyncio.run(run())

    def test_429_recovers_on_subsequent_200_and_resets_breaker(self):
        session = _FakeAsyncSession(
            [
                _FakeAsyncResponse(429, "slow down", headers={"Retry-After": "1"}),
                _FakeAsyncResponse(200, _valid_chat_payload("https://example.com/story-1")),
            ]
        )
        breaker = QwenCircuitBreaker(rate_limit_fail_threshold=2)
        breaker.consecutive_rate_limit_failures = 1
        sem = asyncio.Semaphore(1)

        async def run():
            with patch("src.summarizer.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                res = await run_qwen_async(session, "p1", "Story 1", sem, breaker=breaker)
                self.assertTrue(res)
                self.assertEqual(session.call_count, 2)
                self.assertEqual(mock_sleep.await_count, 1)
                self.assertEqual(breaker.consecutive_rate_limit_failures, 0)

        asyncio.run(run())


class TestRunQwenSyncFailFast(unittest.TestCase):
    def test_sync_401_no_retry_and_trips_breaker(self):
        mock_resp = MagicMock(status_code=401, text="Unauthorized", headers={})
        breaker = QwenCircuitBreaker(auth_fail_threshold=2)
        with patch("src.summarizer.requests.post", return_value=mock_resp) as mock_post, patch(
            "src.summarizer.time.sleep"
        ) as mock_sleep:
            self.assertEqual(run_qwen("p1", breaker=breaker), "")
            self.assertEqual(mock_post.call_count, 1)
            mock_sleep.assert_not_called()

            with self.assertRaises(QwenAuthError):
                run_qwen("p2", breaker=breaker)
            self.assertEqual(mock_post.call_count, 2)
            mock_sleep.assert_not_called()

    def test_sync_429_bounded_retries_and_backoff(self):
        mock_resp = MagicMock(status_code=429, text="Too Many Requests", headers={"Retry-After": "120"})
        breaker = QwenCircuitBreaker(rate_limit_fail_threshold=1)
        with patch.object(summarizer, "QWEN_MAX_RETRIES", 5), patch.object(
            summarizer, "QWEN_RATE_LIMIT_MAX_RETRIES", 1
        ), patch.object(summarizer, "QWEN_RETRY_MAX_BACKOFF", 5.0), patch(
            "src.summarizer.requests.post", return_value=mock_resp
        ) as mock_post, patch("src.summarizer.time.sleep") as mock_sleep:
            with self.assertRaises(QwenRateLimitError):
                run_qwen("p1", breaker=breaker)
            self.assertEqual(mock_post.call_count, 2)
            mock_sleep.assert_called_once_with(5.0)


class TestPipelineFailFastIntegration(unittest.TestCase):
    def test_process_category_aborts_immediately_on_consecutive_401(self):
        articles = [_qualifying_article(i) for i in range(1, 9)]
        fake_session = _FakeAsyncSession([_FakeAsyncResponse(401, "invalid key")])
        breaker = QwenCircuitBreaker(auth_fail_threshold=2)

        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            summarizer, "QWEN_MAX_PARALLEL", 1
        ), patch("src.summarizer.aiohttp.ClientSession", return_value=fake_session), patch(
            "src.summarizer.asyncio.sleep", new_callable=AsyncMock
        ):
            with self.assertRaises(QwenAuthError):
                process_category("AI", articles, tmpdir, "2026-12-31_00-00", breaker=breaker)

            # Stopped right after threshold (2), never processed the remaining 6 stories
            self.assertEqual(fake_session.call_count, 2)
            # No archive JSON should be written for the aborted category
            self.assertEqual(os.listdir(tmpdir), [])

    def test_process_category_cancels_pending_parallel_tasks_on_401(self):
        articles = [_qualifying_article(i) for i in range(1, 10)]
        fake_session = _FakeAsyncSession([_FakeAsyncResponse(401, "invalid key")])
        breaker = QwenCircuitBreaker(auth_fail_threshold=2)

        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            summarizer, "QWEN_MAX_PARALLEL", 3
        ), patch("src.summarizer.aiohttp.ClientSession", return_value=fake_session), patch(
            "src.summarizer.asyncio.sleep", new_callable=AsyncMock
        ):
            with self.assertRaises(QwenAuthError):
                process_category("AI", articles, tmpdir, "2026-12-31_00-00", breaker=breaker)

            # With concurrency=3 and threshold=2, at most 3 in-flight calls could start before cancel
            self.assertLessEqual(fake_session.call_count, 3)
            self.assertEqual(os.listdir(tmpdir), [])

    def test_summarize_all_cleans_up_and_stops_across_categories_on_401(self):
        raw_data = {
            "Strategy": [_qualifying_article(1)],
            "Global": [_qualifying_article(2)],
            "Finance": [_qualifying_article(3)],
            "AI": [_qualifying_article(4)],
        }
        fake_session = _FakeAsyncSession([_FakeAsyncResponse(401, "invalid token")])

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                os.makedirs("data", exist_ok=True)
                with open("data/raw_data.json", "w", encoding="utf-8") as f:
                    json.dump(raw_data, f)
                with open("summary.md", "w", encoding="utf-8") as f:
                    f.write("PREVIOUS SUMMARY")

                with patch.object(summarizer, "QWEN_AUTH_FAIL_THRESHOLD", 2), patch.object(
                    summarizer, "QWEN_MAX_PARALLEL", 1
                ), patch("src.summarizer.aiohttp.ClientSession", return_value=fake_session), patch(
                    "src.summarizer.asyncio.sleep", new_callable=AsyncMock
                ):
                    with self.assertRaises(QwenFatalError):
                        summarize_all()

                # Category 1 (Strategy) hit 1st 401; Category 2 (Global) hit 2nd 401 and tripped.
                # Categories 3 and 4 (Finance, AI) must never be called.
                self.assertEqual(fake_session.call_count, 2)

                # Partial history/<timestamp> dir must be removed
                history_entries = os.listdir("history") if os.path.exists("history") else []
                self.assertEqual(history_entries, [])

                # Existing summary.md must remain intact
                with open("summary.md", "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), "PREVIOUS SUMMARY")
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
