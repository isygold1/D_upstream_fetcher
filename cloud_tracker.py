#!/usr/bin/env python3
"""
Emulation Dependency Tracker v2
Tracks upstream releases for DXVK and related forks across GitHub/GitLab.
Posts grouped digests to Telegram with LLM-generated TL;DRs.
"""

from __future__ import annotations

import os
import json
import time
import logging
import textwrap
import html
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional
from enum import Enum

import requests

# ──────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────

class Platform(Enum):
    GITHUB = "GitHub"
    GITLAB = "GitLab"


@dataclass(frozen=True)
class TrackedRepo:
    """A single repository to track."""
    owner: str
    name: str
    platform: Platform = Platform.GITHUB

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def api_url(self) -> str:
        if self.platform == Platform.GITHUB:
            return f"https://api.github.com/repos/{self.full_name}/releases"
        return f"https://gitlab.com/api/v4/projects/{self.full_name.replace('/', '%2F')}/releases"

    @property
    def web_url(self) -> str:
        if self.platform == Platform.GITHUB:
            return f"https://github.com/{self.full_name}/releases"
        return f"https://gitlab.com/{self.full_name}/-/releases"


@dataclass
class Release:
    """Normalized release data."""
    tag: str
    title: str
    published_at: str
    url: str
    body: Optional[str] = None

    @property
    def short_date(self) -> str:
        return self.published_at.split(" ")[0] if self.published_at else "unknown"


@dataclass
class RepoUpdate:
    """Collected updates for one repository in this run."""
    repo: TrackedRepo
    releases: list[Release] = field(default_factory=list)  # chronological (oldest → newest)

    @property
    def latest(self) -> Release:
        return self.releases[-1]

    @property
    def backlog(self) -> list[Release]:
        return self.releases[:-1]


# ──────────────────────────────────────────────────────────────────────
# Repositories to track (edit here or load from config file)
# ──────────────────────────────────────────────────────────────────────

DEFAULT_REPOS = [
    TrackedRepo("doitsujin", "dxvk"),
    TrackedRepo("isygold", "vegas-releases"),
    TrackedRepo("The412Banner", "Bannerlator"),
    TrackedRepo("Digger1955", "dxvk-gplall"),
    TrackedRepo("netborg-afps", "dxvk-low-latency"),
    TrackedRepo("NVIDIAGameWorks", "dxvk-remix"),
    TrackedRepo("pythonlover02", "DXVK-Sarek"),
    TrackedRepo("Ph42oN", "dxvk-gplasync", Platform.GITLAB),
]

# ──────────────────────────────────────────────────────────────────────
# State & Logging
# ──────────────────────────────────────────────────────────────────────

STATE_FILE = Path("tracked_state.json")
LOG_FILE = Path("updates_log.md")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def load_state() -> dict[str, str]:
    """Returns {repo_full_name: latest_seen_tag}."""
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except json.JSONDecodeError:
        log.warning("State file corrupted, starting fresh")
        return {}


def save_state(state: dict[str, str]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def prepend_log(entries: list[str]) -> None:
    header = "# Emulation Dependency Updates Log\n\n"
    old = LOG_FILE.read_text() if LOG_FILE.exists() else ""
    if old.startswith(header):
        old = old[len(header):]
    LOG_FILE.write_text(header + "\n".join(entries) + "\n\n" + old)


# ──────────────────────────────────────────────────────────────────────
# HTTP Helpers
# ──────────────────────────────────────────────────────────────────────

class APIError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"Accept": "application/vnd.github.v3+json"})
    gh_token = os.getenv("GH_TOKEN")
    if gh_token:
        s.headers["Authorization"] = f"token {gh_token}"
    return s


def fetch_with_retry(
    session: requests.Session,
    url: str,
    *,
    retries: int = 2,
    backoff: float = 2.0,
) -> requests.Response:
    last_exc = None
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code == 200:
                return resp
            if 500 <= resp.status_code < 600 and attempt < retries:
                log.warning("HTTP %s for %s, retrying in %.1fs...", resp.status_code, url, backoff)
                time.sleep(backoff)
                continue
            raise APIError(f"HTTP {resp.status_code}", resp.status_code)
        except requests.RequestException as e:
            last_exc = e
            if attempt < retries:
                time.sleep(backoff)
    raise APIError(f"Request failed after {retries + 1} attempts: {last_exc}")


# ──────────────────────────────────────────────────────────────────────
# Release Fetching
# ──────────────────────────────────────────────────────────────────────

def fetch_github_releases(session: requests.Session, repo: TrackedRepo) -> list[Release]:
    resp = fetch_with_retry(session, repo.api_url)
    data = resp.json()
    releases = []
    for r in data:
        releases.append(Release(
            tag=r.get("tag_name", ""),
            title=r.get("name") or r.get("tag_name", ""),
            published_at=(r.get("published_at") or "").replace("T", " ").replace("Z", ""),
            url=r.get("html_url", ""),
            body=r.get("body"),
        ))
    return releases


def fetch_gitlab_releases(session: requests.Session, repo: TrackedRepo) -> list[Release]:
    resp = fetch_with_retry(session, repo.api_url)
    data = resp.json()
    releases = []
    for r in data:
        tag = r.get("tag_name", "")
        releases.append(Release(
            tag=tag,
            title=r.get("name") or tag,
            published_at=(r.get("released_at") or "").replace("T", " ").replace("Z", ""),
            url=f"https://gitlab.com/{repo.full_name}/-/releases/{tag}",
            body=r.get("description"),
        ))
    return releases


def fetch_releases(session: requests.Session, repo: TrackedRepo) -> list[Release]:
    try:
        if repo.platform == Platform.GITHUB:
            return fetch_github_releases(session, repo)
        return fetch_gitlab_releases(session, repo)
    except APIError as e:
        log.error("Failed to fetch %s: %s", repo.full_name, e)
        return []


# ──────────────────────────────────────────────────────────────────────
# LLM Summary (Groq)
# ──────────────────────────────────────────────────────────────────────

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
GROQ_MAX_TOKENS = int(os.getenv("GROQ_MAX_TOKENS", "300"))
GROQ_TIMEOUT = int(os.getenv("GROQ_TIMEOUT", "45"))


def llm_summarize(repo_name: str, title: str, tag: str, body: Optional[str]) -> Optional[str]:
    """Returns a 1-2 sentence developer-focused TL;DR, or None on failure."""
    if not GROQ_API_KEY or not body:
        log.debug("LLM skipped for %s: no API key or no body", repo_name)
        return None

    prompt = (
        f"Release notes for {repo_name} {tag} ({title}):\n\n{body[:4000]}\n\n"
        "Write a concise TL;DR (1–2 sentences) a developer would jot in a changelog — "
        "clear enough for someone skimming to understand what changed and why it matters. "
        "No markdown. Only state what the notes actually say — do not infer or add anything."
    )

    log.info("Requesting LLM summary for %s...", repo_name)
    try:
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": GROQ_MODEL,
                "max_tokens": GROQ_MAX_TOKENS,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": "You are a concise technical summarizer. Output ONLY the TL;DR summary (1-2 sentences). NEVER repeat the prompt, NEVER output reasoning, NEVER say 'We need to produce' or 'Here is the summary'. Just output the summary directly."},
                    {"role": "user", "content": "Release notes for example/repo v1.0.0 (Fix critical bug):\n\n- Fixed critical crash on startup\n- Improved performance by 20%\n\nWrite a concise TL;DR (1–2 sentences) a developer would jot in a changelog — clear enough for someone skimming to understand what changed and why it matters. No markdown. Only state what the notes actually say — do not infer or add anything."},
                    {"role": "assistant", "content": "v1.0.0 fixes a critical startup crash and improves performance by 20%."},
                    {"role": "user", "content": prompt},
                ],
            },
            timeout=GROQ_TIMEOUT,
        )
        if resp.status_code != 200:
            log.warning("LLM summary failed for %s: HTTP %s - %s", repo_name, resp.status_code, resp.text[:200])
            return None
        data = resp.json()
        msg = data["choices"][0]["message"]
        # Some reasoning models (like gpt-oss) put output in 'reasoning' field
        raw_summary = (msg.get("content") or msg.get("reasoning") or "").strip()
        
        # Filter out prompt echoing (common with reasoning models)
        prompt_echo_phrases = [
            "we need to produce",
            "here is the summary",
            "tl;dr",
            "summarizing the release notes",
            "concise tl;dr",
            "1-2 sentences",
            "must only",
            "only state what",
        ]
        
        summary = raw_summary
        lower = raw_summary.lower()
        if any(phrase in lower for phrase in prompt_echo_phrases):
            # This looks like prompt echoing, try to extract actual content
            # If reasoning contains the prompt but content is empty, we have a problem
            if not msg.get("content"):
                log.warning("LLM returned prompt echo for %s, skipping summary", repo_name)
                return None
            summary = msg.get("content", "").strip()
        
        if not summary:
            log.warning("LLM returned empty summary for %s | raw: %s", repo_name, str(data)[:300])
            return None
        
        log.info("LLM summary OK for %s: %s", repo_name, summary[:80])
        return summary
    except Exception as e:
        log.warning("LLM summary error for %s: %s", repo_name, e)
    return None


# ──────────────────────────────────────────────────────────────────────
# Telegram Formatting
# ──────────────────────────────────────────────────────────────────────

TG_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TG_MAX_LEN = 4096


import re
import html

def strip_html(text: str) -> str:
    """Remove HTML tags and decode entities."""
    # Remove img tags entirely (they're just noise in Telegram)
    text = re.sub(r'<img[^>]*>', '', text)
    # Remove all other tags but keep content
    text = re.sub(r'<[^>]+>', '', text)
    # Decode HTML entities
    text = html.unescape(text)
    return text


def format_notes(body: Optional[str], max_len: int = 2000) -> str:
    """Reformat release notes for Telegram — clean, readable, no HTML/MD debris."""
    if not body:
        return "_(no release notes provided)_"

    # First pass: strip HTML
    body = strip_html(body)

    lines = []
    for raw in body.strip().splitlines():
        line = raw.strip()
        if not line:
            continue
        # Headers → bold
        if line.startswith("#"):
            line = "▸ " + line.lstrip("#").strip()
        # Bullets → clean bullets
        elif line.startswith(("- ", "* ")):
            line = "  • " + line[2:].strip()
        # Numbered lists
        elif re.match(r'^\d+\.\s', line):
            line = "  • " + re.sub(r'^\d+\.\s*', '', line)
        # Strip Markdown formatting chars that break Telegram
        for ch in ["**", "__", "`", "*", "_", "[", "]", "(", ")"]:
            line = line.replace(ch, "")
        # Collapse multiple spaces
        line = re.sub(r'\s{2,}', ' ', line)
        if line:
            lines.append(line)

    text = "\n".join(lines)
    if len(text) > max_len:
        text = textwrap.shorten(text, max_len, placeholder="\n    …")
    return text


def build_digest(updates: list[RepoUpdate]) -> str:
    """Build one grouped Telegram message per run — beautiful, structured, readable."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    divider = "━" * 32
    sections = [
        f"📦 <b>Dependency Tracker</b>",
        f"⏰ {ts}",
        divider,
    ]

    for i, u in enumerate(updates, 1):
        repo = u.repo
        latest = u.latest
        backlog = u.backlog

        # Platform badge
        platform_badge = "🐙" if repo.platform.value == "GitHub" else "🦊"

        lines = [
            f"{platform_badge} <b>{repo.full_name}</b>",
            f"   📍 {repo.platform.value}  ·  #{i}",
        ]

        if backlog:
            lines.append(f"   ⏫ <i>caught up:</i> <code>{backlog[0].tag}</code> → <code>{backlog[-1].tag}</code>  <i>({len(backlog)} versions)</i>")

        lines.append(f"   ✅ <b>Latest:</b> <code>{latest.tag}</code>  <i>({latest.short_date})</i>")

        takeaway = llm_summarize(repo.full_name, latest.title, latest.tag, latest.body)
        if takeaway:
            # Escape HTML in takeaway
            takeaway = html.escape(takeaway)
            lines.append(f"   💡 <i>{takeaway}</i>")

        notes = format_notes(latest.body)
        if notes != "_(no release notes provided)_":
            # notes already cleaned by format_notes (HTML stripped, entities unescaped)
            lines.append(f"   📋 <i>Excerpt:</i>")
            for nl in notes.splitlines():
                if nl.strip():
                    lines.append(f"      {nl}")

        lines.append(f"   🔗 <a href=\"{latest.url}\">View Release</a>")
        sections.append("\n".join(lines))
        sections.append(divider)

    # Footer
    sections.append(f"🤖 <i>Tracked: {len(updates)} repo(s)  ·  Auto-generated</i>")

    return "\n".join(sections[:-1])  # drop trailing divider


def send_telegram(message: str) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log.info("DEBUG: TG_BOT_TOKEN=%s, TG_CHAT_ID=%s", bool(TG_BOT_TOKEN), bool(TG_CHAT_ID))
        log.info("Telegram not configured — skipping notification")
        return False

    log.info("Sending Telegram notification (%d chars)...", len(message))
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"

    def try_send(parse_mode: Optional[str]) -> requests.Response:
        payload = {
            "chat_id": TG_CHAT_ID,
            "text": message,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return requests.post(url, json=payload, timeout=15)

    # Use HTML parse mode (cleaner, more reliable than Markdown)
    for mode in ("HTML", None):
        resp = try_send(mode)
        if resp.status_code == 200:
            log.info("Telegram notification sent successfully")
            return True
        if resp.status_code == 400 and mode == "HTML":
            continue  # retry without parse mode
        log.error("Telegram send failed: %s %s", resp.status_code, resp.text)
    return False


def send_digest_in_chunks(digest: str) -> None:
    """Split digest if > TG_MAX_LEN, one repo per message."""
    log.info("send_digest_in_chunks called, digest length: %d", len(digest))
    if len(digest) <= TG_MAX_LEN:
        log.info("Single message (<= %d chars), sending...", TG_MAX_LEN)
        send_telegram(digest)
        return

    log.info("Digest > %d chars, splitting...", TG_MAX_LEN)
    # Split by repo sections (divider-separated)
    divider = "━" * 32
    parts = digest.split("\n" + divider + "\n")
    header = parts[0] + "\n" + divider
    for part in parts[1:]:
        if not part.strip():
            continue
        chunk = header + "\n" + part
        send_telegram(chunk)


# ──────────────────────────────────────────────────────────────────────
# Main Tracker Logic
# ──────────────────────────────────────────────────────────────────────

def process_repo(
    repo: TrackedRepo,
    releases: list[Release],
    state: dict[str, str],
) -> Optional[RepoUpdate]:
    """Returns RepoUpdate if there are new releases, else None."""
    if not releases:
        log.info("No releases found for %s", repo.full_name)
        return None

    last_seen = state.get(repo.full_name)
    fresh = []
    for r in releases[:10]:  # look at most recent 10
        if r.tag == last_seen:
            break
        fresh.append(r)

    if not fresh:
        log.info("%s up to date at %s", repo.full_name, last_seen or "∅")
        return None

    fresh_chronological = list(reversed(fresh))
    update = RepoUpdate(repo=repo, releases=fresh_chronological)
    state[repo.full_name] = releases[0].tag  # newest tag becomes latest seen

    for r in fresh_chronological:
        log.info("🆕 NEW: %s %s", repo.full_name, r.tag)

    return update


def run_tracker(repos: list[TrackedRepo] = DEFAULT_REPOS) -> None:
    log.info("Starting ingestion run for %d repos...", len(repos))

    state = load_state()
    session = make_session()
    all_updates: list[RepoUpdate] = []
    log_entries: list[str] = []

    for repo in repos:
        releases = fetch_releases(session, repo)
        update = process_repo(repo, releases, state)
        if update:
            all_updates.append(update)
            for r in update.releases:
                log_entries.append(
                    f"- **{repo.full_name}** ({repo.platform.value}) | "
                    f"Tag: `{r.tag}` | *{r.published_at}* | [View Release]({r.url})"
                )

    if not all_updates:
        log.info("No new updates found.")
        return

    prepend_log(log_entries)
    save_state(state)

    digest = build_digest(all_updates)
    send_digest_in_chunks(digest)

    log.info("Logged %d new update(s) across %d repo(s).", len(log_entries), len(all_updates))


# ──────────────────────────────────────────────────────────────────────
# CLI Entry Point
# ──────────────────────────────────────────────────────────────────────

def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Emulation Dependency Tracker")
    parser.add_argument("--config", type=Path, help="JSON config file with repos list")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and log, but don't notify or persist")
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging")
    args = parser.parse_args()

    if args.verbose:
        log.setLevel(logging.DEBUG)

    repos = DEFAULT_REPOS
    if args.config:
        data = json.loads(args.config.read_text())
        repos = [TrackedRepo(**r) for r in data]

    if args.dry_run:
        log.info("DRY RUN — fetching only")
        session = make_session()
        for repo in repos:
            releases = fetch_releases(session, repo)
            log.info("%s: %d releases (latest: %s)", repo.full_name, len(releases), releases[0].tag if releases else "none")
        return

    run_tracker(repos)


if __name__ == "__main__":
    main()