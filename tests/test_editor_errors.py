"""ask_claude must surface the CLI's own reason (e.g. a bad token), not a cut-off JSON dump."""
import dataclasses
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from pipeline import config, editor
from pipeline.media import PipelineError


def fake_claude(folder: Path, stdout: str, code: int) -> str:
    script = folder / "claude"
    script.write_text(f"#!/bin/sh\ncat >/dev/null\ncat <<'EOF'\n{stdout}\nEOF\nexit {code}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


class AskClaudeErrors(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, stdout: str, code: int):
        settings = dataclasses.replace(config.load(), claude_bin=fake_claude(self.dir, stdout, code), claude_model="")
        return editor.ask_claude("prompt", self.dir, settings)

    def test_auth_error_shows_reason(self):
        envelope = {"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
                    "result": "Invalid API key · Please run /login", "usage": {"input_tokens": 0}}
        with self.assertRaises(PipelineError) as ctx:
            self.ask(json.dumps(envelope), 1)
        self.assertIn("Invalid API key", str(ctx.exception))
        self.assertNotIn("usage", str(ctx.exception))

    def test_non_json_failure_shows_output(self):
        with self.assertRaises(PipelineError) as ctx:
            self.ask("boom: something broke", 2)
        self.assertIn("boom", str(ctx.exception))

    def test_success_returns_structured(self):
        envelope = {"type": "result", "subtype": "success", "is_error": False, "result": "",
                    "structured_output": {"segments": []}}
        plan, _ = self.ask(json.dumps(envelope), 0)
        self.assertEqual(plan, {"segments": []})


if __name__ == "__main__":
    unittest.main()
