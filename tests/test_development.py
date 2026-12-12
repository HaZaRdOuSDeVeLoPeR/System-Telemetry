import subprocess
import unittest
from typing import Any
from unittest.mock import patch

import collectors.development as development
from core.models import Metric


class DevelopmentCollectorTests(unittest.TestCase):
    def test_first_nonempty_line_is_used_as_version(self):
        self.assertEqual(development._first_line("\n  Python 3.13.1  \nmore detail\n"), "Python 3.13.1")
        self.assertIsNone(development._first_line(" \n"))

    @patch("collectors.development.subprocess.run")
    @patch("collectors.development.shutil.which", return_value="/usr/bin/python3")
    def test_version_probe_uses_argument_vector_and_records_path(self, _which, run):
        run.return_value = subprocess.CompletedProcess(
            ["/usr/bin/python3", "--version"], 0, "Python 3.13.1\n", ""
        )
        result = development._collect_tool("python3", ("python3", "--version"), 1000)
        self.assertEqual(result["development.python3.version"].value, "Python 3.13.1")
        self.assertTrue(result["development.python3.available"].value)
        self.assertEqual(result["development.python3.path"].value, "/usr/bin/python3")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/python3", "--version"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    @patch("collectors.development.shutil.which", return_value=None)
    def test_missing_tool_is_reported_without_spawning_process(self, _which):
        result = development._collect_tool("clang", ("clang", "--version"), 1000)
        self.assertFalse(result["development.clang.available"].value)
        self.assertIsNone(result["development.clang.version"].value)
        self.assertIsNone(result["development.clang.path"].value)

    @patch("collectors.development.subprocess.run", side_effect=subprocess.TimeoutExpired("clang", 1))
    @patch("collectors.development.shutil.which", return_value="/usr/bin/clang")
    def test_slow_tool_is_reported_without_failing_inventory(self, _which, _run):
        result: Any = development._collect_tool("clang", ("clang", "--version"), 1000)
        self.assertTrue(result["development.clang.available"].value)
        self.assertIsNone(result["development.clang.version"].value)
        self.assertIn("timed out", result["development.clang.error"].value)

    def test_inventory_uses_only_scalar_metric_records(self):
        with patch.object(development, "_collect_tool", side_effect=[
            {"development.git.available": Metric(True, "bool", "PATH")},
            {"development.python3.available": Metric(False, "bool", "PATH")},
        ]):
            with patch.object(development, "TOOLS", (("git", ("git", "--version")), ("python3", ("python3", "--version")))):
                result = development.collect_development_inventory({})
        self.assertEqual(set(result), {"development.git.available", "development.python3.available"})
        self.assertTrue(all(isinstance(value, Metric) for value in result.values()))


    @patch("collectors.development.subprocess.run")
    def test_vscode_uses_pacman_metadata_instead_of_launching_code(self, run):
        run.side_effect = [
            subprocess.CompletedProcess(
                ["/usr/bin/pacman", "-Qqo", "/usr/bin/code"],
                0,
                "visual-studio-code-bin\n",
                "",
            ),
            subprocess.CompletedProcess(
                ["/usr/bin/pacman", "-Q", "visual-studio-code-bin"],
                0,
                "visual-studio-code-bin 1.150.0-1\n",
                "",
            ),
        ]

        def which(command):
            return {
                "code": "/usr/bin/code",
                "pacman": "/usr/bin/pacman",
                "dpkg-query": None,
                "rpm": None,
            }.get(command)

        with patch("collectors.development.shutil.which", side_effect=which):
            result = development._collect_tool("vscode", ("code", "--version"), 2000)

        self.assertEqual(result["development.vscode.version"].value, "1.150.0-1")
        self.assertTrue(result["development.vscode.available"].value)
        self.assertEqual(result["development.vscode.path"].value, "/usr/bin/code")
        self.assertEqual(result["development.vscode.version"].source, "package-manager")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], ["/usr/bin/pacman", "-Qqo", "/usr/bin/code"])
        self.assertEqual(run.call_args_list[1].args[0], ["/usr/bin/pacman", "-Q", "visual-studio-code-bin"])

    @patch("collectors.development.subprocess.run")
    def test_vscode_reports_missing_package_manager_without_running_launcher(self, run):
        with patch(
            "collectors.development.shutil.which",
            side_effect=lambda command: "/usr/bin/code" if command == "code" else None,
        ):
            result: Any = development._collect_tool("vscode", ("code", "--version"), 2000)

        self.assertTrue(result["development.vscode.available"].value)
        self.assertIsNone(result["development.vscode.version"].value)
        self.assertIn("no supported package manager", result["development.vscode.error"].value)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
