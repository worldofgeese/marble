#!/usr/bin/env python3
"""Tests for floating-update freshness. Every host, registry and GitHub call is
replayed from a recorded fixture; nothing here touches the network."""
import importlib.util
import io
import json
import shutil
import sys
import tarfile
import tempfile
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
        self.pass_dir = self.tmp / "passes" / "ma-test"
        self.pass_dir.mkdir(parents=True)
        self.clone = self.tmp / "clone"
        (self.clone / "marble").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patchers = [
            mock.patch.object(freshness, "PASS_DIR", self.pass_dir),
            mock.patch.object(freshness, "CLONE", self.clone),
            mock.patch.object(freshness, "build_units", lambda: []),
            mock.patch.object(freshness, "marble_tools", lambda: []),
            mock.patch.object(freshness._common, "PASS", "scratch"),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.autoupdate = []
        self.containers = []
        self.images = {}
        self.lookups = {}
        self.scripts = []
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
            return completed(tarbytes({}))
        if "skopeo inspect" in script:
            self.scripts.append(script)
            files = {}
            refs = [r for r in freshness.re.findall(r"'([^']+)'", script)
                    if r in self.lookups]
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
        self.report = json.loads((self.pass_dir / "freshness" / "freshness.json").read_text())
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
        self.assertEqual((f["source"], f["notes"], f["notes_urls"]), ("unknown", "unknown", []))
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


if __name__ == "__main__":
    unittest.main()
