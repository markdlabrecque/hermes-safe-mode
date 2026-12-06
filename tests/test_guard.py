"""Data-driven tests. The shell command strings live in cases.json (inert data, never executed)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import guard  # noqa: E402
from guard import ALLOW, APPROVE, BLOCK  # noqa: E402

HOME = "/home/tester"
CASES = json.loads((HERE / "cases.json").read_text())["cases"]
BY_ID = {c["id"]: c["cmd"] for c in CASES if "id" in c}
POLICIES = {
    "default": guard.Policy(protect={"~/Projects/personal": APPROVE, "~/Projects/work": APPROVE}),
    "protect_block": guard.Policy(protect={"~/Code/keep": BLOCK}),
    "disabled": guard.Policy(enabled=False),
}


def act(cmd, policy="default", workdir=None):
    return guard.evaluate(cmd, POLICIES[policy], home=HOME, workdir=workdir).action


class Cases(unittest.TestCase):
    def test_every_case(self):
        ran = 0
        for c in CASES:
            if "expect" not in c:
                continue
            cmd = c["cmd"].replace("{long}", "n" * 200)
            with self.subTest(group=c["g"], cmd=cmd):
                self.assertEqual(act(cmd, c.get("policy", "default"), c.get("workdir")), c["expect"])
            ran += 1
        self.assertGreater(ran, 100)  # guard against the data file silently shrinking


class PolicyFile(unittest.TestCase):
    def test_defaults_without_a_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = guard.load_policy(d)
        self.assertEqual((p.home_dir, p.one_deep, p.unresolved, p.protect), (BLOCK, APPROVE, BLOCK, {}))

    def test_file_overrides_and_ignores_garbage(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "safe-mode.json").write_text(json.dumps(
                {"one_deep": "block", "unresolved": "approve", "home_dir": "nonsense", "protect": ["~/Code"], "bogus": 1}))
            p = guard.load_policy(d)
        self.assertEqual((p.one_deep, p.unresolved, p.home_dir), (BLOCK, APPROVE, BLOCK))
        self.assertEqual(p.protect, {"~/Code": APPROVE})

    def test_broken_json_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "safe-mode.json").write_text("{not json")
            self.assertEqual(guard.load_policy(d).one_deep, APPROVE)


class Symlinks(unittest.TestCase):
    def test_symlink_to_a_top_level_folder_is_followed(self):
        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            os.makedirs(home + "/Documents/stuff")
            os.makedirs(home + "/Projects/other")
            os.symlink(home + "/Documents", home + "/Projects/other/link")
            # lexically three levels deep (would be allowed), but the link resolves to a top-level folder
            r = guard.evaluate(BY_ID["symlink"].replace("{home}", home), guard.Policy(), home=home)
            self.assertEqual(r.action, APPROVE)


class Messages(unittest.TestCase):
    def test_messages_and_rule_keys(self):
        pol = POLICIES["default"]
        a = guard.evaluate(BY_ID["msg_a"], pol, home=HOME)
        b = guard.evaluate(BY_ID["msg_b"], pol, home=HOME)
        c = guard.evaluate(BY_ID["msg_home"], pol, home=HOME)
        self.assertIn("~/Videos", a.message)
        self.assertTrue(a.rule_key.startswith("safe-mode:"))
        self.assertNotEqual(a.rule_key, b.rule_key)  # 'always' can never cover a different command
        self.assertEqual(c.action, BLOCK)
        self.assertIn("Do not retry", c.message)
        self.assertEqual(c.rule_key, "")


if __name__ == "__main__":
    unittest.main()
