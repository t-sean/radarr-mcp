import asyncio
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import requests
from fastmcp import Client
from fastmcp.exceptions import ToolError

import tools


def response(data=None, status=200):
    result = Mock()
    result.status_code = status
    result.content = b"" if data is None else json.dumps(data).encode()
    result.json.return_value = data
    return result


class RadarrRequestTests(unittest.TestCase):
    @patch("tools.requests.request")
    def test_successful_results_and_configured_timeouts(self, request):
        with patch.object(tools, "RADARR_CONNECT_TIMEOUT", 1.5), \
                patch.object(tools, "RADARR_READ_TIMEOUT", 7.0):
            request.return_value = response({"records": [], "page": 1})
            self.assertEqual(tools.get_download_queue(1)["records"], [])
            self.assertEqual(request.call_args.kwargs["timeout"], (1.5, 7.0))
        request.return_value = response([{"id": 42, "title": "Example"}])
        self.assertEqual(tools.lookup_movie("Example")[0]["radarrId"], 42)
        request.return_value = response({"id": 7, "status": "queued"})
        self.assertIn("queued", tools.search_movie(42)["status"])
        request.return_value = response([{"id": 2, "name": "HD"}])
        self.assertEqual(tools.get_quality_profiles()[0]["name"], "HD")
        request.side_effect = [response({"id": 42, "qualityProfileId": 1}),
                               response({"id": 42, "qualityProfileId": 2})]
        self.assertEqual(tools.update_movie_quality(42, 2)["qualityProfileId"], 2)
        request.side_effect = None
        request.return_value = response(status=204)
        self.assertEqual(tools.delete_movie_file(7), {"success": True})

    @patch("tools.requests.request")
    def test_all_tools_propagate_timeout_without_retry(self, request):
        request.side_effect = requests.exceptions.ReadTimeout("private URL")
        calls = [
            (lambda: tools.lookup_movie("example"), False),
            (lambda: tools.search_movie(1), True),
            (lambda: tools.get_download_queue(1), False),
            (lambda: tools.clear_download_queue_items([1]), True),
            (lambda: tools.lookup_movie_file(1), False),
            (lambda: tools.delete_movie_file(1), True),
            (lambda: tools.get_quality_profiles(), False),
            (lambda: tools.update_movie_quality(1, 2), False),
        ]
        for call, mutation in calls:
            with self.subTest(call=call):
                request.reset_mock()
                with self.assertRaisesRegex(ToolError, "request timed out") as caught:
                    call()
                self.assertNotIn("private URL", str(caught.exception))
                self.assertEqual("check Radarr before retrying" in str(caught.exception), mutation)
                self.assertEqual(request.call_count, 1)

    @patch("tools.requests.request")
    def test_update_failure_after_read_does_not_retry_write(self, request):
        request.side_effect = [response({"id": 1}), requests.exceptions.Timeout()]
        with self.assertRaisesRegex(ToolError, "check Radarr before retrying"):
            tools.update_movie_quality(1, 2)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[1].args[0], "PUT")
        self.assertEqual(request.call_args_list[1].kwargs["json"]["qualityProfileId"], 2)

    @patch("tools.requests.request")
    def test_upstream_errors_are_not_successes(self, request):
        error_response = response(status=401)
        error_response.raise_for_status.side_effect = requests.HTTPError(
            "secret", response=error_response
        )
        request.return_value = error_response
        with self.assertRaisesRegex(ToolError, "HTTP 401") as caught:
            tools.lookup_movie("example")
        self.assertNotIn("secret", str(caught.exception))
        request.reset_mock()
        with self.assertRaisesRegex(ToolError, "check Radarr before retrying"):
            tools.search_movie(1)
        self.assertEqual(request.call_count, 1)
        request.side_effect = requests.exceptions.ConnectionError("private URL")
        with self.assertRaisesRegex(ToolError, "connection or request failed"):
            tools.get_quality_profiles()
        request.side_effect = None
        request.return_value = response({"unexpected": "object"})
        with self.assertRaisesRegex(ToolError, "expected a JSON array"):
            tools.get_quality_profiles()
        with self.assertRaisesRegex(ToolError, "expected a records array"):
            tools.get_download_queue(1)
        request.return_value = response()
        with self.assertRaisesRegex(ToolError, "empty response"):
            tools.lookup_movie_file(1)
        request.return_value = response({"ok": True})
        request.return_value.json.side_effect = ValueError("invalid")
        with self.assertRaisesRegex(ToolError, "invalid JSON"):
            tools.lookup_movie("example")
        request.return_value = response({})
        with self.assertRaisesRegex(ToolError, "check Radarr before retrying"):
            tools.search_movie(1)

    def test_timeout_configuration(self):
        with patch.dict("os.environ", {"TEST_TIMEOUT": "1.25"}):
            self.assertEqual(tools._timeout_setting("TEST_TIMEOUT", "20"), 1.25)
        for value in ("0", "-1", "nan", "inf", "invalid"):
            with self.subTest(value=value), patch.dict("os.environ", {"TEST_TIMEOUT": value}):
                with self.assertRaisesRegex(ValueError, "TEST_TIMEOUT"):
                    tools._timeout_setting("TEST_TIMEOUT", "20")


class MCPTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_radarr_returns_mcp_error(self):
        class SlowHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(0.3)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"records":[]}')
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, format, *args):
                pass

        radarr = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        thread = threading.Thread(target=radarr.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(tools, "RADARR_URL", f"http://127.0.0.1:{radarr.server_port}"), \
                    patch.object(tools, "RADARR_READ_TIMEOUT", 0.1):
                async with Client(tools.mcp) as client:
                    result = await asyncio.wait_for(
                        client.call_tool("get_download_queue", {"page": 1}, raise_on_error=False),
                        timeout=2,
                    )
                self.assertTrue(result.is_error)
                self.assertIn("request timed out", result.content[0].text)
        finally:
            await asyncio.to_thread(radarr.shutdown)
            radarr.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
