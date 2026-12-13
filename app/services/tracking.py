"""
Open/click tracking for a job, via Alibaba's per-tag/per-sender statistics API.

Each job sends under its own tag (`job_{id}`), and every send requests
tracking (see app/tasks/send.py). This module creates that tag up front (once
per job, not per email — creating it is an API call) and reads the resulting
stats back for the job detail page.
"""
import logging
from datetime import date, timedelta

from alibabacloud_dm20151123 import models as dm_models

from app.services.alibaba_client import ensure_tag, get_client_for_account

logger = logging.getLogger(__name__)

# GetTrackListByMailFromAndTagName: "the time span ... cannot exceed 15 days."
MAX_SPAN_DAYS = 15


def job_tag_name(job) -> str:
    return f"job_{job.id}"


def ensure_job_tag(job, allocations) -> None:
    """
    Creates this job's tracking tag under every Alibaba account it sends
    from. Best-effort: a job must still send even if this fails (tracking
    data would just be missing for it), so failures are logged, not raised.
    """
    tag_name = job_tag_name(job)
    seen_account_ids = set()
    for allocation in allocations:
        sender = allocation.sender
        if sender is None or sender.account_id in seen_account_ids:
            continue
        seen_account_ids.add(sender.account_id)
        try:
            ensure_tag(get_client_for_account(sender.account), tag_name)
        except Exception:
            logger.exception(
                "Could not create tracking tag %s for account %s — sends will "
                "go out, but open/click tracking may be missing for them.",
                tag_name, sender.account.label,
            )


def job_tracking_stats(job):
    """
    Live totals for this job, summed across every sender it used. Returns
    None if there's nothing to look up yet (nothing sent), or a dict:
    {"total": int, "opens": int, "unique_opens": int, "open_rate": float,
     "clicks": int, "unique_clicks": int, "click_rate": float,
     "partial": bool, "window_truncated": bool}
    `partial` is True if the lookup failed for at least one sender.
    `window_truncated` is True if the job is older than the 15-day window
    this queries, so the numbers only cover its most recent 15 days.
    """
    senders = {a.sender for a in job.allocations if a.sender is not None}
    if not senders:
        return None

    sent_date = (job.started_at or job.created_at)
    sent_date = sent_date.date() if sent_date else date.today()
    end = date.today()
    window_start = end - timedelta(days=MAX_SPAN_DAYS - 1)
    start = max(sent_date, window_start)

    tag_name = job_tag_name(job)
    totals = {"total": 0, "opens": 0, "unique_opens": 0, "clicks": 0, "unique_clicks": 0}
    partial = False
    any_data = False

    for sender in senders:
        try:
            client = get_client_for_account(sender.account)
            body = client.get_track_list_by_mail_from_and_tag_name(
                dm_models.GetTrackListByMailFromAndTagNameRequest(
                    account_name=sender.email_address,
                    tag_name=tag_name,
                    start_time=start.isoformat(),
                    end_time=end.isoformat(),
                    page_number=1,
                    page_size=100,
                )
            ).body
        except Exception:
            logger.exception(
                "Tracking lookup failed for job %s, sender %s", job.id, sender.email_address
            )
            partial = True
            continue

        for row in getattr(body, "stat", None) or []:
            any_data = True
            totals["total"] += row.total_number or 0
            totals["opens"] += row.rcpt_open_count or 0
            totals["unique_opens"] += row.rcpt_unique_open_count or 0
            totals["clicks"] += row.rcpt_click_count or 0
            totals["unique_clicks"] += row.rcpt_unique_click_count or 0

    if not any_data and not partial:
        return None

    total = totals["total"]
    totals["open_rate"] = round(totals["unique_opens"] / total * 100, 1) if total else 0.0
    totals["click_rate"] = round(totals["unique_clicks"] / total * 100, 1) if total else 0.0
    totals["partial"] = partial
    totals["window_truncated"] = start > sent_date
    return totals
