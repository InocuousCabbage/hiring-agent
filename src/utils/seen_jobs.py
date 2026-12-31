"""Skip jobs already written, within a run and across runs.

Why this exists: one run reads several hiring.cafe alert emails, and the same
role shows up in more than one of them. The parser only drops repeats inside a
single email, and the output-file hash is built from the alert link, which
carries per-email tracking parameters, so nothing caught the repeat. hiring.cafe
also re-lists one role under new job ids (different URL, same company and
title), so even the bare job URL is not a reliable identity.

Identity of a job: normalized company + normalized title. Location and URL are
ignored. Seniority words are kept ("Sr. Strategist" is not "Strategist"). When
the parser could not read a company, the job page URL without its query string
is used instead, so two unknown-company cards never merge on title alone.

The record is its own SQLite file (default ``state/seen_jobs.db``, under the
gitignored ``state/`` folder), separate from the auto-apply database. It holds
jobs whose documents were written (outcome ``written``) and jobs skipped as a
poor fit (outcome ``low_confidence``). main.py writes it only after an alert's
digest has been sent, so a job whose page, QA or email failed is tried again
next time. Entries older than ``jobs.forget_repeats_after_days`` (default 60)
are ignored, so a role reopened later is written again.

Every failure of the record (missing, damaged, locked, unwritable) logs a
warning and lets the job through: a repeat is better than a lost job.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit, urlunsplit

DEFAULT_FORGET_AFTER_DAYS = 60
DEFAULT_RECORD_PATH = "state/seen_jobs.db"

WRITTEN = "written"
LOW_CONFIDENCE = "low_confidence"
REPEAT = "repeat"

_LEGAL_SUFFIXES = frozenset({"inc", "llc", "corp", "corporation", "ltd", "gmbh", "co", "company"})
_NON_WORD = re.compile(r"[^\w\s]")


# ── identity ─────────────────────────────────────────────────────────────────


def _base(s: Optional[str]) -> list[str]:
    s = unicodedata.normalize("NFKC", s or "").casefold().replace("&", " and ")
    return _NON_WORD.sub(" ", s).split()


def normalize_title(s: Optional[str]) -> str:
    return " ".join(_base(s))


def normalize_company(s: Optional[str]) -> str:
    tokens = _base(s)
    while len(tokens) > 1 and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _job_page(url: Optional[str]) -> str:
    parts = urlsplit((url or "").strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def job_key(job: dict) -> str:
    company = normalize_company(job.get("company"))
    title = normalize_title(job.get("title"))
    if not company or company == "unknown":
        return f"url|{_job_page(job.get('url'))}|{title}"
    return f"{company}|{title}"


# ── settings ─────────────────────────────────────────────────────────────────


def forget_after_days(config: dict) -> int:
    jobs_cfg = (config or {}).get("jobs") or {}
    return int(jobs_cfg.get("forget_repeats_after_days", DEFAULT_FORGET_AFTER_DAYS))


def record_path(config: dict, root: Path) -> Path:
    jobs_cfg = (config or {}).get("jobs") or {}
    p = Path(str(jobs_cfg.get("seen_record_path", DEFAULT_RECORD_PATH))).expanduser()
    return p if p.is_absolute() else Path(root) / p


# ── the record ───────────────────────────────────────────────────────────────


def _noop_warn(event: str, **kw) -> None:
    pass


class SeenJobs:
    """The record of written and low-confidence jobs. Never raises.

    ``read_only=True`` (dry runs, the replay) opens an existing file without
    creating or changing it; a missing file then means "nothing known".
    """

    def __init__(
        self,
        path: Path,
        *,
        forget_after_days: int = DEFAULT_FORGET_AFTER_DAYS,
        today: Optional[date] = None,
        read_only: bool = False,
        warn: Callable[..., None] = _noop_warn,
    ) -> None:
        self.path = Path(path)
        self.read_only = read_only
        self.today = today or date.today()
        self.cutoff = (self.today - timedelta(days=forget_after_days)).isoformat()
        self._warn = warn
        self.usable = False
        try:
            if read_only:
                if not self.path.exists():
                    return
                with self._connect() as conn:
                    conn.execute("SELECT key FROM seen_jobs LIMIT 1").fetchall()
            else:
                if not self.path.exists():
                    self._warn("seen_jobs.created", path=str(self.path),
                               note="no record of written jobs yet; starting a new one")
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                with self._connect() as conn:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS seen_jobs ("
                        " key TEXT PRIMARY KEY,"
                        " outcome TEXT NOT NULL,"
                        " company TEXT, title TEXT, url TEXT, reason TEXT,"
                        " recorded_on TEXT NOT NULL)"
                    )
            self.usable = True
        except (sqlite3.Error, OSError) as exc:
            self._unusable(exc)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            return sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        return sqlite3.connect(str(self.path))

    def _unusable(self, exc: Exception) -> None:
        self.usable = False
        self._warn("seen_jobs.unusable", path=str(self.path), error_type=type(exc).__name__,
                   error=str(exc), note="record ignored; every job will be written")

    def lookup(self, key: str) -> Optional[dict]:
        if not self.usable:
            return None
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT outcome, reason, recorded_on FROM seen_jobs"
                    " WHERE key = ? AND recorded_on >= ?",
                    (key, self.cutoff),
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._unusable(exc)
            return None
        if row is None:
            return None
        return {"outcome": row[0], "reason": row[1], "date": row[2]}

    def record(self, *, processed: list[dict], skipped: list[dict], today: str) -> int:
        """Remember written jobs and low-confidence skips. Returns rows written."""
        if self.read_only or not self.usable:
            return 0
        rows = [(job_key(j), WRITTEN, j.get("company"), j.get("title"), j.get("url"), None, today)
                for j in processed]
        rows += [(job_key(j), LOW_CONFIDENCE, j.get("company"), j.get("title"), j.get("url"),
                  j.get("reason"), today)
                 for j in skipped if j.get("skip_kind") == LOW_CONFIDENCE]
        if not rows:
            return 0
        try:
            conn = self._connect()
            try:
                with conn:
                    conn.executemany(
                        "INSERT INTO seen_jobs (key, outcome, company, title, url, reason, recorded_on)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(key) DO UPDATE SET outcome = excluded.outcome,"
                        " company = excluded.company, title = excluded.title, url = excluded.url,"
                        " reason = excluded.reason, recorded_on = excluded.recorded_on",
                        rows,
                    )
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._unusable(exc)
            return 0
        return len(rows)


# ── splitting a batch ────────────────────────────────────────────────────────


def remember_in_run(run_seen: dict, *, processed: list[dict], skipped: list[dict], today: str) -> None:
    """In-memory memory for the current run (written + low-confidence only)."""
    for j in processed:
        run_seen.setdefault(job_key(j), {"outcome": WRITTEN, "reason": None, "date": today})
    for j in skipped:
        if j.get("skip_kind") == LOW_CONFIDENCE:
            run_seen.setdefault(job_key(j), {"outcome": LOW_CONFIDENCE, "reason": j.get("reason"), "date": today})


def _reason(hit: dict, in_run: bool) -> str:
    if hit["outcome"] == "same_email":
        return "Repeat: listed earlier in this alert"
    if hit["outcome"] == LOW_CONFIDENCE:
        when = "earlier in this run" if in_run else f"on {hit['date']}"
        return f"Repeat: {hit.get('reason') or 'Poor fit'}, scored {when}"
    if in_run:
        return "Repeat: already written earlier in this run"
    return f"Repeat: already written on {hit['date']}"


def split_repeats(jobs: list[dict], record: Optional[SeenJobs], run_seen: dict) -> tuple[list[dict], list[dict]]:
    """Return (fresh, repeats). Repeats carry ``reason`` and ``skip_kind='repeat'``.

    Two cards with the same key inside one batch: the first goes through, the
    second is a repeat of it.
    """
    fresh: list[dict] = []
    repeats: list[dict] = []
    batch: set[str] = set()
    for job in jobs:
        key = job_key(job)
        hit, in_run = run_seen.get(key), True
        if hit is None and key in batch:
            hit = {"outcome": "same_email", "reason": None, "date": None}
        if hit is None and record is not None:
            hit, in_run = record.lookup(key), False
        if hit is None:
            batch.add(key)
            fresh.append(job)
        else:
            repeats.append({**job, "reason": _reason(hit, in_run), "skip_kind": REPEAT})
    return fresh, repeats
