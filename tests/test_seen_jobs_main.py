"""main() wiring for repeat-job skipping: drives the real alert loop with a
stubbed Gmail client and a stubbed run_pipeline, so the only real code under
test is main()'s alert loop, _process_alert and utils.seen_jobs.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))


def _job(company, title, url):
    return {"company": company, "title": title, "url": url, "location": "United States"}


QAD_A = _job("QAD", "Revenue Marketing Manager", "https://hiringcafe.com/job/rmm-qad-ytj1?utm_term=A")
QAD_B = _job("QAD", "Revenue Marketing Manager", "https://hiringcafe.com/job/rmm-qad-3yvb?utm_term=B")
NOR = _job("Norstella", "Product Marketing Manager", "https://hiringcafe.com/job/pmm-nor?utm_term=A")
TUR = _job("Turing", "Capital Markets Expert", "https://hiringcafe.com/job/cme-tur?utm_term=A")
CARE = _job("CareSource", "Marketing Automation Analyst III", "https://hiringcafe.com/job/maa?utm_term=A")


def _processed(job, tmp_path):
    stem = f"{job['company']}_{abs(hash(job['url'])) % 10000}"
    r = tmp_path / f"{stem}_resume.docx"
    c = tmp_path / f"{stem}_cl.docx"
    r.write_bytes(b"PK")
    c.write_bytes(b"PK")
    return {**job, "lane": "pmm", "resume_pdf": None, "resume_docx": r,
            "cover_letter_pdf": None, "cover_letter_docx": c,
            "hiring_manager": None, "apply_result": None}


class Harness:
    """alerts: list of job lists (one list per alert email).
    outcome(job) -> "written" | "low" | "jd_fail" | "qa_fail" decides what the
    fake pipeline does with each job it is handed."""

    def __init__(self, monkeypatch, tmp_path, main_root_with_config):
        import main as main_mod
        import gmail.client as gmail_client_mod
        self.main = main_mod
        self.tmp = tmp_path
        self.gmail = MagicMock()
        self.calls: list[list[dict]] = []
        self.outcome = lambda job: "written"
        self.alerts: list[list[dict]] = []
        monkeypatch.setattr(gmail_client_mod, "GmailClient", lambda: self.gmail)
        main_root_with_config(monkeypatch, tmp_path)
        monkeypatch.setenv("MY_EMAIL", "jane@example.com")
        self.mp = monkeypatch

        by_html = {}

        def _parse(html_body, text_body, max_jobs):
            return [dict(j) for j in by_html[html_body]]

        def _run_pipeline(**kw):
            jobs = kw["jobs"]
            self.calls.append(jobs)
            processed, skipped = [], []
            for j in jobs:
                o = self.outcome(j)
                if o == "written":
                    processed.append(_processed(j, tmp_path))
                elif o == "low":
                    skipped.append({**j, "reason": "Poor fit — confidence 8/100 (threshold 30)",
                                    "skip_kind": "low_confidence"})
                elif o == "jd_fail":
                    skipped.append({**j, "reason": "JD retrieval failed"})
                elif o == "qa_fail":
                    skipped.append({**j, "reason": "QA failed after retries"})
            return processed, skipped, []

        monkeypatch.setattr(main_mod, "parse_alert_email", _parse)
        monkeypatch.setattr(main_mod, "run_pipeline", _run_pipeline)
        self._by_html = by_html

    def run(self, *alerts, argv=("main.py",)):
        self.calls.clear()
        self.gmail.reset_mock()
        msgs = []
        for i, jobs in enumerate(alerts):
            html = f"<html>{len(self._by_html)}-{i}</html>"
            self._by_html[html] = jobs
            msgs.append({"id": f"msg_{len(self._by_html)}_{i}", "html": html, "text": ""})
        self.gmail.find_unprocessed_alerts.return_value = msgs
        self.mp.setattr(sys, "argv", list(argv))
        self.main.main()

    @property
    def record(self) -> Path:
        return self.tmp / "state" / "seen_jobs.db"

    def recorded(self) -> set[tuple[str, str]]:
        if not self.record.exists():
            return set()
        with sqlite3.connect(self.record) as c:
            return set(c.execute("select company, title from seen_jobs").fetchall())

    def digest_bodies(self) -> list[str]:
        return [call.kwargs["body_text"] for call in self.gmail.send_digest.call_args_list]


@pytest.fixture
def h(monkeypatch, tmp_path, main_root_with_config):
    return Harness(monkeypatch, tmp_path, main_root_with_config)


def test_same_job_in_two_alerts_is_written_once_and_listed_as_skipped(h):
    h.run([QAD_A, NOR], [QAD_B])
    assert [j["url"] for j in h.calls[0]] == [QAD_A["url"], NOR["url"]]
    # The second alert's only job is a repeat, so the pipeline is not called for it.
    assert len(h.calls) == 1
    assert h.recorded() == {("QAD", "Revenue Marketing Manager"), ("Norstella", "Product Marketing Manager")}


def test_repeat_shows_in_that_alerts_digest_with_its_link(h):
    h.run([QAD_A], [QAD_B, NOR])
    assert len(h.calls) == 2 and [j["url"] for j in h.calls[1]] == [NOR["url"]]
    second = h.digest_bodies()[1]
    assert "Skipped (1)" in second
    assert QAD_B["url"] in second
    assert "earlier in this run" in second


def test_written_job_is_skipped_in_the_next_run(h):
    h.run([QAD_A])
    h.run([QAD_B, NOR])
    assert [j["url"] for j in h.calls[0]] == [NOR["url"]]
    assert "already written on" in h.digest_bodies()[0]


def test_alert_whose_jobs_were_all_written_before_is_labelled_without_a_digest(h):
    h.run([QAD_A])
    h.run([QAD_B])
    assert h.calls == []
    h.gmail.send_digest.assert_not_called()
    h.gmail.mark_processed.assert_called_once()


def test_low_confidence_is_remembered_and_not_scored_again(h):
    h.outcome = lambda j: "low" if j["company"] == "Turing" else "written"
    h.run([TUR])
    assert h.recorded() == {("Turing", "Capital Markets Expert")}
    h.run([TUR, NOR])
    assert [j["company"] for j in h.calls[0]] == ["Norstella"]
    assert "Poor fit — confidence 8/100" in h.digest_bodies()[0]


@pytest.mark.parametrize("outcome", ["jd_fail", "qa_fail"])
def test_failed_job_is_not_recorded_and_is_tried_next_time(h, outcome):
    h.outcome = lambda j: outcome
    h.run([CARE])
    assert h.recorded() == set()
    h.outcome = lambda j: "written"
    h.run([CARE])
    assert [j["company"] for j in h.calls[0]] == ["CareSource"]


def test_nothing_is_recorded_when_the_digest_fails_to_send(h):
    h.gmail.send_digest.side_effect = Exception("SMTP timeout")
    h.run([QAD_A])
    assert h.recorded() == set()
    h.gmail.send_digest.side_effect = None
    h.run([QAD_B])
    assert [j["url"] for j in h.calls[0]] == [QAD_B["url"]]


def test_nothing_is_recorded_when_the_run_crashes(h):
    def boom(**kw):
        raise RuntimeError("crash mid-run")
    h.mp.setattr(h.main, "run_pipeline", boom)
    with pytest.raises(RuntimeError):
        h.run([QAD_A])
    assert h.recorded() == set()


def test_dry_run_writes_nothing_to_the_record(h):
    h.run([QAD_A], [QAD_B], argv=("main.py", "--dry-run"))
    assert not h.record.exists()
    # ...but still skips the repeat inside the run.
    assert len(h.calls) == 1


def test_dry_run_reads_an_existing_record_without_changing_it(h):
    h.run([QAD_A])
    before = h.record.read_bytes()
    h.run([QAD_B, NOR], argv=("main.py", "--dry-run"))
    assert [j["company"] for j in h.calls[0]] == ["Norstella"]
    assert h.record.read_bytes() == before


def test_damaged_record_lets_the_job_through(h):
    h.record.parent.mkdir(parents=True, exist_ok=True)
    h.record.write_bytes(b"not a database" * 200)
    h.run([QAD_A])
    assert [j["url"] for j in h.calls[0]] == [QAD_A["url"]]
    h.gmail.send_digest.assert_called_once()


def test_record_is_not_the_auto_apply_database(h):
    h.run([QAD_A])
    assert h.record.name == "seen_jobs.db"
    with sqlite3.connect(h.record) as c:
        tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
    assert tables == {"seen_jobs"}


# ── run_pipeline tags low-confidence skips so the record can tell them apart ─


def _run_pipeline_with_confidence(monkeypatch, tmp_path, confidence):
    from types import SimpleNamespace
    import src.main as main_mod
    monkeypatch.setattr(main_mod, "fetch_job_description",
                        lambda **kw: SimpleNamespace(text="JD", ats=None, ats_apply_url=None, company=None))
    monkeypatch.setattr(main_mod, "classify_lane", lambda **kw: {"name": "pmm", "label": "PMM"})
    monkeypatch.setattr(main_mod, "tailor_resume", lambda **kw: {"confidence_score": confidence, "summary": "x"})
    monkeypatch.setattr(main_mod, "write_cover_letter", lambda **kw: {"body": "x"})
    monkeypatch.setattr(main_mod, "run_qa", lambda **kw: {"pass": False, "errors": ["x"]})
    monkeypatch.setattr(main_mod, "auto_fix", lambda **kw: (kw["tailored_resume"], kw["cover_letter"]))
    monkeypatch.setattr(main_mod, "find_hiring_manager", lambda **kw: None)
    monkeypatch.setattr(main_mod, "_validate_apply_config", lambda cfg: None)
    _p, skipped, _e = main_mod.run_pipeline(
        jobs=[{"title": "Capital Markets Expert", "company": "Turing", "url": "https://example.com/t"}],
        config={"apply": {"enabled": False}, "scraper": {"timeout_seconds": 5, "min_jd_length": 10},
                "lanes": [], "resume": {"min_confidence_score": 30}, "cover_letter": {},
                "qa": {"max_retries": 0}},
        project_bank=[], today="2026-12-31", output_dir=tmp_path,
    )
    return skipped


def test_run_pipeline_marks_low_confidence_skips(monkeypatch, tmp_path):
    skipped = _run_pipeline_with_confidence(monkeypatch, tmp_path, 8)
    assert skipped[0]["skip_kind"] == "low_confidence"
    assert skipped[0]["reason"].startswith("Poor fit — confidence 8/100")


def test_run_pipeline_does_not_mark_other_skips_low_confidence(monkeypatch, tmp_path):
    skipped = _run_pipeline_with_confidence(monkeypatch, tmp_path, 90)  # QA fails instead
    assert skipped[0]["reason"] == "QA failed after retries"
    assert skipped[0].get("skip_kind") != "low_confidence"
