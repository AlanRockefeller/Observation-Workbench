import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / ".claude/skills/paper-to-plan/scripts/dry_run_plans.py"
)
spec = importlib.util.spec_from_file_location("dry_run_plans", SCRIPT)
dry_run_plans = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dry_run_plans)

HEADER = "observation_id,taxon_id,taxon_name,comment\n"


class DryRunPlansTests(unittest.TestCase):
    def run_main(self, contents):
        """Run on one file per item; return (exit code, output, files reached)."""
        reached = []

        def fake_dry_run(_client, _login, path):
            dry_run_plans.load_action_plan(path)
            reached.append(path.name)

        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for index, content in enumerate(contents):
                path = Path(tmp) / f"plan_{index}.csv"
                path.write_text(content)
                paths.append(str(path))
            out = io.StringIO()
            with (
                patch.object(dry_run_plans, "INatClient"),
                patch.object(dry_run_plans, "dry_run", fake_dry_run),
                contextlib.redirect_stdout(out),
            ):
                code = dry_run_plans.main(["--login", "me", *paths])
        return code, out.getvalue(), reached

    def test_empty_plan_does_not_stop_later_ones(self):
        code, out, reached = self.run_main([HEADER, HEADER + "5,4,Aus bus,x\n"])
        self.assertEqual((code, reached), (0, ["plan_1.csv"]))
        self.assertIn("plan_0.csv: no rows", out)

    def test_unusable_plan_is_reported_and_fails_the_run(self):
        code, out, reached = self.run_main(
            [HEADER + "x,4,Aus bus,x\n", HEADER + "5,4,Aus bus,x\n"]
        )
        self.assertEqual((code, reached), (1, ["plan_1.csv"]))
        self.assertIn("plan_0.csv: NOT USABLE", out)


if __name__ == "__main__":
    unittest.main()
