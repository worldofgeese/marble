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
        self.assertTrue(survey.is_problem('level=warning msg="request failed"'))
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


class WordlessPatternTest(unittest.TestCase):
    """A line with no words of its own left, such as one field of a JSON
    record printed over many lines, opens no issue (#1204, #1205)."""
    def scan(self, log):
        patterns, lines = {}, {"marble": 0}
        survey.scan("marble", log, patterns, lines)
        return [p["pattern"] for p in patterns.values()]
    def test_a_field_of_a_printed_record_is_skipped(self):
        self.assertEqual(self.scan(['  "error": "Connection refused",',
                                    '  "last_error": "timed out"']), [])
    def test_a_line_with_words_still_counts(self):
        self.assertEqual(self.scan(['error: "Connection refused"']), ["error: <q>"])
    def test_wordless(self):
        self.assertTrue(survey.wordless("<q>: <q>,"))
        self.assertTrue(survey.wordless("<ts> <n> <q>"))
        self.assertFalse(survey.wordless("error: <q>"))
        self.assertFalse(survey.wordless("ERR <q>"))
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


class TriageBenignTest(unittest.TestCase):
    """The section C entries of the log-pattern triage of 2026-12-23: one
    pattern of each issue they cover is benign, and real faults stay issues."""
    SAMPLES = [
        ('blot', 'Error: Not Found status=<v> statusCode=<v> at httpError (<path>:<n>:<n>) < <path>:<n>:<n> < Layer.handleRequest (<path>:<n>:<n>)'),
        ('blot', 'Error: ENOENT: no such file or directory, stat <q> status=<v> statusCode=<v> code=<v>'),
        ('blot', 'fatal: not a git repository (or any of the parent directories): .git'),
        ('cloudflared', '<ts> ERR Register tunnel error from server side error=<q> connIndex=<v> event=<v> ip=<v>'),
        ('docktail', '<ts> ERR Failed to sync service definitions to Tailscale API error=<q>'),
        ('docktail', '<ts> WRN Failed to parse container, skipping error=<q> container_id=<v> container_name=<v>'),
        ('hermes', '<ts> WARNING hermes_plugins.platforms__telegram.adapter: [Telegram] Telegram network error, scheduling reconnect: Bad Gateway'),
        ('hermes', 'telegram.error.TimedOut: Timed out'),
        ('hermes', '<ts> WARNING gateway.session: gateway.session: pruning stale sessions.json entry <q> -> <token> (end_reason=<q>); left by a crashed gateway'),
        ('hermes-dashboard', '[hermes] WARNING: container entrypoint is not PID <n>; skipping s<n>-overlay <path> and falling back to direct bootstrap. Supervised services are unavailable in this runtime, but the requested command will still run.'),
        ('marble', '<ts> <ts> tmux state cache: refresh recovered after <n> failed attempts (<n> reads suppressed since the last attempt)'),
        ('marble', 'gc: warning: city <q>: agent <q> starts without MCP servers <q> (http, from the city pack), <q> (stdio, from the city pack), <q> (stdio, from the city pack): its provider runs on the <q> harness, which cannot receive MCP'),
        ('marble', '<ts> <ts> conversation-lanes: warning: [session] nudge_poll_interval is deprecated: the conversation lane delivers message, interrupt, respond here, and the key is retired when legacy delivery is removed in a future release; leave it set until then, since it still governs legacy delivery here (queue'),
        ('nogon', '<ts> | ERROR | <path>:<n> > failed to index pdf error=<q> URL=<url>'),
        ('omniroute', '[ProxyEgress] cloudflare-ai status=<v>'),
        ('omniroute', '[ERROR] [<n>]: Upstream request did not return response headers after <n>ms (<path>)'),
        ('openclaw-gateway', '<ts> [ws] ⇄ res ✗ plugins.reload <n>ms errorCode=<v> errorMessage=<v> plugin or config operation is already running; retry when it completes. bytes=<v> conn=<v> id=<v>'),
        ('openclaw-tailscale', '<ts> <ts> logtail: upload: log upload of <n> bytes not-compressed failed <n>: failed to persist logs'),
        ('openclaw-tailscale', '<ts> <ts> logtail: upload succeeded after <n> failures and <n>m<n>s'),
        ('openclaw-tailscale', '<ts> <ts> control: lite map update error after <n>ms: Post <q>: read tcp <n>.<n>.<n>.<n>:<n>-><n>.<n>.<n>.<n>:<n>: read: connection reset by peer'),
        ('openclaw-tailscale', '<ts> <ts> http: TLS handshake error from %!s(<nil>): read tcp [fd<n>a:<n>c:a<n>e<n>::<n>b:<n>aaf]:<n>: connection reset by peer'),
        ('plmail-worker', '<ts> WARNING [app] GraphFolderResolver: unknown folder id, will map on next folder sync [<q> => <n>,<q> => <q>]'),
        ('plmail-worker', '<ts> ERROR [app] ImapAccountSyncer: mailbox structure sync failed [<q> => <n>,<q> => <q>,<q> => App\\Infrastructure\\ImapClient\\Exception\\ImapTimeoutException { …}]'),
        ('plmail-worker', '<ts> ERROR [app] GraphApiSyncer: delta failed [<q> => <n>,<q> => <q>,<q> => <q><url> => Symfony\\Component\\HttpClient\\Exception\\TimeoutException { …}]'),
        ('plmail-db', '<ts> UTC [<n>] ERROR: canceling autovacuum task'),
        ('plmail-web', '<ts> <ts> INFO http.log.access.log<n> handled request {<q>: {<q>: <q>, <q>: <q>, <q>: <q>, <q>: <q>, <q>: <q>, <q>: <q>, <q>: <q>, <q>: {<q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<q>], <q>: [<'),
        ('radicale', '[<ts> +<n>] [<n>] [ERROR] Logging level set to: <q>'),
        ('readeck', '<ts> ERR not matching payloads operation=<v> <n>} event=<v>'),
        ('seekarr', '<ts> | WARNING | seekarr.webui | Smart Sonarr season search expanded into <n> physical download queue items (<n> episodes); stopping more season searches for this run: <title>'),
        ('spacebot', '<ts> WARN sqlx::query: message=<v> statement: execution time exceeded alert thresholdsummary=<q>db.statement=<q>rows_affected=<v>'),
        ('spacebot', '<ts> INFO run:recv_event:handle_event: serenity::gateway::shard: message=<v> { id: ShardId(<n>), total: <n> }] Will attempt to auto-reconnect event=<v>)))'),
        ('spacebot', '<ts> INFO serve_inner: rmcp::service: message=<v> initialized as clientpeer_info=<v> { protocol_version: ProtocolVersion(<q>), capabilities: ServerCapabilities { experimental: None, extensions: None, logging: Some({}), completions: None, prompts: None, resources: None, tools: Some(ToolsCapability { '),
        ('tdarr-node', '[<ts>] [ERROR] Tdarr_Node - <q>'),
        ('tracearr', '[ImagePrecache] <path>?tag=<v> failed (HTTP <n> (<path>)), skipping it for <n>h'),
        ('tracearr', '[cause]: Error: connect ECONNREFUSED <n>.<n>.<n>.<n>:<n>'),
        ('tincan-relay', '<ts> warning: tincan relay-upgrade will fail on this relay until this is fixed: the relay cannot replace its own binary: <path> is not writable by the relay user (read-only file system). Self-upgrade needs the relay user to own its binary; for a root-owned binary, keep upgrading by hand'),
        ('vaultwarden', '[<ts>][vaultwarden::api::icons][WARN] Unable to download icon: Empty response or unable find a valid icon. nemlog-in.mitid.dk'),
        ('vaultwarden', 'error: InvalidCertificate('),
        ('vaultwarden', '[<ts>][vaultwarden::api::identity][ERROR] Username or password is incorrect. Try again. IP: <n>.<n>.<n>.<n>. Username: <email>.'),
        ('foundry', 'Launcher | <ts> | [warn] CONTAINER_PRESERVE_CONFIG is set: Not updating admin.txt'),
        ('home-assistant', 's<n>-rc-compile: warning: source <path> is empty'),
        ('home-assistant', '<ts> WARNING (SyncWorker_<n>) [homeassistant.loader] We found a custom integration tuya_local which has not been tested by Home Assistant. This component might cause stability problems, be sure to disable it if you experience issues with Home Assistant'),
        ('joshu', '[<ts>] [WARN] [localhost] [docId] [userId] nodeJS - notifyLicenseExpiration(): expiration date is not defined'),
    ]
    MOTHER_SAMPLES = [
        '<ts> WRN Connection terminated error=<q> connIndex=<v>',
        '<ts> INFO [EnvUpdateCheck] Error: Registry unreachable: lscr.io (ECONNREFUSED)',
        'MetaBrainz.Common.HttpError: The MusicBrainz web server is currently busy. Please try again later.',
        '[flac @ <hex>] decode_frame() failed',
        '<ts> mother synodrive-redis[<n>]: WARNING Memory overcommit must be enabled! Without it, a background save or replication may fail under low memory condition. Being disabled, it can can also cause failures without low memory condition, see <url> To fix this issue add <q> to <path> and then reboot or',
        'failed to open PID file <q>, reason: Permission denied',
        '[Error] EventAggregator: TaskManager failed while processing [CommandExecutedEvent]',
        '<ts> [error][Download Tracker]: Unable to get queue from Radarr server: Radarr',
        '[Error] ServerSideNotificationService: Failed to retrieve notifications',
        '[Info] RecycleBinProvider: Recycling Bin has not been configured, deleting permanently. <path> <path>',
        '<ts> <ts> mother synoscgi_SYNO.Docker.Project_<n>_get[<n>]: api_container.cpp:<n> [<n>] Fail <path>=<path>, <q>: <q>',
        '<ts> mother synologand[<n>]: analyzer.cpp:<n> Fail to analyze event [{<q>:<q>,<q>:{<q>:<q>,<q>:<q>,<q>:<q>,<q>:<q>,<q>:<q>,<q>:<q>,<q>:<q>,<q>:<q>},<q>:<q>,<q>:<q>,<q>:<q>,<q>:<q>,<q>:<q>}].',
        '[<ts>] [INFO] Tdarr_Server - tv_lib: File detected, adding to queue:<q>',
    ]

    # Section A items: real faults a person fixes, so they must keep their issues.
    REAL = [
        ("blot", "[<ts> +-<n>] [<path>] Error downloading the GeoIP database Error: EACCES: "
                 "permission denied, mkdir <q> code=<v>"),  # #794
        ("plmail-worker", "<ts> WARNING [app] GraphCalendarPush: Microsoft refused a subscription "
                          "call, staying on polling [<q> => <n>,<q> => <q>,<q> => <n>,<q> => "
                          "<q>error<q>code<q>InvalidRequest<q>message<q>Failed to resolve domain "
                          "plmail.hound-celsius.ts.net: No such host is known<q>"),  # #903
        ("openclaw-gateway", "<ts> [gateway] security warning: dangerous config flags enabled: "
                             "plugins.entries.acpx.config.permissionMode=<v> Run <q>."),  # #113
        ("cloudflared", "<ts> ERR error=<q> connIndex=<v> event=<v> ingressRule=<v> "
                        "originService=<url>"),  # #58
        ("cloudflared", "<ts> ERR Request failed error=<q> connIndex=<v> dest=<url> event=<v> "
                        "ip=<v> type=<v>"),  # #59
        ("blot", "Warning: No user found for uid: user_K<n>KBS<n>ED<n>XN"),  # #46
    ]
    REAL_MOTHER = [
        "[WARNING] Blocking Tweaknews (news.tweaknews.eu) for <n> sec",  # #737
        "<ts> - app.app (<hex>) : WARNING (app:<n>) - general.trusted_proxy is empty, so "
        "X-Forwarded-Proto is accepted from any client.",  # #1167
    ]

    def mother_benign(self, pattern):
        kept, suppressed = survey.filter_mother_patterns(
            [{"id": "v1:x", "container": "mother/x", "pattern": pattern, "lines": 1}])
        return [s["reason"] for s in suppressed] == ["benign-noise"]

    def test_samples_are_benign(self):
        for container, pattern in self.SAMPLES:
            self.assertTrue(survey.benign_host(container, pattern), (container, pattern))
        for pattern in self.MOTHER_SAMPLES:
            self.assertTrue(self.mother_benign(pattern), pattern)

    def test_a_sample_is_benign_only_in_its_own_container(self):
        for _, pattern in self.SAMPLES:
            self.assertFalse(survey.benign_host("some-new-app", pattern), pattern)

    def test_real_faults_are_not_benign(self):
        for container, pattern in self.REAL:
            self.assertFalse(survey.benign_host(container, pattern), (container, pattern))
        for pattern in self.REAL_MOTHER:
            self.assertFalse(self.mother_benign(pattern), pattern)


class StructuredTest(unittest.TestCase):
    """A JSON or logfmt record is judged and keyed by its level and message
    (E2, E3 and E4 of the log-pattern triage of 2026-12-23). Lines from the
    live logs, shortened."""
    MERCURE = ('{"level":"info","ts":%s,"logger":"http.handlers.mercure","msg":"Authorization error",'
               '"error":"invalid JWT: token has invalid claims: token is expired by 30h6m52s"}')
    COMBO = ('{"level":40,"time":"2026-12-23T11:36:40.824Z","service":"omniroute","module":"sse",'
             '"tag":"COMBO","status":504,"errorBody":"Model nvidia/minimaxai/minimax-m3.1-flash timed out",'
             '"msg":"Model nvidia/minimaxai/minimax-m3.1-flash failed, trying next"}')
    IDLE = ('time="2026-12-23T00:21:32Z" level=warning msg="IdleTracker: StateClosed transition by '
            'connection marked un-managed" X-Reference-Id=0x352bba58cf90')
    TLS = ('time="2026-12-23T00:21:32Z" level=warning msg="Using the Podman API service with TCP '
           'sockets without TLS is not recommended, please see `podman system service` manpage for details"')
    ABORT = ('{"level":"warn","ts":1797965827.4130206,"logger":"http.handlers.reverse_proxy",'
             '"msg":"aborting with incomplete response","upstream":"mercure:80","duration":0.275691025}')
    IMAP = ('{"message":"An IMAP conversation outlasted its deadline and was closed","context":'
            '{"seconds":300,"connections":1},"level":300,"level_name":"WARNING","channel":"app",'
            '"datetime":"2026-12-23T22:44:00.123456+00:00","extra":{}}')
    DELTA = ('{"message":"GraphApiSyncer: delta failed","context":{"accountId":14,"error":"Idle '
             'timeout reached"},"level":400,"level_name":"ERROR","channel":"app","datetime":'
             '"2026-12-23T10:00:00+00:00","extra":{}}')
    DOCTRINE = ('{"message":"User Deprecated: Passing string as $order to Doctrine\\\\ORM\\\\QueryBuilder'
                '::orderBy() is deprecated, use an instance of SortDirection instead.","context":{},'
                '"level":200,"level_name":"INFO","channel":"php","datetime":"2026-12-23T10:00:00+00:00"}')

    def test_records_become_level_and_message(self):
        self.assertEqual(survey.pattern_of(self.MERCURE % "1797964858.838922"), "info Authorization error")
        self.assertEqual(survey.pattern_of(self.COMBO), "warn Model <path> failed, trying next")
        self.assertEqual(survey.pattern_of(self.IDLE),
                         "warning IdleTracker: StateClosed transition by connection marked un-managed")
        self.assertEqual(survey.pattern_of(self.IMAP),
                         "WARNING An IMAP conversation outlasted its deadline and was closed")
        self.assertEqual(survey.pattern_of(self.DELTA), "ERROR GraphApiSyncer: delta failed")

    def test_an_epoch_time_no_longer_splits_a_pattern(self):
        # #863 and #879: `"ts":<hex>.<hex>` and `"ts":<hex>.<n>` by the digits of the fraction.
        self.assertEqual(survey.pattern_of(self.MERCURE % "1797964858.838922"),
                         survey.pattern_of(self.MERCURE % "1797964858.8"))

    def test_two_messages_of_one_shape_are_two_patterns(self):
        other = self.ABORT.replace("aborting with incomplete response", "upstream connection lost")
        self.assertNotEqual(survey.pattern_of(self.ABORT), survey.pattern_of(other))

    def test_an_info_record_with_a_problem_key_is_not_a_problem(self):
        for line in ('{"level":30,"msg":"combo trace done","errorClass":"none","failures":2}',
                     '{"level":"info","msg":"request handled","errorCount":3}',
                     'time="2026-12-23T00:21:32Z" level=info msg="sync done" error_budget=4'):
            self.assertFalse(survey.is_problem(line), line)

    def test_a_record_with_a_real_error_still_counts(self):
        for line in ('{"level":50,"msg":"database connection lost"}',
                                          '{"message":"Payment capture failed","level":400,"level_name":"ERROR"}',
                     self.DELTA, self.IDLE,
                     'time="2026-12-23T00:21:32Z" level=error msg="container exited"'):
            self.assertTrue(survey.is_problem(line), line)
        self.assertEqual(survey.pattern_of('{"level":50,"msg":"database connection lost"}'),
                         "error database connection lost")

    def test_a_line_that_only_looks_structured_is_unchanged(self):
        for line in ('{not json} error at start', '{"level":"error","code":7}',
                     '["error", "x"]', '{"msg": ["error"]}', "plain error line"):
            self.assertEqual(survey.structured(line), line)

    def test_post_fix_patterns_are_benign(self):
        # Section C entries written against the `level message` form.
        for container, line in (("plmail-worker", self.MERCURE % "1797964858.838922"),
                                ("plmail-worker", self.IMAP), ("plmail-worker", self.DELTA),
                                ("plmail-web", self.ABORT), ("omniroute", self.COMBO),
                                ("podman-in-podman", self.IDLE), ("podman-in-podman", self.TLS)):
            self.assertTrue(survey.benign_host(container, survey.pattern_of(line)), (container, line))
        # The deprecations are upstream bugs to report (#843, #849): they keep an issue.
        self.assertFalse(survey.benign_host("plmail-worker", survey.pattern_of(self.DOCTRINE)))


class StructuredKeyTest(unittest.TestCase):
    """A JSON or logfmt record is judged and keyed by its level and message
    (E2 and E3 of the log-pattern triage of 2026-12-23)."""
    MERCURE = ('{"level":"info","ts":%s,"logger":"http.handlers.mercure","msg":"Authorization error",'
               '"error":"invalid JWT: token has invalid claims: token is expired by 30h6m52s"}\n')

    def test_a_json_record_keeps_its_message(self):
        self.assertEqual(survey.pattern_of(self.MERCURE % "1797964858.838922"),
                         "info Authorization error")

    def test_a_float_timestamp_no_longer_splits_a_pattern(self):
        # #1155 and #1156: `<hex>.<hex>` against `<hex>.<n>` (E4).
        self.assertEqual(survey.pattern_of(self.MERCURE % "1797964858.838922"),
                         survey.pattern_of(self.MERCURE % "1797964859.8"))

    def test_two_messages_of_one_shape_are_two_patterns(self):
        # #843 and #849 were one shape before.
        a = '{"message":"User Deprecated: Twig macro","level":200,"level_name":"INFO"}'
        b = '{"message":"User Deprecated: Doctrine orderBy","level":200,"level_name":"INFO"}'
        self.assertNotEqual(survey.pattern_of(a), survey.pattern_of(b))

    def test_pino_levels_are_named(self):
        line = ('{"level":40,"time":"2026-12-23T11:36:40.824Z","service":"omniroute","status":504,'
                '"errorBody":"Model nvidia/x timed out","msg":"Model nvidia/x failed, trying next"}')
        self.assertEqual(survey.pattern_of(line), "warn Model <path> failed, trying next")

    def test_a_key_name_is_not_a_problem(self):
        self.assertFalse(survey.is_problem('{"level":30,"msg":"request handled","errorCount":3}'))
        self.assertFalse(survey.is_problem('{"level":"info","msg":"combo trace","errorClass":"x"}'))

    def test_a_real_error_still_counts(self):
        for line in ('{"level":50,"msg":"database connection lost"}',
                                          '{"message":"Payment declined","level":400,"level_name":"ERROR"}',
                     'time="2026-12-23T00:21:32Z" level=error msg="cannot remove container"'):
            self.assertTrue(survey.is_problem(line), line)
        self.assertEqual(survey.pattern_of('{"message":"Payment declined","level_name":"ERROR"}'),
                         "ERROR Payment declined")

    def test_a_logfmt_record_keeps_its_message(self):
        line = ('time="2026-12-23T00:21:32Z" level=warning msg="IdleTracker: StateClosed '
                'transition by connection marked un-managed" X-Reference-Id=0x352bba58cf90\n')
        self.assertEqual(survey.pattern_of(line),
                         "warning IdleTracker: StateClosed transition by connection marked un-managed")

    def test_other_lines_are_unchanged(self):
        for line in ("{not json", '{"level":"info"}', '["a", "b"]', "plain ERROR line",
                     '{"msg": 3, "level": "error"}'):
            self.assertEqual(survey.structured(line), line)

    # Post-fix forms of the section C entries for JSON and logfmt records.
    POST_FIX = [
        ("plmail-worker", MERCURE % "1797964858.838922"),  # #863 #879
        ("plmail-worker", '{"message":"An IMAP conversation outlasted its deadline and was closed",'
                          '"context":{"seconds":300},"level":300,"level_name":"WARNING"}'),  # #851
        ("plmail-worker", '{"message":"GraphApiSyncer: delta failed","context":{"accountId":14},'
                          '"level":400,"level_name":"ERROR"}'),  # #1149
        ("plmail-web", '{"level":"warn","ts":1797965827.4130206,"logger":"http.handlers.reverse_proxy",'
                       '"msg":"aborting with incomplete response","upstream":"mercure:80"}'),  # #844
        ("omniroute", '{"level":40,"service":"omniroute","msg":"Model nvidia/x failed, trying next"}'),  # #616
        ("omniroute", '{"level":40,"msg":"Upstream request did not return response headers after '
                      '30000ms (nvidia/x)"}'),  # #1008
        ("omniroute", '{"level":40,"msg":"[gemini/x] [503]: This model is currently experiencing high '
                      'demand. Please try again later. (reset after 30s)"}'),  # #689
        ("podman-in-podman", 'time="2026-12-23T00:21:32Z" level=warning msg="IdleTracker: StateClosed '
                             'transition by connection marked un-managed" X-Reference-Id=0x352b'),  # #1151
        ("podman-in-podman", 'time="2026-12-23T00:21:32Z" level=warning msg="Using the Podman API service '
                             'with TCP sockets without TLS is not recommended, please see `podman system '
                             'service` manpage for details"'),  # #135
    ]

    def test_post_fix_entries_are_benign(self):
        for container, line in self.POST_FIX:
            # An info record is no problem at all; a warning one is benign.
            self.assertTrue(not survey.is_problem(line)
                            or survey.benign_host(container, survey.pattern_of(line)), line)

    def test_post_fix_entries_keep_real_records(self):
        for container, line in (
                ("plmail-worker", '{"message":"GraphApiSyncer: delta failed for good",'
                                  '"level_name":"ERROR"}'),
                ("omniroute", '{"level":50,"msg":"Every model failed"}'),
                ("podman-in-podman", 'level=error msg="IdleTracker: cannot close connection"')):
            self.assertFalse(survey.benign_host(container, survey.pattern_of(line)), line)


class ListenerEventTest(unittest.TestCase):
    def test_one_pattern_for_every_event(self):
        # E10: #1062-#1065 were one MaxListeners leak, split by event name.
        warn = ("(node:7) MaxListenersExceededWarning: Possible EventEmitter memory leak detected. "
                "11 {} listeners added to [Socket]. MaxListeners is 10.")
        self.assertEqual({survey.pattern_of(warn.format(e)) for e in ("unpipe", "error", "close", "finish")},
                         {survey.pattern_of(warn.format("drain"))})
        self.assertIn("<n> <event> listeners added to", survey.pattern_of(warn.format("close")))



class QuietLevelTest(unittest.TestCase):
    """A record the app logged at info or below is not a problem (omniroute's
    fallback machinery, the 24h live logs of 2026-12-23)."""
    def test_an_info_record_is_not_a_problem_whatever_it_says(self):
        for line in ('{"level":30,"msg":"Account 1a2b error cleared"}',
                     '{"level":"info","msg":"upload failed, retrying"}',
                     'time="2026-12-23T00:21:32Z" level=info msg="probe failed once"'):
            self.assertFalse(survey.is_problem(line), line)
    def test_a_plain_line_with_info_is_still_judged_by_its_words(self):
        self.assertTrue(survey.is_problem("info: upload failed"))
    def test_omniroute_fallback_warnings_are_benign(self):
        for line in ('{"level":40,"msg":"Model nvidia/x exceeded 60000ms timeout — falling back"}',
                     '{"level":40,"msg":"gemini | all 2 active accounts cooling down for model g (reset after 30s) | lastErrorCode=429, lastError=x"}',
                     '{"level":40,"msg":"nvidia | all 1 accounts unavailable"}',
                     '{"level":40,"msg":"Account 9f3e2a1b4c5d... unavailable (429), trying fallback"}',
                     '{"level":40,"msg":"Stream ended before producing a non-ping SSE event (nvidia/x)"}'):
            self.assertTrue(survey.is_problem(line), line)
            self.assertTrue(survey.benign_host("omniroute", survey.pattern_of(line)), survey.pattern_of(line))
        self.assertFalse(survey.benign_host("omniroute", "warn Every candidate failed"))

class GatewayIsolationTest(unittest.TestCase):
    def test_the_container_cgroup_fallback_is_benign(self):
        # #478, openclaw/openclaw#215292.
        line = ("2026-12-23T01:22:10.115+00:00 [gateway] Agent exec isolation unavailable: Error: requires "
                "Delegate=yes and DelegateSubgroup=gateway (systemd 254+). Continuing with shared sampled "
                "memory protection. Check Gateway service delegation with openclaw doctor.")
        self.assertTrue(survey.benign_host("openclaw-gateway", survey.pattern_of(line)))
        self.assertFalse(survey.benign_host("openclaw-gateway", "<ts> [gateway] Agent exec failed: Error: spawn"))

class SecondPassTest(unittest.TestCase):
    """New patterns of the first pass after the triage (gcg-612353)."""
    def test_a_pattern_of_placeholders_only_is_not_readable(self):
        for pattern in ("<q>: <q>,", "<q>: <q>", "{<q>: [<n>]}"):
            self.assertFalse(survey.readable(pattern), pattern)
        for pattern in ("gc: order exec worktree-reclaim failed: exit status <n>", "<q>: failed"):
            self.assertTrue(survey.readable(pattern), pattern)
    def test_harmless_patterns_are_benign(self):
        self.assertTrue(survey.benign_host("plmail-worker", "<ts> WARNING [app] GraphApiSyncer: Outlook is "
                        "rate-limiting this mailbox; the folder is read again on the next sync [<q> => <n>]"))
        for pattern in ("<ts> ERR Connection terminated error=<q> connIndex=<v>",
                        "<ts> ERR Serve tunnel error error=<q> connIndex=<v> event=<v> ip=<v>",
                        "[<ts>] [WRN] [<n>] MediaBrowser.MediaEncoding.Encoder.MediaEncoder: I-frame image "
                        "extraction failed, will attempt standard way. Input: file:<q>",
                        "[<ts>] [ERR] [<n>] MediaBrowser.Providers.TV.EpisodeMetadataService: Error in Screen "
                        "Grabber for <path> <path> <path>",
                        "[WARNING] Quick verification failed for good file A.S<n>E<n>.mkv, performing full "
                        "verification instead",
                        "error Handler for GET <path> returned error: context canceled",
                        "warning seccomp is not enabled in your kernel, running container without default profile"):
            self.assertTrue(any(rx.search(pattern) for rx in survey.BENIGN_MOTHER_PATTERNS), pattern)
        self.assertFalse(any(rx.search("[Error] DownloadMonitoringService: Couldn't process tracked download X")
                             for rx in survey.BENIGN_MOTHER_PATTERNS))
    def test_quic_dial_errors_are_benign(self):
        rows = [{"id": str(n), "container": "mother/cloudflared", "lines": 1,
                 "pattern": f"<ts> {kind} Failed to dial a quic connection "
                            "error=<q> connIndex=<v> event=<v> ip=<v>"}
                for n, kind in enumerate(("ERR", "WRN"))]
        kept, suppressed = survey.filter_mother_patterns(rows)
        self.assertEqual(kept, [])
        self.assertEqual([s["reason"] for s in suppressed], ["benign-noise", "benign-noise"])


if __name__ == "__main__":
    unittest.main()
