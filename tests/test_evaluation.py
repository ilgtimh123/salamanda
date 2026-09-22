from pathlib import Path
import json
import tempfile
import unittest

from salamanda.evaluation import run_evaluators
from salamanda.task import EvaluatorSpec


class EvaluationTests(unittest.TestCase):
    def test_evidence_evaluators_pass(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reports").mkdir()
            (root / "reports" / "summary.json").write_text(
                json.dumps({"status": "complete", "processed": 100}),
                encoding="utf-8",
            )
            (root / "reports" / "items.csv").write_text(
                "id,name\n1,a\n2,b\n",
                encoding="utf-8",
            )
            (root / "reports" / "note.txt").write_text("DONE\n", encoding="utf-8")

            specs = (
                EvaluatorSpec(
                    "json-status",
                    "json_value",
                    "error",
                    {
                        "path": "reports/summary.json",
                        "key": "status",
                        "op": "eq",
                        "expected": "complete",
                    },
                ),
                EvaluatorSpec(
                    "json-count",
                    "json_value",
                    "error",
                    {
                        "path": "reports/summary.json",
                        "key": "processed",
                        "op": "gte",
                        "expected": 95,
                    },
                ),
                EvaluatorSpec(
                    "csv-count",
                    "csv_rows",
                    "error",
                    {"path": "reports/items.csv", "min_rows": 2},
                ),
                EvaluatorSpec(
                    "glob-count",
                    "glob_count",
                    "error",
                    {"pattern": "reports/*.txt", "min_count": 1},
                ),
            )
            report = run_evaluators(root, specs)
            self.assertEqual(report.verdict, "PASS")
            self.assertTrue(all(item.status == "PASS" for item in report.results))

    def test_json_string_actual_is_redacted_unless_explicitly_requested(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "secret.json").write_text(
                json.dumps({"token": "SUPER_SECRET_VALUE"}),
                encoding="utf-8",
            )

            hidden = run_evaluators(
                root,
                (
                    EvaluatorSpec(
                        "hidden",
                        "json_value",
                        "error",
                        {
                            "path": "secret.json",
                            "key": "token",
                            "op": "eq",
                            "expected": "SUPER_SECRET_VALUE",
                        },
                    ),
                ),
            )
            self.assertEqual(hidden.verdict, "PASS")
            self.assertEqual(
                hidden.results[0].evidence["actual"],
                "<redacted>",
            )
            self.assertNotIn(
                "SUPER_SECRET_VALUE",
                hidden.results[0].message.split("actual=", 1)[-1],
            )

            exposed = run_evaluators(
                root,
                (
                    EvaluatorSpec(
                        "exposed",
                        "json_value",
                        "error",
                        {
                            "path": "secret.json",
                            "key": "token",
                            "op": "eq",
                            "expected": "SUPER_SECRET_VALUE",
                            "publish_actual": True,
                        },
                    ),
                ),
            )
            self.assertEqual(
                exposed.results[0].evidence["actual"],
                "SUPER_SECRET_VALUE",
            )

    def test_required_unknown_fails_but_optional_missing_warns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            required = run_evaluators(
                root,
                (
                    EvaluatorSpec(
                        "required-json",
                        "json_value",
                        "error",
                        {
                            "path": "missing.json",
                            "key": "status",
                            "expected": "complete",
                        },
                    ),
                ),
            )
            self.assertEqual(required.verdict, "FAIL")
            self.assertEqual(required.results[0].status, "UNKNOWN")

            optional = run_evaluators(
                root,
                (
                    EvaluatorSpec(
                        "optional-file",
                        "file_exists",
                        "warning",
                        {"path": "optional.txt"},
                    ),
                ),
            )
            self.assertEqual(optional.verdict, "WARN")
            self.assertEqual(optional.results[0].status, "WARN")

    def test_path_escape_is_unknown_and_fails_required_evaluator(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            report = run_evaluators(
                root,
                (
                    EvaluatorSpec(
                        "escape",
                        "file_exists",
                        "error",
                        {"path": "../secret.txt"},
                    ),
                ),
            )
            self.assertEqual(report.verdict, "FAIL")
            self.assertEqual(report.results[0].status, "UNKNOWN")
            self.assertIn("invalid evaluator configuration", report.results[0].message)


if __name__ == "__main__":
    unittest.main()
