"""Regression tests for the Dec 2026 zero-processed runs.

Every job was skipped with 'JD retrieval failed' because:
  * alert links moved from SendGrid to AWS SES (awstrack.me) wrapping, so the
    direct hiring.cafe step never fired;
  * DuckDuckGo answered with its 202 "anomaly" bot page, which was treated
    as a successful search;
  * hiring.cafe's Cloudflare hard-blocks headless Chromium (403), and the
    fetch did not wait for the challenge page to clear.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from scraper import jd_fetcher  # noqa: E402

AWS = (
    "https://185mhqcq.r.us-east-2.awstrack.me/L0/https:%2F%2Fhiringcafe.com%2Fjob%2F"
    "marketing-specialist-grand-living-jacksonville-florida-6uarah6mc8iwqf13%3Futm_source"
    "=saved-search%26utm_medium=Email/1/010f01a267662bb5-f81884e0/pgzAxfs2NwjN1wg1Tk8Q_niw0oI=258"
)


def test_awstrack_link_unwraps_to_hiringcafe_job():
    out = jd_fetcher._resolve_if_sendgrid(AWS, timeout=5)
    assert out.startswith(
        "https://hiringcafe.com/job/marketing-specialist-grand-living-jacksonville-florida-6uarah6mc8iwqf13"
    )
    assert jd_fetcher._is_hiringcafe_job_url(out)


def test_non_tracking_url_passes_through():
    u = "https://boards.greenhouse.io/acme/jobs/1"
    assert jd_fetcher._resolve_if_sendgrid(u, timeout=5) == u


def test_ddg_anomaly_page_is_not_a_search_result():
    resp = MagicMock(status_code=202, text="<html>" + "x" * 600 + "anomaly-modal</html>")
    client = MagicMock()
    client.__enter__.return_value.get.return_value = resp
    with patch.object(jd_fetcher.httpx, "Client", return_value=client), \
         patch.object(jd_fetcher, "_rate_limit_google"), \
         patch.object(jd_fetcher, "_browser_or_launch", side_effect=RuntimeError("no browser")):
        assert jd_fetcher._web_search("q", "ats") is None


def test_wait_past_challenge_returns_when_title_clears():
    page = MagicMock()
    page.title.side_effect = ["Just a moment...", "Attention Required! | Cloudflare", "Marketing Specialist at Grand Living"]
    with patch.object(jd_fetcher.time, "sleep"):
        assert jd_fetcher._wait_past_challenge(page, timeout_s=10) is True


def test_wait_past_challenge_gives_up():
    page = MagicMock()
    page.title.return_value = "Attention Required! | Cloudflare"
    with patch.object(jd_fetcher.time, "sleep"):
        assert jd_fetcher._wait_past_challenge(page, timeout_s=2) is False


def test_scraper_browser_launches_real_chrome_headed():
    pw = MagicMock()
    jd_fetcher.launch_scraper_browser(pw)
    kw = pw.chromium.launch.call_args.kwargs
    assert kw["channel"] == "chrome" and kw["headless"] is False
    assert "--disable-blink-features=AutomationControlled" in kw["args"]


GOOGLE_LOGIN = (
    "https://accounts.google.com/ServiceLogin?hl=en&continue=https://www.google.com/search"
    "%3Fq%3D%2522Marketing%2522%2Bsite%253Agreenhouse.io"
)


def test_search_link_with_ats_name_in_query_is_not_an_ats_hit():
    html = f'<a href="{GOOGLE_LOGIN}">Sign in</a><a href="https://job-boards.greenhouse.io/acme/jobs/9">x</a>'
    assert jd_fetcher._extract_urls_from_html(html, filter_domains=jd_fetcher.ATS_DOMAINS) == [
        "https://job-boards.greenhouse.io/acme/jobs/9"
    ]


def test_infer_ats_name_matches_host_not_query():
    assert jd_fetcher._infer_ats_name(GOOGLE_LOGIN) is None
    assert jd_fetcher._infer_ats_name("https://jobs.lever.co/acme/1") == "Lever"
