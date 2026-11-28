#!/usr/bin/env python3
"""Stub-only tests for the factory-upgrade rehearsal shell.

No podman, ssh, network, live volume or gc doctor is touched. A temporary PATH
holds small shell stubs that only log calls and return canned results.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("factory_upgrade", STEPS / "factory-upgrade.py")
factory_upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory_upgrade)

REHEARSE = factory_upgrade.REHEARSE
FORMULA = Path(__file__).resolve().parents[1] / "formulas" / "maintenance-pass.toml"


class StubbedDone(Exception):
    """Stop main() when done() would exit, keeping the emitted call."""

    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome = outcome
        self.summary = summary
        self.metadata = metadata

PODMAN = r"""#!/usr/bin/env bash
printf 'podman %s\n' "$*" >> "$STUB_LOG"
case "$1" in
  volume)
    case "$2" in
      rm|create) exit 0 ;;
    esac ;;
  rm|stop) exit 0 ;;
  run)
    if [ "$2" = "--rm" ]; then
      n=0
      [ -f "$STUB_COPY_COUNT" ] && n=$(cat "$STUB_COPY_COUNT")
      n=$((n + 1))
      printf '%s\n' "$n" > "$STUB_COPY_COUNT"
      printf 'copy run %s\n' "$n" >> "$STUB_LOG"
      [ "$n" -le "${STUB_COPY_FAILS:-0}" ] && exit 1
      if [ -n "${STUB_TAR_ROOT:-}" ]; then
        cmd=
        prev=
        for arg in "$@"; do
          [ "$prev" = "-c" ] && cmd=$arg
          prev=$arg
        done
        cmd=$(printf '%s' "$cmd" | sed "s|/from/|$STUB_TAR_ROOT/from/|g; s|/to/|$STUB_TAR_ROOT/to/|g")
        for v in home work; do
          __REAL_RM__ -rf -- "$STUB_TAR_ROOT/to/$v"
          mkdir -p -- "$STUB_TAR_ROOT/to/$v"
        done
        bash -c "$cmd"
        exit $?
      fi
    fi
    exit 0 ;;
  exec)
    case " $* " in
      *' gc doctor --json '*)
        [ -n "${STUB_DOCTOR_SLEEP:-}" ] && sleep "$STUB_DOCTOR_SLEEP"
        printf '{"results":[{"name":"check","status":"ok"}]}\n'
        [ -n "${STUB_DOCTOR_DONE:-}" ] && : > "$STUB_DOCTOR_DONE"
        exit 0 ;;
    esac
    case " $* " in
      *'opencode --help'*) printf 'Usage: opencode --model --session --prompt\n' ;;
    esac
    exit 0 ;;
esac
exit 0
""".replace("__REAL_RM__", shutil.which("rm"))


TAR = r"""#!/usr/bin/env bash
printf 'tar %s\n' "$*" >> "$STUB_LOG"
src=
prev=
for arg in "$@"; do
  [ "$prev" = "-C" ] && src=$arg
  prev=$arg
done
if [ -n "${STUB_CHANGING_NOMS:-}" ] && [ -e "$src/${STUB_CHANGING_NOMS#./}" ]; then
  excluded=0
  for arg in "$@"; do
    [ "$arg" = "--exclude=$STUB_CHANGING_NOMS" ] && excluded=1
  done
  if [ "$excluded" -eq 0 ]; then
    printf 'tar: %s: file changed as we read it\n' "$STUB_CHANGING_NOMS" >&2
    exit 1
  fi
fi
exec __REAL_TAR__ "$@"
""".replace("__REAL_TAR__", shutil.which("tar"))


JQ = """#!/usr/bin/env bash
cat >/dev/null
exit 0
"""

RM = r"""#!/usr/bin/env bash
live=0
new=0
for arg in "$@"; do
  case "$arg" in
    */live) live=1 ;;
    */new) new=1 ;;
  esac
done
done_flag=0
if [ -n "${STUB_DOCTOR_DONE:-}" ] && [ -e "$STUB_DOCTOR_DONE" ]; then done_flag=1; fi
printf 'rmtrap live=%s new=%s doctor_done=%s\n' "$live" "$new" "$done_flag" >> "$STUB_LOG"
exec __REAL_RM__ "$@"
""".replace("__REAL_RM__", shutil.which("rm"))


class StubRehearsal(unittest.TestCase):
    """Common stub setup and log helpers."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.log = root / "stub.log"
        self.log.touch()
        self.copy_count = root / "copy.count"
        self.doctor_done = root / "doctor.done"
        for name, body in (("podman", PODMAN), ("jq", JQ), ("rm", RM), ("tar", TAR)):
            stub = self.bin / name
            stub.write_text(body)
            stub.chmod(0o755)

    def rehearsal(self, copy_fails=0, doctor_sleep="", tar_root=None, changing_noms=""):
        env = os.environ.copy()
        env.update({
            "PATH": f"{self.bin}{os.pathsep}{env.get('PATH', '')}",
            "STUB_LOG": str(self.log),
            "STUB_COPY_COUNT": str(self.copy_count),
            "STUB_COPY_FAILS": str(copy_fails),
            "STUB_DOCTOR_DONE": str(self.doctor_done),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        if doctor_sleep:
            env["STUB_DOCTOR_SLEEP"] = doctor_sleep
        env.pop("TAR_OPTIONS", None)
        env["STUB_TAR_ROOT"] = str(tar_root) if tar_root is not None else ""
        env["STUB_CHANGING_NOMS"] = changing_noms
        proc = subprocess.run(
            ["bash", "-c", REHEARSE, "rehearse", "new-image", "old-image"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        return proc, self.log.read_text().splitlines()

    @staticmethod
    def copy_segments(lines):
        runs = [i for i, line in enumerate(lines) if line.startswith("copy run ")]
        segments = []
        start = 0
        for i in runs:
            segments.append(lines[start:i])
            start = i + 1
        return segments

    @staticmethod
    def indexes(segment, prefix):
        return [i for i, line in enumerate(segment) if line.startswith(prefix)]

    def trap_lines(self, lines):
        return [line for line in lines if line.startswith("rmtrap ")]


class RehearsalSyntaxTest(unittest.TestCase):
    def test_generated_shell_is_valid_bash(self):
        result = subprocess.run(["bash", "-n"], input=REHEARSE, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class CopyOnceTest(StubRehearsal):
    def test_one_attempt_waits_for_doctor_before_cleanup(self):
        started = time.monotonic()
        proc, lines = self.rehearsal(doctor_sleep="0.4")
        elapsed = time.monotonic() - started
        segments = self.copy_segments(lines)
        self.assertEqual(len(segments), 1, segments)
        segment = segments[0]
        container_rm = self.indexes(segment, "podman rm -f -t 10 ")
        volume_rm = self.indexes(segment, "podman volume rm -f ")
        home_create = self.indexes(segment, "podman volume create marble-rehearsal-home")
        work_create = self.indexes(segment, "podman volume create marble-rehearsal-work")
        self.assertEqual(len(container_rm), 1, segment)
        self.assertEqual(len(volume_rm), 1, segment)
        self.assertEqual(len(home_create), 1, segment)
        self.assertEqual(len(work_create), 1, segment)
        self.assertLess(container_rm[0], home_create[0])
        self.assertLess(volume_rm[0], home_create[0])
        self.assertLess(home_create[0], work_create[0])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok copied the factory's volumes", proc.stdout)
        self.assertIn("ok gc doctor fails no check that passes live", proc.stdout)
        self.assertNotIn("fail ", proc.stdout)
        self.assertNotIn("copy attempt", proc.stderr)
        traps = self.trap_lines(lines)
        self.assertEqual(len(traps), 1, traps)
        self.assertIn("live=1", traps[0])
        self.assertIn("new=1", traps[0])
        self.assertIn("doctor_done=1", traps[0])
        self.assertGreaterEqual(elapsed, 0.35)

    def test_one_failure_is_reported_once_and_waits_for_doctor(self):
        started = time.monotonic()
        proc, lines = self.rehearsal(copy_fails=1, doctor_sleep="0.4")
        self.assertEqual(len(self.copy_segments(lines)), 1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "fail cannot copy the factory's volumes\n")
        self.assertNotIn("copy attempt", proc.stderr)
        traps = self.trap_lines(lines)
        self.assertEqual(len(traps), 1, traps)
        self.assertIn("live=1", traps[0])
        self.assertIn("doctor_done=1", traps[0])
        self.assertGreaterEqual(time.monotonic() - started, 0.35)


class RehearsalExclusionTest(StubRehearsal):
    HOME_EXCLUDED = ("./.beads/eventsData",)
    WORK_EXCLUDED = (
        "./city/.beads/dolt/server.log",
        "./city/.beads/dolt/proxy.log",
        "./openclaw-config/.beads/dolt/server.log",
        "./openclaw-config/.beads/dolt/proxy.log",
        "./worktrees/ma-yvq1x/.beads/dolt/server.log",
        "./worktrees/ma-yvq1x/.beads/dolt/proxy.log",
        "./city/.gc/runtime/session-reconciler-trace",
        "./city/.gc/runtime/core.control-dispatcher-trace.log",
        "./city/.gc/*.sock",
        "./city/.dolt-backup",
        "./openclaw-config/.dolt-backup",
        "./worktrees/ma-yvq1x/.dolt-backup",
    )
    NOMS = "city/.beads/dolt/noms/abc.dat"
    PROTECTED = (
        ("home", ".beads/issues.jsonl"),
        ("home", ".beads/dolt/config.yaml"),
        ("work", NOMS),
        ("work", "city/.beads/dolt/.dolt/working-set"),
        ("work", "city/.beads/dolt/config.yaml"),
        ("work", "openclaw-config/.beads/dolt/config.yaml"),
        ("work", "openclaw-config/.beads/dolt/proxy.secret"),
        ("work", "worktrees/ma-yvq1x/.beads/dolt/config.yaml"),
        ("work", "city/.beads/dolt/proxy.secret"),
        ("work", "openclaw-config/.beads/dolt/branches/main"),
        ("work", "worktrees/ma-yvq1x/.beads/dolt/branches/main"),
        ("work", "city/.beads/dolt/branches/main"),
        ("work", "city/.beads/issues.jsonl"),
        ("work", "city/.dolt/HEAD"),
    )

    def tree(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for volume in ("home", "work"):
            (root / "from" / volume).mkdir(parents=True)
        (root / "to").mkdir()
        files = [("home", ".beads/eventsData/evtq")]
        for exclude in self.WORK_EXCLUDED:
            rel = exclude[2:]
            if rel == "city/.dolt-backup":
                rel += "/payload"
            files.append(("work", rel))
        files.extend(self.PROTECTED)
        for volume, rel in files:
            path = root / "from" / volume / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rel)
        return root

    def test_emits_exactly_the_approved_exclusions(self):
        excludes = re.findall(r"--exclude=(\S+)", REHEARSE)
        expected = list(self.HOME_EXCLUDED + self.WORK_EXCLUDED)
        self.assertEqual(len(excludes), len(expected), excludes)
        self.assertEqual(set(excludes), set(expected), excludes)
        for volume, wanted in (("home", self.HOME_EXCLUDED), ("work", self.WORK_EXCLUDED)):
            line = next(l for l in REHEARSE.splitlines() if "-C /from/" + volume in l)
            self.assertEqual(re.findall(r"--exclude=(\S+)", line), list(wanted), line)
        for broad in ("--exclude-vcs", "--exclude-caches", "--exclude-from", "bd metrics off",
                      "--exclude=./.dolt", "--exclude=./city/.dolt ", "--exclude=./city/.beads/dolt ",
                      "--exclude=./city/.beads "):
            self.assertNotIn(broad, REHEARSE)
        for forbidden in ("config.yaml", "proxy.secret", "branches", "issues.jsonl"):
            self.assertFalse(any(forbidden in e for e in excludes), excludes)
        for gate in ("set -u -o pipefail", "set -o pipefail", "bd migrate schema", "bd list",
                     "gc doctor", "previous image"):
            self.assertIn(gate, REHEARSE)

    def test_copy_excludes_only_derived_files(self):
        root = self.tree()
        proc, _ = self.rehearsal(tar_root=root)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok copied the factory's volumes", proc.stdout)
        self.assertNotIn("fail ", proc.stdout)
        excluded = [("home", ".beads/eventsData/evtq")]
        for exclude in self.WORK_EXCLUDED:
            rel = exclude[2:]
            if rel == "city/.dolt-backup":
                rel += "/payload"
            excluded.append(("work", rel))
        for volume, rel in excluded:
            self.assertFalse((root / "to" / volume / rel).exists(), rel)
        for volume, rel in self.PROTECTED:
            self.assertTrue((root / "to" / volume / rel).is_file(), rel)

    def test_rig_log_change_is_excluded_while_real_noms_change_fails(self):
        root = self.tree()
        rel = "openclaw-config/.beads/dolt/server.log"
        self.assertTrue((root / "from" / "work" / rel).is_file())
        proc, lines = self.rehearsal(tar_root=root, changing_noms="./" + rel)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok copied the factory's volumes", proc.stdout)
        self.assertNotIn("file changed as we read it", proc.stderr)
        self.assertIn("--exclude=./" + rel, "\n".join(lines))
        self.assertFalse((root / "to" / "work" / rel).exists())

        proc, lines = self.rehearsal(tar_root=root, changing_noms="./" + self.NOMS)
        self.assertEqual(proc.stdout, "fail cannot copy the factory's volumes\n")
        self.assertIn(f"tar: ./{self.NOMS}: file changed as we read it", proc.stderr)

    def test_real_noms_change_still_fails_the_copy(self):
        root = self.tree()
        proc, lines = self.rehearsal(tar_root=root, changing_noms="./" + self.NOMS)
        self.assertTrue((root / "from" / "work" / self.NOMS).is_file())
        self.assertEqual(len(self.copy_segments(lines)), 1)
        self.assertEqual(proc.stdout, "fail cannot copy the factory's volumes\n")
        self.assertNotIn("ok copied the factory's volumes", proc.stdout)
        self.assertNotIn("copy attempt", proc.stderr)
        self.assertIn("file changed as we read it", proc.stderr)
        traps = self.trap_lines(lines)
        self.assertEqual(len(traps), 1, traps)
        self.assertIn("doctor_done=1", traps[0])


class FailAttemptTest(unittest.TestCase):
    state = {"tag": "localhost/marble:test", "previous": "localhost/marble:old",
             "what": "tools", "commit": "abc123"}

    def fail_metadata(self, reason, transient):
        calls = []

        def fake_done(outcome, summary, metadata):
            calls.append((outcome, summary, metadata))
            raise StubbedDone(outcome, summary, metadata)

        with mock.patch.object(factory_upgrade.deploy, "git") as git, \
             mock.patch.object(factory_upgrade, "host") as host, \
             mock.patch.object(factory_upgrade, "done", side_effect=fake_done):
            with self.assertRaises(StubbedDone):
                factory_upgrade.fail_attempt(self.state, "the rehearsal failed", reason, transient)
        git.assert_not_called()  # no clone reset: the retry needs the commit
        host.assert_not_called()  # no podman rmi: the retry needs the image
        outcome, summary, metadata = calls[0]
        # run-step.py folds gc.outcome into the step's emitted metadata.
        return {"gc.outcome": outcome, **metadata}, summary

    def test_transient_attempt_emits_retry_metadata_and_keeps_image(self):
        metadata, summary = self.fail_metadata("doctor_read_failed", True)
        self.assertEqual({"gc.outcome", "gc.failure_class", "gc.failure_reason"},
                         {key for key in metadata if key.startswith("gc.")})
        self.assertEqual(metadata["gc.outcome"], "fail")
        self.assertEqual(metadata["gc.failure_class"], "transient")
        self.assertEqual(metadata["gc.failure_reason"], "doctor_read_failed")
        self.assertEqual(metadata["marble.result"], "failed")
        self.assertEqual(metadata["marble.image"], self.state["tag"])
        self.assertIn(self.state["tag"], summary)

    def test_hard_attempt_emits_hard_classification(self):
        metadata, _ = self.fail_metadata("push_failed", False)
        self.assertEqual(metadata["gc.outcome"], "fail")
        self.assertEqual(metadata["gc.failure_class"], "hard")
        self.assertEqual(metadata["gc.failure_reason"], "push_failed")
        self.assertEqual(metadata["marble.change"], "upgrade")
        self.assertEqual(metadata["marble.class"], "factory")
        self.assertEqual(metadata["marble.title"], f"factory image {self.state['tag']}")
        self.assertEqual(metadata["marble.image"], self.state["tag"])


class ClassifierTest(unittest.TestCase):
    def classify(self, *lines):
        return factory_upgrade.classify_rehearsal(list(lines), "new-image", "old-image")

    def test_transient_allowlist(self):
        cases = (
            ("the rehearsal took over 250 s", "rehearsal_timeout"),
            ("fail cannot copy the factory's volumes", "volume_copy_failed"),
            ("fail /health does not answer on new-image", "health_not_ready"),
            ("fail gc doctor could not read new checks", "doctor_read_failed"),
            ("fail gc doctor could not process new checks", "doctor_process_failed"),
            ("fail cannot compare gc doctor results", "doctor_compare_failed"),
        )
        for line, reason in cases:
            with self.subTest(line=line):
                self.assertEqual(self.classify(line), (reason, True))

    def test_hard_default(self):
        cases = (
            ("fail gc doctor: check-a,check-b", "doctor_regression"),
            ("fail cannot create doctor scratch directory", "scratch_dir_failed"),
            ("fail bd migrate schema", "schema_migration_failed"),
            ("fail the bead store does not read after the migration", "store_read_failed"),
            ("fail opencode's TUI has no --model", "opencode_flag_failed"),
            ("fail the previous image old-image does not run on the migrated copy: no rollback",
             "rollback_failed"),
            ("the push failed: rejected", "push_failed"),
            ("the live checkout did not fast-forward", "fast_forward_failed"),
            ("marble-upgrade@1.service did not start: denied", "upgrade_unit_start_failed"),
            ("exit 7", "rehearsal_failed"),
            ("missing rehearsal proof: ok copied the factory's volumes", "rehearsal_failed"),
        )
        for line, reason in cases:
            with self.subTest(line=line):
                self.assertEqual(self.classify(line), (reason, False))

    def test_real_doctor_regression_wins_over_a_transient_line(self):
        self.assertEqual(self.classify("fail gc doctor: check-a",
                                       "fail cannot copy the factory's volumes"),
                         ("doctor_regression", False))


class MainRehearsalClassificationTest(unittest.TestCase):
    state = {"tag": "localhost/marble:test", "previous": "localhost/marble:old",
             "what": "tools", "commit": "abc123"}

    def run_rehearsal(self, stdout, returncode=0):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        pass_dir = Path(temp.name)
        (pass_dir / "factory.json").write_text(json.dumps({**self.state, "worktree_bead": "factory/upgrade"}))
        worktree_dir = pass_dir / "worktrees"
        worktree_dir.mkdir()
        receipt_path = worktree_dir / "factory-upgrade.json"
        receipt = {key: "x" for key in factory_upgrade.wt.IDENTITY}
        receipt.update({"bead_id": "factory/upgrade", "repo": str(factory_upgrade.deploy.CLONE),
                        "path": str(pass_dir / "worktree"), "branch": "marble/upgrade"})
        receipt_path.write_text(json.dumps(receipt))
        calls = []

        def fake_done(outcome, summary, metadata):
            calls.append((outcome, summary, metadata))
            raise StubbedDone(outcome, summary, metadata)

        proc = SimpleNamespace(stdout=stdout.encode(), stderr=b"", returncode=returncode)
        with mock.patch.object(factory_upgrade, "PASS_DIR", pass_dir), \
             mock.patch.object(factory_upgrade.wt, "verify_identity"), \
             mock.patch.object(factory_upgrade.wt, "verify"), \
             mock.patch.object(factory_upgrade.deploy, "git", return_value=self.state["commit"]) as git, \
             mock.patch.object(factory_upgrade, "host", return_value=proc) as host, \
             mock.patch.object(factory_upgrade, "done", side_effect=fake_done):
            with self.assertRaises(StubbedDone):
                factory_upgrade.main()
        self.assertEqual(len(calls), 1, calls)
        return calls[0], git, host

    def test_transient_rehearsal_line_reaches_done_as_transient(self):
        (outcome, summary, metadata), git, host = self.run_rehearsal(
            "fail cannot copy the factory's volumes\n")
        self.assertEqual(outcome, "fail")
        self.assertEqual(metadata["gc.failure_class"], "transient")
        self.assertEqual(metadata["gc.failure_reason"], "volume_copy_failed")
        self.assertEqual(metadata["marble.result"], "failed")
        self.assertEqual(metadata["marble.image"], self.state["tag"])
        self.assertIn("cannot copy the factory's volumes", summary)
        self.assertEqual([call.args[0] for call in git.call_args_list], ["fetch", "rev-list"])
        self.assertEqual(host.call_count, 1)
        self.assertNotIn("podman rmi", host.call_args.args[0])

    def test_nonzero_exit_forces_hard_even_with_a_transient_line(self):
        (outcome, _, metadata), _, _ = self.run_rehearsal(
            "fail cannot copy the factory's volumes\n", returncode=1)
        self.assertEqual(outcome, "fail")
        self.assertEqual(metadata["gc.failure_class"], "hard")
        self.assertEqual(metadata["gc.failure_reason"], "rehearsal_failed")


class FormulaRetryTest(unittest.TestCase):
    def test_factory_upgrade_has_native_retry(self):
        text = FORMULA.read_text()
        block = text.split('[[steps]]\nid = "factory-upgrade"', 1)[1].split("[[steps]]", 1)[0]
        self.assertIn("[steps.retry]", block)
        self.assertRegex(block, r"max_attempts\s*=\s*3\b")
        self.assertRegex(block, r'on_exhausted\s*=\s*"hard_fail"')
        self.assertNotIn("[steps.on_complete]", block)


class PostPushFailureTest(unittest.TestCase):
    def run_main(self, ff_status, start_status):
        state = {"tag": "localhost/marble:test", "previous": "localhost/marble:old",
                 "what": "tools", "commit": "abc123"}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        pass_dir = Path(temp.name)
        (pass_dir / "factory.json").write_text(json.dumps({**state, "worktree_bead": "factory/upgrade"}))
        worktree_dir = pass_dir / "worktrees"
        worktree_dir.mkdir()
        receipt = {key: "x" for key in factory_upgrade.wt.IDENTITY}
        receipt.update({"bead_id": "factory/upgrade", "repo": str(factory_upgrade.deploy.CLONE),
                        "path": str(pass_dir / "worktree"), "branch": "marble/upgrade"})
        (worktree_dir / "factory-upgrade.json").write_text(json.dumps(receipt))
        calls = []

        def fake_done(outcome, summary, metadata):
            calls.append((outcome, summary, metadata))
            raise StubbedDone(outcome, summary, metadata)

        proof = [
            "ok copied the factory's volumes",
            f"ok /health answers on {state['tag']}",
            "ok bd migrate schema",
            "ok the bead store reads",
            *(f"ok opencode takes {flag}" for flag in factory_upgrade.TUI_FLAGS),
            "ok gc doctor fails no check that passes live",
            f"ok the previous image {state['previous']} runs on the migrated copy",
        ]
        results = [SimpleNamespace(stdout=("\n".join(proof) + "\n").encode(),
                                   stderr=b"", returncode=0),
                   SimpleNamespace(returncode=ff_status, stderr=b"ff failed")]
        if ff_status == 0:
            results.append(SimpleNamespace(returncode=start_status, stderr=b"unit denied"))
        hosts = []

        def fake_host(script, timeout=None):
            hosts.append(script)
            return results.pop(0)

        with mock.patch.object(factory_upgrade, "PASS_DIR", pass_dir), \
             mock.patch.object(factory_upgrade.wt, "verify_identity"), \
             mock.patch.object(factory_upgrade.wt, "verify"), \
             mock.patch.object(factory_upgrade.deploy, "git", return_value=state["commit"]) as git, \
             mock.patch.object(factory_upgrade.deploy, "live_claims", return_value=(set(), set())), \
             mock.patch.object(factory_upgrade.deploy, "notice"), \
             mock.patch.object(factory_upgrade, "host", side_effect=fake_host), \
             mock.patch.object(factory_upgrade.subprocess, "run",
                               return_value=SimpleNamespace(returncode=0, stderr="")), \
             mock.patch.object(factory_upgrade, "done", side_effect=fake_done):
            with self.assertRaises(StubbedDone):
                factory_upgrade.main()
        self.assertEqual(len(calls), 1, calls)
        return calls[0], hosts, [call.args for call in git.call_args_list]

    def test_fast_forward_failure_is_hard(self):
        (outcome, _, metadata), hosts, git_calls = self.run_main(ff_status=1, start_status=0)
        self.assertEqual(outcome, "fail")
        self.assertEqual(metadata["gc.failure_class"], "hard")
        self.assertEqual(metadata["gc.failure_reason"], "fast_forward_failed")
        self.assertNotIn("transient", str(metadata))
        self.assertFalse(any("podman rmi" in script for script in hosts))
        self.assertFalse(any(call and call[0] == "reset" for call in git_calls))

    def test_upgrade_unit_start_failure_is_hard(self):
        (outcome, _, metadata), hosts, git_calls = self.run_main(ff_status=0, start_status=1)
        self.assertEqual(outcome, "fail")
        self.assertEqual(metadata["gc.failure_class"], "hard")
        self.assertEqual(metadata["gc.failure_reason"], "upgrade_unit_start_failed")
        self.assertNotIn("transient", str(metadata))
        self.assertFalse(any("podman rmi" in script for script in hosts))
        self.assertFalse(any(call and call[0] == "reset" for call in git_calls))


if __name__ == "__main__":
    unittest.main()
