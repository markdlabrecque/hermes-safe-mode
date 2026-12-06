import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import guard  # noqa: E402
from guard import ALLOW, APPROVE, BLOCK  # noqa: E402

HOME = "/home/tester"
POL = guard.Policy(protect={"~/Projects/personal": APPROVE, "~/Projects/work": APPROVE})


def act(cmd, pol=POL, workdir=None):
    return guard.evaluate(cmd, pol, home=HOME, workdir=workdir).action


class OneDeep(unittest.TestCase):
    def test_any_top_level_folder_asks_even_if_it_does_not_exist_yet(self):
        for c in ["rm -rf ~/Documents", "rm -rf ~/test", "rm -rf ~/brand-new-folder", "rm -rf ~/.ssh", "rm -rf ~/.hermes",
                  "rm -rf $HOME/Music", "rm -rf ${HOME}/Music", "rm -rf /home/tester/Pictures", 'rm -rf "$HOME/with space"',
                  "rm -rf ~/Documents/", "rm -rf ~/Documents/.", "rm -rf ~//Documents", "rm -r -f ~/Videos", "rm -fr ~/Videos",
                  "rm --recursive --force ~/Videos", "rm ~/Videos -rf", "rm -Rf ~/Videos", "rm -rf -- ~/Videos",
                  "rm -rf a.txt ~/Videos", "rm -rf ~/Documents-old"]:
            self.assertEqual(act(c), APPROVE, c)

    def test_very_long_names_are_still_covered(self):
        self.assertEqual(act("rm -rf ~/" + "n" * 200), APPROVE)

    def test_deeper_paths_are_allowed(self):
        for c in ["rm -rf ~/Documents/test", "rm -rf ~/Documents/test/sub", "rm -rf ~/.cache/foo", "rm -rf ~/.hermes/cache/scratch/x",
                  "rm -rf $HOME/.cache/x", 'rm -rf "$HOME/Documents/a b"', "rm -rf /home/tester/Documents/test",
                  "rm -rf ~/Projects/other/x", "rm -rf ~/Projects/personal/app", "rm -rf ~/Documents/test ~/Music/old"]:
            self.assertEqual(act(c), ALLOW, c)

    def test_traversal_is_resolved_not_pattern_matched(self):
        self.assertEqual(act("rm -rf ~/Documents/test/../../Music"), APPROVE)
        self.assertEqual(act("rm -rf ~/Documents/../Music"), APPROVE)
        self.assertEqual(act("rm -rf ~/Documents/test/../sub"), ALLOW)
        self.assertEqual(act("rm -rf ~/Documents/test/../../.."), BLOCK)  # lands on /home

    def test_non_recursive_and_unrelated_commands_pass(self):
        for c in ["rm ~/Documents/a.txt", "rm -f ~/notes.txt", "git rm -r --cached x", "ls ~/Documents", "echo rm -rf ~/Documents",
                  "rmdir ~/empty", "trash ~/Documents/test", "rm -rf /tmp/x", "rm -rf ./dist", "rm -rf ../build"]:
            self.assertEqual(act(c), ALLOW, c)


class HomeAndParents(unittest.TestCase):
    def test_home_and_its_contents_and_parents_are_blocked(self):
        for c in ["rm -rf ~", "rm -rf ~/", "rm -rf $HOME", 'rm -rf "$HOME"', "rm -rf /home/tester", "rm -rf /home/tester/",
                  "rm -rf ~/*", "rm -rf /home/tester/*", "rm -rf ~/.*", "rm -rf /home", "rm -rf /home/*", "rm -rf /", "rm -rf /*"]:
            self.assertEqual(act(c), BLOCK, c)


class ProtectedFolders(unittest.TestCase):
    def test_named_two_deep_folders_ask(self):
        for c in ["rm -rf ~/Projects/personal", "rm -rf ~/Projects/work/", "rm -rf $HOME/Projects/work", "rm -rf /home/tester/Projects/personal"]:
            self.assertEqual(act(c), APPROVE, c)

    def test_protect_is_configurable_and_can_block(self):
        pol = guard.Policy(protect={"~/Code/keep": BLOCK})
        self.assertEqual(act("rm -rf ~/Code/keep", pol), BLOCK)
        self.assertEqual(act("rm -rf ~/Code/other", pol), ALLOW)

    def test_contents_wipe_asks(self):
        for c in ["rm -rf ~/Documents/*", "rm -rf ~/Projects/personal/*", "rm -rf ~/.cache/*"]:
            self.assertIn(act(c), (APPROVE,), c) if c != "rm -rf ~/.cache/*" else self.assertEqual(act(c), APPROVE, c)
        self.assertEqual(act("rm -rf ~/Documents/test/*"), ALLOW)
        self.assertEqual(act("rm -rf ~/*/node_modules"), APPROVE)  # wildcard may hit any top-level folder
        self.assertEqual(act("rm -rf ~/Documents/*/cache"), ALLOW)


class Unresolved(unittest.TestCase):
    def test_variables_and_substitutions_are_blocked(self):
        for c in ["rm -rf $X", 'rm -rf "$DIR"/x', "rm -rf ${TARGET}", "rm -rf $(pwd)", "rm -rf `pwd`", "rm -rf $PWD",
                  "rm -rf ~/Documents/$X", "rm -rf $DIR/x", "rm -rf ~other/x"]:
            self.assertEqual(act(c), BLOCK, c)

    def test_variable_below_a_path_outside_home_is_fine(self):
        self.assertEqual(act("rm -rf /tmp/build-$ID"), ALLOW)
        self.assertEqual(act("rm -rf /var/tmp/$USER/x"), ALLOW)

    def test_xargs_without_targets_asks(self):
        self.assertEqual(act("find . -name x | xargs rm -rf"), APPROVE)
        self.assertEqual(act("ls | xargs -n1 rm -rf"), APPROVE)
        self.assertEqual(act("echo a | xargs rm -f"), ALLOW)  # not recursive


class Wrappers(unittest.TestCase):
    def test_wrappers_and_shells_are_seen_through(self):
        for c in ["sudo rm -rf ~/Videos", "sudo -u root rm -rf ~/Videos", "/bin/rm -rf ~/Videos", "\\rm -rf ~/Videos",
                  "command rm -rf ~/Videos", "env FOO=1 rm -rf ~/Videos", "nice -n 5 rm -rf ~/Videos", "timeout 5 rm -rf ~/Videos",
                  "nohup rm -rf ~/Videos", 'bash -c "rm -rf ~/Videos"', "sh -c 'rm -rf ~/Videos'", "bash -lc 'echo hi; rm -rf ~/Videos'",
                  "eval 'rm -rf ~/Videos'", 'sudo bash -c "rm -rf ~/Videos"', "FOO=1 rm -rf ~/Videos"]:
            self.assertEqual(act(c), APPROVE, c)

    def test_compound_commands(self):
        for c in ["cd /tmp && rm -rf ~/Videos", "echo a; rm -rf ~/Videos", "true || rm -rf ~/Videos", "rm -rf ~/Videos &",
                  "echo a\nrm -rf ~/Videos", "ls | rm -rf ~/Videos", "(rm -rf ~/Videos)", "rm -rf /tmp/x 2>/dev/null; rm -rf ~/Videos"]:
            self.assertEqual(act(c), APPROVE, c)
        self.assertEqual(act("echo a && rm -rf ~/Documents/test 2>&1"), ALLOW)

    def test_strongest_finding_wins(self):
        self.assertEqual(act("rm -rf ~/Videos; rm -rf ~"), BLOCK)
        self.assertEqual(act("rm -rf ~/Videos $X"), BLOCK)


class FindAndHeredocs(unittest.TestCase):
    def test_find_delete(self):
        self.assertEqual(act("find ~/Documents -delete"), APPROVE)
        self.assertEqual(act("find ~/Documents -name '*.tmp' -delete"), APPROVE)
        self.assertEqual(act("find ~/Documents -exec rm -rf {} +"), APPROVE)
        self.assertEqual(act("find ~/Documents/test -delete"), ALLOW)
        self.assertEqual(act("find ~/Documents -name x"), ALLOW)
        self.assertEqual(act("find ~ -delete"), BLOCK)

    def test_heredoc_data_is_ignored_but_shell_scripts_are_read(self):
        data = "python3 - <<'EOF'\nprint('rm -rf ~/Documents and rm -rf $X')\nEOF\nls"
        self.assertEqual(act(data), ALLOW)
        script = "bash <<'EOF'\nrm -rf ~/Documents\nEOF"
        self.assertEqual(act(script), APPROVE)
        self.assertEqual(act("cat <<EOF > notes.txt\nrm -rf ~\nEOF"), ALLOW)


class WorkingDirectory(unittest.TestCase):
    def test_cd_in_the_same_command_sets_the_directory(self):
        self.assertEqual(act("cd ~ && rm -rf Documents"), APPROVE)
        self.assertEqual(act("cd && rm -rf Documents"), APPROVE)
        self.assertEqual(act("cd ~/Documents && rm -rf *"), APPROVE)
        self.assertEqual(act("cd ~/Documents/test && rm -rf *"), ALLOW)
        self.assertEqual(act("cd ~/Documents && rm -rf test"), ALLOW)
        self.assertEqual(act("cd ~/Documents/test && rm -rf .."), APPROVE)

    def test_workdir_argument_is_used(self):
        self.assertEqual(act("rm -rf Documents", workdir=HOME), APPROVE)
        self.assertEqual(act("rm -rf *", workdir=HOME), BLOCK)
        self.assertEqual(act("rm -rf build", workdir=HOME + "/Projects/other"), ALLOW)

    def test_relative_paths_with_unknown_cwd_are_not_guessed(self):
        self.assertEqual(act("rm -rf Documents"), ALLOW)  # documented limitation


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

    def test_disabled_allows_everything(self):
        self.assertEqual(act("rm -rf ~", guard.Policy(enabled=False)), ALLOW)


class Symlinks(unittest.TestCase):
    def test_symlink_to_a_protected_folder_is_followed(self):
        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            os.makedirs(home + "/Documents/stuff")
            os.makedirs(home + "/Projects/other")
            os.symlink(home + "/Documents", home + "/Projects/other/link")
            # lexically depth 3 (allowed), but the link resolves to ~/Documents (depth 1)
            r = guard.evaluate(f"rm -rf {home}/Projects/other/link", guard.Policy(), home=home)
            self.assertEqual(r.action, APPROVE)


class Messages(unittest.TestCase):
    def test_messages_and_rule_keys(self):
        a = guard.evaluate("rm -rf ~/Videos", POL, home=HOME)
        self.assertIn("~/Videos", a.message)
        self.assertTrue(a.rule_key.startswith("safe-mode:"))
        b = guard.evaluate("rm -rf ~/Music", POL, home=HOME)
        self.assertNotEqual(a.rule_key, b.rule_key)  # 'always' can never cover a different command
        c = guard.evaluate("rm -rf ~", POL, home=HOME)
        self.assertEqual(c.action, BLOCK)
        self.assertIn("Do not retry", c.message)

    def test_unparseable_rm_still_asks(self):
        self.assertEqual(act("rm -rf 'unterminated ~/Videos"), APPROVE)
        self.assertEqual(act("echo 'unterminated"), ALLOW)


if __name__ == "__main__":
    unittest.main()
