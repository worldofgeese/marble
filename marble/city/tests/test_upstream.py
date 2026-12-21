"""Filing upstream as worldofgeese (ticket #1112): search first, a minimal
example, the secret scan, a Telegram note with the link, and one path only."""
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
REPO = CITY.parents[1]
sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True
import upstream as up  # noqa: E402
from exitcodes import EX_CONFIG, EX_OK, EX_REFUSED, EX_TEMPFAIL  # noqa: E402

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
EXAMPLE = "$ gc ready --json --limit 0\nError: limit must be positive\n"
BODY = "`gc ready --limit 0` should list every bead, as `--help` says. It errors.\n\ngc 1.5.1, Linux."
SOURCE = "https://github.com/org/repo/blob/v1.5.1/cmd/ready.go#L40"


class Fake:
    """gh and gc as upstream.py calls them."""

    def __init__(self, items=(), fail=None):
        self.calls, self.items, self.fail = [], list(items), fail

    def __call__(self, *args, timeout=None):
        self.calls.append(args)
        if self.fail and args[0] == self.fail:
            raise RuntimeError(f"{self.fail} did not answer")
        if args[:2] == ("gh", "api"):
            return json.dumps({"items": self.items})
        if args[:3] == ("gh", "issue", "create"):
            self.posted = Path(args[args.index("--body-file") + 1]).read_text()
            return "https://github.com/org/repo/issues/42\n"
        if args[:3] == ("gh", "issue", "comment"):
            self.posted = Path(args[args.index("--body-file") + 1]).read_text()
            return "https://github.com/org/repo/issues/7#issuecomment-1\n"
        return ""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.tmp = tmp
        (tmp / "secrets").mkdir()
        (tmp / "state").mkdir()
        (tmp / "state" / "dominion-peers.json").write_text(json.dumps({"peers": [{"host": "zircon-box"}]}))
        (tmp / "fleet-map.json").write_text(json.dumps({"hosts": {"quartz-nas": {}}}))
        for name, value in (("STATE_DIR", tmp / "state"), ("LEDGER", tmp / "state" / "upstream.jsonl"),
                            ("SECRETS", tmp / "secrets"), ("FLEET_MAP", tmp / "fleet-map.json")):
            patcher = mock.patch.object(up, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        quiet = mock.patch("sys.stdout", new_callable=io.StringIO)
        self.out = quiet.start()
        self.addCleanup(quiet.stop)
        self.fake = Fake()
        patcher = mock.patch.object(up, "run", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text)
        return str(path)

    def main(self, *argv, now=NOW):
        return up.main(list(argv), now=now)

    def search(self, items=(), repo="org/repo", now=NOW):
        self.fake.items = list(items)
        return self.main("search", "--repo", repo, "--query", "ready limit zero", now=now)

    def file(self, body=BODY, example=EXAMPLE, title="gc ready --limit 0 errors", *extra, now=NOW,
             source=SOURCE):
        where = ("--source", source) if source is not None else ()
        return self.main("file", "--repo", "org/repo", "--title", title, "--body", self.write("b.md", body),
                         "--example", self.write("e.txt", example), *where, *extra, now=now)

    def ledger(self):
        return [json.loads(line) for line in up.LEDGER.read_text().splitlines()]


class SearchFirst(Base):
    def test_filing_without_a_search_is_refused(self):
        self.assertEqual(self.file(), EX_REFUSED)
        self.assertFalse([c for c in self.fake.calls if c[:3] == ("gh", "issue", "create")])
        self.assertEqual(self.ledger()[-1]["action"], "refused")

    def test_a_search_older_than_the_window_does_not_count(self):
        self.search(now=NOW - timedelta(hours=2))
        self.assertEqual(self.file(), EX_REFUSED)

    def test_a_search_of_another_repo_does_not_count(self):
        self.search(repo="org/other")
        self.assertEqual(self.file(), EX_REFUSED)

    def test_search_lists_open_and_closed_issues_and_records_them(self):
        self.search([{"number": 7, "title": "ready --limit 0", "state": "closed",
                      "html_url": "https://github.com/org/repo/issues/7"}])
        out = self.out.getvalue()
        q = [c for c in self.fake.calls if c[:2] == ("gh", "api")][0]
        self.assertIn("q=repo:org/repo is:issue ready limit zero", q)
        self.assertNotIn("is:open", " ".join(q))
        self.assertIn("#7 [closed]", out)
        self.assertEqual(self.ledger()[-1]["numbers"], [7])

    def test_a_comment_goes_only_to_an_issue_the_search_found(self):
        self.search([{"number": 7, "title": "t", "state": "open", "html_url": "u"}])
        args = ("comment", "--repo", "org/repo", "--body", self.write("b.md", BODY),
                "--example", self.write("e.txt", EXAMPLE), "--source", SOURCE)
        self.assertEqual(self.main(*args, "--issue", "8"), EX_REFUSED)
        self.assertEqual(self.main(*args, "--issue", "7"), EX_OK)
        self.assertIn(("gh", "issue", "comment", "7", "--repo", "org/repo"), [c[:6] for c in self.fake.calls])

    def test_a_query_that_leaks_is_never_sent(self):
        self.assertEqual(self.main("search", "--repo", "org/repo", "--query", "zircon-box disk"), EX_REFUSED)
        self.assertFalse([c for c in self.fake.calls if c[0] == "gh"])

    def test_a_repo_that_is_not_owner_name_is_refused(self):
        self.assertEqual(self.main("search", "--repo", "repo", "--query", "x"), EX_CONFIG)


class Filing(Base):
    def test_a_clean_issue_is_filed_with_its_example_and_noted_to_tao(self):
        self.search()
        self.assertEqual(self.file(BODY, EXAMPLE, "gc ready --limit 0 errors", "--why", "bit the patrol"), EX_OK)
        self.assertIn("## Minimal example", self.fake.posted)
        self.assertIn("Error: limit must be positive", self.fake.posted)
        self.assertIn("Filed by Marble", self.fake.posted)
        mail = [c for c in self.fake.calls if c[:3] == ("gc", "mail", "send")][0]
        self.assertEqual(mail[3], "human")
        self.assertTrue(mail[5].startswith("[silent] Marble filed org/repo"))
        self.assertIn("https://github.com/org/repo/issues/42", mail[7])
        entry = self.ledger()[-1]
        self.assertEqual((entry["action"], entry["url"], entry["noted"]),
                         ("filed", "https://github.com/org/repo/issues/42", True))

    def test_the_example_is_required(self):
        self.search()
        self.assertEqual(self.file(BODY, "  "), EX_REFUSED)

    def test_a_source_in_the_repo_itself_is_required_and_posted(self):
        # DecapodLabs/decapod#2611: our own backup check filed against Decapod, with nothing of theirs
        self.search()
        for source in (None, "", "https://github.com/other/repo/blob/main/x.go", "https://github.com/org/repo",
                       "https://github.com/org/repo/wiki/Home", "https://example.com/org/repo/blob/x",
                       "https://github.com/org/repo-fork/blob/main/x.go", "see /srv/marble/city/x.py"):
            with self.subTest(source=source):
                self.assertEqual(self.file(source=source), EX_REFUSED)
        self.assertIn("marble-self bead", self.out.getvalue())
        self.assertFalse([c for c in self.fake.calls if c[:3] == ("gh", "issue", "create")])
        self.assertEqual(self.file(source="https://github.com/Org/Repo/releases/tag/v1.5.1"), EX_OK)
        self.assertIn("Where it comes from: https://github.com/Org/Repo/releases/tag/v1.5.1", self.fake.posted)

    def test_a_dry_run_posts_nothing_and_notes_nothing(self):
        self.search()
        self.assertEqual(self.file(BODY, EXAMPLE, "t", "--dry-run"), EX_OK)
        self.assertFalse([c for c in self.fake.calls if c[:2] == ("gh", "issue") or c[:2] == ("gc", "mail")])

    def test_a_failed_note_still_records_the_filing(self):
        self.search()
        self.fake.fail = "gc"
        self.assertEqual(self.file(), EX_OK)
        self.assertFalse(self.ledger()[-1]["noted"])

    def test_gh_failing_is_a_tempfail(self):
        self.search()
        self.fake.fail = "gh"
        self.assertEqual(self.file(), EX_TEMPFAIL)

    def test_an_example_with_backticks_keeps_its_fence(self):
        text = up.compose("b", "run ```x```")
        self.assertIn("````text\nrun ```x```\n````", text)


class SecretScan(Base):
    def refused(self, body="", example=EXAMPLE, title="t"):
        self.search()
        return self.file(BODY + "\n" + body, example, title) == EX_REFUSED

    def test_a_mounted_secret_value_is_refused_without_being_shown(self):
        (self.tmp / "secrets" / "relay_token").write_text("s3cr3t-relay-value-91\n")
        self.search()
        self.assertEqual(self.file(BODY, EXAMPLE + "header: s3cr3t-relay-value-91"), EX_REFUSED)
        out = self.out
        self.assertNotIn("s3cr3t-relay-value-91", up.LEDGER.read_text())
        self.assertIn("/run/secrets/relay_token", out.getvalue())

    def test_plaintext_secrets_and_tokens_are_refused(self):
        self.assertTrue(self.refused("password=hunter2hunter2"))
        self.assertTrue(self.refused("ghp_" + "a" * 36))
        self.assertTrue(self.refused("https://bob:pw@example.com/x"))

    def test_homelab_names_from_the_peers_the_fleet_map_and_the_list_are_refused(self):
        for name in ("zircon-box", "quartz-nas", "loving-kypris", "Paphos"):
            with self.subTest(name=name):
                self.assertTrue(self.refused(f"seen on {name} today"))
        self.assertTrue(self.refused(title="crash on mahakala"))

    def test_tailnet_names_private_addresses_paths_and_emails_are_refused(self):
        for text in ("box.tail1234.ts.net", "10.0.0.5", "192.168.1.20", "100.101.102.103",
                     "/srv/marble/state", "/var/home/tao/x", "/run/secrets/x", "tao@linux.com"):
            with self.subTest(text=text):
                self.assertTrue(self.refused(text))

    def test_synthetic_stand_ins_pass(self):
        for text in ("host-a", "192.0.2.10", "127.0.0.1", "/path/to/repo", "/home/user/x", "user@example.com",
                     "version 1.2.3.4"):
            with self.subTest(text=text):
                self.assertFalse(self.refused(text))


class OnePath(unittest.TestCase):
    def test_the_filing_token_is_mounted_into_one_unit_only(self):
        units = (REPO / "openclaw.quadlets").read_text().split("\n---\n")
        holders = [re.search(r"# FileName=(\S+)", u).group(1) for u in units if "factory_github_token" in u]
        self.assertEqual(holders, ["marble"])

    def test_upstream_py_is_the_only_script_that_files_or_comments(self):
        writes = re.compile(r"""["']issue["']\s*,\s*["'](?:create|comment)["']|gh issue (?:create|comment)""")
        offenders = [str(p.relative_to(CITY)) for p in (CITY / "assets").rglob("*.py")
                     if p.name != "upstream.py" and writes.search(p.read_text())]
        self.assertEqual(offenders, [])

    def test_the_agents_that_meet_upstream_bugs_are_told_the_one_path(self):
        for prompt in ("fault", "maintainer", "shepherd"):
            with self.subTest(prompt=prompt):
                text = (CITY / "agents" / prompt / "prompt.template.md").read_text()
                self.assertIn("assets/upstream.py", text)
                self.assertIn("--source", text)
                self.assertIn("marble-self", text)


if __name__ == "__main__":
    unittest.main()
