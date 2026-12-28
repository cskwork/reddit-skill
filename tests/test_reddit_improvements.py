"""Tests for HTML flair unescaping, edit/delete --dry-run, and the markdown post linter."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from reddit_mcp import cli, reddit_ops  # noqa: E402

LINTER = ROOT / "skills" / "reddit-poster" / "scripts" / "reddit_post_check.py"


class FlairUnescapeTests(unittest.TestCase):
    def test_from_template_unescapes_html_entities(self):
        flair = reddit_ops.Flair.from_template({
            "id": "f-1",
            "text": "Memory &amp; Context",
            "text_editable": True,
        })
        self.assertEqual(flair.text, "Memory & Context")
        self.assertTrue(flair.editable)

    def test_resolve_flair_id_matches_unescaped_text(self):
        fake_reddit = SimpleNamespace(
            subreddit=lambda name: SimpleNamespace(
                flair=SimpleNamespace(
                    link_templates=[
                        {"id": "f-1", "text": "Memory &amp; Context", "text_editable": False},
                    ]
                )
            )
        )
        self.assertEqual(
            reddit_ops.resolve_flair_id(fake_reddit, "testsub", "Memory & Context"),
            "f-1",
        )


class CliDryRunTests(unittest.TestCase):
    def test_edit_and_delete_dry_run_do_not_call_client_or_mutate(self):
        with patch.object(cli, "reddit_client", side_effect=AssertionError("must not authenticate on dry-run")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["edit", "abc123", "--body", "updated body", "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads(buf.getvalue()),
                {"would_edit": {"target": "abc123", "kind": "post", "body_chars": len("updated body")}},
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["delete", "abc123", "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads(buf.getvalue()),
                {"would_delete": {"target": "abc123", "kind": "post"}},
            )


class PostLinterTests(unittest.TestCase):
    def _run_linter(self, body: str, title: str = "Clean release note") -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp)
            (pkg / "title.txt").write_text(title, encoding="utf-8")
            (pkg / "body.md").write_text(body, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(LINTER), str(pkg)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

    def test_linter_builtin_selftest_passes(self):
        res = subprocess.run(
            [sys.executable, str(LINTER), "--selftest"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_valid_markdown_passes_without_blocking_errors(self):
        valid = (
            "## Summary\n"
            "- Uses `delete|wal` inside inline code without triggering table checks\n"
            "- Ordinary lowercase word todo in prose is fine\n"
            "- Sibling bold runs **one** and **two** are fine\n\n"
            "| Col A | Col B |\n"
            "|---|---|\n"
            "| val1 | val2 |\n"
        )
        res = self._run_linter(valid)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_invalid_markdown_flags_blocking_errors(self):
        broken = (
            "Here is a leftover TODO placeholder.\n\n"
            "Nested _a __b__ c_ emphasis.\n"
        )
        res = self._run_linter(broken)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("TODO", res.stdout)
        self.assertIn("nested emphasis", res.stdout)


if __name__ == "__main__":
    unittest.main()
