"""Behaviour tests for the reusable workflows.

Shell steps are read out of the YAML and run as GitHub runs them (bash -eo pipefail),
with the package managers replaced by stubs, so no network is needed.
"""
import os
import pathlib
import shutil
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


TEMPLATE_NAMES = ("node-web", "pnpm", "python", "expo", "security", "checks")
STEP_LIMIT = "${{ inputs.timeout-minutes }}"
TEMPLATE_FILES = [f for f in sorted(WORKFLOWS.glob("*.yml")) if f.stem != "ci"]  # ci.yml is this repo's own check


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
        self.assertEqual([f.stem for f in TEMPLATE_FILES], sorted(TEMPLATE_NAMES))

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


class Checks(unittest.TestCase):
    """checks.yml on a real repo, with stubs only for the download and the scanner."""

    STUBS = {"curl": 'while [ "$1" != "-o" ]; do shift; done; : >"$2"\n', "sha256sum": "cat >/dev/null\n",
             # "tar -xzf x -C dir gitleaks": put a scanner there that prints $REPORT and exits $RC
             "tar": 'printf \'#!/bin/sh\\necho "$REPORT"\\nexit "${RC:-0}"\\n\' >"$4/gitleaks"; chmod +x "$4/gitleaks"\n'}

    GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]

    def run_scan(self, report, rc="0", inside=":", refs=(), setup=None, stubs=None):
        """Run the scan step in a real repo. `inside` is shell the stand-in scanner runs first."""
        tar = ('printf \'#!/bin/sh\\n%s\\necho "$REPORT"\\nexit "${RC:-0}"\\n\' "$INSIDE" >"$4/gitleaks"; '
               'chmod +x "$4/gitleaks"\n')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for d in ("bin", "work", "temp"):
                (root / d).mkdir()
            for cmd, body in {**self.STUBS, "tar": tar, **(stubs or {})}.items():
                (root / "bin" / cmd).write_text("#!/bin/sh\n" + body)
                (root / "bin" / cmd).chmod(0o755)
            for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "one"],
                         *(["update-ref", ref, "HEAD"] for ref in refs)):
                subprocess.run([*self.GIT, *args], cwd=root / "work", check=True)
            if setup:
                setup(root / "work")
            return subprocess.run(
                ["bash", "-eo", "pipefail", "-c", step("checks", "Secret scan")["run"]], cwd=root / "work",
                text=True, capture_output=True,
                env={**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                     "RUNNER_TEMP": str(root / "temp"), "REPORT": report, "RC": rc, "INSIDE": inside,
                     "GITLEAKS_VERSION": "0", "SHA256_X64": "0", "SHA256_ARM64": "0"})

    def scan(self, report, rc="0", **kw):
        return self.run_scan(report, rc, **kw).returncode

    def test_a_git_that_dies_without_a_word_fails_the_scan(self):
        # like gitleaks: whatever git writes to stderr becomes an ERR line, and the exit stays 0
        inside = 'git config --get no.such.key 2>&1 | sed "s/^/1:00PM ERR /"'
        self.assertEqual(self.scan("1:00PM INF 12 commits scanned.", inside=inside), 1)

    # like gitleaks: read "git log -p" with the options it was given, or its own defaults
    READS = ('o="--full-history --all --diff-filter=tuxdb"; for a; do case "$a" in --log-opts=*) o=${a#--log-opts=};; '
             'esac; done; git log -p -U0 $o | grep -a "^+.*PLANTED" && exit 1')

    def history(self, how):
        def setup(work):
            def git(*args, check=True):
                subprocess.run([*self.GIT, *args], cwd=work, check=check, capture_output=True)

            def commit(name, data):
                (work / name).write_bytes(data)
                git("add", "-A")
                git("commit", "-qm", name)

            git("checkout", "-qB", "main")
            commit("f", b"one\n")
            if how == "merge conflict fix":
                git("checkout", "-qb", "b")
                commit("f", b"theirs\n")
                git("checkout", "-q", "main")
                commit("f", b"ours\n")
                git("merge", "b", check=False)
                commit("f", b"PLANTED\n")
            elif how == "binary file":
                commit("data", b"\0\1\nPLANTED\n")
            elif how == "file marked -diff":
                commit(".gitattributes", b"*.conf -diff\n")
                commit("a.conf", b"PLANTED\n")
            elif how == "symlink replaced by a file":
                os.symlink("nowhere", work / "k")
                git("add", "-A")
                git("commit", "-qm", "link")
                (work / "k").unlink()
                commit("k", b"PLANTED\n")
        return setup

    def test_what_plain_git_log_hides_is_read(self):
        for how in ("merge conflict fix", "binary file", "file marked -diff", "symlink replaced by a file"):
            with self.subTest(how=how):
                run = self.run_scan("1:00PM INF 12 commits scanned.", inside=self.READS, setup=self.history(how))
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(self.scan("1:00PM INF 12 commits scanned.", inside=self.READS), 0)

    def test_an_old_git_is_named(self):
        old = f'case "$*" in *remerge-diff*) exit 129;; esac; exec {shutil.which("git")} "$@"\n'
        run = self.run_scan("1:00PM INF 12 commits scanned.", stubs={"git": old})
        self.assertEqual(run.returncode, 1)
        self.assertIn("needs git 2.36 or newer", run.stdout)

    def test_a_shallow_checkout_fails(self):
        def shallow(work):
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True)
            (work / ".git" / "shallow").write_text(head)
        run = self.run_scan("1:00PM INF 12 commits scanned.", setup=shallow)
        self.assertEqual(run.returncode, 1)
        self.assertIn("shallow", run.stdout)

    def test_refs_of_earlier_pull_requests_are_not_scanned(self):
        run = self.run_scan("1:00PM INF 12 commits scanned.", inside="git for-each-ref",
                            refs=("refs/remotes/pull/8/merge", "refs/remotes/origin/main"))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn("refs/remotes/pull/8/merge", run.stdout)
        self.assertIn("refs/remotes/origin/main", run.stdout)

    def test_clean_scan_passes(self):
        self.assertEqual(self.scan("1:00PM INF 12 commits scanned."), 0)

    def test_scan_that_read_nothing_fails(self):
        self.assertEqual(self.scan("1:00PM INF 0 commits scanned."), 1)
        self.assertEqual(self.scan("1:00PM WRN skipping"), 1)

    def test_scan_that_broke_off_partway_fails(self):
        self.assertEqual(self.scan("1:00PM ERR failed to scan Git repository\n1:00PM INF 12 commits scanned."), 1)

    def test_finding_fails(self):
        self.assertEqual(self.scan("1:00PM INF 12 commits scanned.", rc="1"), 1)

    def lint(self, name, text, stubs=None):
        script = "git init -q . && git add -A >/dev/null\n" + step("checks", "Shell syntax and lint")["run"]
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as bin_:
            pathlib.Path(tmp, name).write_text(text)
            for tool, body in (stubs or {}).items():
                stub = pathlib.Path(bin_, tool)
                stub.write_text("#!/bin/sh\n" + body)
                stub.chmod(0o755)
            env = {**os.environ, "SEVERITY": "warning", "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"}
            return subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=tmp, text=True,
                                  capture_output=True, env=env)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_reading_the_first_line_never_closes_the_pipe_early(self):
        # a slow second write fails the step if the reader has already left (seen as "tr: write error")
        slow = {"tr": "cat >/dev/null; echo '#!/bin/bash'; sleep 0.3; echo more\n"}
        self.assertEqual(self.lint("ok.sh", "#!/bin/bash\necho hi\n", slow).returncode, 0)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_broken_script_fails_and_good_one_passes(self):
        self.assertEqual(self.lint("ok.sh", "#!/bin/bash\necho hi\n").returncode, 0)
        self.assertEqual(self.lint("bad.sh", "#!/bin/bash\nif true; then\n").returncode, 1)
        # CRLF or a tab after the shell name must not hide a broken script
        self.assertEqual(self.lint("crlf.sh", "#!/bin/bash\r\nif true; then\r\n").returncode, 1)
        self.assertEqual(self.lint("tab.sh", "#!/bin/bash\t-e\nif true; then\n").returncode, 1)
        self.assertEqual(self.lint("-dash.sh", "#!/bin/bash\necho hi\n").returncode, 0)
        zsh = self.lint("z.sh", "#!/bin/zsh\necho hi\n")
        self.assertIn("not checked, not a sh, bash or dash script: z.sh", zsh.stdout)
        self.assertEqual(zsh.returncode, 0)
        bare = self.lint("runme", "#!/usr/bin/env zsh\necho hi\n")
        self.assertIn("not checked, not a sh, bash or dash script: runme", bare.stdout)
        self.assertEqual(bare.returncode, 0)
        self.assertEqual(self.lint("bad.bash", "if true; then\n").returncode, 1)
        for name, text in (("tool2", "#!/bin/mksh\necho hi\n"), ("x.zsh", "echo hi\n"), ("py.sh", "#!/usr/bin/python3\n"), ("old", "#!/bin/ksh93\n")):
            other = self.lint(name, text)
            self.assertIn(f"not checked, not a sh, bash or dash script: {name}", other.stdout)
            self.assertEqual(other.returncode, 0)
        forged = self.lint("a\n::error::forged.zsh", "#!/bin/zsh\n")
        self.assertEqual(forged.returncode, 1)
        self.assertNotIn("\n::error::forged", forged.stdout)
        # no .sh name: found by its first line
        self.assertEqual(self.lint("tool", "#!/usr/bin/env bash\nif true; then\n").returncode, 1)


class Pipelines(unittest.TestCase):
    def check(self, step_yaml, top="", runner="x", job=""):
        with tempfile.TemporaryDirectory() as tmp:
            flows = pathlib.Path(tmp, ".github", "workflows")
            flows.mkdir(parents=True)
            body = "".join(f"        {line}\n" for line in step_yaml.splitlines())
            (flows / "ci.yml").write_text(f"on: push\n{top}jobs:\n  test:\n    runs-on: {runner}\n{job}    steps:\n      - name: t\n{body}")
            done = subprocess.run(["bash", "-eo", "pipefail", "-c", step("checks", "Pipelines that hide a failure")["run"]],
                                  cwd=tmp, text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)  # a hint, never a red run
        return done.stdout

    def test_the_plain_case_is_warned_about_on_its_line(self):
        # "run: |" is line 7 of the file, so the text of a block begins on line 8
        for run, line in (("run: npm test | tee log", 7), ("run: cargo bench -p core --no-default-features 2>&1 | tee bench.txt", 7),
                          ('run: bash scripts/check.sh 2>&1 | tee "$LOG"', 7), ("run: |\n  set -e\n  cd app && npm test | sudo tee -a log", 9),
                          ("run: |\n  echo start\n  cargo bench \\\n    --all 2>&1 |\n    tee out.txt", 9),
                          ("run: |\n  echo 'two\n  lines'\n  npm test | /usr/bin/tee ${{ env.LOG }}  # keep it", 10),
                          ('run: |\n  bash scripts/check.sh 2>&1 | tee "$T/log"\n  grep -q ok "$T/log" || { echo "::error::no"; exit 1; }', 8),
                          ("shell: sh\nrun: npm test | tee log", 8)):
            with self.subTest(run=run):
                out = self.check(run)
                self.assertIn(f"::warning file=.github/workflows/ci.yml,line={line}::", out)
                self.assertEqual(out.count("::warning"), 1, out)

    def test_everything_else_is_silent(self):
        for run in (
            # results that are not tee's, and jobs in the background
            'run: if ./scan 2>&1 | tee log | grep -q "FAIL"; then exit 1; fi', 'run: ./scan 2>&1 | tee log | grep -q "0 issues"',
            "run: npm test | tee log | tail -5 || true", "run: python main.py --cpu 2>&1 | tee console_output.log &",
            # harmless lines
            'run: |\n  echo "n=$(grep -cE "error|warning" log)" | tee -a "$GITHUB_OUTPUT"',
            'run: |\n  echo "v=$(jq -r ".version | tostring" package.json)" | tee f',
            "run: |\n  cat <<\\EOF\n  | npm test | tee log |\n  EOF", "run: |\n  cat <<'END-IT'\n  npm test | tee log\n  END-IT",
            "run: sudo echo x | sudo tee f", "run: /bin/echo x | tee f", "run: command echo x | tee f", "run: |\n  >&2 echo x | tee f",
            "run: cat a | tee b", 'run: echo "v=${VERSION}" | tee f', "run: |\n  # npm test | tee log\n  npm test", "run: |\n  bash -c '\n  npm test | tee log\n  '",
            # handled already, not blocking, or not read
            "run: npm test | tee log || true", "run: npm audit | tee a || exit 1", "shell: bash\nrun: npm test | tee log",
            "run: |\n  set -o pipefail\n  npm test | tee log", "run: |\n  npm test | tee log\n  exit ${PIPESTATUS[0]}",
            'run: |\n  npm test | tee log; rc="${PIPESTATUS[0]}"\n  exit "$rc"', 'run: |\n  npm test | tee log\n  exit "${PIPESTATUS[0]}"',
            "run: |\n  find . | while read f; do\n  npm test | tee log\n  done", "run: |\n  cd x && if npm test | tee log; then\n  echo ok\n  fi",
            'run: echo "v=1" | tee -a "$GITHUB_ENV" | tee -a "$GITHUB_OUTPUT"',
            "continue-on-error: true\nrun: npm test | tee log", "run: |\n  for f in a b; do\n    npm test | tee log\n  done",
            "run: |\n  {\n    npm test | tee log\n  }", "run: npm test $(echo a) | tee log", "run: npm test | grep ok",
            # with more after tee, "shell: bash" would hide the failure (exit 0) instead of showing it
            "run: |\n  npm test 2>&1 | tee log && grep -q PASS log\n  echo done", "run: |\n  npm test | tee log && echo ok\n  echo done",
            "run: |\n  npm test | tee log &&\n    grep -q PASS log\n  echo done", "run: |\n  npm test | tee log &&\n    echo ok || true", "run: npm test | tee log; echo done",
            # the step does not stop at a failure, or can't be read this simply
            "run: |\n  set +e\n  npm test | tee log\n  echo done", "run: |\n  set +o errexit\n  npm test | tee log\n  echo done",
            'run: |\n  echo "n=`grep -cE "error|warning" log`" | tee f', 'run: echo "${X:-"a | b"}" | tee f', "run: |\n  cd x && ( npm ci\n  npm test | tee log\n  ) || true",
            'run: |\n  echo "$(\n  grep -c "a | b" log\n  )" | tee f', "run: sudo -E echo x | tee f", "run: env A=1 echo x | tee f", "run: A=1 echo x | tee f",
            "shell: ${{ matrix.shell }}\nrun: npm test | tee log", "shell: pwsh -File {0}\nrun: npm test | tee log",
        ):
            with self.subTest(run=run):
                self.assertEqual(self.check(run), "")
        self.assertEqual(self.check("run: npm test | tee log", "defaults:\n  run:\n    shell: bash\n"), "")
        self.assertEqual(self.check("run: npm test | tee log", job="    continue-on-error: true\n"), "")
        self.assertEqual(self.check("run: npm test | tee log", runner="[self-hosted, windows]"), "")
        self.assertEqual(self.check("run: npm test | tee log", runner="${{ matrix.os }}", job="    strategy:\n      matrix:\n        os: [windows-2025]\n"), "")

    def test_the_advice_shows_the_failure_and_is_not_given_where_it_would_hide_it(self):
        def ends(run, *shell):
            with tempfile.TemporaryDirectory() as tmp:
                return subprocess.run(["bash", *shell, "-c", run], cwd=tmp, capture_output=True).returncode
        fail = "(echo FAIL; exit 3)"
        for run, before, after in ((f"{fail} | tee log\necho done", 0, 3), (f"cd . && {fail} | tee log\necho done", 0, 3),
                                   (f"{fail} | tee log && grep -q PASS log\necho done", 1, 0)):
            with self.subTest(run=run):
                self.assertEqual((ends(run, "-e"), ends(run, "-eo", "pipefail")), (before, after))

    def test_a_file_that_is_no_workflow_does_not_stop_the_look_at_the_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            flows = pathlib.Path(tmp, ".github", "workflows")
            flows.mkdir(parents=True)
            (flows / "a.yml").write_text("on: [push\n")
            (flows / "b.yml").write_text("- a list\n")
            (flows / "c.yml").write_text("on: push\njobs:\n  t:\n    runs-on: x\n    steps:\n      - run: npm test | tee log\n")
            done = subprocess.run(["bash", "-e", "-c", step("checks", "Pipelines that hide a failure")["run"]], cwd=tmp, text=True, capture_output=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual([word in done.stdout for word in ("a.yml could not", "b.yml could not", "c.yml,line=6::")], [True] * 3, done.stdout)

    def test_the_step_can_not_fail_the_job(self):
        self.assertIs(step("checks", "Pipelines that hide a failure")["continue-on-error"], True)

    def test_without_python3_it_says_so_and_stays_green(self):
        done = subprocess.run(["/bin/bash", "-e", "-c", step("checks", "Pipelines that hide a failure")["run"]], text=True, capture_output=True, env={"PATH": "/nowhere"})
        self.assertEqual((done.returncode, "no python3" in done.stdout), (0, True), done.stdout + done.stderr)

    def test_without_pyyaml_it_says_so_and_stays_green(self):
        script = step("checks", "Pipelines that hide a failure")["run"].replace("import yaml", "import yaml_is_not_here")
        done = subprocess.run(["bash", "-e", "-c", script], text=True, capture_output=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("::warning::", done.stdout)


class PinnedActions(unittest.TestCase):
    def test_every_remote_uses_is_a_commit(self):
        seen = 0
        for f in WORKFLOWS.glob("*.y*ml"):
            for j in yaml.safe_load(f.read_text())["jobs"].values():
                for uses in [j.get("uses")] + [s.get("uses") for s in j.get("steps", [])]:
                    if not uses or uses.startswith("./"):
                        continue
                    seen += 1
                    with self.subTest(file=f.name, uses=uses):
                        self.assertRegex(uses, r"@[0-9a-f]{40}$")
        self.assertGreater(seen, 10)


class ReadmeMatchesTemplates(unittest.TestCase):
    def test_default_timeout(self):
        readme = (WORKFLOWS.parent.parent / "README.md").read_text()
        for f in TEMPLATE_FILES:
            with self.subTest(f.name):
                doc = yaml.safe_load(f.read_text())
                inputs = doc[True]["workflow_call"]["inputs"]  # YAML 1.1 reads the key "on" as True
                self.assertIn(f"`timeout-minutes` {inputs['timeout-minutes']['default']}", readme)


if __name__ == "__main__":
    unittest.main()
