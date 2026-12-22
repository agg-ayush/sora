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


if __name__ == "__main__":
    unittest.main()
