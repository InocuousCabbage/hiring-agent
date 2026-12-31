"""
main.py — Orchestrator for the Hiring.cafe job alert agent.

Runs the full pipeline:
  Gmail intake → Parse → Fetch JDs → Classify → Tailor → QA → PDF → Digest

Flags:
  --test      Load from test_data/sample_alert.eml instead of Gmail.
              Implies dry-run (no email send, no mark-processed).
  --dry-run   Run the full pipeline but skip sending digest and marking processed.
"""

# Ensure repo root is on sys.path when invoked as a script (`python src/main.py`).
# Module mode (`python -m src.main`) already has this on sys.path via the
# package structure. Idempotent: no-op if repo root already present.
# Must run BEFORE any `from src.apply.*` import (see run_pipeline in this file).
import os as _os_bootstrap
import sys as _sys_bootstrap
_REPO_ROOT_BOOTSTRAP = _os_bootstrap.path.dirname(
    _os_bootstrap.path.dirname(_os_bootstrap.path.abspath(__file__))
)
if _REPO_ROOT_BOOTSTRAP not in _sys_bootstrap.path:
    _sys_bootstrap.path.insert(0, _REPO_ROOT_BOOTSTRAP)
del _os_bootstrap, _sys_bootstrap, _REPO_ROOT_BOOTSTRAP

import argparse
import logging
import os
import sys
from typing import Optional
import yaml
import structlog
from datetime import date
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(Path(__file__).parent))

from email.utils import parseaddr

from browser.session import shared_browser
from parser.email_parser import is_cta_text, parse_alert_from_eml, parse_alert_email
from parser.link_submission import extract_job_links, build_jobs_from_links
from scraper.jd_fetcher import fetch_job_description
from classifier.lane_selector import classify_lane
from tailor.resume_tailor import tailor_resume
from tailor.cover_letter import write_cover_letter
from qa.checker import run_qa, auto_fix
from pdf_gen.renderer import render_resume, render_cover_letter
from gmail.digest import compose_digest
from contacts.hm_finder import find_hiring_manager
from src.utils import seen_jobs

log = structlog.get_logger()

# Alert intake bounds (gmail.alert_lookback_days / gmail.max_alerts_per_run).
# The window keeps an old unprocessed backlog from being drained; the cap
# bounds one run's model cost and outbound digest emails if many alerts land.
DEFAULT_ALERT_LOOKBACK_DAYS = 14
DEFAULT_MAX_ALERTS_PER_RUN = 10

# ── Config-gate (Phase 3 auto-apply) ────────────────────────────────────────
# See .agent/one-big-feature/auto-apply-2026-07-06/03-specs/03-s3-config-gate.md
# `_validate_apply_config` runs at pipeline entry BEFORE the S17 seam. When
# apply.enabled is false, it no-ops so a malformed apply block cannot break
# the pre-Phase-3 pipeline.

_config_logger = logging.getLogger(__name__)


class ConfigError(RuntimeError):
    """Raised on invalid apply: config when apply.enabled is true.

    Caught by main() and surfaced with sys.exit(1) — never leaks a stack trace
    to end-users. Never raised when apply.enabled is false (soft-fail path).
    """


# Hard-coded enum tuples — a rename in src/apply/types.py surfaces here as a
# test failure rather than a silent import shim (landmine L14 guardrail).
_ALLOWED_ATS = ("greenhouse", "lever", "ashby", "workday", "icims", "computer_use")
_MODE_VALUES = ("review", "auto")
_LONG_TAIL_VALUES = ("none", "computer_use")
_CAPTCHA_ACTION_VALUES = ("escalate", "skip")
_CAPTCHA_TRANSPORT_VALUES = ("browserbase", "local")

_APPLY_TOP_LEVEL_KEYS = frozenset({
    "enabled", "mode", "allowed_ats", "long_tail", "dry_run",
    "timeout_seconds", "navigation_retries", "rate_limit_per_ats_per_day",
    "review_timeout_hours", "review_reping_hours", "retention_days",
    "screenshot_dir", "trace_dir", "storage_state_dir", "dedup_db_path",
    "captcha_action", "captcha_transport", "profile_path",
    "gmail_label_prefix", "fast_path_recipient", "browserbase",
})
_APPLY_BROWSERBASE_KEYS = frozenset({"enabled", "solve_captchas", "proxies", "block_ads"})

# Path keys treated as DIRECTORIES (mkdir target). `dedup_db_path` is a FILE
# so its parent is what needs to be writable / created.
_PATH_DIR_KEYS = ("screenshot_dir", "trace_dir", "storage_state_dir")


def _writable_ancestor(path: Path) -> Path:
    """Walk `path` upward until an existing filesystem node is found —
    that node is the writability target. Pure filesystem inspection; no side
    effects (no mkdir), so a validation failure downstream cannot leak a
    partial-state dir tree onto disk."""
    check = path
    while not check.exists() and check.parent != check:
        check = check.parent
    return check


def _dedup_db_writability_target(raw: "str | os.PathLike[str]") -> Optional[Path]:
    """Return the parent directory to writability-check + mkdir for the
    dedup_db_path config value, or ``None`` to skip.

    Consistency fix (sibling of PR #5): naive ``Path(raw).parent`` is
    CWD-relative — so main.py's writability precheck could log
    ``dedup DB writable at ./state/…`` while ``src/apply/dedup.py`` silently
    opens ``<repo>/state/…``. Precheck was meaningless when CWDs differed.

    This routes through the SAME ``_anchor_at_repo_root`` helper dedup.py
    uses (see ``src/apply/dedup.py``), so the precheck targets the exact
    filesystem node the DB actually opens against.

    SQLite non-filesystem specs — ``":memory:"`` and ``"file:..."`` URIs —
    have nothing to check on disk; ``None`` signals "skip both the writability
    check and the mkdir." Matches the passthrough in dedup._is_sqlite_special_path.
    """
    # Lazy-import to keep the top of main.py free of apply-side dependencies
    # and to preserve the pre-Phase-3 pipeline path (no apply imports pulled
    # when apply.enabled=false — this function only fires from inside the
    # apply.enabled=true branch of _validate_apply_config).
    from apply.dedup import _anchor_at_repo_root, _is_sqlite_special_path

    if _is_sqlite_special_path(os.fspath(raw)):
        return None
    return _anchor_at_repo_root(raw).parent


def _validate_apply_config(config: dict) -> None:
    """Validate the `apply:` block. No-op when `apply.enabled` is false.

    Pure inspection — never mutates `config`. On any validation failure raises
    ConfigError WITHOUT creating any directories (atomicity: all-or-nothing).
    Directories are materialized only after every check passes.
    """
    apply_cfg = config.get("apply", {})
    if not isinstance(apply_cfg, dict):
        # Soft-fail: without a mapping we can't inspect `enabled`; treat as OFF.
        # A dict with enabled=true will be validated fully below.
        return
    if not apply_cfg.get("enabled", False):
        return  # soft-fail — pre-Phase-3 pipeline unaffected by malformed block

    # ── Unknown-key rejection ───────────────────────────────────────────────
    unknown = set(apply_cfg) - _APPLY_TOP_LEVEL_KEYS
    if unknown:
        raise ConfigError(f"apply: unknown key: {sorted(unknown)[0]}")

    # ── Required-key presence ───────────────────────────────────────────────
    missing = _APPLY_TOP_LEVEL_KEYS - set(apply_cfg)
    if missing:
        raise ConfigError(f"apply: missing required key: {sorted(missing)[0]}")

    # ── Bool types ──────────────────────────────────────────────────────────
    for bkey in ("enabled", "dry_run"):
        if not isinstance(apply_cfg[bkey], bool):
            raise ConfigError(
                f"apply.{bkey}: must be a bool, got {type(apply_cfg[bkey]).__name__}"
            )

    # ── Enum values ─────────────────────────────────────────────────────────
    mode = apply_cfg["mode"]
    if mode not in _MODE_VALUES:
        raise ConfigError(f"apply.mode: must be one of {_MODE_VALUES}, got {mode!r}")

    long_tail = apply_cfg["long_tail"]
    if long_tail not in _LONG_TAIL_VALUES:
        raise ConfigError(
            f"apply.long_tail: must be one of {_LONG_TAIL_VALUES}, got {long_tail!r}"
        )

    captcha_action = apply_cfg["captcha_action"]
    if captcha_action not in _CAPTCHA_ACTION_VALUES:
        raise ConfigError(
            f"apply.captcha_action: must be one of {_CAPTCHA_ACTION_VALUES}, got {captcha_action!r}"
        )

    captcha_transport = apply_cfg["captcha_transport"]
    if captcha_transport not in _CAPTCHA_TRANSPORT_VALUES:
        raise ConfigError(
            f"apply.captcha_transport: must be one of {_CAPTCHA_TRANSPORT_VALUES}, got {captcha_transport!r}"
        )

    # ── allowed_ats: non-empty list of known ATSes ──────────────────────────
    allowed = apply_cfg["allowed_ats"]
    if not isinstance(allowed, list) or not allowed:
        raise ConfigError("apply.allowed_ats: must be a non-empty list")
    for ats in allowed:
        if ats not in _ALLOWED_ATS:
            raise ConfigError(
                f"apply.allowed_ats: unknown ATS {ats!r}, must be one of {_ALLOWED_ATS}"
            )

    # ── Integer range checks ────────────────────────────────────────────────
    rate = apply_cfg["rate_limit_per_ats_per_day"]
    if not isinstance(rate, int) or isinstance(rate, bool) or rate <= 0 or rate > 100:
        raise ConfigError(
            f"apply.rate_limit_per_ats_per_day: must be int in (0, 100], got {rate!r}"
        )

    timeout_seconds = apply_cfg["timeout_seconds"]
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ConfigError(
            f"apply.timeout_seconds: must be a positive int, got {timeout_seconds!r}"
        )

    nav_retries = apply_cfg["navigation_retries"]
    if not isinstance(nav_retries, int) or isinstance(nav_retries, bool) or nav_retries < 0:
        raise ConfigError(
            f"apply.navigation_retries: must be a non-negative int, got {nav_retries!r}"
        )

    retention_days = apply_cfg["retention_days"]
    if not isinstance(retention_days, int) or isinstance(retention_days, bool) or retention_days <= 0:
        raise ConfigError(
            f"apply.retention_days: must be a positive int, got {retention_days!r}"
        )

    reping = apply_cfg["review_reping_hours"]
    review_timeout = apply_cfg["review_timeout_hours"]
    if not isinstance(reping, int) or isinstance(reping, bool) or reping <= 0:
        raise ConfigError(
            f"apply.review_reping_hours: must be a positive int, got {reping!r}"
        )
    if not isinstance(review_timeout, int) or isinstance(review_timeout, bool) or review_timeout <= 0:
        raise ConfigError(
            f"apply.review_timeout_hours: must be a positive int, got {review_timeout!r}"
        )
    if reping >= review_timeout:
        raise ConfigError(
            f"apply.review_reping_hours ({reping}) must be < review_timeout_hours ({review_timeout})"
        )

    # ── String types ────────────────────────────────────────────────────────
    label_prefix = apply_cfg["gmail_label_prefix"]
    if not isinstance(label_prefix, str) or not label_prefix:
        raise ConfigError("apply.gmail_label_prefix: must be a non-empty string")

    # ── fast_path_recipient env: prefix (L9-shaped allowlist) ──────────────
    fpr = apply_cfg["fast_path_recipient"]
    if not isinstance(fpr, str) or not fpr:
        raise ConfigError("apply.fast_path_recipient: must be a non-empty string")
    if fpr.startswith("env:"):
        env_name = fpr[len("env:"):]
        if not env_name:
            raise ConfigError(
                "apply.fast_path_recipient: 'env:' prefix requires a variable name"
            )
        if env_name not in os.environ:
            raise ConfigError(
                f"apply.fast_path_recipient: env var {env_name!r} is unset"
            )

    # ── browserbase sub-block ───────────────────────────────────────────────
    bb = apply_cfg["browserbase"]
    if not isinstance(bb, dict):
        raise ConfigError("apply.browserbase: must be a mapping")
    bb_unknown = set(bb) - _APPLY_BROWSERBASE_KEYS
    if bb_unknown:
        raise ConfigError(
            f"apply.browserbase: unknown key: {sorted(bb_unknown)[0]}"
        )
    bb_missing = _APPLY_BROWSERBASE_KEYS - set(bb)
    if bb_missing:
        raise ConfigError(
            f"apply.browserbase: missing required key: {sorted(bb_missing)[0]}"
        )
    for bkey in sorted(_APPLY_BROWSERBASE_KEYS):
        if not isinstance(bb[bkey], bool):
            raise ConfigError(
                f"apply.browserbase.{bkey}: must be a bool, got {type(bb[bkey]).__name__}"
            )

    # Transport wiring must be consistent.
    if captcha_transport == "browserbase" and not bb["enabled"]:
        raise ConfigError(
            "browserbase transport selected but browserbase.enabled is false"
        )

    # ── profile_path: file exists + dry-load via S1's CandidateProfile ─────
    profile_path = Path(apply_cfg["profile_path"])
    if not profile_path.is_file():
        raise ConfigError(
            f"apply.profile_path: file does not exist: {profile_path}"
        )

    # S1 stub or real impl — both expose CandidateProfile.load + ProfileValidationError.
    try:
        from apply.profile import CandidateProfile, ProfileValidationError
    except ImportError:  # pragma: no cover — pre-S1 defensive path
        CandidateProfile = None  # type: ignore[assignment]
        ProfileValidationError = Exception  # type: ignore[misc,assignment]
    if CandidateProfile is not None:
        try:
            CandidateProfile.load(profile_path)
        except ProfileValidationError as exc:
            raise ConfigError(
                f"apply.profile_path: invalid candidate profile: {exc}"
            ) from exc

    # ── Path key writability (dirs + dedup_db_path parent) ──────────────────
    for pkey in _PATH_DIR_KEYS:
        pval = Path(apply_cfg[pkey])
        anchor = _writable_ancestor(pval)
        if not os.access(anchor, os.W_OK):
            raise ConfigError(
                f"apply.{pkey}: parent path is not writable: {anchor}"
            )

    # Route the dedup_db_path writability check through the SAME
    # `_anchor_at_repo_root` helper that `src/apply/dedup.py` uses, so the
    # precheck reflects the actual open-path (repo-root anchor) instead of
    # a CWD-relative fiction. SQLite ``:memory:`` and ``file:`` URIs return
    # None (nothing to check on disk).
    ddp_target = _dedup_db_writability_target(apply_cfg["dedup_db_path"])
    if ddp_target is not None:
        ddp_anchor = _writable_ancestor(ddp_target)
        if not os.access(ddp_anchor, os.W_OK):
            raise ConfigError(
                f"apply.dedup_db_path: parent path is not writable: {ddp_anchor}"
            )

    # ── All validation passed — NOW emit warnings + create dirs ────────────
    if long_tail == "computer_use":
        # Ben's opt-in default OFF is expressed by the YAML default of `none`;
        # a live `computer_use` selection is a loud signal.
        _config_logger.warning("apply.long_tail.computer_use.enabled")

    for pkey in _PATH_DIR_KEYS:
        Path(apply_cfg[pkey]).mkdir(parents=True, exist_ok=True)
    # Same anchored target for mkdir — never mkdir a CWD-relative sibling of
    # the DB dedup.py actually opens against. None → SQLite special path,
    # nothing to mkdir.
    if ddp_target is not None:
        ddp_target.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    with open(ROOT / "config" / "settings.yaml") as f:
        return yaml.safe_load(f)


def load_project_bank() -> list[dict]:
    """Load projects + substitute {{USER_COMPANY}} tokens from settings.local.yaml.

    The template file carries {{USER_COMPANY}} where the user's real employer
    name should render. Substitution happens here so downstream consumers
    (resume_tailor + cover_letter) receive projects with the real name
    already substituted, and the LLM never sees the placeholder token.

    Fail-loud on missing settings.local.yaml OR missing user.company OR
    a token surviving substitution, per src/utils/user_company. Pre-fix
    behaviour silently shipped "At Acme Corp I built..." into a real
    cover letter; this raises rather than shipping the token OR falling
    back to a placeholder.
    """
    from src.utils.user_company import (
        assert_no_unsubstituted_tokens,
        load_user_company,
        substitute_user_company,
    )

    with open(ROOT / "templates" / "project_bank.yaml") as f:
        data = yaml.safe_load(f)
    projects = data.get("projects", [])

    user_company = load_user_company(ROOT)
    substituted = substitute_user_company(projects, user_company)
    assert_no_unsubstituted_tokens(substituted, context="project_bank after load")
    return substituted


class _NoopGmailClient:
    """No-auth stub matching the ``GmailClient`` method surface that the
    S17 auto-apply seam calls into. Used by ``--test`` mode so
    ``run_pipeline`` can invoke the seam without real Gmail credentials.

    Extracted to module scope (Phase 5 iter-2, finding M17) so the
    method contract can be verified against the real ``GmailClient`` in a
    unit test — a nested-in-main() class was invisible to tests, so
    ``send_with_labels(subject, body, to, labels, attachments)`` had drifted
    from the real ``send_with_labels(*, subject, body, to, labels=None,
    attachments=None)`` keyword-only shape without any test noticing.

    Every method signature MUST match the corresponding ``GmailClient``
    method (name + arity + kw-only markers). ``test_noop_gmail_client_matches_real_signatures``
    proves this at every test run.
    """

    def search(self, query: str, max_results: int = 100) -> list[dict]:
        return []

    def get_or_create_label(self, name: str) -> str:
        return f"stub:{name}"

    def send_with_labels(
        self,
        *,
        subject: str,
        body: str,
        to: str,
        labels: list[str] | None = None,
        attachments: list[Path] | None = None,
    ) -> tuple[str, str]:
        return ("stub_msg_id", "stub_thread_id")

    def apply_label(self, msg_id: str, label_id: str) -> None:
        return None

    def remove_label(self, msg_id: str, label_id: str) -> None:
        return None

    def reply_to_thread(self, thread_id: str, body: str) -> str:
        return "stub_reply_msg_id"


def _build_attachments(processed: list[dict]) -> list[Path]:
    """Flatten per-job (resume_pdf, resume_docx, cover_letter_pdf,
    cover_letter_docx) into a single deduped attachment list.

    Resilient to:
      - PDF fallback: renderer returns None in the pdf slot when no
        LibreOffice/docx2pdf is installed — those Nones are filtered out, so
        only real files are attached and the digest body can honestly say
        "DOCX only" instead of falsely claiming a PDF + DOCX pair exists.
      - Partial-rollout dicts: missing keys (e.g. 'resume_docx' from a stale
        producer) are tolerated via .get() instead of raising KeyError.
      - Duplicate paths (e.g. older callers that returned the same docx in
        both pdf and docx slots) are deduped so attachments don't double up.
    """
    keys = (
        "resume_pdf",
        "resume_docx",
        "cover_letter_pdf",
        "cover_letter_docx",
    )
    attachments: list[Path] = []
    seen: set[str] = set()
    for p in processed:
        for k in keys:
            path = p.get(k)
            if path is None:
                continue
            # Normalise to Path + canonical string key for dedup.
            path_obj = Path(path)
            key = str(path_obj)
            if key in seen:
                continue
            seen.add(key)
            attachments.append(path_obj)
    return attachments


def _adopt_jd_company(job: dict, jd_result, job_log) -> None:
    """When the alert email yielded no real company, use the one the JD fetch
    read from the posting page. Never overrides a parsed company and never
    accepts a call-to-action label. Runs before tailoring and rendering, so
    file names, prompts and the digest all see the adopted name."""
    if job.get("company") not in ("Unknown", "", None):
        return
    jd_company = (getattr(jd_result, "company", None) or "").strip()
    if not jd_company or is_cta_text(jd_company):
        return
    job["company"] = jd_company
    job_log.info("step.fetch_jd", company_source="jd_page", company=jd_company)


def run_pipeline(
    jobs: list[dict],
    config: dict,
    project_bank: list[dict],
    today: str,
    output_dir: Path,
    dry_run: bool = False,
    gmail_client=None,
) -> tuple[list[dict], list[dict], list]:
    """
    Process a list of parsed job dicts through the full pipeline.
    Returns (processed, skipped, apply_events).

    `apply_events` is the list of `ApplyEvent` items returned by the S12
    review poller (S17 seam). Empty list when `apply.enabled` is false or
    the poller failed. Callers may pass through as
    `compose_digest(processed, skipped, apply_events=apply_events)` for
    the S14 rollup.
    """
    # ── S3 config-gate: validate apply: block before any adapter code runs.
    # No-op when apply.enabled is false (soft-fail); on invalid config raises
    # ConfigError caught by main(). MUST run BEFORE the S17 auto-apply seam.
    _validate_apply_config(config)

    # ── S17 auto-apply seam: initialize once per run_pipeline invocation.
    # Called unconditionally (even when apply.enabled=false) so the S16 PII
    # scrubber (M9) is guaranteed active before any log line — including
    # contacts/hm_finder's raw-LLM-output warnings, which run regardless of
    # apply.enabled. See _seam.initialize() for the enabled-gated steps.
    # Threads apply.storage_state_dir into the S6 credentials backend, and
    # runs the S12 review poller once for the 24h/72h state machine.
    # Live-config guarantee (L14): apply_config is a REFERENCE, not a copy.
    from src.apply import _seam as _apply_seam
    # SG4 (Phase 3 xhigh iter-1): use setdefault so the SAME dict is threaded
    # through to the seam. `config.get('apply', {})` returns a fresh orphan
    # dict when 'apply' is missing, so any downstream mutation (including
    # a prior dry_run ratchet) would be lost. setdefault ensures the config
    # carries a live reference.
    apply_config = config.setdefault("apply", {})
    if not isinstance(apply_config, dict):
        # Defensive: `apply: null` / non-dict scalar. Reset to empty dict
        # on the outer config so the seam's _safe_apply_config sees it too.
        apply_config = {}
        config["apply"] = apply_config
    # SB2 (Phase 3 xhigh iter-1): DO NOT mutate `apply_config['dry_run']` here.
    # The pre-fix ratchet (`apply_config['dry_run'] = True`) was a one-way
    # flag that persisted for the lifetime of the config dict — a long-lived
    # process invoked once with `--test` (or any dry_run=True call) would
    # silently stay in dry_run forever on every subsequent call. Instead we
    # thread `dry_run` as an explicit kwarg to run_for_job; the seam OR's it
    # with the config-supplied value.
    # I2-B1: thread per-call dry_run into initialize so the review-loop
    # YES branch (execute_confirmed_submit → _AutoModeCtx) honors CLI
    # --dry-run even when config's apply.dry_run is false.
    apply_events = _apply_seam.initialize(config, gmail_client, dry_run=dry_run)

    processed = []
    skipped = []

    # H15 (Phase 6 audit): open Chromium ONCE for the whole batch and
    # thread the shared handle into every fetch. Pre-fix, the three
    # Playwright call sites inside fetch_job_description each did their
    # own pw.start() + chromium.launch() + browser.close(), so a 5-job
    # run with any fallbacks paid ~20-60s of pure startup/teardown. The
    # shared handle is only opened if there ARE jobs; an empty run
    # short-circuits and pays no launch cost. The wrapping try/finally
    # guarantees teardown even on an unexpected exception inside the loop.
    from contextlib import ExitStack
    _browser_stack = ExitStack()
    shared = _browser_stack.enter_context(shared_browser(headless=False)) if jobs else None
    try:
        for i, job in enumerate(jobs):
            job_log = log.bind(job_index=i, title=job["title"], company=job["company"])
            job_log.info("step.process_job", status="starting")

            try:
                # ── Fetch JD ─────────────────────────────────────────────────────
                jd_result = fetch_job_description(
                    url=job["url"],
                    timeout=config["scraper"]["timeout_seconds"],
                    min_length=config["scraper"]["min_jd_length"],
                    job_title=job.get("title", ""),
                    company=job.get("company", ""),
                    browser=shared,
                )
                if jd_result is None:
                    job_log.warning("step.fetch_jd", status="skipped", reason="JD retrieval failed")
                    skipped.append({**job, "reason": "JD retrieval failed"})
                    continue
                jd = jd_result.text
                # Surface ATS metadata onto the job dict for Phase 3 auto-apply.
                # Falls back to None when the JD came from a non-ATS source
                # (e.g. pure hiring.cafe or a company careers page).
                job["ats_apply_url"] = jd_result.ats_apply_url
                job["ats"] = jd_result.ats
                _adopt_jd_company(job, jd_result, job_log)
                job_log.info(
                    "step.fetch_jd",
                    status="success",
                    jd_length=len(jd),
                    ats=jd_result.ats,
                    ats_apply_url=jd_result.ats_apply_url,
                )
    
                # ── Classify lane ─────────────────────────────────────────────────
                lane = classify_lane(jd_text=jd, lanes_config=config["lanes"])
                job_log.info("step.classify_lane", lane=lane["name"])

                # NO WORK-AUTHORISATION GATE HERE, DELIBERATELY (Ben, 2026-08-06).
                # A gate belongs at this point: after the lane is known, before we
                # spend a tailoring call. It is absent because the hiring.cafe email
                # alerts that feed this pipeline already filter to US postings, where
                # Ben is authorised, so a gate here would re-check a condition the
                # source has already enforced.
                #
                # THE SAFETY THEREFORE LIVES IN A THIRD-PARTY FILTER SETTING THAT
                # NOTHING IN THIS CODEBASE CAN SEE OR ASSERT ON. Two changes put it
                # back on the table, and neither one will announce itself here:
                #   1. the hiring.cafe alert criteria are edited to drop the US condition
                #   2. jobs start arriving from any source other than those alerts
                # If you are adding a new job source, this is the comment you needed.

                # ── Tailor resume ─────────────────────────────────────────────────
                tailored_resume = tailor_resume(
                    jd_text=jd,
                    lane=lane,
                    project_bank=project_bank,
                    config=config["resume"],
                )
    
                # Parse-error sentinel (from src/utils/llm_json.LLMJsonParseError
                # fallback in resume_tailor). Distinct from legit-low-confidence:
                # parser-broke means we don't know the candidate's fit AT ALL, vs
                # confidence_score=0 which means we do know + they're a bad match.
                # Different failure modes with different remediation.
                parse_error = tailored_resume.get("_parse_error")
                if parse_error:
                    job_log.warning(
                        "step.tailor_resume",
                        status="skipped_parse_error",
                        parse_error=parse_error,
                    )
                    skipped.append({
                        **job,
                        "reason": f"Skipped — resume JSON parse error: {parse_error}",
                    })
                    continue

                confidence = tailored_resume.get("confidence_score", 100)
                min_confidence = config["resume"].get("min_confidence_score", 30)
                if confidence < min_confidence:
                    job_log.warning(
                        "step.tailor_resume",
                        status="skipped_low_confidence",
                        confidence=confidence,
                        threshold=min_confidence,
                    )
                    skipped.append({
                        **job,
                        "reason": f"Poor fit — confidence {confidence}/100 (threshold {min_confidence})",
                        "skip_kind": seen_jobs.LOW_CONFIDENCE,
                    })
                    continue
    
                # ── Write cover letter ────────────────────────────────────────────
                cover_letter = write_cover_letter(
                    jd_text=jd,
                    job=job,
                    lane=lane,
                    project_bank=project_bank,
                    config=config["cover_letter"],
                )
    
                # ── QA + auto-fix loop ────────────────────────────────────────────
                qa_passed = False
                for attempt in range(config["qa"]["max_retries"] + 1):
                    qa_result = run_qa(
                        tailored_resume=tailored_resume,
                        cover_letter=cover_letter,
                        jd_text=jd,
                        lane=lane,
                        config=config,
                    )
                    if qa_result["pass"]:
                        qa_passed = True
                        break
    
                    job_log.warning(
                        "step.qa",
                        attempt=attempt + 1,
                        errors=qa_result["errors"],
                    )
    
                    if attempt < config["qa"]["max_retries"]:
                        tailored_resume, cover_letter = auto_fix(
                            tailored_resume=tailored_resume,
                            cover_letter=cover_letter,
                            issues=qa_result["errors"],
                            jd_text=jd,
                            lane=lane,
                            project_bank=project_bank,
                        )
    
                # Copy-gate errors that survive every auto_fix attempt do NOT
                # drop the job: the documents are still rendered and the digest
                # says "copy check failed: <rule>" so a human fixes the wording.
                # Any other QA error (alone or mixed with copy errors) keeps
                # the original skip behaviour.
                copy_check_failed: list[str] = []
                if not qa_passed:
                    copy_errors = qa_result.get("copy_errors") or []
                    copy_messages = {c["message"] for c in copy_errors}
                    other_errors = [e for e in qa_result["errors"] if e not in copy_messages]
                    if other_errors or not copy_errors:
                        job_log.error("step.qa", status="failed_after_retries")
                        skipped.append({**job, "reason": "QA failed after retries"})
                        continue
                    copy_check_failed = sorted({c["rule_id"] for c in copy_errors})
                    job_log.warning(
                        "step.qa",
                        status="copy_check_failed_rendering_anyway",
                        rules=copy_check_failed,
                    )
    
                # ── Render DOCX + PDF ─────────────────────────────────────────────
                # DOCX is always produced; PDF is Optional (None when no
                # LibreOffice/docx2pdf is installed). Downstream code (digest body
                # + attachments) handles the None case explicitly.
                output_dir.mkdir(parents=True, exist_ok=True)
                resume_pdf, resume_docx = render_resume(
                    tailored_resume=tailored_resume,
                    lane=lane,
                    job=job,
                    date_str=today,
                    output_dir=output_dir,
                )
                cl_pdf, cl_docx = render_cover_letter(
                    cover_letter=cover_letter,
                    job=job,
                    date_str=today,
                    output_dir=output_dir,
                )
                job_log.info(
                    "step.render_documents",
                    resume_pdf=str(resume_pdf) if resume_pdf else None,
                    resume_docx=str(resume_docx),
                    cover_letter_pdf=str(cl_pdf) if cl_pdf else None,
                    cover_letter_docx=str(cl_docx),
                )
    
                # ── Hiring manager lookup ──────────────────────────────────────
                hm_info = None
                contacts_config = config.get("contacts", {})
                if contacts_config.get("enabled", False):
                    try:
                        hm_info = find_hiring_manager(
                            job=job,
                            jd_text=jd,
                            lane=lane["label"],
                            config=contacts_config,
                        )
                        if hm_info:
                            job_log.info("step.hm_lookup", name=hm_info["name"],
                                         confidence=hm_info["confidence"])
                        else:
                            job_log.info("step.hm_lookup", status="not_found")
                    except Exception as exc:
                        job_log.warning("step.hm_lookup", status="error", error=str(exc))
    
                # ── S17 auto-apply seam (per-job) ───────────────────────────────
                # Runs deferred inside `_apply_seam.run_for_job` — never raises;
                # returns ApplyResult or None. `apply_result` is stapled onto the
                # processed[] dict for the S14 digest rollup + downstream shape
                # stability. When apply.enabled is false, run_for_job returns
                # None immediately without importing the dispatcher stack.
                apply_result = _apply_seam.run_for_job(
                    job=job,
                    jd_text=jd,
                    lane=lane,
                    resume_path=resume_pdf,
                    cover_letter_path=cl_pdf,
                    resume_docx_path=resume_docx,
                    cover_letter_docx_path=cl_docx,
                    apply_config=apply_config,
                    job_log=job_log,
                    gmail_client=gmail_client,
                    # SB2: explicit per-call dry_run flag — the seam OR's it with
                    # apply_config.get('dry_run', False). This replaces the pre-fix
                    # `apply_config['dry_run'] = True` one-way ratchet.
                    dry_run=dry_run,
                )
    
                processed_job = {
                    **job,
                    "lane": lane["label"],
                    "resume_pdf": resume_pdf,
                    "resume_docx": resume_docx,
                    "cover_letter_pdf": cl_pdf,
                    "cover_letter_docx": cl_docx,
                    "hiring_manager": hm_info,
                    "apply_result": apply_result,
                }
                if copy_check_failed:
                    processed_job["copy_check_failed"] = copy_check_failed
                processed.append(processed_job)
    
            except Exception as exc:
                job_log.error("step.process_job", status="error", error=str(exc), exc_info=True)
                skipped.append({**job, "reason": f"Unexpected error: {exc}"})
    finally:
        # H15: always tear down the shared Chromium — even if the loop
        # raised an unexpected exception past the inner per-job try/except.
        _browser_stack.close()

    # ── S17 auto-apply seam: finalize once per run_pipeline (retention).
    # Runs S15's `rotate(config)` inside its own try/except so a filesystem
    # error can never abort the pipeline. No-op when apply.enabled is false.
    _apply_seam.finalize(config)

    return processed, skipped, apply_events


def _parse_addr(from_header: str) -> str:
    """Extract the bare email address from a ``From:`` header, lowercased.

    ``email.utils.parseaddr`` handles both ``"Jane Doe <jane@example.com>"``
    and a bare ``jane@example.com``. Lowercasing makes the allowlist check
    case-insensitive.
    """
    return parseaddr(from_header or "")[1].strip().lower()


def _resolve_allowed_senders(raw) -> set[str]:
    """Resolve the configured link-submission allowlist to a set of lowercased
    addresses.

    Entries may be a literal address or an ``env:VARNAME`` reference (mirrors
    ``apply.fast_path_recipient`` at main.py:244). An ``env:`` entry whose var
    is unset contributes NOTHING — so an allowlist of only ``["env:MY_EMAIL"]``
    with ``MY_EMAIL`` unset resolves to the EMPTY set, i.e. FAIL-CLOSED (nobody
    allowed). This is the intended default per the weemeemee GATE (plan R3):
    the feature must never fail open into an LLM-spend relay.
    """
    out: set[str] = set()
    for entry in (raw or []):
        if not isinstance(entry, str) or not entry.strip():
            continue
        entry = entry.strip()
        if entry.startswith("env:"):
            val = os.environ.get(entry[len("env:"):], "")
            if val.strip():
                out.add(val.strip().lower())
        else:
            out.add(entry.lower())
    return out


def run_link_submissions(gmail, config, project_bank, today, dry_run=False):
    """HALF 2 orchestrator: process user-submitted hiring.cafe /job link emails
    and reply the digest to the SENDER.

    Reuses the existing pieces verbatim — ``run_pipeline`` (unchanged),
    ``_build_attachments``, ``compose_digest`` — this is a sibling orchestration
    entry, not a pipeline fork. Reply routing (the only multi-user piece) lives
    here: the digest goes to the message sender via
    ``gmail.send_email(to=sender)`` with a ``Re:`` subject (plan R5 — attachments
    survive; NOT ``reply_to_thread``, which cannot attach; NOT ``MY_EMAIL``,
    which stays the alert path). Each submission writes to its own per-message
    output subdir so concurrent submissions never collide.
    """
    gmail_cfg = config["gmail"]
    marker = gmail_cfg["link_submission_subject_contains"]
    processed_label = gmail_cfg["link_submission_processed_label"]
    max_per_submission = config.get("jobs", {}).get("max_per_submission", 10)

    # FAIL-CLOSED sender allowlist (plan R3 / weemeemee GATE): an un-allowlisted
    # sender is skipped with ZERO compute — no pipeline run, no reply — so the
    # feature can never become an open relay to Ben's Anthropic key. An empty
    # allowlist (e.g. env:MY_EMAIL with MY_EMAIL unset) allows NOBODY.
    allowed_senders = _resolve_allowed_senders(
        gmail_cfg.get("link_submission_allowed_senders", [])
    )
    if not allowed_senders:
        log.warning(
            "step.link_intake",
            status="allowlist_empty_fail_closed",
            reason="link_submission_allowed_senders resolved to empty; skipping all",
        )

    submissions = gmail.find_link_submissions(
        subject_marker=marker,
        processed_label=processed_label,
        max_results=max_per_submission,
    )
    if not submissions:
        log.info("step.link_intake", status="no_new_submissions")
        return

    apply_on = bool(config.get("apply", {}).get("enabled", False))

    for msg in submissions:
        sender = _parse_addr(msg.get("from", ""))

        # Fail-closed gate: skip un-allowlisted senders with zero compute — no
        # pipeline, no reply, no state change on untrusted mail.
        if sender not in allowed_senders:
            log.warning(
                "step.link_intake",
                status="sender_not_allowed",
                message_id=msg.get("id"),
            )
            continue

        links = extract_job_links(msg.get("body_text", ""), msg.get("html", ""))
        jobs = build_jobs_from_links(links, config=config)
        if not jobs:
            log.warning(
                "step.link_intake", status="no_jobs", message_id=msg.get("id")
            )
            if not dry_run:
                gmail.mark_processed(msg["id"], processed_label)
            continue

        output_dir = ROOT / "output" / today / str(msg["id"])
        processed, skipped, apply_events = run_pipeline(
            jobs=jobs,
            config=config,
            project_bank=project_bank,
            today=today,
            output_dir=output_dir,
            dry_run=dry_run,
            gmail_client=gmail,
        )

        attachments = _build_attachments(processed)
        digest_output = compose_digest(
            processed=processed,
            skipped=skipped,
            attachments=attachments,
            apply_events=apply_events if apply_on else None,
        )
        if isinstance(digest_output, str):
            body = digest_output
            extra_attachments: list = []
        else:
            body = digest_output.body
            extra_attachments = list(digest_output.attachments or [])
        attachments.extend(extra_attachments)

        if not dry_run:
            orig_subject = msg.get("subject", "") or "your hiring.cafe links"
            reply_subject = (
                orig_subject
                if orig_subject.lower().startswith("re:")
                else f"Re: {orig_subject}"
            )
            gmail.send_email(
                to=sender,
                subject=reply_subject,
                body_text=body,
                attachments=attachments,
            )
            log.info("step.link_reply", status="sent", message_id=msg["id"])
            gmail.mark_processed(msg["id"], processed_label)


def main() -> None:
    parser = argparse.ArgumentParser(description="Hiring.cafe job alert agent")
    parser.add_argument(
        "--test",
        action="store_true",
        help=(
            "Load from test_data/sample_alert.eml instead of Gmail. "
            "Skips Gmail auth, digest send, and mark-processed."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the full pipeline but skip sending digest and marking email processed.",
    )
    parser.add_argument(
        "--links",
        action="store_true",
        help=(
            "HALF 2 intake: process user-submitted hiring.cafe /job link emails "
            "(subject marker gmail.link_submission_subject_contains) and reply "
            "the digest to each SENDER. Mutually exclusive from the alert path."
        ),
    )
    args = parser.parse_args()

    config = load_config()
    project_bank = load_project_bank()
    # Fail loud at startup (not mid-run inside a per-job try/except) when the
    # allowed-employer list in config/settings.local.yaml is missing or empty.
    from src.utils.employers import get_allowed_employers
    get_allowed_employers()
    today = date.today().isoformat()

    # ── Test mode ─────────────────────────────────────────────────────────────
    if args.test:
        eml_path = ROOT / "test_data" / "sample_alert.eml"
        output_dir = ROOT / "test_data" / "output" / today

        log.info("pipeline.test_mode", eml=str(eml_path), output_dir=str(output_dir))
        jobs = parse_alert_from_eml(eml_path, max_jobs=config["jobs"]["max_per_run"])
        if not jobs:
            log.error("pipeline.test_mode", status="no_jobs_parsed")
            sys.exit(1)
        log.info("pipeline.test_mode", job_count=len(jobs))

        # H13 fix: pass a gmail_client even in --test mode. The seam's
        # poll_pending_reviews needs a client (or a stub) — passing
        # gmail_client=None would crash when the seam calls gmail.search().
        # A None-safe stub keeps --test hermetic (no real Gmail auth).
        # Phase 5 iter-2 (M17): _NoopGmailClient extracted to module scope
        # so tests can verify its method contract against GmailClient.
        try:
            processed, skipped, apply_events = run_pipeline(
                jobs=jobs,
                config=config,
                project_bank=project_bank,
                today=today,
                output_dir=output_dir,
                dry_run=True,
                gmail_client=_NoopGmailClient(),
            )
        except ConfigError as exc:
            print(f"config error: {exc}", file=sys.stderr)
            sys.exit(1)

        print(f"\n{'='*60}")
        print(f"TEST MODE COMPLETE  ({today})")
        print(f"{'='*60}")
        print(f"Processed : {len(processed)}")
        for p in processed:
            print(f"\n  • {p['title']} @ {p['company']}  [{p['lane']}]")

            # Resume: PDF is Optional. None → fallback mode (no PDF converter).
            if p["resume_pdf"] is None:
                print(f"    Resume (DOCX, no PDF converter) : {p['resume_docx']}")
            else:
                print(f"    Resume PDF                       : {p['resume_pdf']}")
                print(f"    Resume DOCX                      : {p['resume_docx']}")

            # Cover letter: same Optional-pdf handling.
            if p["cover_letter_pdf"] is None:
                print(f"    Cover Letter (DOCX, no PDF converter) : {p['cover_letter_docx']}")
            else:
                print(f"    Cover Letter PDF                       : {p['cover_letter_pdf']}")
                print(f"    Cover Letter DOCX                      : {p['cover_letter_docx']}")
            hm = p.get("hiring_manager")
            if hm:
                # PR #12 iter-2 sweep: same L2 class as digest.py hm-block.
                # `.get('title', 'N/A')` returns '' (not the default) when
                # the key exists with an empty value — same class the
                # digest sweep fixed. `hm['name']` and `hm['confidence']`
                # would also render blank tails on empty-string LLM output;
                # coerce all three to a fallback for --test print parity
                # with the production digest.
                hm_name = hm.get("name") or "Unknown"
                hm_title = hm.get("title") or "N/A"
                hm_conf = hm.get("confidence") or "N/A"
                print(f"    Hiring Manager       : {hm_name} — {hm_title} ({hm_conf})")
                if hm.get("linkedin_url"):
                    print(f"    LinkedIn             : {hm['linkedin_url']}")
                if hm.get("outreach_note"):
                    print(f"    Outreach Note        : {hm['outreach_note']}")
        print(f"\nSkipped   : {len(skipped)}")
        for s in skipped:
            print(f"  • {s['title']} @ {s['company']}  — {s['reason']}")
        print()
        return

    # ── Production / dry-run mode ─────────────────────────────────────────────
    from gmail.client import AuthError, GmailClient

    # SE5 (Phase 3 xhigh iter-1): catch AuthError from GmailClient() and exit
    # non-zero with a grep-able signal. Pre-fix: an expired-token AuthError
    # (raised by the B4 headless guard) propagated as an uncaught traceback
    # under a cron entrypoint — no structured event, no clear exit code,
    # operator only sees a stack trace in stderr.
    # I2-B2 (Phase 3 xhigh iter-2): also catch google.auth RefreshError.
    # SE5's original scope missed the "expired refresh grant" class — 60-day
    # Google inactivity, security event, or scope change all raise
    # RefreshError from creds.refresh(Request()), which the AuthError-only
    # catch let propagate as an uncaught traceback (the exact SE5 failure
    # mode).
    from google.auth.exceptions import RefreshError as _GoogleRefreshError
    try:
        gmail = GmailClient()
    except (AuthError, _GoogleRefreshError) as exc:
        # I2-B9: SD1 pattern — log exc_type only. print() still surfaces
        # str(exc) to stderr for operator diagnosis; only the structured
        # log line drops the payload-carrying string.
        log.error("gmail.auth_required", exc_type=type(exc).__name__)
        print(f"gmail auth required: {exc}", file=sys.stderr)
        sys.exit(2)

    # ── HALF 2: link-submission intake (mutually exclusive from the alert
    # path). Replies the digest to each SENDER, not MY_EMAIL. ──────────────
    if args.links:
        try:
            run_link_submissions(
                gmail=gmail,
                config=config,
                project_bank=project_bank,
                today=today,
                dry_run=args.dry_run,
            )
        except ConfigError as exc:
            print(f"config error: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    log.info("step.gmail_intake", status="starting")

    gmail_cfg = config["gmail"]
    alerts = gmail.find_unprocessed_alerts(
        sender=gmail_cfg["alert_sender"],
        subject_contains=gmail_cfg["alert_subject_contains"],
        processed_label=gmail_cfg["processed_label"],
        lookback_days=int(gmail_cfg.get("alert_lookback_days", DEFAULT_ALERT_LOOKBACK_DAYS)),
        max_results=int(gmail_cfg.get("max_alerts_per_run", DEFAULT_MAX_ALERTS_PER_RUN)),
    )

    if not alerts:
        log.info("step.gmail_intake", status="no_new_alerts")
        return

    log.info("step.gmail_intake", status="found_alerts", count=len(alerts))

    # Repeat-job record (utils/seen_jobs.py). Dry runs open it read-only so
    # they skip known jobs but never create or change the file. run_seen
    # carries jobs already handled earlier in THIS run across alerts.
    record = seen_jobs.SeenJobs(
        seen_jobs.record_path(config, ROOT),
        forget_after_days=seen_jobs.forget_after_days(config),
        read_only=bool(args.dry_run),
        warn=lambda event, **kw: log.warning(event, **kw),
    )
    run_seen: dict = {}

    # Oldest first. Each alert is labelled only after its digest is sent; the
    # first failure stops the run so it and every later alert stay unlabelled
    # and are retried next run, in order.
    total_processed = total_skipped = 0
    for alert in alerts:
        log.info("step.gmail_intake", status="processing_alert", message_id=alert["id"])
        ok, n_processed, n_skipped = _process_alert(
            gmail=gmail,
            alert=alert,
            config=config,
            project_bank=project_bank,
            today=today,
            dry_run=args.dry_run,
            record=record,
            run_seen=run_seen,
        )
        total_processed += n_processed
        total_skipped += n_skipped
        if not ok:
            log.warning("step.gmail_intake", status="stopped_on_failure", message_id=alert["id"])
            break

    log.info(
        "pipeline.complete",
        processed=total_processed,
        skipped=total_skipped,
        dry_run=args.dry_run,
    )


def _process_alert(
    *, gmail, alert, config, project_bank, today, dry_run, record=None, run_seen=None,
) -> tuple[bool, int, int]:
    """Run one alert end to end. Returns (ok, processed_count, skipped_count).

    ``ok`` is True when the alert is finished (digest sent and labelled, no
    jobs and labelled, or a dry run) and False when it must be retried, so
    the caller stops before touching later alerts.

    Jobs already written (or skipped as a poor fit) earlier in this run or in
    a recent run are not processed again; they are listed under Skipped in
    this alert's digest with their link. ``record`` is written only after the
    digest is sent and the alert labelled.
    """
    jobs = parse_alert_email(
        html_body=alert["html"],
        text_body=alert.get("text", ""),
        max_jobs=config["jobs"]["max_per_run"],
    )
    log.info("step.parse_jobs", job_count=len(jobs))

    if not jobs:
        log.warning("step.parse_jobs", status="no_jobs_found")
        if not dry_run:
            gmail.mark_processed(alert["id"], config["gmail"]["processed_label"])
        return True, 0, 0

    if run_seen is None:
        run_seen = {}
    jobs, repeats = seen_jobs.split_repeats(jobs, record, run_seen)
    if repeats:
        log.info(
            "step.skip_repeats",
            count=len(repeats),
            jobs=[f"{j['company']} | {j['title']}" for j in repeats],
        )
    if not jobs:
        log.info("step.skip_repeats", status="all_jobs_already_handled")
        if not dry_run:
            gmail.mark_processed(alert["id"], config["gmail"]["processed_label"])
        return True, 0, len(repeats)

    output_dir = ROOT / "output" / today
    try:
        processed, skipped, apply_events = run_pipeline(
            jobs=jobs,
            config=config,
            project_bank=project_bank,
            today=today,
            output_dir=output_dir,
            dry_run=dry_run,
            gmail_client=gmail,
        )
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        sys.exit(1)

    seen_jobs.remember_in_run(run_seen, processed=processed, skipped=skipped, today=today)
    pipeline_skipped = skipped
    skipped = skipped + repeats

    if dry_run:
        return True, len(processed), len(skipped)

    recipient = os.getenv("MY_EMAIL")
    if not recipient:
        log.error("step.send_digest", status="aborted", reason="MY_EMAIL not set")
        return False, len(processed), len(skipped)

    subject = config["gmail"]["digest_subject_template"].format(date=today)
    # S17 seam: when apply.enabled=true, compose_digest gets the
    # S12 review-poller output via apply_events kwarg (S14 rollup).
    # S14's contract: apply_events=None -> legacy str; any list
    # (even []) -> DigestPayload. We MUST pass the list (even empty)
    # when apply is enabled so the S14 extension surface stays live.
    # AUDIT: use _build_attachments() to filter None (docx-only lane)
    # + dedup, then hand the same list to compose_digest for the
    # PDF/DOCX detection note AND to gmail.send_digest for real send.
    attachments = _build_attachments(processed)

    _apply_on = bool(config.get("apply", {}).get("enabled", False))
    digest_output = compose_digest(
        processed=processed,
        skipped=skipped,
        attachments=attachments,
        apply_events=apply_events if _apply_on else None,
    )
    # S14 returns DigestPayload (namedtuple: body, attachments) when
    # apply_events is a list; a plain str otherwise. Normalize to
    # (body, extra_attachments).
    if isinstance(digest_output, str):
        body = digest_output
        extra_attachments: list = []
    else:
        body = digest_output.body
        extra_attachments = list(digest_output.attachments or [])
    # S14 review-required rows attach a confirmation screenshot;
    # append those AFTER the resume/cover-letter pairs so digest
    # ordering stays predictable.
    attachments.extend(extra_attachments)
    try:
        gmail.send_digest(
            to=recipient,
            subject=subject,
            body_text=body,
            attachments=attachments,
        )
        log.info("step.send_digest", status="sent", to=recipient)
        gmail.mark_processed(alert["id"], config["gmail"]["processed_label"])
    except Exception as exc:
        log.error("step.send_digest", status="failed", error=str(exc))
        return False, len(processed), len(skipped)

    # Digest sent and alert labelled: only now do these jobs count as done.
    if record is not None:
        n = record.record(processed=processed, skipped=pipeline_skipped, today=today)
        log.info("step.record_seen_jobs", recorded=n)
    return True, len(processed), len(skipped)


if __name__ == "__main__":
    main()
