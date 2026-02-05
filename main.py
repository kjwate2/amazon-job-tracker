import json
import os
import re
from dataclasses import dataclass
from email.message import EmailMessage
from smtplib import SMTP_SSL
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote

from playwright.sync_api import sync_playwright


US_STATES = {
    "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA","HI","ID","IL","IN","IA","KS","KY","LA","ME","MD",
    "MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ","NM","NY","NC","ND","OH","OK","OR","PA","RI","SC",
    "SD","TN","TX","UT","VT","VA","WA","WV","WI","WY","DC"
}


@dataclass(frozen=True)
class Job:
    key: str
    title: str
    location: str
    url: str
    state: str = ""


def _safe_str(x: Any) -> str:
    if x is None:
        return ""
    return str(x).strip()


def load_seen(path: str) -> Set[str]:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return set(map(str, data))
        if isinstance(data, dict) and "seen" in data and isinstance(data["seen"], list):
            return set(map(str, data["seen"]))
    except Exception:
        pass
    return set()


def save_seen(path: str, seen: Set[str]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"seen": sorted(seen)}, f, indent=2)
    os.replace(tmp, path)


def send_email_smtp(subject: str, body: str) -> None:
    host = os.environ.get("SMTP_HOST", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    pwd = os.environ.get("SMTP_PASS", "").strip()
    to_addr = os.environ.get("EMAIL_TO", "").strip()
    from_addr = os.environ.get("EMAIL_FROM", "").strip() or user
    port = int(os.environ.get("SMTP_PORT", "465").strip() or "465")

    if not (host and user and pwd and to_addr and from_addr):
        raise RuntimeError("Missing SMTP config env vars. Set SMTP_HOST/USER/PASS, EMAIL_TO, optionally EMAIL_FROM/PORT.")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(body)

    with SMTP_SSL(host, port) as smtp:
        smtp.login(user, pwd)
        smtp.send_message(msg)


def looks_like_job_dict(d: Dict[str, Any]) -> bool:
    title_keys = ("jobTitle", "title", "positionTitle", "roleName")
    id_keys = ("jobId", "jobID", "id", "requisitionId", "reqId")
    url_keys = ("jobUrl", "jobDetailUrl", "applyUrl", "url")

    has_title = any(k in d and _safe_str(d.get(k)) for k in title_keys)
    has_id = any(k in d and _safe_str(d.get(k)) for k in id_keys)
    has_url = any(k in d and _safe_str(d.get(k)) for k in url_keys)

    return has_title and (has_id or has_url)


def parse_state(location_text: str) -> str:
    loc = (location_text or "").strip()

    # Typical patterns: "Baltimore, MD" or "Baltimore MD"
    m = re.search(r"(?:,\s*|\s+)([A-Z]{2})\b", loc)
    if m:
        cand = m.group(1)
        if cand in US_STATES:
            return cand

    # Full name fallback
    if re.search(r"\bMaryland\b", loc, re.IGNORECASE):
        return "MD"

    return ""


def extract_job_fields(d: Dict[str, Any], base_url: str = "https://hiring.amazon.com") -> Optional[Job]:
    title = _safe_str(d.get("jobTitle") or d.get("title") or d.get("positionTitle") or d.get("roleName"))
    if not title:
        return None

    location = _safe_str(d.get("location") or d.get("city") or d.get("jobLocation") or d.get("primaryLocation"))
    if not location:
        locs = d.get("locations")
        if isinstance(locs, list) and locs:
            location = _safe_str(locs[0])

    job_id = _safe_str(d.get("jobId") or d.get("jobID") or d.get("requisitionId") or d.get("reqId") or d.get("id"))

    url = _safe_str(d.get("jobDetailUrl") or d.get("jobUrl") or d.get("applyUrl") or d.get("url"))
    if url and url.startswith("/"):
        url = base_url.rstrip("/") + url

    # Prefer structured state fields if present
    state = _safe_str(d.get("state") or d.get("stateCode"))
    state = state if state in US_STATES else ""

    if not state:
        state = parse_state(location)

    key = job_id or (title + "|" + location + "|" + url)
    key = key.strip()
    if not key:
        return None

    return Job(
        key=key,
        title=title,
        location=location,
        url=url or "",
        state=state
    )


def walk_json_for_jobs(obj: Any, out: List[Job]) -> None:
    if isinstance(obj, dict):
        if looks_like_job_dict(obj):
            job = extract_job_fields(obj)
            if job:
                out.append(job)
        for v in obj.values():
            walk_json_for_jobs(v, out)
    elif isinstance(obj, list):
        for item in obj:
            walk_json_for_jobs(item, out)


def dedupe_jobs(jobs: List[Job]) -> List[Job]:
    seen: Set[str] = set()
    uniq: List[Job] = []
    for j in jobs:
        if j.key in seen:
            continue
        seen.add(j.key)
        uniq.append(j)
    return uniq


def dom_fallback_extract(page) -> List[Job]:
    jobs: List[Job] = []
    anchors = page.query_selector_all("a[href]")
    for a in anchors:
        href = a.get_attribute("href") or ""
        if not re.search(r"job(detail|[-_]details)|jobId=", href, re.IGNORECASE):
            continue
        text = (a.inner_text() or "").strip()
        if not text or len(text) < 4:
            continue

        url = href
        if url.startswith("/"):
            url = "https://hiring.amazon.com" + url

        # No state/location in DOM fallback reliably
        jobs.append(Job(key=url, title=text, location="", url=url, state=""))
    return dedupe_jobs(jobs)


def fetch_jobs(url: str, headless: bool = True) -> List[Job]:
    captured: List[Job] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
            viewport={"width": 1280, "height": 900},
        )
        page = context.new_page()

        def on_response(resp):
            try:
                ct = (resp.headers or {}).get("content-type", "")
                if "application/json" not in ct:
                    return
                data = resp.json()
                jobs: List[Job] = []
                walk_json_for_jobs(data, jobs)
                if jobs:
                    captured.extend(jobs)
            except Exception:
                return

        page.on("response", on_response)

        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(10_000)
        browser.close()

    jobs = dedupe_jobs(captured)
    if jobs:
        return jobs

    # DOM fallback if JSON capture finds nothing
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(8_000)
        jobs = dom_fallback_extract(page)
        browser.close()
    return jobs


def is_maryland(job: Job) -> bool:
    if job.state == "MD":
        return True
    if re.search(r"\bMaryland\b", job.location or "", re.IGNORECASE):
        return True
    # Common format: "City, MD"
    if re.search(r"\bMD\b", job.location or ""):
        # Avoid false positives like "MDS" etc by requiring word boundary
        if re.search(r"(?:,\s*|\s)\bMD\b", job.location):
            return True
    return False


def format_alert(new_jobs: List[Job]) -> str:
    lines = []
    for j in new_jobs:
        loc = f" ({j.location})" if j.location else ""
        link = f"\n  {j.url}" if j.url else ""
        lines.append(f"- {j.title}{loc}{link}")
    return "\n".join(lines)


def main() -> int:
    query = os.environ.get("AMZ_QUERY", "").strip()
    locale = os.environ.get("AMZ_LOCALE", "en-US").strip()
    seen_path = os.environ.get("SEEN_PATH", "seen_jobs.json").strip()
    headless = os.environ.get("HEADLESS", "1").strip() != "0"

    base = "https://hiring.amazon.com/app#/jobSearch"
    url = f"{base}?query={query and quote(query) or ''}&locale={quote(locale)}"

    jobs = fetch_jobs(url, headless=headless)
    if not jobs:
        print("No jobs extracted. Try HEADLESS=0 to debug visually.")
        return 2

    md_jobs = [j for j in jobs if is_maryland(j)]
    if not md_jobs:
        print(f"Extracted {len(jobs)} jobs, 0 appear to be in Maryland.")
        return 0

    seen = load_seen(seen_path)

    new = [j for j in md_jobs if j.key not in seen]
    for j in md_jobs:
        seen.add(j.key)
    save_seen(seen_path, seen)

    if not new:
        print(f"No new Maryland postings. Tracked total (MD keys): {len(seen)}")
        return 0

    subject = f"New Amazon postings in Maryland (MD): {len(new)}"
    body = "New Maryland postings found:\n\n" + format_alert(new) + f"\n\nTracked total (MD keys): {len(seen)}"
    print(body)

    if os.environ.get("SMTP_HOST"):
        send_email_smtp(subject, body)
        print("\nEmail sent.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
