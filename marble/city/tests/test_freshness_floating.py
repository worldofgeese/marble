#!/usr/bin/env python3
"""Tests for floating-update freshness. Every host, registry and GitHub call is
replayed from a recorded fixture; nothing here touches the network."""
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("freshness_floating", STEPS / "freshness.py")
freshness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(freshness)

PODMAN_MAP = '["quay.io/podman/stable"]\nsource = "github.com/podman-container-tools/podman"\n'
BLOB = ("https://github.com/podman-container-tools/image_build/blob/"
        "646b7f7f8d7a/podman/")


class DoneCalled(BaseException):
    """Stop main() when done() would exit, keeping every argument it got."""

    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome = outcome
        self.summary = summary
        self.metadata = metadata


def completed(stdout=b"", returncode=0, stderr=b""):
    return __import__("subprocess").CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def tarbytes(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def loop_args(script, var):
    """The words a host script loops over: `for <var> in <words>; do`."""
    line = next(l for l in script.splitlines() if l.startswith(f"for {var} in "))
    return shlex.split(line[len(f"for {var} in "):-len("; do")])


def bash_host(tmp):
    """A host() that runs the script in a real bash, with a skopeo that answers
    every lookup, so a test sees what the host shell makes of the script."""
    bin_dir = Path(tmp) / "bin"
    bin_dir.mkdir()
    skopeo = bin_dir / "skopeo"
    skopeo.write_text('#!/bin/sh\n[ "$1" = list-tags ] && echo \'{"Tags": ["1.2.4"]}\' '
                      '|| echo \'{"Digest": "sha256:5555", "Labels": {}}\'\n')
    skopeo.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin:{__import__('os').environ.get('PATH', '')}"}

    def run(script, timeout=180):
        return subprocess.run(["bash", "-c", script], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60, env=env)
    return run


def container(name, image, image_id):
    return {"Names": [name], "Image": image, "ImageID": image_id}


def local(image_id, repo, labels, digest):
    return {"Id": image_id, "Config": {"Labels": labels},
            "RepoDigests": [f"{repo}@{digest}"]}


def pending(unit, container_name, image):
    return {"Unit": unit, "ContainerName": container_name, "Image": image,
            "Policy": "registry", "Updated": "pending"}


class FloatingFreshness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.pass_dir = self.tmp / "passes" / "ma-test"
        self.pass_dir.mkdir(parents=True)
        self.clone = self.tmp / "clone"
        (self.clone / "marble").mkdir(parents=True)
        # holds.read fails loudly without Marble's Containerfile.
        (self.clone / "marble" / "Containerfile").write_text("FROM scratch\n")
        patchers = [
            mock.patch.object(freshness, "PASS_DIR", self.pass_dir),
            mock.patch.object(freshness, "CLONE", self.clone),
            mock.patch.object(freshness, "SRC", self.clone),
            mock.patch.object(freshness, "build_units", lambda: []),
            mock.patch.object(freshness, "marble_tools", lambda: []),
            mock.patch.object(freshness._common, "PASS", "scratch"),
            # The step's clock starts with each test, not when the suite imported it.
            mock.patch.object(freshness, "STARTED", time.time()),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.autoupdate = []
        self.containers = []
        self.images = {}
        self.lookups = {}
        self.tags = {}
        self.scripts = []
        self.timeouts = []
        self.inspect_answer = None
        github = mock.patch.object(freshness, "github", self.github)
        github.start()
        self.addCleanup(github.stop)
        self.report = None

    def github(self, path):
        repo = path.split("/repos/", 1)[1].split("/releases", 1)[0]
        fixture = FIXTURES / f"github_releases_{repo.replace('/', '_')}.json"
        return json.loads(fixture.read_text())

    def host(self, script, timeout=180):
        if "podman auto-update" in script:
            return completed(tarbytes({
                "autoupdate.json": json.dumps(self.autoupdate).encode(),
                "autoupdate.err": b"",
                "autoupdate.exit": b"0",
                "containers.json": json.dumps(self.containers).encode(),
                "images.json": json.dumps(list(self.images.values())).encode(),
            }))
        if "skopeo list-tags" in script:
            files = {}
            repos = [r for r in loop_args(script, "repo") if r in self.tags]
            for i, repo in enumerate(repos, start=1):
                files[f"{i}.repo"] = repo.encode()
                files[f"{i}.json"] = json.dumps({"Tags": self.tags[repo]}).encode()
            return completed(tarbytes(files))
        if "skopeo inspect" in script:
            self.scripts.append(script)
            self.timeouts.append(timeout)
            if self.inspect_answer is not None:
                return completed(self.inspect_answer)
            files = {}
            refs = [r for r in loop_args(script, "ref") if r in self.lookups]
            for i, ref in enumerate(refs, start=1):
                files[f"{i}.ref"] = ref.encode()
                answer = self.lookups[ref]
                if answer is None:
                    files[f"{i}.err"] = b"manifest unknown"
                else:
                    files[f"{i}.json"] = json.dumps(answer).encode()
            return completed(tarbytes(files))
        raise AssertionError(f"unexpected host script: {script[:80]}")

    def record(self, outcome, summary, metadata=None):
        path = self.pass_dir / "freshness" / "freshness.json"
        self.report = json.loads(path.read_text()) if path.exists() else None
        self.outcome, self.summary, self.metadata = outcome, summary, metadata
        raise DoneCalled(outcome, summary, metadata)

    def run_step(self, sources=""):
        (self.clone / "marble" / "sources.toml").write_text(sources)
        freshness.errors[:] = []
        self.report = None
        with mock.patch.object(freshness, "host", self.host), \
                mock.patch.object(freshness, "done", self.record):
            try:
                freshness.main()
            except DoneCalled:
                pass
        self.assertIsNotNone(self.report, "main did not report")
        return self.report

    def test_versions_from_labels_with_github_notes(self):
        """RFC: labels give both versions; GitHub gives the notes between them."""
        self.images["sha256:aaa"] = local(
            "sha256:aaa", "docker.io/felddy/foundryvtt",
            {"org.opencontainers.image.version": "14.370.1",
             "org.opencontainers.image.source": "https://github.com/felddy/foundryvtt-docker"},
            "sha256:1111")
        self.containers = [container("foundry", "docker.io/felddy/foundryvtt:latest", "sha256:aaa")]
        self.autoupdate = [pending("foundryvtt.service", "foundry", "docker.io/felddy/foundryvtt:latest")]
        self.lookups["docker.io/felddy/foundryvtt:latest"] = {
            "Digest": "sha256:beef",
            "Labels": {"org.opencontainers.image.version": "14.371.0",
                       "org.opencontainers.image.source": "https://github.com/felddy/foundryvtt-docker"}}
        report = self.run_step()

        floating = report["floating"]
        self.assertEqual(len(floating), 1)
        f = floating[0]
        self.assertEqual((f["unit"], f["image"], f["running"], f["candidate"], f["digest"]),
                         ("foundryvtt.service", "docker.io/felddy/foundryvtt:latest",
                          "14.370.1", "14.371.0", "sha256:beef"))
        self.assertEqual(f["running_digest"], "sha256:1111")
        self.assertEqual(f["source"], "github.com/felddy/foundryvtt-docker")
        self.assertEqual(f["notes"], "ok")
        self.assertEqual(f["notes_path"], "freshness/release-notes.md")
        self.assertEqual(f["notes_urls"],
                         ["https://github.com/felddy/foundryvtt-docker/releases/tag/v14.371.0"])
        notes = (self.pass_dir / "freshness" / "release-notes.md").read_text()
        self.assertIn("## github.com/felddy/foundryvtt-docker v14.371.0", notes)
        # the existing contract stays in place
        self.assertEqual(report["pending_digests"], self.autoupdate)
        self.assertEqual(self.metadata["marble.floating_updates"], 1)
        self.assertEqual(self.metadata["marble.floating_notes_unknown"], 0)

    def test_blob_source_resolved_through_the_map(self):
        """RFC: the podman image's .source is a build URL; sources.toml answers."""
        self.images["sha256:bbb"] = local(
            "sha256:bbb", "quay.io/podman/stable",
            {"org.opencontainers.image.version": "6.2.0",
             "org.opencontainers.image.source": BLOB}, "sha256:2222")
        self.containers = [container("podman", "quay.io/podman/stable:latest", "sha256:bbb")]
        self.autoupdate = [pending("podman-in-podman.service", "podman", "quay.io/podman/stable")]
        self.lookups["quay.io/podman/stable"] = {
            "Digest": "sha256:cafe",
            "Labels": {"org.opencontainers.image.version": "6.2.1",
                       "org.opencontainers.image.source": BLOB}}
        report = self.run_step(PODMAN_MAP)

        f = report["floating"][0]
        self.assertEqual((f["running"], f["candidate"], f["digest"]),
                         ("6.2.0", "6.2.1", "sha256:cafe"))
        self.assertEqual(f["source"], "github.com/podman-container-tools/podman")
        self.assertEqual(f["notes"], "ok")
        self.assertEqual(f["notes_urls"],
                         ["https://github.com/podman-container-tools/podman/releases/tag/v6.2.1"])

    def test_unknown_source_is_an_entry_not_a_failure(self):
        """RFC: an image with neither labels nor a map entry still gets an entry."""
        self.images["sha256:ccc"] = local("sha256:ccc", "ghcr.io/example/mystery", {}, "sha256:3333")
        self.containers = [container("mystery", "ghcr.io/example/mystery:latest", "sha256:ccc")]
        self.autoupdate = [pending("mystery.service", "mystery", "ghcr.io/example/mystery:latest")]
        self.lookups["ghcr.io/example/mystery:latest"] = {"Digest": "sha256:dddd", "Labels": {}}
        report = self.run_step()

        f = report["floating"][0]
        self.assertEqual((f["running"], f["candidate"], f["digest"]),
                         ("unknown", "unknown", "sha256:dddd"))
        self.assertEqual(f["source"], "unknown")
        self.assertEqual((f["notes"], f["notes_urls"]), ("unknown", []))
        self.assertRegex(f["checked"], r"^\d{4}-\d{2}-\d{2}T")
        self.assertEqual(self.metadata["marble.floating_notes_unknown"], 1)
        self.assertEqual(report["errors"], [])
        notes = (self.pass_dir / "freshness" / "release-notes.md").read_text()
        self.assertEqual(notes.strip(), "No skipped releases.")

    def test_candidate_lookup_is_cached_by_digest(self):
        """RFC: a retry of the step spends no second registry manifest read."""
        self.images["sha256:bbb"] = local(
            "sha256:bbb", "quay.io/podman/stable",
            {"org.opencontainers.image.version": "6.2.0",
             "org.opencontainers.image.source": BLOB}, "sha256:2222")
        self.containers = [container("podman", "quay.io/podman/stable:latest", "sha256:bbb")]
        self.autoupdate = [pending("podman-in-podman.service", "podman", "quay.io/podman/stable")]
        self.lookups["quay.io/podman/stable"] = {
            "Digest": "sha256:cafe",
            "Labels": {"org.opencontainers.image.version": "6.2.1",
                       "org.opencontainers.image.source": BLOB}}
        first = self.run_step(PODMAN_MAP)
        second = self.run_step(PODMAN_MAP)

        self.assertEqual(len(self.scripts), 1)
        self.assertEqual(second["floating"], first["floating"])
        self.assertEqual(second["floating"][0]["digest"], "sha256:cafe")
        cache = json.loads((self.pass_dir / "freshness" / "image-cache.json").read_text())
        self.assertEqual(second["floating"][0]["checked"],
                         cache["refs"]["quay.io/podman/stable"]["checked"])

    def test_version_falls_back_to_a_versioned_tag(self):
        """RFC: no label, no map; a tag carrying a version is the version."""
        self.images["sha256:eee"] = local("sha256:eee", "docker.io/example/tool", {}, "sha256:4444")
        self.containers = [container("tool", "docker.io/example/tool:1.2.3", "sha256:eee")]
        self.autoupdate = [pending("tool.service", "tool", "docker.io/example/tool:1.2.3")]
        self.lookups["docker.io/example/tool:1.2.3"] = {"Digest": "sha256:eeee", "Labels": {}}
        report = self.run_step()

        f = report["floating"][0]
        self.assertEqual((f["running"], f["candidate"]), ("1.2.3", "1.2.3"))
        self.assertEqual(f["notes"], "unknown")

    def test_a_hostile_ref_reaches_the_host_shell_literally(self):
        """A ref from a model-authored Image= line with a quote and $(...) is
        looked up as written and runs nothing on the host (832c.6.8)."""
        marker = self.tmp / "pwned"
        hostile = f"docker.io/example/it's'$(touch {marker})'`touch {marker}`:latest"
        with mock.patch.object(freshness, "host", bash_host(self.tmp)):
            out = freshness.inspect_candidates([hostile, "docker.io/example/tool:1.2.3"])
        self.assertFalse(marker.exists(), "the host shell ran a command from the ref")
        self.assertEqual(sorted(out), sorted([hostile, "docker.io/example/tool:1.2.3"]))

    def test_a_hostile_repo_reaches_the_tag_listing_literally(self):
        """The tag listing quotes repositories the same way."""
        marker = self.tmp / "pwned"
        image = f"docker.io/example/to'$(touch {marker})'ol:1.2.3"
        self.images["sha256:abc"] = local("sha256:abc", "docker.io/example/tool", {}, "sha256:1111")
        self.containers = [container("tool", image, "sha256:abc")]
        real = bash_host(self.tmp)
        fake = self.host

        def host(script, timeout=180):
            return real(script, timeout) if "skopeo list-tags" in script else fake(script, timeout)
        self.host = host
        report = self.run_step()
        self.assertFalse(marker.exists(), "the host shell ran a command from the repo")
        self.assertEqual(report["exact_tags"][0]["latest"], "1.2.4")

    def test_exact_tags_use_the_policy_word_and_field(self):
        """A versioned tag is reported as an exact tag, with the action to take."""
        self.images["sha256:abc"] = local("sha256:abc", "docker.io/example/tool", {}, "sha256:1111")
        self.containers = [container("tool", "docker.io/example/tool:1.2.3", "sha256:abc")]
        self.tags["docker.io/example/tool"] = ["1.2.3", "1.2.4"]
        report = self.run_step()

        self.assertEqual([t["image"] for t in report["exact_tags"]],
                         ["docker.io/example/tool:1.2.3"])
        self.assertEqual(report["exact_tags"][0]["latest"], "1.2.4")
        self.assertNotIn("pinned", json.dumps(report).lower())
        self.assertNotIn("Pinned", self.summary)
        self.assertIn("Exact tags: 1 of 1 have newer releases", self.summary)
        self.assertIn("Move each to a floating tag or record a hold", self.summary)

    def test_changelog_substitutes_for_a_releases_feed(self):
        """RFC: a source map entry can name a changelog instead of a feed."""
        self.images["sha256:fff"] = local("sha256:fff", "docker.io/example/notes", {}, "sha256:5555")
        self.containers = [container("notes", "docker.io/example/notes:2.0.0", "sha256:fff")]
        self.autoupdate = [pending("notes.service", "notes", "docker.io/example/notes:2.0.0")]
        self.lookups["docker.io/example/notes:2.0.0"] = {"Digest": "sha256:ffff", "Labels": {}}
        sources = '["docker.io/example/notes"]\nchangelog = "https://example.test/CHANGELOG.md"\n'
        with mock.patch.object(freshness, "anonymous_text", lambda url: "2.0.0 fixed the thing"):
            report = self.run_step(sources)

        f = report["floating"][0]
        self.assertEqual(f["notes"], "changelog")
        self.assertEqual(f["notes_urls"], ["https://example.test/CHANGELOG.md"])
        self.assertIn("2.0.0 fixed the thing",
                      (self.pass_dir / "freshness" / "release-notes.md").read_text())

    def test_held_back_lookup_is_labelled_and_counted(self):
        """RFC: the allowance labels what it skips, and the metric counts it."""
        self.images["sha256:aaa"] = local(
            "sha256:aaa", "docker.io/example/one",
            {"org.opencontainers.image.version": "1.0.0"}, "sha256:1111")
        self.images["sha256:bbb"] = local(
            "sha256:bbb", "docker.io/example/two",
            {"org.opencontainers.image.version": "2.0.0"}, "sha256:2222")
        self.containers = [container("one", "docker.io/example/one:latest", "sha256:aaa"),
                           container("two", "docker.io/example/two:latest", "sha256:bbb")]
        self.autoupdate = [pending("one.service", "one", "docker.io/example/one:latest"),
                           pending("two.service", "two", "docker.io/example/two:latest")]
        self.lookups["docker.io/example/one:latest"] = {
            "Digest": "sha256:cccc",
            "Labels": {"org.opencontainers.image.version": "1.1.0"}}
        with mock.patch.object(freshness, "FLOATING_LOOKUP_MAX", 1):
            report = self.run_step()

        self.assertEqual(len(self.scripts), 1)
        held = [f for f in report["floating"] if f["notes"] == "held-back"]
        self.assertEqual([f["unit"] for f in held], ["two.service"])
        self.assertEqual((held[0]["candidate"], held[0]["digest"], held[0]["checked"]),
                         ("unknown", "unknown", "unknown"))
        self.assertEqual(held[0]["running"], "2.0.0")
        self.assertTrue(any("held back" in e for e in report["errors"]))
        self.assertEqual(self.metadata["marble.floating_notes_unknown"], 2)  # held + unknown
        self.assertIn("1 more have no notes", self.summary)

    def test_release_feed_error_is_unknown(self):
        """RFC: an API error degrades the entry to unknown, never to a crash."""
        self.images["sha256:aaa"] = local(
            "sha256:aaa", "docker.io/felddy/foundryvtt",
            {"org.opencontainers.image.version": "14.370.1",
             "org.opencontainers.image.source": "https://github.com/felddy/foundryvtt-docker"},
            "sha256:1111")
        self.containers = [container("foundry", "docker.io/felddy/foundryvtt:latest", "sha256:aaa")]
        self.autoupdate = [pending("foundryvtt.service", "foundry", "docker.io/felddy/foundryvtt:latest")]
        self.lookups["docker.io/felddy/foundryvtt:latest"] = {
            "Digest": "sha256:beef",
            "Labels": {"org.opencontainers.image.version": "14.371.0",
                       "org.opencontainers.image.source": "https://github.com/felddy/foundryvtt-docker"}}
        with mock.patch.object(freshness, "github",
                               mock.Mock(side_effect=freshness.URLError("boom"))):
            report = self.run_step()

        f = report["floating"][0]
        self.assertEqual((f["running"], f["candidate"]), ("14.370.1", "14.371.0"))
        self.assertEqual(f["notes"], "unknown")
        self.assertTrue(any("releases of felddy/foundryvtt-docker" in e
                            for e in report["errors"]))
        self.assertEqual(self.metadata["marble.floating_notes_unknown"], 1)

    def test_feed_without_a_release_in_range_is_none(self):
        """RFC: a feed that answers with nothing in range is none, not unknown."""
        self.images["sha256:aaa"] = local(
            "sha256:aaa", "docker.io/felddy/foundryvtt",
            {"org.opencontainers.image.version": "14.371.0",
             "org.opencontainers.image.source": "https://github.com/felddy/foundryvtt-docker"},
            "sha256:1111")
        self.containers = [container("foundry", "docker.io/felddy/foundryvtt:latest", "sha256:aaa")]
        self.autoupdate = [pending("foundryvtt.service", "foundry", "docker.io/felddy/foundryvtt:latest")]
        self.lookups["docker.io/felddy/foundryvtt:latest"] = {
            "Digest": "sha256:beef",
            "Labels": {"org.opencontainers.image.version": "14.371.0",
                       "org.opencontainers.image.source": "https://github.com/felddy/foundryvtt-docker"}}
        report = self.run_step()

        self.assertEqual(report["floating"][0]["notes"], "none")
        self.assertEqual(self.metadata["marble.floating_notes_unknown"], 0)

    def test_forgejo_releases_url_is_exact(self):
        """The Forgejo feed URL is hand-built: assert it, not the script text."""
        urls = []

        def answer(url):
            urls.append(url)
            return [{"tag_name": "v2.0.0", "name": "2.0.0", "draft": False,
                     "prerelease": False, "published_at": "2026-01-02T00:00:00Z",
                     "html_url": "https://forgejo.example/owner/repo/releases/2.0.0",
                     "body": "notes"}]

        with mock.patch.object(freshness, "anonymous_json", answer):
            out = freshness.forgejo_releases("https://forgejo.example/owner/repo", "1.0.0")

        self.assertEqual(urls, ["https://forgejo.example/api/v1/repos/owner/repo/releases?limit=50"])
        self.assertEqual([r["tag"] for r in out], ["v2.0.0"])

    def test_codeberg_releases_url_is_exact(self):
        """The Codeberg feed URL is hand-built: assert it, not the script text."""
        urls = []

        def answer(url):
            urls.append(url)
            return [{"tag_name": "v2.0.0", "name": "2.0.0", "draft": False,
                     "prerelease": False, "published_at": None,
                     "html_url": "https://codeberg.org/owner/repo/releases/2.0.0",
                     "body": "notes"}]

        with mock.patch.object(freshness, "anonymous_json", answer):
            out = freshness.codeberg_releases("owner/repo", "1.0.0")

        self.assertEqual(urls, ["https://codeberg.org/api/v1/repos/owner/repo/releases?limit=50"])
        self.assertEqual(out[0]["repo"], "codeberg.org/owner/repo")

    def test_bad_sources_entry_warns_instead_of_crashing(self):
        """A string where sources.toml wants a table is a warning, not a crash."""
        self.images["sha256:ddd"] = local(
            "sha256:ddd", "docker.io/example/x",
            {"org.opencontainers.image.version": "1.0.0"}, "sha256:4444")
        self.containers = [container("x", "docker.io/example/x:latest", "sha256:ddd")]
        self.autoupdate = [pending("x.service", "x", "docker.io/example/x:latest")]
        self.lookups["docker.io/example/x:latest"] = {"Digest": "sha256:5555", "Labels": {}}
        report = self.run_step('"docker.io/example/x" = "github.com/example/x"\n')

        self.assertEqual(report["floating"][0]["source"], "unknown")
        self.assertTrue(any("[docker.io/example/x] is not a table" in e
                            for e in report["errors"]))
        # the helpers also tolerate a string entry handed to them directly
        self.assertEqual(freshness.version_of(
            {"org.opencontainers.image.version": "2.0"}, "x:latest", "oops"), "2.0")
        self.assertIsNone(freshness.source_of("x:latest", {}, "oops"))

    def test_unreadable_inspect_answer_is_an_unknown_entry(self):
        """A tar that is not a tar is an error entry, not the end of the step."""
        self.images["sha256:eee"] = local(
            "sha256:eee", "docker.io/example/tool",
            {"org.opencontainers.image.version": "1.0.0"}, "sha256:4444")
        self.containers = [container("tool", "docker.io/example/tool:latest", "sha256:eee")]
        self.autoupdate = [pending("tool.service", "tool", "docker.io/example/tool:latest")]
        self.inspect_answer = b"this is not a tar archive"
        report = self.run_step()

        f = report["floating"][0]
        self.assertEqual((f["running"], f["candidate"]), ("1.0.0", "unknown"))
        self.assertTrue(any("not a readable archive" in e for e in report["errors"]))
        self.assertEqual(report["pending_digests"], self.autoupdate)

    def test_unreadable_gather_answer_fails_cleanly(self):
        """An unreadable host answer is a clean fail, not an uncaught exception."""
        with mock.patch.object(freshness, "host",
                               lambda script, timeout=180: completed(b"not a tar")), \
                mock.patch.object(freshness, "done", self.record):
            try:
                freshness.main()
            except DoneCalled:
                pass

        self.assertEqual(self.outcome, "fail")
        self.assertIn("no readable container list", self.summary)
        self.assertIn("not a readable archive", self.summary)

    def test_two_units_on_one_image_share_one_lookup(self):
        """One image, two units: one manifest read, two entries."""
        label = {"org.opencontainers.image.version": "14.370.1",
                 "org.opencontainers.image.source": "https://github.com/felddy/foundryvtt-docker"}
        self.images["sha256:aaa"] = local("sha256:aaa", "docker.io/felddy/foundryvtt", label, "sha256:1111")
        self.images["sha256:bbb"] = local("sha256:bbb", "docker.io/felddy/foundryvtt", label, "sha256:2222")
        self.containers = [
            container("foundry", "docker.io/felddy/foundryvtt:latest", "sha256:aaa"),
            container("foundry-worker", "docker.io/felddy/foundryvtt:latest", "sha256:bbb")]
        self.autoupdate = [
            pending("foundryvtt.service", "foundry", "docker.io/felddy/foundryvtt:latest"),
            pending("foundryvtt-worker.service", "foundry-worker",
                    "docker.io/felddy/foundryvtt:latest")]
        self.lookups["docker.io/felddy/foundryvtt:latest"] = {
            "Digest": "sha256:beef", "Labels": dict(label, **{
                "org.opencontainers.image.version": "14.371.0"})}
        report = self.run_step()

        self.assertEqual(len(self.scripts), 1)
        self.assertEqual([f["unit"] for f in report["floating"]],
                         ["foundryvtt-worker.service", "foundryvtt.service"])
        self.assertEqual({f["candidate"] for f in report["floating"]}, {"14.371.0"})
        self.assertEqual(len(report["pending_digests"]), 2)

    def test_expired_cache_entry_is_refreshed(self):
        """A cache entry past the TTL is a lookup again, not the candidate."""
        self.images["sha256:eee"] = local(
            "sha256:eee", "docker.io/example/tool",
            {"org.opencontainers.image.version": "1.0.0"}, "sha256:4444")
        self.containers = [container("tool", "docker.io/example/tool:latest", "sha256:eee")]
        self.autoupdate = [pending("tool.service", "tool", "docker.io/example/tool:latest")]
        self.lookups["docker.io/example/tool:latest"] = {"Digest": "sha256:5555", "Labels": {}}
        self.run_step()
        self.assertEqual(len(self.scripts), 1)

        cache_path = self.pass_dir / "freshness" / "image-cache.json"
        cache = json.loads(cache_path.read_text())
        self.assertNotEqual(cache["refs"]["docker.io/example/tool:latest"]["checked"],
                            "2019-12-31T00:00:00Z")
        cache["refs"]["docker.io/example/tool:latest"]["checked"] = "2019-12-31T00:00:00Z"
        cache_path.write_text(json.dumps(cache))

        report = self.run_step()
        self.assertEqual(len(self.scripts), 2)
        self.assertNotEqual(report["floating"][0]["checked"], "2019-12-31T00:00:00Z")

    def test_inspect_argv_and_timeout_are_exact(self):
        """The skopeo read is asserted as an argv, and the call is bounded."""
        self.images["sha256:eee"] = local("sha256:eee", "docker.io/example/tool", {}, "sha256:4444")
        self.containers = [container("tool", "docker.io/example/tool:1.2.3", "sha256:eee")]
        self.autoupdate = [pending("tool.service", "tool", "docker.io/example/tool:1.2.3")]
        self.lookups["docker.io/example/tool:1.2.3"] = {"Digest": "sha256:5555", "Labels": {}}
        self.run_step()

        script = self.scripts[0]
        self.assertEqual(loop_args(script, "ref"), ["docker.io/example/tool:1.2.3"])
        self.assertIn('  (timeout 10 skopeo inspect --no-tags "docker://$ref" </dev/null', script)
        self.assertEqual(self.timeouts, [75])

        seen = []

        def answer(script, timeout=180):
            seen.append(timeout)
            return completed(tarbytes({}))

        with mock.patch.object(freshness, "host", answer):
            freshness.inspect_candidates([f"docker.io/example/tool{i}:latest" for i in range(20)])
        self.assertEqual(seen, [90])

    def test_real_podman_dry_run_fixture_parses(self):
        """The recorded `podman auto-update --dry-run` keeps its field names."""
        data = json.loads((FIXTURES / "podman_auto_update.json").read_text())
        self.assertTrue(data)
        self.assertLessEqual({u["Updated"] for u in data}, {"pending", "false", "failed"})
        units = [u for u in data if u.get("Updated") == "pending"]
        self.assertTrue(units, "the recording holds no pending update")
        for u in units:
            self.assertEqual(u["Policy"], "registry")
            self.assertTrue(u["Unit"] and u["ContainerName"] and u["Image"])

        self.autoupdate = units
        for u in units:
            self.lookups[u["Image"]] = {"Digest": "sha256:feed", "Labels": {}}
        report = self.run_step()
        self.assertEqual(sorted(f["unit"] for f in report["floating"]),
                         sorted(u["Unit"] for u in units))
        self.assertEqual(len(report["pending_digests"]), len(units))


    def test_digest_pinned_image_not_treated_as_exact_tag(self):
        """A digest-pinned image (repo@sha256:...) has no version tag and must not
        be passed to skopeo list-tags with '@sha256' in the repo name."""
        ref = "docker.io/library/alpine@sha256:0f49f331d9212aff11b932863be4eb01cdf962969aa86dab7d1ee21ac6f5f52b"
        self.assertEqual(freshness.split_ref(ref), ("docker.io/library/alpine", "latest"))
        self.assertEqual(freshness.split_ref("docker.io/library/alpine:3.20@sha256:abcd"),
                         ("docker.io/library/alpine", "3.20"))
        self.assertIsNone(freshness.version_of({}, ref))
        self.containers = [{"Names": ["plmail-hydroxide"], "Image": ref, "ImageID": "id-alpine"}]
        self.images = {"id-alpine": {"Id": "id-alpine", "Config": {"Labels": {}}}}
        self.autoupdate = [{"Unit": "app.service", "ContainerName": "app", "Updated": "false", "Policy": "registry", "Image": "ghcr.io/ex/app:latest"}]
        report = self.run_step()
        self.assertEqual(report["exact_tags"], [])
        self.assertEqual(report["errors"], [])

    # Dry-run failures (home-manager-832c.29). The gateway case is the one of
    # pass gcg-195194: exit 125, one stderr line, one failed entry.
    GATEWAY = {"Unit": "openclaw-gateway.service", "ContainerName": "openclaw-gateway",
               "ContainerID": "e819f4b10672327919e8f7860b3ab0599d07a6fc8022b4b535d60597f6bfb60b",
               "Image": "localhost/openclaw-docker-openclaw-gateway:latest",
               "Policy": "local", "Updated": "failed"}
    GATEWAY_ERR = (b"Error: checking image updates for container e819f4b10672327919e8f786"
                   b"0b3ab0599d07a6fc8022b4b535d60597f6bfb60b: localhost/openclaw-docker-"
                   b"openclaw-gateway:latest: image not known\n")

    def dry_runs(self, *answers):
        """A host whose dry-runs answer in turn with (entries, exit, stderr). An
        answer that is an exception is raised; a CompletedProcess is returned."""
        answers = list(answers)
        self.dry_run_timeouts = []
        self.dry_run_scripts = []
        fake = self.host

        def host(script, timeout=180):
            if "podman auto-update" not in script:
                return fake(script, timeout)
            self.dry_run_timeouts.append(timeout)
            self.dry_run_scripts.append(script)
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, subprocess.CompletedProcess):
                return answer
            entries, code, err = answer
            files = {"autoupdate.json": json.dumps(entries).encode(),
                     "autoupdate.err": err, "autoupdate.exit": code.encode()}
            if "podman ps" in script:
                files["containers.json"] = json.dumps(self.containers).encode()
                files["images.json"] = json.dumps(list(self.images.values())).encode()
            return completed(tarbytes(files))
        self.host = host
        self.answers = answers

    def test_one_failing_container_is_one_lookup_failure(self):
        """Exit, stderr line and failed entry name one unit: it counts once."""
        entry = dict(self.GATEWAY, Policy="registry",
                     Image="docker.io/example/gateway:latest")
        err = (b"Error: checking image updates for container e819f4b10672327919e8f786"
               b"0b3ab0599d07a6fc8022b4b535d60597f6bfb60b: docker.io/example/gateway:latest:"
               b" manifest unknown\n")
        self.dry_runs(([entry], "125", err), ([entry], "125", err))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("openclaw-gateway.service", report["errors"][0])
        self.assertEqual(report["autoupdate_exits"], ["125", "125"])

    def test_a_local_image_that_is_not_known_is_a_warning(self):
        """A local-policy image with no tag is its build unit's, not a lookup
        failure, and a run with only warnings is not retried."""
        self.dry_runs(([self.GATEWAY], "125", self.GATEWAY_ERR))
        report = self.run_step()

        self.assertEqual(len(self.dry_run_timeouts), 1)
        self.assertEqual(report["autoupdate_exits"], ["125"])
        self.assertEqual(report["local_missing"], {"openclaw-gateway.service": "scratch"})

        self.assertEqual(self.outcome, "pass")
        self.assertEqual(self.metadata["marble.freshness_errors"], 0)
        self.assertEqual(self.metadata["marble.freshness_warnings"], 1)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["warnings"]), 1)
        self.assertIn("openclaw-gateway.service", report["warnings"][0])
        self.assertIn("build unit will make the image again", report["warnings"][0])
        self.assertNotIn("lookups failed", self.summary)
        self.assertIn("1 warnings: openclaw-gateway.service", self.summary)

    def test_a_registry_image_that_is_not_known_still_counts(self):
        """Under registry policy the same error is a lookup failure."""
        entry = dict(self.GATEWAY, Policy="registry")
        self.dry_runs(([entry], "125", self.GATEWAY_ERR), ([entry], "125", self.GATEWAY_ERR))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertEqual(report["warnings"], [])

    def test_a_failure_that_names_no_unit_counts_once(self):
        """A failed command that names no container is one failure."""
        ok = {"Unit": "a.service", "ContainerName": "a", "Image": "docker.io/x/a:latest",
              "Policy": "registry", "Updated": "false"}
        self.dry_runs(([ok], "1", b"Error: one\nError: two\n"))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertIn("failed (exit 1): Error: one; Error: two", report["errors"][0])
        self.assertEqual(report["autoupdate_exits"], ["1"])

    def test_a_failing_unit_that_no_line_names_counts_once(self):
        """A failed entry and a stderr line that does not name it are one failure."""
        entry = dict(self.GATEWAY, Policy="registry", ContainerID="", Image="docker.io/x/g:latest")
        self.dry_runs(([entry], "125", b"Error: registry said no\n"),
                      ([entry], "125", b"Error: registry said no\n"))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertIn("registry said no", report["errors"][0])

    def test_a_local_warning_and_an_error_that_names_no_unit_is_one_failure(self):
        """The warning does not hide a command error that names no unit."""
        err = self.GATEWAY_ERR + b"Error: something else broke\n"
        self.dry_runs(([self.GATEWAY], "125", err), ([self.GATEWAY], "125", err))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertEqual(self.metadata["marble.freshness_warnings"], 1)
        self.assertIn("failed (exit 125): Error: something else broke", report["errors"][0])
        self.assertNotIn("image not known", report["errors"][0])

    def test_exit_125_then_a_clean_retry_gives_0_errors(self):
        """Exit 125 is retried once; a clean retry leaves nothing failed."""
        ok = {"Unit": "a.service", "ContainerName": "a", "Image": "docker.io/x/a:latest",
              "Policy": "registry", "Updated": "false"}
        self.dry_runs(([], "125", b"Error: something passing\n"), ([ok], "0", b""))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 0)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["autoupdate_exits"], ["125", "0"])
        self.assertEqual(self.answers, [])

    def test_the_retry_fits_inside_the_step_deadline(self):
        """The retry's limit leaves the reserve before the deadline, and a
        deadline too close skips it."""
        ok = {"Unit": "a.service", "ContainerName": "a", "Image": "docker.io/x/a:latest",
              "Policy": "registry", "Updated": "false"}
        with mock.patch.object(freshness._common, "DEADLINE", __import__("time").time() + 150):
            self.dry_runs(([], "125", b"Error: x\n"), ([ok], "0", b""))
            self.run_step()
        retry = self.dry_run_timeouts[1]
        self.assertLessEqual(retry, 150 - freshness.AFTER_RETRY_RESERVE)
        self.assertGreaterEqual(retry, freshness.RETRY_MIN_SECONDS)
        # The ssh call outlasts the dry-run, its kill grace and the overhead.
        limit = int(self.dry_run_scripts[1].split("timeout -k 5 ", 1)[1].split()[0])
        self.assertEqual(retry, limit + 5 + freshness.HOST_OVERHEAD)

        with mock.patch.object(freshness._common, "DEADLINE", __import__("time").time() + 100):
            self.dry_runs(([], "125", b"Error: x\n"), ([ok], "0", b""))
            report = self.run_step()
        self.assertEqual(len(self.dry_run_timeouts), 1)
        self.assertEqual(report["autoupdate_exits"], ["125", "skipped: deadline"])
        self.assertEqual(self.metadata["marble.freshness_errors"], 1)

    # Review of ad075be (home-manager-832c.29): retry, counts and escalation.
    OK = {"Unit": "a.service", "ContainerName": "a", "Image": "docker.io/x/a:latest",
          "Policy": "registry", "Updated": "false"}

    def failed(self, unit, image, cid="", policy="registry"):
        return {"Unit": unit, "ContainerName": unit.split(".")[0], "ContainerID": cid,
                "Image": image, "Policy": policy, "Updated": "failed"}

    def test_a_rate_limited_dry_run_is_not_retried(self):
        """A retry after toomanyrequests or 429 only spends more of the allowance."""
        entry = self.failed("g.service", "docker.io/x/g:latest")
        for err in (b"Error: docker.io/x/g:latest: toomanyrequests: slow down\n",
                    b"Error: docker.io/x/g:latest: 429 Too Many Requests\n",
                    b"Error: docker.io/x/g:latest: you have reached your pull rate limit\n"):
            self.dry_runs(([entry], "125", err), ([self.OK], "0", b""))
            report = self.run_step()
            self.assertEqual(len(self.dry_run_timeouts), 1, err)
            self.assertEqual(report["autoupdate_exits"], ["125"])
            self.assertEqual(self.metadata["marble.freshness_errors"], 1)

    def test_a_retried_pass_spends_two_gathers_of_the_allowance(self):
        """The lookup cap counts the dry-runs the pass really made."""
        self.assertEqual(freshness.floating_lookup_cap(30, 0), 12)
        self.assertEqual(freshness.floating_lookup_cap(30, 0, gathers=2), 0)
        self.assertEqual(freshness.floating_lookup_cap(20, 5), 17)
        self.assertEqual(freshness.floating_lookup_cap(20, 5, gathers=2), 7)
        seen = []
        real = freshness.floating_lookup_cap

        def cap(*args):
            seen.append(args)
            return real(*args)
        p = pending("p.service", "p", "docker.io/x/p:latest")
        with mock.patch.object(freshness, "floating_lookup_cap", cap):
            self.dry_runs(([], "125", b"Error: x\n"), ([p], "0", b""))
            self.run_step()
            self.dry_runs(([p], "0", b""))
            self.run_step()
            self.dry_runs(([], "125", b"Error: x\n"), ([p], "0", b""))
            with mock.patch.object(freshness._common, "DEADLINE", time.time() + 100):
                self.run_step()
        self.assertEqual([a[2] for a in seen], [2, 1, 1])

    def test_a_retry_that_times_out_keeps_the_first_answer(self):
        """The retry's TimeoutExpired is an error, not a crash of the step."""
        entry = self.failed("g.service", "docker.io/x/g:latest")
        self.dry_runs(([entry], "125", b"Error: docker.io/x/g:latest: manifest unknown\n"),
                      subprocess.TimeoutExpired("ssh", 60))
        report = self.run_step()

        self.assertEqual(self.outcome, "pass")
        self.assertEqual(report["autoupdate_exits"], ["125", "timed out"])
        self.assertEqual(report["failed_checks"], [entry])
        self.assertEqual(len(report["errors"]), 2)
        self.assertIn("g.service: Error: docker.io/x/g:latest: manifest unknown", report["errors"])
        self.assertTrue(any("retry timed out" in e for e in report["errors"]))
        self.assertEqual(report["autoupdate_first_err"],
                         ["Error: docker.io/x/g:latest: manifest unknown"])

    def test_a_retry_whose_ssh_fails_keeps_the_first_answer(self):
        """An ssh failure of the retry is its own error, and says so in the
        exits, even when some output came back."""
        entry = self.failed("g.service", "docker.io/x/g:latest")
        self.dry_runs(([entry], "125", b"Error: docker.io/x/g:latest: manifest unknown\n"),
                      completed(stdout=tarbytes({"autoupdate.json": b"[]", "autoupdate.err": b"",
                                                 "autoupdate.exit": b"0"}),
                                returncode=255, stderr=b"ssh: connection refused"))
        report = self.run_step()

        self.assertEqual(report["autoupdate_exits"], ["125", "failed: ssh exit 255"])
        self.assertEqual(report["failed_checks"], [entry])
        self.assertTrue(any("retry failed (ssh exit 255): ssh: connection refused" in e
                            for e in report["errors"]))
        self.assertEqual(self.metadata["marble.freshness_errors"], 2)

    def test_a_retry_with_an_unreadable_answer_keeps_the_first_answer(self):
        entry = self.failed("g.service", "docker.io/x/g:latest")
        self.dry_runs(([entry], "125", b"Error: docker.io/x/g:latest: manifest unknown\n"),
                      completed(stdout=b"not a tar"))
        report = self.run_step()

        self.assertEqual(report["autoupdate_exits"], ["125", "failed: unreadable answer"])
        self.assertEqual(report["failed_checks"], [entry])
        self.assertTrue(any("the dry-run retry" in e for e in report["errors"]))

    def test_a_retry_with_no_entries_keeps_the_first_answer(self):
        """An empty retry does not throw away the first run's units."""
        entry = self.failed("g.service", "docker.io/x/g:latest")
        p = pending("p.service", "p", "docker.io/x/p:latest")
        self.dry_runs(([entry, p], "125", b"Error: docker.io/x/g:latest: manifest unknown\n"),
                      ([], "125", b"Error: worse\n"))
        report = self.run_step()

        self.assertEqual(report["autoupdate_exits"], ["125", "125"])
        self.assertEqual(report["failed_checks"], [entry])
        self.assertEqual([u["Unit"] for u in report["pending_digests"]], ["p.service"])
        self.assertEqual(report["errors"][0], "g.service: Error: docker.io/x/g:latest: manifest unknown")

    def test_exit_124_with_no_entries_says_it_ran_out_of_time(self):
        self.dry_runs(([], "124", b""))
        report = self.run_step()

        self.assertEqual(report["errors"], ["podman auto-update --dry-run gave no answer within 150 s"])
        self.assertEqual(report["autoupdate_exits"], ["124"])
        out, _ = freshness.autoupdate_problems([], "124", [], 45)
        self.assertEqual(out, ["podman auto-update --dry-run gave no answer within 45 s"])

    def test_a_registry_failure_does_not_hide_an_error_that_names_no_unit(self):
        """A line no failing unit took is one more failure, and is shown."""
        entry = self.failed("g.service", "docker.io/x/g:latest")
        err = b"Error: docker.io/x/g:latest: manifest unknown\nError: something else\n"
        self.dry_runs(([entry], "125", err), ([entry], "125", err))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 2)
        self.assertEqual(report["errors"],
                         ["podman auto-update --dry-run failed (exit 125): Error: something else",
                          "g.service: Error: docker.io/x/g:latest: manifest unknown"])

    def test_a_warning_and_a_registry_failure_in_one_run(self):
        entry = self.failed("g.service", "docker.io/x/g:latest")
        err = self.GATEWAY_ERR + b"Error: docker.io/x/g:latest: manifest unknown\n"
        self.dry_runs(([self.GATEWAY, entry], "125", err), ([self.GATEWAY, entry], "125", err))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertEqual(self.metadata["marble.freshness_warnings"], 1)
        self.assertEqual(report["errors"], ["g.service: Error: docker.io/x/g:latest: manifest unknown"])
        self.assertIn("openclaw-gateway.service", report["warnings"][0])

    def test_two_failing_units_are_two_failures(self):
        a = self.failed("a.service", "docker.io/x/a:latest")
        b = self.failed("b.service", "docker.io/x/b:latest")
        err = b"Error: docker.io/x/a:latest: denied\nError: docker.io/x/b:latest: denied\n"
        self.dry_runs(([a, b], "125", err), ([a, b], "125", err))
        report = self.run_step()

        self.assertEqual(report["errors"], ["a.service: Error: docker.io/x/a:latest: denied",
                                            "b.service: Error: docker.io/x/b:latest: denied"])

    def test_failing_units_with_no_name_count_once_each(self):
        a = {"ContainerID": "aaaaaaaaaaaa1111", "Updated": "failed"}
        b = {"ContainerID": "bbbbbbbbbbbb2222", "Updated": "failed"}
        out, _ = freshness.autoupdate_problems(
            [a, b], "125", ["Error: aaaaaaaaaaaa: no", "Error: bbbbbbbbbbbb: no"])
        self.assertEqual(out, ["container aaaaaaaaaaaa: Error: aaaaaaaaaaaa: no",
                               "container bbbbbbbbbbbb: Error: bbbbbbbbbbbb: no"])

    def test_a_local_image_not_known_and_another_error_is_a_failure(self):
        """The warning does not hide a different error for the same container."""
        err = self.GATEWAY_ERR + b"Error: e819f4b10672: permission denied\n"
        self.dry_runs(([self.GATEWAY], "125", err), ([self.GATEWAY], "125", err))
        report = self.run_step()

        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertEqual(report["warnings"], [])
        self.assertIn("permission denied", report["errors"][0])
        self.assertTrue(report["errors"][0].startswith("openclaw-gateway.service: "))

    def test_an_image_is_named_only_as_a_whole_word(self):
        """docker.io/x/r:latest-alpine does not name docker.io/x/r:latest."""
        r = self.failed("r.service", "docker.io/x/r:latest")
        alpine = self.failed("alpine.service", "docker.io/x/r:latest-alpine")
        out, _ = freshness.autoupdate_problems(
            [r, alpine], "125", ["Error: docker.io/x/r:latest-alpine: denied"])
        self.assertEqual(out, ["r.service: its update check failed",
                               "alpine.service: Error: docker.io/x/r:latest-alpine: denied"])
        self.assertTrue(freshness.image_named('pulling "docker.io/x/r:latest"', "docker.io/x/r:latest"))
        self.assertFalse(freshness.image_named("ghcr.io/docker.io/x/r:latest", "docker.io/x/r:latest"))

    def test_a_line_names_a_unit_by_its_container_id_alone(self):
        gateway_err = ("Error: checking image updates for container e819f4b10672: "
                       "image not known")
        _out, missing = freshness.autoupdate_problems([self.GATEWAY], "125", [gateway_err])
        self.assertEqual(list(missing), ["openclaw-gateway.service"])

    def test_a_line_names_a_unit_by_its_image_alone(self):
        entry = dict(self.GATEWAY, ContainerID="")
        _out, missing = freshness.autoupdate_problems(
            [entry], "125", ["Error: localhost/openclaw-docker-openclaw-gateway:latest: image not known"])
        self.assertEqual(list(missing), ["openclaw-gateway.service"])

    def test_a_container_id_beats_a_shared_image(self):
        """Two containers on one image: a line with one's ID is only that one's."""
        image = "localhost/shared:latest"
        a = self.failed("a.service", image, cid="aaaaaaaaaaaa1111", policy="local")
        b = self.failed("b.service", image, cid="bbbbbbbbbbbb2222", policy="local")
        out, missing = freshness.autoupdate_problems([a, b], "125", [
            f"Error: container aaaaaaaaaaaa1111: {image}: image not known",
            f"Error: container bbbbbbbbbbbb2222: {image}: permission denied"])
        self.assertEqual(list(missing), ["a.service"])
        self.assertEqual(out, [f"b.service: Error: container bbbbbbbbbbbb2222: {image}: permission denied"])

    def write_pass(self, pass_id, data, age):
        path = self.pass_dir.parent / pass_id / "freshness" / "freshness.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(data))
        when = time.time() - age
        os.utime(path, (when, when))

    def test_a_local_image_missing_in_the_previous_pass_too_fails(self):
        """A missing local image is a warning once; the next pass counts it."""
        self.write_pass("gcg-1", {"local_missing": {"openclaw-gateway.service": "gcg-0"}}, 600)
        self.dry_runs(([self.GATEWAY], "125", self.GATEWAY_ERR))
        report = self.run_step()

        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["errors"], [
            "openclaw-gateway.service: its local image localhost/openclaw-docker-openclaw-gateway:latest"
            " has not been known since pass gcg-0; its build unit has not made it again"])
        self.assertEqual(self.metadata["marble.freshness_errors"], 1)
        self.assertEqual(report["local_missing"], {"openclaw-gateway.service": "gcg-0"})
        self.assertEqual(len(self.dry_run_timeouts), 1)

    def test_only_the_newest_earlier_pass_counts_for_a_missing_image(self):
        """An older pass that missed it, or this pass's own file, does not."""
        self.write_pass("gcg-old", {"local_missing": {"openclaw-gateway.service": "gcg-old"}}, 900)
        self.write_pass("gcg-new", {"local_missing": {}}, 300)
        (self.pass_dir / "freshness").mkdir()
        (self.pass_dir / "freshness" / "freshness.json").write_text(json.dumps(
            {"local_missing": {"openclaw-gateway.service": "ma-test"}}))
        self.dry_runs(([self.GATEWAY], "125", self.GATEWAY_ERR))
        report = self.run_step()

        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["warnings"]), 1)
        self.assertEqual(report["local_missing"], {"openclaw-gateway.service": "scratch"})

    def test_an_unreadable_previous_pass_leaves_a_warning(self):
        self.write_pass("gcg-1", {}, 600)
        (self.pass_dir.parent / "gcg-1" / "freshness" / "freshness.json").write_text("{")
        self.dry_runs(([self.GATEWAY], "125", self.GATEWAY_ERR))
        report = self.run_step()

        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["warnings"]), 1)

    def test_the_default_deadline_is_run_steps_limit_less_its_margin(self):
        """With no deadline set the step keeps to run-step.py's own limit."""
        text = (STEPS.parent / "run-step.py").read_text()
        timeout = int(re.search(r"^STEP_TIMEOUT = (\d+)", text, re.M).group(1))
        margin = int(re.search(r"^STEP_MARGIN = (\d+)", text, re.M).group(1))
        with mock.patch.object(freshness._common, "DEADLINE", None):
            self.assertEqual(freshness.step_deadline(), freshness.STARTED + timeout - margin)

    def test_a_host_call_that_runs_out_of_time_is_an_error_not_a_crash(self):
        """Tag lists and registry lookups that time out become errors."""
        self.containers = [container("db", "docker.io/library/postgres:16.1", "sha256:pg")]
        self.images = {"sha256:pg": local("sha256:pg", "docker.io/library/postgres", {}, "sha256:1")}
        self.autoupdate = [pending("p.service", "p", "docker.io/x/p:latest")]
        fake = self.host

        def host(script, timeout=180):
            if "skopeo" in script:
                raise subprocess.TimeoutExpired("ssh", timeout)
            return fake(script, timeout)
        self.host = host
        report = self.run_step()

        self.assertEqual(self.outcome, "pass")
        self.assertIn("the tag lists ran out of time", report["errors"])
        self.assertIn("the registry lookups ran out of time", report["errors"])

    def test_a_host_query_that_runs_out_of_time_fails_the_step(self):
        freshness.errors[:] = []

        def host(script, timeout=180):
            raise subprocess.TimeoutExpired("ssh", timeout)
        with mock.patch.object(freshness, "host", host), \
                mock.patch.object(freshness, "done", self.record):
            with self.assertRaises(DoneCalled):
                freshness.main()
        self.assertEqual(self.outcome, "fail")
        self.assertIn("ran out of time", self.summary)

    def test_marble_holds_is_the_number_of_holds(self):
        """A held-back floating lookup does not replace the holds count."""
        hold = {"unit": "opencode", "cap": "2", "reason": "upstream bug", "lift": "issue",
                "url": "https://example.test/issues/1", "lift_kind": "issue"}
        self.images["sha256:aaa"] = local("sha256:aaa", "docker.io/example/one", {}, "sha256:1111")
        self.images["sha256:bbb"] = local("sha256:bbb", "docker.io/example/two", {}, "sha256:2222")
        self.containers = [container("one", "docker.io/example/one:latest", "sha256:aaa"),
                           container("two", "docker.io/example/two:latest", "sha256:bbb")]
        self.autoupdate = [pending("one.service", "one", "docker.io/example/one:latest"),
                           pending("two.service", "two", "docker.io/example/two:latest")]
        with mock.patch.object(freshness.holds, "read", lambda units, repo, **kw: [dict(hold)]), \
                mock.patch.object(freshness.holds, "lookup_issues", lambda held: {}), \
                mock.patch.object(freshness, "FLOATING_LOOKUP_MAX", 0):
            self.run_step()

        self.assertIn("Holds: 1,", self.summary)
        self.assertIn("2 more have no notes", self.summary)
        self.assertEqual(self.metadata["marble.holds"], 1)


class SkillPinWithoutSource(unittest.TestCase):
    def test_a_pin_without_a_source_is_an_error_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            (src / "marble" / "city" / ".agents" / "skills" / "x").mkdir(parents=True)
            (src / "marble" / "Containerfile").write_text("FROM scratch\n")
            (src / "marble" / "city" / ".agents" / "skills" / "x" / "SKILL.md").write_text(
                '---\nmetadata:\n  version: "1.0.0"\n---\n')
            (src / "marble" / "city" / "skills-lock.json").write_text(json.dumps(
                {"skills": {"x": {"ref": "a" * 40}}}))
            errors = []
            with mock.patch.object(freshness, "SRC", src), mock.patch.object(freshness, "errors", errors), \
                    mock.patch.object(freshness, "skipped_releases") as releases:
                self.assertEqual(freshness.marble_tools(), [])
            releases.assert_not_called()
            self.assertEqual(errors, ["marble/city/skills-lock.json: the skill x names no source"])


if __name__ == "__main__":
    unittest.main()
