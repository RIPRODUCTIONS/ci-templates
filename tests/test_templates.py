"""Behaviour tests for the reusable workflows.

Shell steps are read out of the YAML and run as GitHub runs them (bash -eo pipefail),
with the package managers replaced by stubs, so no network is needed.
"""
import os
import pathlib
import subprocess
import tempfile
import unittest

import yaml

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"


def job(name):
    return next(iter(yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())["jobs"].values()))


def step(name, title):
    return next(s for s in job(name)["steps"] if s.get("name") == title)


def run_step(name, title, stubs=None, files=(), env=None):
    """Run one step; returns (exit code, output, $GITHUB_ENV text, step summary text)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        for d in ("bin", "work", "temp"):
            (root / d).mkdir()
        for cmd, body in (stubs or {}).items():
            (root / "bin" / cmd).write_text("#!/usr/bin/env bash\n" + body)
            (root / "bin" / cmd).chmod(0o755)
        for f in files:
            (root / "work" / f).touch()
        for f in ("env", "summary"):
            (root / f).touch()
        proc = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step(name, title)["run"]],
            cwd=root / "work", text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env={"PATH": f"{root / 'bin'}:{os.environ['PATH']}", "RUNNER_TEMP": str(root / "temp"),
                 "GITHUB_ENV": str(root / "env"), "GITHUB_STEP_SUMMARY": str(root / "summary"), **(env or {})},
        )
        return proc.returncode, proc.stdout, (root / "env").read_text(), (root / "summary").read_text()


class SecurityAudit(unittest.TestCase):
    # step title, stubbed command, needed file, real "found" line, real "could not run" line
    CASES = [
        ("npm audit", "npm", "package-lock.json",
         "2 high severity vulnerabilities", "npm error audit endpoint returned an error"),
        ("pnpm audit", "npx", "pnpm-lock.yaml",
         "9 vulnerabilities found", "ERR_PNPM_AUDIT_BAD_RESPONSE  The audit endpoint responded with 500"),
        ("pip-audit", "uvx", "requirements.txt",
         "Found 1 known vulnerability in 1 package", "ERROR:pip_audit._cli:Failed to install packages"),
    ]

    def audit(self, title, cmd, file, line, rc):
        return run_step("security", title, {cmd: f"echo '{line}'\nexit {rc}\n"}, [file], {"LEVEL": "high"})

    def test_findings_are_reported_as_findings(self):
        for title, cmd, file, found, _ in self.CASES:
            with self.subTest(title):
                rc, out, _, summary = self.audit(title, cmd, file, found, 1)
                self.assertEqual(rc, 0)
                self.assertIn("::warning::", out)
                self.assertIn("found", out)
                self.assertNotIn("did not complete", out)
                self.assertIn(found, summary)

    def test_audit_that_could_not_run_does_not_claim_findings(self):
        for title, cmd, file, _, broken in self.CASES:
            with self.subTest(title):
                rc, out, _, summary = self.audit(title, cmd, file, broken, 1)
                self.assertEqual(rc, 0)
                self.assertIn("did not complete", out)
                self.assertNotIn("found", out)
                self.assertIn(broken, summary)

    def test_clean_audit_is_quiet(self):
        for title, cmd, file, _, _ in self.CASES:
            with self.subTest(title):
                rc, out, _, _ = self.audit(title, cmd, file, "found 0 vulnerabilities", 0)
                self.assertEqual((rc, out), (0, ""))


class NodeCache(unittest.TestCase):
    def test_automatic_cache_is_off_on_self_hosted(self):
        # setup-node caches npm by itself when package.json names npm as packageManager, even with
        # cache: ''. Only package-manager-cache turns that off.
        for name in ("node-web", "pnpm", "expo", "security"):
            with self.subTest(name):
                setup = next(s for s in job(name)["steps"] if s.get("uses", "").startswith("actions/setup-node@"))
                self.assertEqual(setup["with"].get("package-manager-cache"),
                                 "${{ runner.environment == 'github-hosted' }}")


class Concurrency(unittest.TestCase):
    def test_version_matrix_jobs_do_not_cancel_each_other(self):
        for name, key in (("node-web", "node"), ("pnpm", "node"), ("expo", "node"), ("python", "python")):
            with self.subTest(name):
                self.assertIn("${{ inputs.%s-version }}" % key, job(name)["concurrency"]["group"])


class DummyEnv(unittest.TestCase):
    TEMPLATES = ("node-web", "pnpm", "expo", "python")

    def test_pairs_are_exported_and_comments_skipped(self):
        for name in self.TEMPLATES:
            with self.subTest(name):
                rc, _, env, _ = run_step(name, "Random port + dummy env", env={"DUMMY_ENV": "# note\nA=1\n\nB=x=y z\n"})
                self.assertEqual(rc, 0)
                self.assertEqual([x for x in env.splitlines() if "PORT=" not in x], ["A=1", "B=x=y z"])

    def test_bad_line_fails_without_printing_it(self):
        for name in self.TEMPLATES:
            with self.subTest(name):
                rc, out, _, _ = run_step(name, "Random port + dummy env", env={"DUMMY_ENV": "not a pair"})
                self.assertEqual(rc, 1)
                self.assertNotIn("not a pair", out)


TEMPLATE_NAMES = ("node-web", "pnpm", "python", "expo", "security")
STEP_LIMIT = "${{ inputs.timeout-minutes }}"


def job_limit(name, runs_on, minutes):
    """Evaluate the job's timeout-minutes expression. GitHub's && and || return an operand, as Python's and/or do."""
    text = job(name)["timeout-minutes"].strip()
    assert text.startswith("${{") and text.endswith("}}"), text
    expr = text[3:-2].replace("&&", " and ").replace("||", " or ")
    expr = expr.replace("inputs.runs-on", "runs_on").replace("inputs.timeout-minutes", "minutes")
    # GitHub's contains() on strings ignores case.
    names = {"runs_on": runs_on, "minutes": minutes, "contains": lambda a, b: b.lower() in a.lower()}
    return eval(" ".join(expr.split()), {"__builtins__": {}}, names)


class TimeLimits(unittest.TestCase):
    """The limit counts work: every step carries it, and only the job on our own runners allows for the slot wait."""

    OWN = ('["self-hosted","linux","x64"]', '["self-hosted","Linux","X64"]', '["tower"]', '"tower"')
    HOSTED = ('"ubuntu-latest"', '"ubuntu-24.04"', '"macos-15"', '["windows-latest"]')
    LONGEST_WAIT = 90  # minutes; MAXWAIT=5400 in sovereign-ops ci-slot-hook.sh

    def test_every_template_is_covered(self):
        self.assertEqual(sorted(f.stem for f in WORKFLOWS.glob("*.yml")), sorted(TEMPLATE_NAMES))

    def test_every_step_has_the_limit_so_a_hang_is_stopped(self):
        for name in TEMPLATE_NAMES:
            for number, s in enumerate(job(name)["steps"]):
                with self.subTest(template=name, step=s.get("name") or s.get("uses") or number):
                    self.assertEqual(s.get("timeout-minutes"), STEP_LIMIT)

    def test_job_on_our_own_runners_outlives_the_longest_wait_and_a_full_step(self):
        for name in TEMPLATE_NAMES:
            for runs_on in self.OWN:
                for minutes in (*range(1, 362), 1000):
                    with self.subTest(template=name, runs_on=runs_on, minutes=minutes):
                        self.assertGreaterEqual(job_limit(name, runs_on, minutes), minutes + 100)
                        self.assertGreater(job_limit(name, runs_on, minutes), self.LONGEST_WAIT + minutes)

    def test_common_values_get_exactly_100_more(self):
        for name in TEMPLATE_NAMES:
            for minutes in (10, 15, 20, 30, 45, 60, 90, 120, 180):
                with self.subTest(template=name, minutes=minutes):
                    self.assertEqual(job_limit(name, '["tower"]', minutes), minutes + 100)

    def test_job_on_github_hosted_runners_is_unchanged(self):
        for name in TEMPLATE_NAMES:
            for runs_on in self.HOSTED:
                for minutes in (1, 10, 30, 45, 360):
                    with self.subTest(template=name, runs_on=runs_on, minutes=minutes):
                        self.assertEqual(job_limit(name, runs_on, minutes), minutes)


class ReadmeMatchesTemplates(unittest.TestCase):
    def test_default_timeout(self):
        readme = (WORKFLOWS.parent.parent / "README.md").read_text()
        for f in WORKFLOWS.glob("*.yml"):
            with self.subTest(f.name):
                doc = yaml.safe_load(f.read_text())
                inputs = doc[True]["workflow_call"]["inputs"]  # YAML 1.1 reads the key "on" as True
                self.assertIn(f"`timeout-minutes` {inputs['timeout-minutes']['default']}", readme)


if __name__ == "__main__":
    unittest.main()
