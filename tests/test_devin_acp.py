import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = ROOT / "plugins" / "devin-orchestrate" / "__init__.py"
devin_orchestrate = None
if PLUGIN_PATH.exists():
    SPEC = importlib.util.spec_from_file_location("devin_orchestrate", PLUGIN_PATH)
    assert SPEC and SPEC.loader
    devin_orchestrate = importlib.util.module_from_spec(SPEC)
    sys.modules[SPEC.name] = devin_orchestrate
    SPEC.loader.exec_module(devin_orchestrate)


FAKE_DEVIN = r'''#!/usr/bin/env python3
import json
import os
import sys
import time

log_path = os.environ["FAKE_ACP_LOG"]
cloud = "--cloud" in sys.argv

def log(kind, value):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": kind, "value": value}) + "\n")

def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

log("argv", sys.argv[1:])
pending = []
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    msg_id = message.get("id")
    log("request", message)
    if method == "initialize":
        if os.environ.get("FAKE_ACP_INIT_DELAY"):
            time.sleep(float(os.environ["FAKE_ACP_INIT_DELAY"]))
        if os.environ.get("FAKE_ACP_INIT_ERROR"):
            send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": "authentication required"}})
            continue
        send({"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": False}},
            "authMethods": [],
        }})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg_id, "result": {"sessionId": "devin-cloud-1" if cloud else "devin-local-1"}})
    elif method == "session/load":
        load_error_once = os.environ.get("FAKE_ACP_LOAD_ERROR_ONCE")
        if load_error_once and not os.path.exists(load_error_once):
            with open(load_error_once, "w", encoding="utf-8") as fh:
                fh.write("failed\n")
            send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32002, "message": "load rejected by test"}})
            continue
        if os.environ.get("FAKE_ACP_REPLAY_HISTORY"):
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": message["params"]["sessionId"],
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PONG"}},
            }})
        send({"jsonrpc": "2.0", "id": msg_id, "result": None})
    elif method == "session/prompt":
        pending.append(msg_id)
        text = message["params"]["prompt"][0]["text"]
        if "CRASH" in text:
            os._exit(23)
        if "PROMPT_ERROR" in text:
            pending.remove(msg_id)
            send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32001, "message": "prompt rejected by test"}})
            continue
        if "HANG" in text:
            continue
        if "PONG" in text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": message["params"]["sessionId"],
                "update": {"sessionUpdate": "tool_call", "toolCallId": "tool-1", "title": "Check", "status": "completed"},
            }})
            chunks = ["PO", "NG"]
        elif "STEER" in text:
            chunks = ["STEERED"]
        else:
            chunks = ["OK"]
        if os.environ.get("FAKE_ACP_DELAY"):
            time.sleep(float(os.environ["FAKE_ACP_DELAY"]))
        for chunk in chunks:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": message["params"]["sessionId"],
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}},
            }})
        send({"jsonrpc": "2.0", "id": msg_id, "result": {"stopReason": "end_turn"}})
        pending.remove(msg_id)
    elif method == "session/cancel":
        if os.environ.get("FAKE_ACP_CANCEL_DELAY"):
            time.sleep(float(os.environ["FAKE_ACP_CANCEL_DELAY"]))
        for pending_id in pending:
            send({"jsonrpc": "2.0", "id": pending_id, "result": {"stopReason": "cancelled"}})
        pending.clear()
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": msg_id, "result": None})
        break
'''


class DevinACPTest(unittest.TestCase):
    def setUp(self):
        if devin_orchestrate is None:
            self.fail("Devin ACP plugin is not implemented")
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.workdir = self.root / "work"
        self.workdir.mkdir()
        self.log = self.root / "fake-acp.jsonl"
        self.fake = self.root / "fake-devin"
        self.fake.write_text(FAKE_DEVIN)
        self.fake.chmod(0o755)
        self.env = patch.dict(os.environ, {
            "DEVIN_BIN": str(self.fake),
            "FAKE_ACP_LOG": str(self.log),
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.home = patch.object(devin_orchestrate, "get_hermes_home", return_value=self.root)
        self.home.start()
        self.addCleanup(self.home.stop)
        self.addCleanup(self._stop_all)
        self.counter = 0

    def _stop_all(self):
        for task_id in list(devin_orchestrate._WORKERS):
            self.call("stop", task_id=task_id, timeout=2)

    def call(self, action, **args):
        return json.loads(devin_orchestrate._handle({"action": action, **args}))

    def start(self, prompt="Reply PONG", **overrides):
        self.counter += 1
        args = {
            "task_id": f"devin-test-{self.counter}",
            "prompt": prompt,
            "workdir": str(self.workdir),
        }
        args.update(overrides)
        result = self.call("start", **args)
        self.assertTrue(result.get("ok"), result)
        return args["task_id"]

    def log_entries(self, kind=None):
        if not self.log.exists():
            return []
        entries = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [entry["value"] for entry in entries if kind is None or entry["kind"] == kind]

    def test_local_session_creation_structured_events_and_idempotent_result(self):
        task_id = self.start()
        waited = self.call("wait", task_id=task_id, timeout=3)
        self.assertEqual(waited.get("state"), "idle", waited)
        status = self.call("status", task_id=task_id)
        self.assertEqual(status["session_id"], "devin-local-1")
        updates = [event for event in status["events"] if event.get("method") == "session/update"]
        self.assertTrue(any(event["params"]["update"]["sessionUpdate"] == "tool_call" for event in updates))
        first = self.call("result", task_id=task_id)
        second = self.call("result", task_id=task_id)
        self.assertEqual(first["text"], "PONG")
        self.assertEqual(second["text"], "PONG")
        prompts = [entry for entry in self.log_entries("request") if entry.get("method") == "session/prompt"]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(self.call("poll", task_id=task_id)["state"], "idle")

    def test_wait_timeout_then_completion(self):
        with patch.dict(os.environ, {"FAKE_ACP_DELAY": "0.25"}):
            task_id = self.start()
            early = self.call("wait", task_id=task_id, timeout=0.03)
            self.assertTrue(early.get("timed_out"), early)
            done = self.call("wait", task_id=task_id, timeout=3)
            self.assertEqual(done.get("state"), "idle", done)
            self.assertEqual(self.call("result", task_id=task_id)["text"], "PONG")

    def test_prompt_and_steer(self):
        task_id = self.start()
        self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        steered = self.call("steer", task_id=task_id, message="STEER now")
        self.assertTrue(steered.get("ok"), steered)
        self.assertTrue(steered.get("command_id"))
        self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        self.assertEqual(self.call("result", task_id=task_id)["text"], "PONGSTEERED")
        prompts = [entry for entry in self.log_entries("request") if entry.get("method") == "session/prompt"]
        self.assertEqual(len(prompts), 2)

    def test_cancel_stop_and_idempotent_stop(self):
        task_id = self.start(prompt="HANG until cancelled")
        deadline = time.monotonic() + 2
        while self.call("status", task_id=task_id).get("state") != "working" and time.monotonic() < deadline:
            time.sleep(0.01)
        stopped = self.call("stop", task_id=task_id, timeout=3)
        self.assertTrue(stopped.get("ok"), stopped)
        self.assertEqual(stopped.get("state"), "stopped")
        self.assertTrue(any(entry.get("method") == "session/cancel" for entry in self.log_entries("request")))
        again = self.call("stop", task_id=task_id, timeout=1)
        self.assertTrue(again.get("ok"), again)
        cancels = [entry for entry in self.log_entries("request") if entry.get("method") == "session/cancel"]
        self.assertEqual(len(cancels), 1)

    def test_steer_is_rejected_while_stop_is_settling(self):
        task_id = self.start(prompt="HANG until cancelled")
        deadline = time.monotonic() + 2
        while self.call("status", task_id=task_id).get("state") != "working" and time.monotonic() < deadline:
            time.sleep(0.01)
        with patch.dict(os.environ, {"FAKE_ACP_CANCEL_DELAY": "0.3"}):
            stopping = self.call("stop", task_id=task_id, timeout=0.05)
            self.assertTrue(stopping.get("timed_out"), stopping)
            steered = self.call("steer", task_id=task_id, message="STEER during stop")
            self.assertFalse(steered.get("ok"), steered)
            self.assertIn("stop", steered.get("error", ""))
            stopped = self.call("stop", task_id=task_id, timeout=3)
        self.assertEqual(stopped.get("state"), "stopped", stopped)
        self.assertEqual(stopped.get("pending_prompts"), 0, stopped)
        prompts = [entry for entry in self.log_entries("request") if entry.get("method") == "session/prompt"]
        self.assertEqual(len(prompts), 1)

    def test_stop_during_session_creation_cancels_after_id_is_assigned(self):
        with patch.dict(os.environ, {"FAKE_ACP_INIT_DELAY": "0.2"}):
            task_id = self.start(prompt="HANG until cancelled")
            stopped = self.call("stop", task_id=task_id, timeout=3)
            self.assertTrue(stopped.get("ok"), stopped)
            self.assertEqual(stopped.get("state"), "stopped")
            self.assertTrue(any(entry.get("method") == "session/cancel" for entry in self.log_entries("request")))

    def test_recovery_loads_existing_session_without_replaying_prompt(self):
        task_id = self.start()
        self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        worker = devin_orchestrate._WORKERS[task_id]
        worker.process.terminate()
        worker.thread.join(timeout=2)
        with patch.dict(os.environ, {"FAKE_ACP_REPLAY_HISTORY": "1"}):
            steered = self.call("steer", task_id=task_id, message="STEER after recovery")
            self.assertTrue(steered.get("ok"), steered)
            self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        requests = self.log_entries("request")
        self.assertTrue(any(entry.get("method") == "session/load" and entry["params"]["sessionId"] == "devin-local-1" for entry in requests))
        self.assertEqual(len([entry for entry in requests if entry.get("method") == "session/new"]), 1)
        prompts = [entry for entry in requests if entry.get("method") == "session/prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(self.call("result", task_id=task_id)["text"], "PONGSTEERED")
        chunks = [
            event["params"]["update"]["content"]["text"]
            for event in devin_orchestrate._events(task_id)
            if event.get("method") == "session/update"
            and event["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        self.assertEqual(chunks, ["PO", "NG", "STEERED"])

    def test_wait_recovers_dead_session_without_prompt_replay(self):
        task_id = self.start()
        self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        worker = devin_orchestrate._WORKERS[task_id]
        worker.process.terminate()
        worker.thread.join(timeout=2)
        recovered = self.call("wait", task_id=task_id, timeout=3)
        self.assertEqual(recovered.get("state"), "idle", recovered)
        requests = self.log_entries("request")
        self.assertEqual(len([entry for entry in requests if entry.get("method") == "session/load"]), 1)
        self.assertEqual(len([entry for entry in requests if entry.get("method") == "session/prompt"]), 1)

    def test_active_prompt_is_interrupted_on_recovery(self):
        task_id = self.start(prompt="CRASH during prompt")
        recovered = self.call("wait", task_id=task_id, timeout=3)
        self.assertTrue(recovered.get("done"), recovered)
        self.assertEqual(recovered.get("state"), "idle", recovered)
        self.assertEqual(recovered.get("pending_prompts"), 0, recovered)
        completions = [
            event for event in devin_orchestrate._events(task_id)
            if event.get("method") == "orchestration/prompt_complete"
        ]
        self.assertEqual(len(completions), 1)
        self.assertEqual(completions[0]["params"]["status"], "interrupted")
        self.assertEqual(completions[0]["params"]["stop_reason"], "supervisor_restarted")

    def test_terminal_load_error_is_preserved_without_retry(self):
        task_id = self.start()
        self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        worker = devin_orchestrate._WORKERS[task_id]
        worker.process.terminate()
        worker.thread.join(timeout=2)
        with patch.dict(os.environ, {"FAKE_ACP_LOAD_ERROR_ONCE": str(self.root / "load-error-once")}):
            first = self.call("wait", task_id=task_id, timeout=3)
            second = self.call("wait", task_id=task_id, timeout=3)
        for result in (first, second):
            self.assertFalse(result.get("ok"), result)
            self.assertEqual(result.get("state"), "error", result)
            self.assertIn("session/load failed (-32002): load rejected by test", result.get("error", ""))
        self.assertEqual(first["error"], second["error"])
        requests = self.log_entries("request")
        self.assertEqual(len([entry for entry in requests if entry.get("method") == "session/load"]), 1)

    def test_explicit_cloud_selection(self):
        task_id = self.start(cloud=True)
        self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        argv = self.log_entries("argv")[0]
        self.assertIn("--cloud", argv)
        self.assertNotIn("--sandbox", argv)
        self.assertEqual(self.call("status", task_id=task_id)["session_id"], "devin-cloud-1")

    def test_sandbox_is_opt_in(self):
        task_id = self.start(sandbox=True)
        self.assertEqual(self.call("wait", task_id=task_id, timeout=3)["state"], "idle")
        argv = self.log_entries("argv")[0]
        self.assertIn("--sandbox", argv)
        self.assertLess(argv.index("--sandbox"), argv.index("acp"))

    def test_initialization_error_is_actionable(self):
        with patch.dict(os.environ, {"FAKE_ACP_INIT_ERROR": "1"}):
            task_id = self.start()
            result = self.call("wait", task_id=task_id, timeout=3)
            self.assertEqual(result.get("state"), "error", result)
            self.assertIn("devin auth login", result.get("error", ""))

    def test_prompt_error_is_terminal_and_preserved_by_wait(self):
        task_id = self.start(prompt="PROMPT_ERROR")
        result = self.call("wait", task_id=task_id, timeout=3)
        self.assertFalse(result.get("ok"), result)
        self.assertEqual(result.get("state"), "error", result)
        self.assertIn("session/prompt failed (-32001): prompt rejected by test", result.get("error", ""))
        requests = self.log_entries("request")
        self.assertEqual(len([entry for entry in requests if entry.get("method") == "session/load"]), 0)


class DevinInstallationContractTest(unittest.TestCase):
    def test_fresh_configs_enable_devin_plugin(self):
        import yaml

        for relative in ("config/config.yaml.template", "hosts/sora/config-overrides.yaml"):
            with self.subTest(config=relative):
                config = yaml.safe_load((ROOT / relative).read_text())
                self.assertIn("devin-orchestrate", config["plugins"]["enabled"])


class DevinSkillContractTest(unittest.TestCase):
    def test_skill_documents_operator_contract(self):
        path = ROOT / "skills" / "devin-orchestration" / "SKILL.md"
        self.assertTrue(path.is_file(), "Devin sister skill is missing")
        text = path.read_text()
        for needle in ("start", "status", "wait", "steer", "result", "stop", "devin auth login", "--cloud", "sandbox", "session/load"):
            self.assertIn(needle, text)
        self.assertNotIn("tmux", text.lower())


if __name__ == "__main__":
    unittest.main()
