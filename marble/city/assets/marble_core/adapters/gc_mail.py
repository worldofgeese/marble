"""Notifier adapter over `gc mail send human` with a durable outbox.

The mail goes to the human mailbox, which telegram-relay delivers. A send
that fails (a non-zero exit, a timeout, no gc) appends the notice to a JSON
Lines outbox; flush() resends it, and the dedup key makes a second delivery
harmless. stall-watch flushes every two minutes.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from marble_core.ports.notify import Notice, Receipt
from marble_core.domain.attention import routine

CITY = os.environ.get("GC_CITY") or "/srv/marble/city"
OUTBOX = Path(os.environ.get("MARBLE_NOTICE_OUTBOX") or "/srv/marble/state/notice-outbox.jsonl")
SEND_TIMEOUT = 60
# A kept notice older than this is dropped with a line on stderr: news that
# old misleads more than it helps, and the outbox must not grow without end.
MAX_AGE = 7 * 24 * 3600

Runner = Callable[..., subprocess.CompletedProcess]


def producer_notice(subject: str, text: str, key: str, kind: str, *, run: Callable[..., str],
                    timeout: int, dry_run: bool, state: Path | None = None) -> bool | None:
    """For producers that already own durable retry state. Never advance it on failure.

    Return None for local evidence, True for new mail and False for a duplicate.
    Keep the producer's deadline and dedup key; do not create a second outbox.
    """
    local = routine(kind)
    if dry_run:
        print(f"would {'record' if local else 'mail'}: {subject}\n  key: {key}\n  {text}")
        return None if local else True
    if local:
        sink = GcMailNotifier(outbox=state.with_name('notice-outbox.jsonl') if state else OUTBOX)
        try:
            sink.record(Notice(subject, text, False, key, kind))
        except OSError:
            day = datetime.now(timezone.utc).date()
            run('gc', 'mail', 'send', 'human', '-s', 'Marble: operational history unavailable',
                '-m', f'Cannot record {kind}. Check state storage; evidence remains pending.',
                '--dedup', f'marble-attention-storage-{day}', timeout=timeout)
            raise
        return None
    out = run('gc', 'mail', 'send', 'human', '-s', subject, '-m', text,
              '--dedup', key, '--json', timeout=timeout)
    try:
        response = json.loads((out.strip().splitlines() or ['{}'])[-1])
        return not response.get('already_done')
    except (ValueError, AttributeError) as error:
        raise OSError('invalid mailbox receipt') from error


class GcMailNotifier:
    def __init__(self, *, city: str = CITY, outbox: Path = OUTBOX,
                 runner: Runner = subprocess.run, clock: Callable[[], float] = time.time):
        self._city = city
        self._outbox = Path(outbox)
        self._run = runner
        self._now = clock

    def _deliver(self, notice: Notice) -> str:
        """'' when the mail went out, else why not."""
        cmd = ["gc", "mail", "send", "human", "-s", notice.wire_subject(), "-m", notice.body]
        if notice.dedup:
            cmd += ["--dedup", notice.dedup]
        try:
            proc = self._run(cmd, cwd=self._city, capture_output=True, text=True, timeout=SEND_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError) as e:
            return f"{type(e).__name__}: {e}"
        if proc.returncode != 0:
            return f"gc mail exited {proc.returncode}: {(proc.stderr or '').strip()[-200:]}"
        return ""

    def record(self, notice: Notice) -> None:
        """Retain operational evidence independently of the Telegram outbox."""
        now = datetime.fromtimestamp(self._now(), timezone.utc)
        folder = self._outbox.parent / "attention"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / f"{now.date()}.jsonl"
        row = {"ts": now.isoformat(), "kind": notice.kind, "subject": notice.subject,
               "body": notice.body, "key": notice.dedup}
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.write(json.dumps(row) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def send(self, notice: Notice) -> Receipt:
        if routine(notice.kind):
            try:
                self.record(notice)
                return "recorded"
            except OSError as exc:
                # An unavailable history is a loss of monitoring. Warn once per day,
                # not once per record, and leave the original in the order log.
                print(f"attention: {exc}; record not saved: {notice.dedup}", file=sys.stderr)
                day = datetime.fromtimestamp(self._now(), timezone.utc).date()
                notice = Notice("operational history unavailable",
                                f"Cannot save {notice.kind} evidence. Check state storage.",
                                True, f"marble-attention-storage-{day}")
        why = self._deliver(notice)
        if not why:
            return "sent"
        try:
            self._append(notice, why)
        except OSError as e:  # the last resort: the order log and the step's stderr
            print(f"notify: could not send or keep {notice.subject!r}: {why}; {e}", file=sys.stderr)
            return "queued"
        print(f"notify: kept {notice.subject!r} for the next flush: {why}", file=sys.stderr)
        return "queued"

    @contextmanager
    def _locked(self):
        """One writer at a time. The lock is its own file: flush replaces the
        outbox, and a lock on the old outbox would not stop an append to it."""
        self._outbox.parent.mkdir(parents=True, exist_ok=True)
        with open(self._outbox.with_name(self._outbox.name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _append(self, notice: Notice, why: str) -> None:
        row = {"subject": notice.subject, "body": notice.body, "loud": notice.loud,
               "dedup": notice.dedup, "kept_at": self._now(), "why": why}
        with self._locked(), open(self._outbox, "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def kept(self) -> list[dict]:
        """The notices waiting in the outbox."""
        return self._read(self._outbox)

    def _read(self, path: Path) -> list[dict]:
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            return []
        rows = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                print(f"notify: dropped an unreadable outbox line: {line[:120]!r}", file=sys.stderr)
                continue
            if isinstance(row, dict) and row.get("subject"):
                rows.append(row)
        return rows

    def _write_rows(self, path: Path, rows: list[dict], mode: str) -> None:
        with open(path, mode) as f:
            f.writelines(json.dumps(r, sort_keys=True) + "\n" for r in rows)
            f.flush()
            os.fsync(f.fileno())

    def flush(self) -> tuple[int, int]:
        """Resend kept notices. The outbox is moved aside under the lock and
        sent without it, so a send that fails meanwhile does not wait on a
        slow flush; what still fails is appended back. A flush that died
        half-way leaves its batch aside, and the next flush picks it up."""
        aside = self._outbox.with_name(self._outbox.name + ".flushing")
        if not self._outbox.exists() and not aside.exists():
            return 0, 0  # nothing kept: no lock files, no folder made
        with open(self._outbox.with_name(self._outbox.name + ".flush-lock"), "a") as one:
            try:  # one flush at a time; a second one has nothing to do
                fcntl.flock(one, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0, len(self.kept())
            return self._flush()

    def _flush(self) -> tuple[int, int]:
        aside = self._outbox.with_name(self._outbox.name + ".flushing")
        with self._locked():
            if self._outbox.exists():
                if aside.exists():  # an earlier flush died: merge its batch
                    self._write_rows(aside, self.kept(), "a")
                    self._outbox.unlink()
                else:
                    os.replace(self._outbox, aside)
            if not aside.exists():
                return 0, 0
        rows = self._read(aside)
        sent, keep = 0, []
        for row in rows:
            if self._now() - float(row.get("kept_at") or 0) > MAX_AGE:
                print(f"notify: dropped {row['subject']!r}, kept since {row.get('kept_at')}", file=sys.stderr)
                continue
            notice = Notice(row["subject"], row.get("body", ""), bool(row.get("loud", True)),
                            row.get("dedup", ""))
            why = self._deliver(notice)
            if why:
                keep.append({**row, "why": why})
            else:
                sent += 1
        with self._locked():
            if keep:
                self._write_rows(self._outbox, keep, "a")
            aside.unlink()
        return sent, len(keep)
