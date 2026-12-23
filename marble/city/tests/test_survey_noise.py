#!/usr/bin/env python3
"""The survey's patterns stay one per problem, not one per show, file or
pointer, and Marble's own audit lines and known-harmless retries open no
issue (#1119-#1137)."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("survey_noise", STEPS / "survey.py")
survey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survey)


class ProblemLineTest(unittest.TestCase):
    """A zero count and a file name are not problems (#1196, #1197, #1202)."""
    def test_zero_counts_are_not_problems(self):
        for line in ("[2026-12-22T10:05:07.429] [INFO] Tdarr_Server - [Plugin Update] Failures during update: 0",
                     "[health] Managed worktree cleanup completed: removed 0; deferred 0; failed 0; protected 0",
                     "sync done errors=0", "sync done errors: 0"):
            self.assertFalse(survey.is_problem(line), line)

    def test_real_counts_still_are(self):
        for line in ("[Plugin Update] Failures during update: 2", "cleanup: failed 3; protected 0",
                     "sync done errors=4", "ERROR 0x80004005 while opening"):
            self.assertTrue(survey.is_problem(line), line)

    def test_more_zeros_are_not_problems(self):
        # E5-E7 of the log-pattern triage of 2026-12-23, on lines from the live logs.
        for line in (
                # #399-#402, #456: a float zero.
                "2026-12-23T01:22:28.932+01:00 [gateway] startup trace: plugins.gateway-load."
                "plugin.active-memory configValidationMs=0.1 loadMs=791.8 loadFailedCount=0.0 "
                "registerMs=2.6 registerFailedCount=0.0 workersStarted=1",
                # #45: an empty count.
                "[23/Dec/2026:06:00:00 +-100] [green/node-a] Git store: blogs=0 swept=0 "
                "sweepErrors=0 orphanPrefixes=- orphansRemoved=- orphanErrors=- scratchRemoved=0 ms=9",
                # #142: no last error.
                "\x1b[2m2026-12-21T06:04:29.197827Z\x1b[0m \x1b[32m INFO\x1b[0m spacebot: "
                "message=startup warmup pass finishedagent_id=mainstate=Warmbulletin_age_secs="
                "Some(0)last_error=None",
                # #614: a JSON key inside an escaped JSON string.
                '{"level":30,"time":"2026-12-23T10:18:22.176Z","service":"omniroute","module":"sse",'
                '"tag":"COMBO","msg":"combo trace combo-ccaa5c7b-90b4-4069-8846-e2d64834cebd '
                'terminal={\\"status\\":200,\\"errorClass\\":null} decisions=7"}',
                'result {"error": null, "status": "ok"}',
                # #109: a zero with a noun between.
                "gc supervisor: adoption barrier: 0 session(s) failed bead creation",
                # #41, #42: a scanner asks for a file named error_log.
                "[22/Dec/2026:00:28:17 +-100] [green/node-a] no-request-id 404 0.007 "
                "https://homunculi.rocks/error_log elu=1.00",
                "[22/Dec/2026:00:28:17 +-100] [green/node-a] no-request-id https://homunculi.rocks/error_log GET"):
            self.assertFalse(survey.is_problem(line), line)

    def test_near_zeros_still_count(self):
        for line in ("loadFailedCount=0.5", "registerFailedCount=1.0", "errors=-1",
                     "2026-12-23 10:00:00,123 - app - ERROR - Database connection lost",
                     "ERROR None of the upstream providers answered",
                     "Error: null pointer dereference in worker", "failed None",
                     "3 session(s) failed bead creation",
                     "request to https://api.example.com/v1 failed: timeout",
                     "GET <url> error 502"):
            self.assertTrue(survey.is_problem(line), line)

    def test_a_word_in_a_quoted_path_is_not_a_problem(self):
        line = ('[INFO] Tdarr_Server - tv_lib: File detected, adding to queue:'
                '"/media/tv/Alone/Season 4/Alone.-.S04E03.-.Margin.of.Error.WEBDL-1080p.mkv"')
        self.assertFalse(survey.is_problem(line))

    def test_a_quoted_message_still_counts(self):
        self.assertTrue(survey.is_problem('level=info msg="request failed"'))
        self.assertTrue(survey.is_problem('open "/etc/x.conf": permission denied, startup failed'))


class PatternTest(unittest.TestCase):
    def same(self, a, b):
        self.assertEqual(survey.pattern_of(a), survey.pattern_of(b))

    def test_a_pointer_is_one_pattern(self):
        self.same("[flac @ 0x7f0419add380] decode_frame() failed",
                  "[flac @ 0x55d1c0a2b9e0] decode_frame() failed")
        self.assertEqual(survey.pattern_of("[flac @ 0x7f0419add380] decode_frame() failed"),
                         "[flac @ <hex>] decode_frame() failed")

    def test_a_gc_line_with_and_without_its_log_prefix_is_one_pattern(self):
        self.same("2026/12/22 06:12:03 gc: order exec tdarr-import-commission failed: exit status 1",
                  "gc: order exec tdarr-import-commission failed: exit status 1")
        # Only gc's own prefix goes: another line keeps its timestamps.
        self.assertTrue(survey.pattern_of("2026/12/22 06:12:03 tmux state cache: refresh failed")
                        .startswith("<ts> <ts> "))
    def test_a_seekarr_title_is_one_pattern(self):
        line = ("2026-12-19 22:10:01 | WARNING | seekarr.webui | Smart Sonarr season search expanded "
                "into 12 physical download queue items (12 episodes); stopping more season searches "
                "for this run: {} (TV Shows)")
        self.same(line.format("Chopped Season 3"), line.format("Real Humans Season 1"))

    def test_an_nzbget_release_is_one_pattern(self):
        line = "[WARNING] Cancelling download and deleting {} due to health 85.1% below critical 98.0%"
        self.same(line.format("Sex.and.the.City.S01E02.1080p.HMAX.Web-DL.[TR-EN].DDP5.1.Atmos.H.264-TURG"),
                  line.format("Other.Show.S02E01.720p-GRP"))

    def test_a_path_with_spaces_is_one_pattern(self):
        line = "[Warn] MediaFileAttributeService: Unable to apply permissions to: {}"
        self.same(line.format("/movies/Cthulhu [2007] Dan Gildark/Cthulhu.2007.mp4"),
                  line.format("/movies/Alien [1979]/Alien.mkv"))


class MotherAuditTest(unittest.TestCase):
    ROWS = [
        "Dec 20 01:43:11 mother sudo[2784]: pam_unix(sudo:session): session opened for user root by (uid=1026)",
        "Dec 20 01:43:22 mother sudo[3029]: taohansen : PWD=/volume1/homes/taohansen ; USER=root ; "
        "COMMAND=/usr/bin/python3 -B -c",
        "                                   import os,json,sys",
        "                                    except FileNotFoundError: continue",
        "Dec 20 01:43:23 mother marble-ro[3040]: taohansen systemctl --system --failed --no-legend --plain",
        "Dec 20 01:44:26 mother sshd[4116]: error: kex_exchange_identification: Connection closed",
        "Dec 20 01:44:27 mother sudo[4200]: pam_unix(sudo:auth): authentication failure; logname=x",
    ]

    def test_drops_the_audit_and_keeps_real_lines(self):
        kept = survey.without_audit(self.ROWS)
        self.assertEqual(kept, [self.ROWS[0], self.ROWS[5], self.ROWS[6]])


class BenignHostTest(unittest.TestCase):
    def test_known_retries_are_benign(self):
        self.assertTrue(survey.benign_host(
            "openclaw-tailscale", survey.pattern_of(
                "2026/12/19 22:00:01 logtail: upload: log upload of 1234 bytes compressed failed: "
                "429 Too Many Requests")))
        self.assertTrue(survey.benign_host(
            "tracearr", survey.pattern_of("error: HttpClientError: github request failed: 403")))
        self.assertTrue(survey.benign_host(
            "omniroute", survey.pattern_of(
                "[ERROR] [12]: Function id 'abc-123': DEGRADED function cannot be invoked")))

    def test_the_same_line_elsewhere_is_not(self):
        self.assertFalse(survey.benign_host(
            "seekarr", survey.pattern_of("error: HttpClientError: github request failed: 403")))

    def test_mother_permission_noise_is_benign(self):
        pat = survey.pattern_of("[Warn] MediaFileAttributeService: Unable to apply permissions to: "
                                "/movies/Cthulhu [2007] Dan Gildark/x.mp4")
        kept, suppressed = survey.filter_mother_patterns(
            [{"id": "v1:x", "container": "mother/radarr", "pattern": pat, "lines": 1}])
        self.assertEqual(kept, [])
        self.assertEqual(suppressed[0]["reason"], "benign-noise")


class UnmanagedTest(unittest.TestCase):
    """A container outside Quadlet opens no log-pattern issue; the host
    finding reports it instead (E9, #1171-#1181)."""
    def test_only_quadlet_containers_are_surveyed(self):
        unit = {"PODMAN_SYSTEMD_UNIT": "tdarr-node.service"}
        containers = [{"Names": ["tdarr-node"], "Labels": unit},
                      {"Names": ["determined_nash"], "Labels": {}},
                      {"Names": ["thirsty_ardinghelli"]}]
        line = "[2026-12-22T10:00:00.000] [ERROR] Tdarr_Server - getaddrinfo EAI_AGAIN api.github.com\n"
        with tempfile.TemporaryDirectory() as d:
            for c in containers:
                (Path(d) / f"{c['Names'][0]}.log").write_text(line)
            patterns, lines = survey.survey(Path(d), containers)
        self.assertEqual([p["container"] for p in patterns], ["tdarr-node"])
        self.assertEqual(dict(lines), {"tdarr-node": 1})


if __name__ == "__main__":
    unittest.main()
