"""Repeat-job skipping across alerts and across runs (task: skip repeat jobs).

Identity of a job = normalized company + normalized title. Location and URL
are ignored, because hiring.cafe re-lists one role under new job ids and the
alert links carry per-email tracking parameters. The record of written jobs
lives in its own SQLite file (never the auto-apply DB) and is written only
after an alert's digest has gone out.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))

from src.utils import seen_jobs as sj  # noqa: E402

TODAY = "2026-12-31"


def _job(company, title, url="https://hiringcafe.com/job/x-1?utm_term=a", location="United States"):
    return {"company": company, "title": title, "url": url, "location": location}


# ── identity ─────────────────────────────────────────────────────────────────


def test_same_job_with_different_tracking_links_has_one_key():
    a = _job("QAD", "Revenue Marketing Manager", "https://hiringcafe.com/job/rmm-qad-ytj1?utm_term=A")
    b = _job("QAD", "Revenue Marketing Manager", "https://hiringcafe.com/job/rmm-qad-3yvb?utm_term=B",
             location="United States or Florida")
    assert sj.job_key(a) == sj.job_key(b)


def test_case_and_punctuation_do_not_split_a_job():
    a = _job("Genesys", "Marketing Events, Specialist")
    b = _job("genesys", "Marketing Events Specialist")
    assert sj.job_key(a) == sj.job_key(b)


def test_ampersand_matches_and():
    assert sj.job_key(_job("Forbes", "Search & AI Strategist")) == sj.job_key(_job("Forbes", "Search and AI Strategist"))


def test_legal_suffix_does_not_split_a_company():
    assert sj.job_key(_job("Forbes Media LLC", "Strategist")) == sj.job_key(_job("Forbes Media", "Strategist"))


def test_seniority_words_keep_jobs_apart():
    a = _job("EducationDynamics", "Digital Marketing Strategist")
    b = _job("EducationDynamics", "Sr. Digital Marketing Strategist")
    assert sj.job_key(a) != sj.job_key(b)


def test_same_title_at_different_companies_stays_apart():
    assert sj.job_key(_job("Norstella", "Product Marketing Manager")) != sj.job_key(_job("DuPont", "Product Marketing Manager"))


def test_unknown_company_keys_on_the_job_page_without_tracking():
    a = _job("Unknown", "Marketing Manager", "https://hiringcafe.com/job/mm-abc?utm_term=1")
    b = _job("Unknown", "Marketing Manager", "https://hiringcafe.com/job/mm-abc?utm_term=2")
    c = _job("Unknown", "Marketing Manager", "https://hiringcafe.com/job/mm-xyz?utm_term=1")
    assert sj.job_key(a) == sj.job_key(b)
    assert sj.job_key(a) != sj.job_key(c)


# ── within one run ───────────────────────────────────────────────────────────


def test_repeat_inside_a_run_is_skipped_with_its_link_and_reason():
    run_seen: dict = {}
    first = _job("QAD", "Revenue Marketing Manager", "https://hiringcafe.com/job/a?u=1")
    fresh, repeats = sj.split_repeats([first], None, run_seen)
    assert fresh == [first] and repeats == []
    sj.remember_in_run(run_seen, processed=[first], skipped=[], today=TODAY)

    again = _job("QAD", "Revenue Marketing Manager", "https://hiringcafe.com/job/b?u=2")
    fresh, repeats = sj.split_repeats([again], None, run_seen)
    assert fresh == []
    assert len(repeats) == 1
    assert repeats[0]["url"] == again["url"]
    assert "earlier in this run" in repeats[0]["reason"]
    assert repeats[0]["skip_kind"] == "repeat"


def test_job_page_failure_in_a_run_is_tried_again_in_the_next_alert():
    run_seen: dict = {}
    job = _job("CareSource", "Marketing Automation Analyst III")
    sj.remember_in_run(run_seen, processed=[], skipped=[{**job, "reason": "JD retrieval failed"}], today=TODAY)
    fresh, repeats = sj.split_repeats([job], None, run_seen)
    assert fresh == [job] and repeats == []


def test_low_confidence_skip_in_a_run_is_not_scored_again():
    run_seen: dict = {}
    job = _job("Turing", "Capital Markets Expert")
    low = {**job, "reason": "Poor fit — confidence 8/100 (threshold 30)", "skip_kind": "low_confidence"}
    sj.remember_in_run(run_seen, processed=[], skipped=[low], today=TODAY)
    fresh, repeats = sj.split_repeats([job], None, run_seen)
    assert fresh == []
    assert "Poor fit — confidence 8/100" in repeats[0]["reason"]


# ── the record across runs ───────────────────────────────────────────────────


def test_written_job_is_skipped_next_run(tmp_path):
    db = tmp_path / "seen.db"
    job = _job("Amgen", "Senior Associate, Medical Marketing – TEPEZZA")
    rec = sj.SeenJobs(db, today=date(2026, 12, 31))
    assert rec.record(processed=[job], skipped=[], today=TODAY) == 1

    later = sj.SeenJobs(db, today=date(2027, 1, 2))
    fresh, repeats = sj.split_repeats([job], later, {})
    assert fresh == []
    assert "already written on 2026-12-31" in repeats[0]["reason"]


def test_low_confidence_is_remembered_across_runs_with_its_reason(tmp_path):
    db = tmp_path / "seen.db"
    job = _job("Turing", "Capital Markets Expert")
    low = {**job, "reason": "Poor fit — confidence 8/100 (threshold 30)", "skip_kind": "low_confidence"}
    sj.SeenJobs(db, today=date(2026, 12, 31)).record(processed=[], skipped=[low], today=TODAY)

    fresh, repeats = sj.split_repeats([job], sj.SeenJobs(db, today=date(2027, 1, 2)), {})
    assert fresh == []
    assert "Poor fit — confidence 8/100" in repeats[0]["reason"]
    assert "2026-12-31" in repeats[0]["reason"]


@pytest.mark.parametrize("reason", [
    "JD retrieval failed",
    "QA failed after retries",
    "Unexpected error: boom",
    "Skipped — resume JSON parse error: bad",
])
def test_other_skips_are_not_recorded(tmp_path, reason):
    db = tmp_path / "seen.db"
    job = _job("CareSource", "Marketing Automation Analyst III")
    n = sj.SeenJobs(db, today=date(2026, 12, 31)).record(processed=[], skipped=[{**job, "reason": reason}], today=TODAY)
    assert n == 0
    fresh, _ = sj.split_repeats([job], sj.SeenJobs(db, today=date(2027, 1, 2)), {})
    assert fresh == [job]


def test_repeats_are_never_recorded_as_new_entries(tmp_path):
    db = tmp_path / "seen.db"
    job = _job("QAD", "Revenue Marketing Manager")
    n = sj.SeenJobs(db, today=date(2026, 12, 31)).record(
        processed=[], skipped=[{**job, "reason": "Repeat", "skip_kind": "repeat"}], today=TODAY)
    assert n == 0


def test_record_forgets_after_the_window(tmp_path):
    db = tmp_path / "seen.db"
    job = _job("QAD", "Revenue Marketing Manager")
    sj.SeenJobs(db, today=date(2026, 12, 31)).record(processed=[job], skipped=[], today=TODAY)

    day_60 = sj.SeenJobs(db, forget_after_days=60, today=date(2027, 3, 1))   # 60 days later
    day_61 = sj.SeenJobs(db, forget_after_days=60, today=date(2027, 3, 2))   # 61 days later
    assert sj.split_repeats([job], day_60, {})[0] == []
    assert sj.split_repeats([job], day_61, {})[0] == [job]


def test_record_path_setting_anchors_at_the_given_root(tmp_path):
    assert sj.record_path({"jobs": {"seen_record_path": "x/seen.db"}}, root=tmp_path) == tmp_path / "x" / "seen.db"


def test_forget_window_is_a_setting():
    assert sj.forget_after_days({"jobs": {}}) == 60
    assert sj.forget_after_days({"jobs": {"forget_repeats_after_days": 14}}) == 14


def test_record_path_defaults_to_its_own_file_in_state():
    p = sj.record_path({"jobs": {}, "apply": {"dedup_db_path": "state/applied_jobs.db"}}, root=ROOT)
    assert p == ROOT / "state" / "seen_jobs.db"
    assert p.name != "applied_jobs.db"


def test_record_file_is_gitignored():
    gi = (ROOT / ".gitignore").read_text().splitlines()
    assert "state/" in gi


def test_read_only_record_never_creates_or_writes(tmp_path):
    db = tmp_path / "seen.db"
    ro = sj.SeenJobs(db, today=date(2026, 12, 31), read_only=True)
    assert not db.exists()
    assert ro.record(processed=[_job("QAD", "X")], skipped=[], today=TODAY) == 0
    assert not db.exists()


def test_read_only_record_still_skips_known_jobs(tmp_path):
    db = tmp_path / "seen.db"
    job = _job("QAD", "Revenue Marketing Manager")
    sj.SeenJobs(db, today=date(2026, 12, 31)).record(processed=[job], skipped=[], today=TODAY)
    before = db.read_bytes()
    ro = sj.SeenJobs(db, today=date(2027, 1, 2), read_only=True)
    assert sj.split_repeats([job], ro, {})[0] == []
    assert ro.record(processed=[_job("DuPont", "Y")], skipped=[], today=TODAY) == 0
    assert db.read_bytes() == before


def test_missing_record_file_warns_and_starts_fresh(tmp_path, caplog):
    db = tmp_path / "state" / "seen.db"
    events = []
    rec = sj.SeenJobs(db, today=date(2026, 12, 31), warn=lambda ev, **kw: events.append(ev))
    job = _job("QAD", "X")
    assert sj.split_repeats([job], rec, {})[0] == [job]
    assert "seen_jobs.created" in events
    assert rec.record(processed=[job], skipped=[], today=TODAY) == 1


def test_damaged_record_file_warns_and_lets_every_job_through(tmp_path):
    db = tmp_path / "seen.db"
    db.write_bytes(b"this is not a sqlite database at all" * 100)
    events = []
    rec = sj.SeenJobs(db, today=date(2026, 12, 31), warn=lambda ev, **kw: events.append(ev))
    job = _job("QAD", "X")
    fresh, repeats = sj.split_repeats([job], rec, {})
    assert fresh == [job] and repeats == []
    assert rec.record(processed=[job], skipped=[], today=TODAY) == 0
    assert "seen_jobs.unusable" in events
    # The damaged file is left as found for a person to look at.
    assert db.read_bytes().startswith(b"this is not a sqlite")


def test_two_spellings_inside_one_alert_go_through_once():
    a = _job("Genesys", "Marketing Events, Specialist")
    b = _job("Genesys", "Marketing Events Specialist")
    fresh, repeats = sj.split_repeats([a, b], None, {})
    assert fresh == [a]
    assert repeats[0]["reason"] == "Repeat: listed earlier in this alert"
