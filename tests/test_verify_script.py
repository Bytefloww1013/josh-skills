"""Run from any directory with python3 tests/test_verify_script.py.

Runs copies of scripts/verify.sh and scripts/check_arch_skills_version.py in temporary Git repositories whose checks
are stubs, and with a stub `cargo` on PATH. The script therefore never runs this module from inside this module.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_env  # drops the variables that Git sets for its own hooks

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("scripts/verify.sh", "scripts/check_arch_skills_version.py")
MANIFESTS = [f"plugins/arch-skills/.{host}-plugin/plugin.json" for host in ("claude", "codex", "antigravity")]
SKILL = "plugins/arch-skills/skills/demo/SKILL.md"
VERSION_CHECK = "scripts/check_arch_skills_version.py"
PASSING_TEST = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_passes(self):\n        pass\n"
STUBS = {
    "tests/test_one.py": PASSING_TEST,
    "tests/test_byte_stack_perf.py": PASSING_TEST,
    "tests/test_byte_stack_perf_deterministic.py": PASSING_TEST,
    "tests/test_byte_stack_perf_ru.py": PASSING_TEST,
    "tests/test_evals.py": PASSING_TEST,
    "tests/test_antigravity_plugin_install.py": "",
    "plugins/arch-skills/hooks/hook.py": "",
    "plugins/arch-skills/hooks/test_pre_pr_reminder.py": "",
    "plugins/arch-skills/skills/pr-erosion-check/scripts/test_erosion_scan.py": "",
    "plugins/arch-skills/check-copies.sh": "",
    SKILL: "demo\n",
    "evals/run.py": "",
    "Cargo.toml": "",
}
XARGS = shutil.which("xargs")
CI_LEAVES_OUT = ("byte_stack_perf", "byte_stack_perf_ru", "antigravity_plugin_install", "evals")
# Writes down its arguments, and fails for the call that FAIL_CARGO names.
CARGO = '#!/bin/sh\necho "$*" >>"$(dirname "$0")/calls"\necho "$CARGO_TARGET_DIR" >>"$(dirname "$0")/targets"\necho "cargo ran"\n[ "$*" != "$FAIL_CARGO" ]\n'
CARGO_CALLS = [
    "fmt --all --check",
    "clippy --locked -- -D warnings",
    "clippy --locked --all-targets --all-features -- -D warnings",
    "test --locked",
]
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


class RepoCase(unittest.TestCase):
    """A repository on a branch off origin/main, where arch-skills is at 0.9.0 and every check passes."""

    def setUp(self):
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory(prefix="verify script ")
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        self.cargo = Path(temp.name) / "cargo bin/cargo"
        self.cargo.parent.mkdir()
        self.cargo.write_text(CARGO, encoding="utf-8")
        self.cargo.chmod(0o755)
        os.environ["PATH"] = f"{self.cargo.parent}{os.pathsep}{os.environ['PATH']}"  # the env patch restores it
        for path in SCRIPTS:
            self.write(path, (ROOT / path).read_text(encoding="utf-8"))
        for path, text in STUBS.items():
            self.write(path, text)
        self.set_version("0.9.0")
        self.git("init", "--quiet", "-b", "main")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "--quiet", "-b", "topic")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def set_version(self, *versions):
        for path, version in zip(MANIFESTS, versions * 3 if len(versions) == 1 else versions):
            self.write(path, json.dumps({"name": "arch-skills", "version": version}))

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "change")

    def move_base_to(self, version):
        """Another pull request that takes this version reaches origin/main."""
        self.git("checkout", "--quiet", "main")
        self.set_version(version)
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "--quiet", "topic")

    def verify(self, *args, env=None):
        result = subprocess.run(
            ["bash", str(self.repo / "scripts/verify.sh"), *args], cwd=self.repo.parent, env=env,
            capture_output=True, text=True,
        )
        return result.returncode, result.stdout + result.stderr

    def assert_result(self, output, result, check):
        self.assertRegex(output, rf"(?m)^{result} +{check}  ")


class RunTests(RepoCase):
    def test_every_check_runs_and_passes(self):
        bin_dir = self.repo.parent / "bin"
        bin_dir.mkdir()
        (bin_dir / "agy").write_text("#!/bin/sh\n", encoding="utf-8")
        (bin_dir / "agy").chmod(0o755)
        code, output = self.verify(env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        self.assertEqual(code, 0, output)
        for check in self.verify("--list")[1].splitlines():
            self.assert_result(output, "ok", check)
        self.assertIn("0 skipped", output)

    def test_a_killed_check_fails_alone_and_every_check_gets_a_line(self):
        self.write("tests/test_aaa_killed.py", "import os, signal\nos.kill(os.getppid(), signal.SIGKILL)\n")
        for number in range(12):
            self.write(f"tests/test_later_{number}.py", PASSING_TEST)
        self.commit()
        code, output = self.verify("--ci")
        self.assertEqual(code, 1, output)
        self.assert_result(output, "FAIL", "tests/test_aaa_killed.py")
        for number in range(12):
            self.assert_result(output, "ok", f"tests/test_later_{number}.py")
        self.assertIn("verify: 1 of ", output)

    def test_antigravity_is_skipped_without_agy(self):
        path = [d for d in os.environ["PATH"].split(os.pathsep) if not os.access(os.path.join(d, "agy"), os.X_OK)]
        bin_dir = self.repo.parent / "bin"  # the tools that shared a folder with agy
        bin_dir.mkdir()
        for tool in ("bash", "git", "python3"):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        code, output = self.verify(env={**os.environ, "PATH": os.pathsep.join([str(bin_dir), *path])})
        self.assertEqual(code, 0, output)
        self.assert_result(output, "skip", "tests/test_antigravity_plugin_install.py")
        self.assertIn("not on PATH", output)

    def test_a_failed_check_is_named_with_its_output(self):
        self.write("tests/test_broken name.py", PASSING_TEST.replace("pass\n", "self.fail('the reason')\n"))
        code, output = self.verify("--ci")
        self.assertEqual(code, 1)
        self.assert_result(output, "FAIL", "tests/test_broken name.py")
        self.assert_result(output, "ok", "tests/test_one.py")
        self.assertIn("the reason", output)
        self.assertIn("1 of 8 checks failed", output)

    def test_each_rust_command_can_fail_the_check(self):
        self.assert_result(self.verify("--ci")[1], "ok", "Cargo.toml")
        calls = self.cargo.with_name("calls")
        self.assertCountEqual(calls.read_text(encoding="utf-8").splitlines(), CARGO_CALLS)
        for call in CARGO_CALLS:
            with self.subTest(call=call):
                code, output = self.verify("--ci", env={**os.environ, "FAIL_CARGO": call})
                self.assertEqual(code, 1, output)
                self.assert_result(output, "FAIL", "Cargo.toml")
                self.assertIn("cargo ran", output)

    def test_the_rust_check_builds_in_the_folder_that_the_other_checks_use(self):
        targets = self.cargo.with_name("targets")
        for given in ("", "elsewhere"):
            with self.subTest(given=given):
                targets.unlink(missing_ok=True)
                env = {name: value for name, value in os.environ.items() if name != "CARGO_TARGET_DIR"}
                self.verify("--ci", env=env | ({"CARGO_TARGET_DIR": given} if given else {}))
                self.assertEqual(set(targets.read_text(encoding="utf-8").splitlines()), {given})

    def test_clippy_runs_while_the_rust_tests_run_and_ctrl_c_ends_both(self):
        # The stub sleeps, so the second program only starts in time when it doesn't wait for the first one.
        started = self.cargo.with_name("started")
        self.cargo.write_text(f'#!/bin/sh\ncase "$1" in fmt) ;; *) echo $$ >>"{started}"; exec sleep 60 ;; esac\n',
                              encoding="utf-8")
        child = subprocess.Popen(["bash", str(self.repo / "scripts/verify.sh"), "--ci"], cwd=self.repo.parent,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                                 preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(child.wait)
        self.addCleanup(lambda: child.poll() is None and os.killpg(child.pid, signal.SIGKILL))
        end = time.monotonic() + 40
        while not (started.exists() and len(started.read_text().split()) == 2):
            self.assertLess(time.monotonic(), end, "the lints and the tests do not run at the same time")
            time.sleep(0.02)
        os.killpg(child.pid, signal.SIGINT)
        child.wait(20)
        left = started.read_text().split()
        while left and time.monotonic() < end:
            left = [pid for pid in left if subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True,
                                                          text=True).stdout.strip(" \n")[:1] not in ("", "Z")]
        self.assertEqual(left, [])

    def test_a_missing_check_fails(self):
        (self.repo / "plugins/arch-skills/hooks/test_pre_pr_reminder.py").unlink()
        code, output = self.verify("--ci")
        self.assertEqual(code, 1)
        self.assert_result(output, "FAIL", "plugins/arch-skills/hooks/test_pre_pr_reminder.py")

    def test_a_killed_check_fails(self):
        # The stub kills the shell that would report the result.
        self.write("plugins/arch-skills/check-copies.sh", "kill -9 $PPID\n")
        code, output = self.verify("--ci")
        self.assertEqual(code, 1, output)
        self.assertIn("== FAIL plugins/arch-skills/check-copies.sh", output)

    def test_ci_names_each_check_it_leaves_out(self):
        code, output = self.verify("--ci")
        self.assertEqual(code, 0, output)
        self.assert_result(output, "ok", "tests/test_byte_stack_perf_deterministic.py")
        for name in CI_LEAVES_OUT:
            self.assertRegex(output, rf"(?m)^skip  tests/test_{name}\.py  \w+")

    def test_ci_runs_the_evals_test_when_evals_change(self):
        self.write("evals/new.py", "")
        self.assert_result(self.verify("--ci")[1], "ok", "tests/test_evals.py")
        self.commit()
        self.assert_result(self.verify("--ci")[1], "ok", "tests/test_evals.py")

    def test_the_ci_list_holds_the_checks_that_ci_runs(self):
        full, ci = (set(self.verify(*args)[1].splitlines()) for args in (["--list"], ["--ci", "--list"]))
        left_out = {f"tests/test_{name}.py" for name in CI_LEAVES_OUT}
        self.assertEqual(full - ci, left_out)
        self.assertIn("tests/test_byte_stack_perf_deterministic.py", ci)
        self.assertLess(ci, full)

    def test_a_base_that_cannot_be_resolved_fails(self):
        for args in (["--base", "origin/gone"], ["--base", ""], ["--base", "--ci"], ["--base", "^HEAD"], ["--base"]):
            with self.subTest(args=args):
                code, output = self.verify(*args)
                self.assertEqual(code, 2)
                self.assertIn("verify: ", output)
                self.assertNotIn("origin/gone", output)
        self.git("checkout", "--quiet", "--orphan", "unrelated")
        self.write("README.md", "other history\n")  # an equal commit would get the SHA of main
        self.commit()
        code, output = self.verify("--ci")
        self.assertEqual(code, 2)
        self.assertIn("no common commit", output)

    def test_an_unknown_option_is_refused_with_fixed_text(self):
        code, output = self.verify("--fast")
        self.assertEqual(code, 2)
        self.assertNotIn("--fast", output)

    def jobs(self, *args, cores):
        """The most checks that a run starts at the same time on a machine with this many cores."""
        seen = self.repo.parent / "jobs"
        seen.unlink(missing_ok=True)
        for name, body in {
            "nproc": f"echo {cores}\n",
            "xargs": f'for arg; do [ "$last" != -P ] || echo "$arg" >>"{seen}"; last=$arg; done\nexec {XARGS} "$@"\n',
        }.items():
            stub = self.cargo.with_name(name)
            stub.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
            stub.chmod(0o755)
        code, output = self.verify("--ci", *args)
        self.assertEqual(code, 0, output)
        return int(seen.read_text(encoding="utf-8").split()[0])

    def test_the_cores_and_the_limit_of_12_set_the_jobs(self):
        self.assertEqual([self.jobs(cores=cores) for cores in (2, 12, 64)], [2, 12, 12])

    def test_jobs_replaces_the_default(self):
        self.assertEqual([self.jobs("--jobs", n, cores=4) for n in ("1", "20")], [1, 20])

    def test_a_bad_number_of_jobs_is_refused_with_fixed_text(self):
        for args in (["0"], ["-1"], ["08"], ["1000"], ["2x"], ["2\n3"], ["1.5"], [""], ["--ci"], []):
            with self.subTest(args=args):
                code, output = self.verify("--jobs", *args)
                self.assertEqual(code, 2)
                self.assertEqual(output, "verify: --jobs needs a whole number from 1 to 999\n")

    def test_only_the_ru_limits_run_alone(self):
        flags = self.repo.parent / "flags"
        flags.mkdir()
        head = f"import pathlib, time\nflags = pathlib.Path({str(flags)!r})\n"
        # This check ends only after the perf check has started, so the two have to run at the same time.
        self.write("tests/test_one.py", head + (
            "end = time.monotonic() + 30\n"
            "while not (flags / 'perf').exists():\n"
            "    assert time.monotonic() < end, 'the perf check did not start'\n"
            "    time.sleep(0.01)\n"
            "time.sleep(0.3)\n"
            "(flags / 'one').touch()\n"
        ) + PASSING_TEST)
        self.write("tests/test_byte_stack_perf.py", head + "(flags / 'perf').touch()\n" + PASSING_TEST)
        self.write("tests/test_byte_stack_perf_ru.py", head + "assert (flags / 'one').exists()\n" + PASSING_TEST)
        output = self.verify("--jobs", "4")[1]
        for name in ("one", "byte_stack_perf", "byte_stack_perf_ru"):
            self.assert_result(output, "ok", f"tests/test_{name}.py")

    def test_compiled_python_goes_to_a_folder_that_the_run_removes(self):
        seen = self.repo.parent / "prefix"
        self.write("tests/helper.py", "")
        self.write("tests/test_one.py", (
            "import pathlib, sys\nimport helper\n"
            f"pathlib.Path({str(seen)!r}).write_text(sys.pycache_prefix)\n"
            "assert pathlib.Path(helper.__cached__).is_file()\n"
        ) + PASSING_TEST)
        env = {name: value for name, value in os.environ.items() if name != "PYTHONDONTWRITEBYTECODE"}
        kill = "import os, signal, time; time.sleep(0.5); os.killpg(0, signal.SIGTERM)"
        for end, code in (("pass", 0), ("self.fail()", 1), (kill, -signal.SIGTERM)):
            with self.subTest(end=end):
                self.write("tests/test_two.py", PASSING_TEST.replace("        pass\n", f"        {end}\n"))
                seen.unlink(missing_ok=True)
                result = subprocess.run(
                    ["bash", str(self.repo / "scripts/verify.sh"), "--ci"], cwd=self.repo, env=env,
                    capture_output=True, text=True, start_new_session=True,
                )
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assertFalse(Path(seen.read_text(encoding="utf-8")).parent.exists())
                self.assertEqual(list(self.repo.rglob("__pycache__")), [])


class ArchSkillsVersionTests(RepoCase):
    def version_check(self):
        """The version check's result line and output, from a run that has no other failure."""
        code, output = self.verify("--ci")
        self.assert_result(output, "FAIL" if code else "ok", VERSION_CHECK)
        self.assertNotIn(" 2 of ", output)
        return code, output

    def test_a_skill_change_needs_a_new_version(self):
        self.write(SKILL, "changed\n")
        self.commit()
        code, output = self.version_check()
        self.assertEqual(code, 1)
        self.assertIn("the arch-skills version is 0.9.0", output)
        self.assertIn("Set the same higher version", output)
        self.set_version("0.10.0")  # higher than 0.9.0 as numbers, lower as text
        self.commit()
        self.assertEqual(self.version_check()[0], 0)

    def test_a_moved_or_deleted_hook_needs_a_new_version(self):
        self.git("mv", "plugins/arch-skills/hooks/hook.py", "plugins/arch-skills/hook.py")
        self.commit()
        self.assertEqual(self.version_check()[0], 1)

    def test_the_antigravity_hook_file_needs_a_new_version(self):
        self.write("plugins/arch-skills/hooks.json", "{}\n")
        self.commit()
        self.assertEqual(self.version_check()[0], 1)
        self.set_version("0.10.0")
        self.commit()
        self.assertEqual(self.version_check()[0], 0)

    def test_a_change_to_test_files_alone_needs_no_version(self):
        self.write("plugins/arch-skills/hooks/test_pre_pr_reminder.py", "# changed\n")
        self.write("plugins/arch-skills/skills/pr-erosion-check/scripts/test_erosion_scan.py", "# changed\n")
        self.write("plugins/arch-skills/README.md", "changed\n")
        self.commit()
        self.assertEqual(self.version_check()[0], 0)

    def test_a_version_that_the_base_branch_took_meanwhile_fails(self):
        self.write(SKILL, "changed\n")
        self.set_version("0.10.0")
        self.commit()
        self.assertEqual(self.version_check()[0], 0)
        self.move_base_to("0.10.0")
        code, output = self.version_check()
        self.assertEqual(code, 1)
        self.assertIn("the base branch already has 0.10.0", output)

    def test_the_three_manifests_need_the_same_version(self):
        self.write(SKILL, "changed\n")
        self.set_version("0.10.0", "0.10.0", "0.9.0")
        self.assertIn("different versions", self.version_check()[1])

    def test_a_version_that_is_not_three_numbers_fails(self):
        self.write(SKILL, "changed\n")
        for version in ("1.0", "1.0.0-beta", "", None, 1):
            with self.subTest(version=version):
                self.set_version(version)
                self.assertIn("no version of the form", self.version_check()[1])


class GitVariableTests(RepoCase):
    """Git sets GIT_DIR and others for its own hooks. They must not point the scripts at another repository (#217)."""

    def setUp(self):
        super().setUp()
        self.write(SKILL, "changed without a new version\n")
        self.commit()
        self.linked = self.repo.parent / "linked"
        self.git("worktree", "add", "--quiet", "-b", "linked", str(self.linked))
        # The base of the other repository has a lower version, and its topic branch changes no skill.
        other = self.repo.parent / "other"
        shutil.copytree(self.repo, other)
        in_other = ["git", "-C", str(other)]
        subprocess.run([*in_other, "checkout", "--quiet", "main"], check=True, capture_output=True)
        for path in MANIFESTS:
            (other / path).write_text(json.dumps({"name": "arch-skills", "version": "0.1.0"}), encoding="utf-8")
        subprocess.run([*in_other, "commit", "--quiet", "-am", "lower"], check=True, capture_output=True)
        subprocess.run([*in_other, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, capture_output=True)
        self.redirects = git_env.redirects(other)

    def assert_refuses_the_old_version(self, *command):
        for root in (self.repo, self.linked):
            for variables in ({"GIT_DIR": self.redirects["GIT_DIR"]}, self.redirects):
                with self.subTest(root=root.name, variables=list(variables)):
                    result = subprocess.run(
                        [command[0], str(root / command[1]), *command[2:]], cwd=root / "tests",
                        env={**os.environ, **variables}, capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("version is 0.9.0 and the base branch already has 0.9.0", result.stdout + result.stderr)

    def test_verify_measures_the_change_of_its_own_checkout(self):
        self.assert_refuses_the_old_version("bash", "scripts/verify.sh", "--ci")

    def test_the_version_check_reads_the_base_of_its_own_checkout(self):
        self.assert_refuses_the_old_version("python3", VERSION_CHECK, "origin/main")


class ListTests(unittest.TestCase):
    def test_every_test_file_is_in_the_list(self):
        listed = subprocess.run(
            ["bash", str(ROOT / "scripts/verify.sh"), "--list"], check=True, capture_output=True, text=True
        ).stdout.splitlines()
        found = {
            str(path.relative_to(ROOT))
            for folder in ("tests", "plugins")
            for pattern in ("test_*.py", "check-*.sh")
            for path in (ROOT / folder).rglob(pattern)
        }
        self.assertEqual(sorted(listed), sorted(found | {VERSION_CHECK, "Cargo.toml"}))


if __name__ == "__main__":
    unittest.main()
