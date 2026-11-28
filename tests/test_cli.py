"""Verify the installed command's dispatch contract."""

import contextlib
import io
import unittest
from unittest.mock import Mock, patch

from agent_readiness_check import cli


class CliTests(unittest.TestCase):
    def test_help_does_not_load_workflows(self):
        with patch.object(cli.importlib, "import_module") as importer:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["--help"]), 0)
        importer.assert_not_called()
        self.assertIn("visibility-compare", output.getvalue())

    def test_unknown_command_returns_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["unknown"]), 2)

    def test_dispatch_preserves_arguments_and_exit_status(self):
        workflow = Mock()
        workflow.main.return_value = 3
        with patch.object(cli.importlib, "import_module", return_value=workflow) as importer:
            self.assertEqual(cli.main(["site", "--config", "example.json"]), 3)
        importer.assert_called_once_with("agent_readiness_check.audit.site")
        workflow.main.assert_called_once_with(["--config", "example.json"])
