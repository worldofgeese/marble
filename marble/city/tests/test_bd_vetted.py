"""factory-build.py moves bd only to a release the gc being built vets (pass gcg-515073)."""
import importlib.util
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
os.environ.setdefault("GC_SCRIPT_BEAD_METADATA_MARBLE_KIND", "post-update")
spec = importlib.util.spec_from_file_location("factory_build_bd", STEPS / "factory-build.py")
factory_build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory_build)

GC = "a" * 40
CONTAINERFILE = f"""ARG GC_COMMIT={GC}
ARG BD_VERSION=1.4.0
ARG BD_SHA256={"0" * 64}
RUN fetch bd.tgz "https://github.com/gastownhall/beads/releases/download/v${{BD_VERSION}}/beads_${{BD_VERSION}}_linux_amd64.tar.gz"
"""


def tools(*tags):
    return [{"tool": "bd", "current": "1.4.0", "skipped": [{"tag": t} for t in tags]}]


def fake_github(inventoried, down=False):
    def github(path):
        if "/contents/internal/bdflags/inventory/" in path:
            if down:
                raise OSError("network down")
            version = path.split("bd-", 1)[1].split(".json", 1)[0]
            if version in inventoried:
                return {"name": f"bd-{version}.json"}
            raise HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
        tag = path.rsplit("/", 1)[1]
        return {"assets": [{"name": f"beads_{tag[1:]}_linux_amd64.tar.gz", "digest": "sha256:" + "b" * 64}]}
    return github


class BdVetted(unittest.TestCase):
    def test_bd_waits_for_gc_to_vet_the_new_release(self):
        with patch.object(factory_build, "github", fake_github({"1.4.0"})):
            raised, notes = factory_build.bumps(CONTAINERFILE, tools("v1.4.1"))
        self.assertEqual(raised, [])
        self.assertTrue(any("bd 1.4.1: gc aaaaaaa has no inventory" in n for n in notes), notes)

    def test_bd_moves_to_the_newest_vetted_release(self):
        with patch.object(factory_build, "github", fake_github({"1.4.0", "1.4.1"})):
            raised, notes = factory_build.bumps(CONTAINERFILE, tools("v1.4.1", "v1.4.2"))
        self.assertEqual(raised, [("BD", "1.4.0", "1.4.1", "b" * 64)])
        self.assertTrue(any("bd 1.4.2" in n for n in notes), notes)

    def test_the_gc_being_built_decides(self):
        seen = []
        def github(path):
            seen.append(path)
            return fake_github({"1.4.1"})(path)
        with patch.object(factory_build, "github", github):
            factory_build.bumps(CONTAINERFILE, tools("v1.4.1"), gc_commit="c" * 40)
        self.assertTrue(any(p.endswith("?ref=" + "c" * 40) for p in seen), seen)

    def test_an_unreachable_api_holds_bd(self):
        with patch.object(factory_build, "github", fake_github(set(), down=True)):
            raised, notes = factory_build.bumps(CONTAINERFILE, tools("v1.4.1"))
        self.assertEqual(raised, [])
        self.assertTrue(any("cannot be asked" in n for n in notes), notes)


if __name__ == "__main__":
    unittest.main()
