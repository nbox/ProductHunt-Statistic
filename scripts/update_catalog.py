#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Update the daily Product Hunt catalog, README and archive.

Environment: PRODUCTHUNT_TOKEN (required), PH_TZ (default America/Los_Angeles),
DATE (optional YYYY-MM-DD). Empty days do not modify any files.
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

PH_ENDPOINT = "https://api.producthunt.com/v2/api/graphql"
README_PATH = "README.md"
START_TODAY = "<!-- START:PH_TODAY -->"
END_TODAY = "<!-- END:PH_TODAY -->"
START_ARCHIVE = "<!-- START:ARCHIVE -->"
END_ARCHIVE = "<!-- END:ARCHIVE -->"
PAGE_SIZE = 10
MAX_ATTEMPTS = 4
MAX_API_SECONDS = 50 * 60

QUERY_POSTS = r"""
query Posts($first: Int, $after: String, $postedAfter: DateTime, $postedBefore: DateTime) {
  posts(first: $first, after: $after, postedAfter: $postedAfter, postedBefore: $postedBefore) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        slug
        name
        tagline
        description
        url
        website
        votesCount
        commentsCount
      }
    }
  }
}
"""


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def md_escape_text(s: str) -> str:
    return (s or "").replace("\n", " ").replace("|", "\\|").strip()


def safe_link(label: str, url: str) -> str:
    label = md_escape_text(label)
    url = (url or "").strip()
    return f"[{label}](<{url}>)" if url else label


def html_compact(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    s = html.escape(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return s.replace("\n", "<br>")


def website_icon_link(website: str) -> str:
    w = (website or "").strip()
    return f"[🔗](<{w}>)" if w else "—"


def build_description_cell(tagline: str, description: str) -> str:
    short = html_compact(tagline)
    full = html_compact(description)
    if not short and not full:
        return "—"
    if not short and full:
        short = full
        if len(short) > 180:
            short = short[:177].rstrip() + "…"
    if not full:
        return short
    return (
        f"{short}<br>"
        f"<details><summary><strong>Full description</strong></summary><br>"
        f"{full}<br></details>"
    )


def rate_limit_wait(headers) -> int:
    """Product Hunt reset is seconds; Retry-After may also be an HTTP date."""
    delays = []
    reset = (headers.get("X-Rate-Limit-Reset") or "").strip()
    if reset.isdigit():
        delays.append(int(reset))
    retry_after = (headers.get("Retry-After") or "").strip()
    if retry_after.isdigit():
        delays.append(int(retry_after))
    elif retry_after:
        try:
            dt = parsedate_to_datetime(retry_after)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = (dt - datetime.now(timezone.utc)).total_seconds()
            delays.append(max(0, int(seconds) + 1))
        except (ValueError, TypeError, OverflowError):
            pass
    return max(15, max(delays, default=900) + 5)


def wait_before_retry(seconds: int, deadline: float, reason: str) -> None:
    if time.monotonic() + seconds + 45 > deadline:
        raise RuntimeError(f"{reason}: retry would exceed the API time budget; try later.")
    print(f"{reason}. Retrying in {seconds} seconds.", flush=True)
    time.sleep(seconds)


def ph_call(token: str, query: str, variables: dict, deadline: float | None = None) -> dict:
    if deadline is None:
        deadline = time.monotonic() + MAX_API_SECONDS
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = Request(
        PH_ENDPOINT,
        data=payload,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    for attempt in range(1, MAX_ATTEMPTS + 1):
        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            raise RuntimeError("Product Hunt API time budget exhausted.")
        print(f"Product Hunt API: attempt {attempt}/{MAX_ATTEMPTS}", flush=True)
        try:
            with urlopen(req, timeout=min(45, remaining_time)) as response:
                raw = response.read().decode("utf-8")
                print(
                    "Rate limit: "
                    f"remaining={response.headers.get('X-Rate-Limit-Remaining', 'unknown')}, "
                    f"limit={response.headers.get('X-Rate-Limit-Limit', 'unknown')}, "
                    f"reset={response.headers.get('X-Rate-Limit-Reset', 'unknown')}s",
                    flush=True,
                )
        except HTTPError as exc:
            status = exc.code
            headers = exc.headers or {}
            exc.close()
            if status == 429:
                print(
                    "HTTP 429: "
                    f"remaining={headers.get('X-Rate-Limit-Remaining', 'unknown')}, "
                    f"limit={headers.get('X-Rate-Limit-Limit', 'unknown')}, "
                    f"reset={headers.get('X-Rate-Limit-Reset', 'unknown')}, "
                    f"retry-after={headers.get('Retry-After', 'unknown')}",
                    flush=True,
                )
                if attempt == MAX_ATTEMPTS:
                    raise RuntimeError("Product Hunt API still returns HTTP 429 after retries.") from exc
                wait_before_retry(rate_limit_wait(headers), deadline, "HTTP 429: rate limited")
                continue
            if status in (500, 502, 503, 504):
                if attempt == MAX_ATTEMPTS:
                    raise RuntimeError(f"Product Hunt API HTTP {status} after retries.") from exc
                delay = 30 * attempt
                if headers.get("Retry-After"):
                    delay = max(delay, rate_limit_wait(headers))
                wait_before_retry(delay, deadline, f"HTTP {status}")
                continue
            if status in (401, 403):
                raise RuntimeError(f"Product Hunt API HTTP {status}: check PRODUCTHUNT_TOKEN and API access.") from exc
            raise RuntimeError(f"Product Hunt API HTTP {status}.") from exc
        except (URLError, TimeoutError, ConnectionError) as exc:
            if attempt == MAX_ATTEMPTS:
                raise RuntimeError("Product Hunt API network failure after retries.") from exc
            wait_before_retry(30 * attempt, deadline, "Product Hunt API network error")
            continue

        out = json.loads(raw)
        if out.get("errors"):
            raise RuntimeError(json.dumps(out["errors"], ensure_ascii=False))
        if not isinstance(out.get("data"), dict):
            raise RuntimeError("Product Hunt API returned no valid data.")
        return out["data"]
    raise RuntimeError("Product Hunt API request failed.")


def get_target_day(tz_name: str) -> tuple[datetime, datetime, str, str, str]:
    tz = ZoneInfo(tz_name)
    override = (os.getenv("DATE") or "").strip()
    if override:
        y, m, d = [int(x) for x in override.split("-")]
        start = datetime(y, m, d, 0, 0, 0, tzinfo=tz)
    else:
        now = datetime.now(tz)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return start, end, start.strftime("%d-%m-%Y"), start.strftime("%Y"), start.strftime("%m")


def fetch_posts_for_day(token: str, start_local: datetime, end_local: datetime) -> list[dict]:
    deadline = time.monotonic() + MAX_API_SECONDS
    after = None
    seen_cursors = set()
    items: list[dict] = []
    page_number = 0
    while True:
        page_number += 1
        vars_ = {
            "first": PAGE_SIZE,
            "after": after,
            "postedAfter": iso_z(start_local),
            "postedBefore": iso_z(end_local),
        }
        print(f"Fetching page {page_number} (up to {PAGE_SIZE} products)", flush=True)
        data = ph_call(token, QUERY_POSTS, vars_, deadline=deadline)
        conn = data.get("posts")
        if not isinstance(conn, dict) or not isinstance(conn.get("edges"), list):
            raise RuntimeError("Invalid posts response; no reports will be updated.")
        edges = conn["edges"]
        for e in edges:
            node = (e or {}).get("node")
            if node:
                items.append(node)
        page = conn.get("pageInfo")
        if not isinstance(page, dict) or not isinstance(page.get("hasNextPage"), bool):
            raise RuntimeError("Invalid pagination response; no reports will be updated.")
        print(f"Page {page_number}: {len(edges)} records; total {len(items)}", flush=True)
        if not page["hasNextPage"]:
            break
        after = page.get("endCursor")
        if not after or after in seen_cursors:
            raise RuntimeError("Missing or repeated pagination cursor; no reports will be updated.")
        seen_cursors.add(after)
    return items


@dataclass
class DailyStats:
    launches: int
    total_votes: int
    avg_votes: float
    median_votes: float
    total_comments: int
    avg_comments: float
    median_comments: float


def compute_daily_stats(posts: list[dict]) -> DailyStats:
    votes = sorted(int(p.get("votesCount") or 0) for p in posts)
    comments = sorted(int(p.get("commentsCount") or 0) for p in posts)
    n = len(posts)

    def median(values):
        if not n:
            return 0.0
        if n % 2:
            return float(values[n // 2])
        return (values[n // 2 - 1] + values[n // 2]) / 2.0

    return DailyStats(
        launches=n,
        total_votes=sum(votes),
        avg_votes=sum(votes) / n if n else 0.0,
        median_votes=median(votes),
        total_comments=sum(comments),
        avg_comments=sum(comments) / n if n else 0.0,
        median_comments=median(comments),
    )


def render_posts_table(posts: list[dict]) -> str:
    lines = [
        "| # | App | Description | Votes | Comments | Website |",
        "|---:|---|---|---:|---:|---|",
    ]
    posts_sorted = sorted(posts, key=lambda p: int(p.get("votesCount") or 0), reverse=True)
    for i, p in enumerate(posts_sorted, 1):
        name = md_escape_text(p.get("name") or "")
        ph_url = (p.get("url") or "").strip()
        app_cell = safe_link(name, ph_url) if ph_url else name
        desc_cell = build_description_cell(p.get("tagline") or "", p.get("description") or "")
        votes = int(p.get("votesCount") or 0)
        comments = int(p.get("commentsCount") or 0)
        website_cell = website_icon_link(p.get("website") or "")
        lines.append(f"| {i} | {app_cell} | {desc_cell} | {votes} | {comments} | {website_cell} |")
    return "\n".join(lines) + "\n"


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def write_text(path: str, content: str) -> None:
    ensure_dir(os.path.dirname(path) or ".")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def replace_block(text: str, start: str, end: str, new_block: str) -> str:
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), flags=re.DOTALL)
    replacement = f"{start}\n{new_block}\n{end}"
    if pattern.search(text):
        return pattern.sub(lambda _: replacement, text, count=1)
    return text.rstrip() + "\n\n" + replacement + "\n"


def scan_archive_nav() -> str:
    years = sorted(
        (entry for entry in os.listdir(".") if entry.isdigit() and len(entry) == 4 and os.path.isdir(entry)),
        reverse=True,
    )
    if not years:
        return "_No reports yet._"
    lines: list[str] = []
    for y in years:
        months = sorted(
            (m for m in os.listdir(y) if m.isdigit() and len(m) == 2 and os.path.isdir(os.path.join(y, m))),
            reverse=True,
        )
        lines.append("<details>")
        lines.append(f"<summary>{y}</summary>\n")
        for m in months:
            month_dir = os.path.join(y, m)
            files = [f for f in os.listdir(month_dir) if f.lower().endswith(".md")]

            def sort_key(fn: str):
                try:
                    return datetime.strptime(fn[:-3], "%d-%m-%Y")
                except ValueError:
                    return datetime.min

            files.sort(key=sort_key, reverse=True)
            lines.append("  <details>")
            lines.append(f"  <summary>{m}</summary>\n")
            if not files:
                lines.append("  _Empty_\n")
                lines.append("  </details>\n")
                continue
            for fn in files:
                rel = f"{y}/{m}/{fn}"
                title = fn[:-3]
                lines.append(f"  - [{title}]({rel})")
            lines.append("\n  </details>\n")
        lines.append("</details>\n")
    return "\n".join(lines).rstrip() + "\n"


def summary_lines(stats: DailyStats) -> list[str]:
    return [
        f"- Launches: **{stats.launches}**",
        f"- Total votes: **{stats.total_votes}**",
        f"- Avg / Median votes: **{stats.avg_votes:.2f} / {stats.median_votes:.2f}**",
        f"- Total comments: **{stats.total_comments}**",
        f"- Avg / Median comments: **{stats.avg_comments:.2f} / {stats.median_comments:.2f}**",
    ]


def build_daily_report_md(tz_name: str, label_dd_mm_yyyy: str, stats: DailyStats,
                          posts: list[dict], rel_link_to_today: str) -> str:
    header = f"# Product Hunt — launches for {label_dd_mm_yyyy}\n"
    follow_me = "[![Follow me on Product Hunt](https://img.shields.io/badge/Follow%20me%20on%20Product%20Hunt-@nbox-orange?style=for-the-badge)](https://www.producthunt.com/@nbox)\n\n"
    summary = ["## Summary\n", *summary_lines(stats),
               f"- Report file: {safe_link(label_dd_mm_yyyy, rel_link_to_today)}", "\n"]
    launches = ["## Launches (sorted by votes)\n", render_posts_table(posts)]
    return header + follow_me + "\n".join(summary) + "\n" + "\n".join(launches)


def build_today_readme_block(tz_name: str, label_dd_mm_yyyy: str, stats: DailyStats,
                             posts: list[dict], rel_link_to_today: str) -> str:
    lines = [f"### {label_dd_mm_yyyy} ({tz_name})\n", *summary_lines(stats),
             f"- Full report: {safe_link(label_dd_mm_yyyy, rel_link_to_today)}\n", render_posts_table(posts)]
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    token = (os.getenv("PRODUCTHUNT_TOKEN") or "").strip()
    if not token:
        print("Missing env PRODUCTHUNT_TOKEN", file=sys.stderr)
        return 2
    tz_name = (os.getenv("PH_TZ") or "America/Los_Angeles").strip() or "America/Los_Angeles"
    start_local, end_local, label, year, month = get_target_day(tz_name)
    print(f"Updating Product Hunt report for {label} ({tz_name})", flush=True)
    posts = fetch_posts_for_day(token, start_local, end_local)
    if not posts:
        print("No launches found for selected day. Skipping all updates.")
        return 0
    if not os.path.exists(README_PATH):
        print("README.md not found. Create it first.", file=sys.stderr)
        return 3
    stats = compute_daily_stats(posts)
    daily_filename = f"{label}.md"
    daily_path = os.path.join(year, month, daily_filename)
    rel_link_to_today = f"{year}/{month}/{daily_filename}"
    daily_md = build_daily_report_md(tz_name, label, stats, posts, rel_link_to_today)
    today_block = build_today_readme_block(tz_name, label, stats, posts, rel_link_to_today)
    with open(README_PATH, "r", encoding="utf-8") as f:
        readme = f.read()
    write_text(daily_path, daily_md)
    print(f"Wrote/updated: {daily_path}")
    archive_block = scan_archive_nav()
    readme = replace_block(readme, START_TODAY, END_TODAY, today_block)
    readme = replace_block(readme, START_ARCHIVE, END_ARCHIVE, archive_block)
    write_text(README_PATH, readme)
    print("README updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
