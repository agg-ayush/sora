"""Gemini STT credential loading under Hermes command-child scrubbing."""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "stt-gemini.py"
_spec = importlib.util.spec_from_file_location("stt_gemini_under_test", _SCRIPT)
assert _spec and _spec.loader
stt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stt)


def _response():
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps({
        "candidates": [{"content": {"parts": [{"text": "transcript"}]}}],
    }).encode()
    return response


class GeminiSttTest(unittest.TestCase):
    def invoke(self, args, *, modules=None, env=None, urlopen=None):
        urlopen = urlopen or mock.Mock()
        output = io.StringIO()
        error = io.StringIO()
        with (
            mock.patch.dict(sys.modules, modules or {"tools": None}),
            mock.patch.dict(os.environ, env or {}, clear=True),
            mock.patch.object(stt.urllib.request, "urlopen", urlopen),
            mock.patch.object(sys, "argv", args),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
        ):
            try:
                result = stt.main()
            except Exception as exc:
                self.fail(f"stt.main() raised {type(exc).__name__}: {exc}")
        return result, output.getvalue(), error.getvalue(), urlopen

    def test_uses_hermes_resolver_when_command_child_env_is_scrubbed(self):
        resolver = mock.Mock(return_value="resolved-key")
        helpers = types.ModuleType("tools.tool_backend_helpers")
        helpers.resolve_provider_secret = resolver
        tools = types.ModuleType("tools")
        tools.tool_backend_helpers = helpers
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "voice.ogg"
            audio.write_bytes(b"audio")
            output = io.StringIO()
            with (
                mock.patch.dict(sys.modules, {"tools": tools, "tools.tool_backend_helpers": helpers}),
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(stt.urllib.request, "urlopen", return_value=_response()) as urlopen,
                mock.patch.object(sys, "argv", ["stt-gemini.py", str(audio)]),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(stt.main(), 0)

        resolver.assert_called_once_with("GEMINI_API_KEY", "gemini")
        self.assertEqual(output.getvalue(), "transcript\n")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("X-goog-api-key"), "resolved-key")

    def test_direct_environment_is_standalone_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "voice.ogg"
            audio.write_bytes(b"audio")
            output = io.StringIO()
            with (
                mock.patch.dict(sys.modules, {"tools": None}),
                mock.patch.dict(os.environ, {"GEMINI_API_KEY": "standalone-key"}, clear=True),
                mock.patch.object(stt.urllib.request, "urlopen", return_value=_response()) as urlopen,
                mock.patch.object(sys, "argv", ["stt-gemini.py", str(audio)]),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(stt.main(), 0)

        self.assertEqual(output.getvalue(), "transcript\n")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("X-goog-api-key"), "standalone-key")

    def test_missing_helper_module_uses_standalone_fallback(self):
        tools = types.ModuleType("tools")
        tools.__path__ = []
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "voice.ogg"
            audio.write_bytes(b"audio")
            result, output, _, _ = self.invoke(
                ["stt-gemini.py", str(audio)],
                modules={"tools": tools, "tools.tool_backend_helpers": None},
                env={"GEMINI_API_KEY": "standalone-key"},
                urlopen=mock.Mock(return_value=_response()),
            )
        self.assertEqual(result, 0)
        self.assertEqual(output, "transcript\n")

    def test_broken_helper_imports_surface_resolver_errors(self):
        for failure in ("api-drift", "transitive-dependency"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as d:
                helpers = types.ModuleType("tools.tool_backend_helpers")
                if failure == "transitive-dependency":
                    def missing_resolver(name):
                        raise ModuleNotFoundError(
                            "No module named 'broken_transitive'", name="broken_transitive"
                        )
                    helpers.__getattr__ = missing_resolver
                tools = types.ModuleType("tools")
                tools.tool_backend_helpers = helpers
                audio = Path(d) / "voice.ogg"
                audio.write_bytes(b"audio")
                result, _, error, urlopen = self.invoke(
                    ["stt-gemini.py", str(audio)],
                    modules={"tools": tools, "tools.tool_backend_helpers": helpers},
                    env={"GEMINI_API_KEY": "must-not-be-used"},
                    urlopen=mock.Mock(return_value=_response()),
                )
                self.assertEqual(result, 1)
                self.assertIn("credential resolver", error)
                self.assertIn("resolve_provider_secret" if failure == "api-drift" else "broken_transitive", error)
                urlopen.assert_not_called()

    def test_missing_credentials_exit_without_http_request(self):
        result, _, error, urlopen = self.invoke(["stt-gemini.py", "voice.ogg"])
        self.assertEqual(result, 1)
        self.assertIn("GEMINI_API_KEY is not set", error)
        urlopen.assert_not_called()

    def test_http_invalid_credentials_then_corrected_retry(self):
        http_error = stt.urllib.error.HTTPError(
            "https://generativelanguage.googleapis.com", 401, "Unauthorized", None,
            io.BytesIO(b"invalid credential"),
        )
        urlopen = mock.Mock(side_effect=[http_error, _response()])
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "voice.ogg"
            audio.write_bytes(b"audio")
            first, _, first_error, _ = self.invoke(
                ["stt-gemini.py", str(audio)], env={"GEMINI_API_KEY": "bad-key"}, urlopen=urlopen
            )
            second, output, _, _ = self.invoke(
                ["stt-gemini.py", str(audio)], env={"GEMINI_API_KEY": "corrected-key"}, urlopen=urlopen
            )
        self.assertEqual(first, 1)
        self.assertIn("Gemini HTTP 401", first_error)
        self.assertEqual(second, 0)
        self.assertEqual(output, "transcript\n")
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(urlopen.call_args.args[0].get_header("X-goog-api-key"), "corrected-key")

    def test_transport_and_timeout_failures_are_concise(self):
        for failure in (stt.urllib.error.URLError("connection refused"), TimeoutError("timed out")):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as d:
                audio = Path(d) / "voice.ogg"
                audio.write_bytes(b"audio")
                result, _, error, _ = self.invoke(
                    ["stt-gemini.py", str(audio)],
                    env={"GEMINI_API_KEY": "key"},
                    urlopen=mock.Mock(side_effect=failure),
                )
                self.assertEqual(result, 1)
                self.assertIn("Gemini request failed", error)
                self.assertNotIn("Traceback", error)

    def test_invalid_json_is_a_concise_error(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"{not-json"
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "voice.ogg"
            audio.write_bytes(b"audio")
            result, _, error, _ = self.invoke(
                ["stt-gemini.py", str(audio)],
                env={"GEMINI_API_KEY": "key"},
                urlopen=mock.Mock(return_value=response),
            )
        self.assertEqual(result, 1)
        self.assertIn("Gemini returned invalid JSON", error)
        self.assertNotIn("Traceback", error)

    def test_malformed_success_responses_are_concise_errors(self):
        bodies = (
            None,
            [],
            {"candidates": {}},
            {"candidates": [None]},
            {"candidates": [{"content": None}]},
            {"candidates": [{"content": {"parts": None}}]},
            {"candidates": [{"content": {"parts": [None]}}]},
            {"candidates": [{"content": {"parts": [{"text": 42}]}}]},
        )
        for body in bodies:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as d:
                response = mock.MagicMock()
                response.__enter__.return_value = response
                response.read.return_value = json.dumps(body).encode()
                audio = Path(d) / "voice.ogg"
                audio.write_bytes(b"audio")
                result, _, error, _ = self.invoke(
                    ["stt-gemini.py", str(audio)],
                    env={"GEMINI_API_KEY": "key"},
                    urlopen=mock.Mock(return_value=response),
                )
                self.assertEqual(result, 1)
                self.assertIn("Gemini returned malformed response", error)
                self.assertNotIn("Traceback", error)

    def test_valid_empty_parts_reports_no_transcript(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({
            "candidates": [{"content": {"parts": []}}],
        }).encode()
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "voice.ogg"
            audio.write_bytes(b"audio")
            result, _, error, _ = self.invoke(
                ["stt-gemini.py", str(audio)],
                env={"GEMINI_API_KEY": "key"},
                urlopen=mock.Mock(return_value=response),
            )
        self.assertEqual(result, 1)
        self.assertIn("Gemini returned no transcript", error)


if __name__ == "__main__":
    unittest.main()
