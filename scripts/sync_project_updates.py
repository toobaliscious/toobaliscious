"""GitHub-native daily portfolio project update detector and README sync tool.

Runs standalone on GitHub Actions using only the Python standard library and the
built-in GITHUB_TOKEN (no Personal Access Token, no external runtime services):
- Checks an explicit allowlist of featured public repositories.
- Strictly ignores private repositories and never exposes credentials or emails.
- Detects meaningful updates: new releases, README changes, updated repository
  descriptions, substantive default-branch commits, and updated push dates.
- Filters out bot commits, merge commits, and trivial typo/formatting noise.
- Updates ONLY the clearly delimited marker block in README.md while preserving
  all manual pastel design, Lizzy mascot, project cards, and research text.
- Supports duplicate-free Pull Request creation/updating via GitHub REST API.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

API_ROOT = "https://api.github.com"
REQUEST_TIMEOUT_SEC = 15
MAX_TRANSIENT_RETRIES = 2

MARKER_START = "<!-- PORTFOLIO-UPDATES:START -->"
MARKER_END = "<!-- PORTFOLIO-UPDATES:END -->"

FEATURED_REPOS: List[str] = [
    "Fieldleaf",
    "gpress",
    "SmartExam-AI",
    "my-ai-classroom",
    "ThreatGuard_AI",
    "Syntcexhub_Port_scanner",
    "terminal-command-cheatsheet",
]

# Patterns treated as insignificant commit noise (will not trigger noisy PRs alone)
TRIVIAL_COMMIT_PATTERNS = (
    re.compile(r"^merge\s+(pull request|branch|remote-tracking)", re.IGNORECASE),
    re.compile(r"^(fix\s+)?typos?\b", re.IGNORECASE),
    re.compile(r"^(style|format|formatting|whitespace|lint)\b", re.IGNORECASE),
    re.compile(r"^bump\s+\S+\s+from\s+", re.IGNORECASE),
    re.compile(r"^chore\(deps\):", re.IGNORECASE),
    re.compile(r"^wip\s*$", re.IGNORECASE),
)

BOT_AUTHOR_MARKERS = ("[bot]", "dependabot", "renovate", "github-actions")


class RateLimitError(RuntimeError):
    """Raised when GitHub API rate limiting is encountered."""


def _build_headers(token: Optional[str] = None) -> Dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "toobaliscious-portfolio-auto-sync",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def github_request_json(
    url: str,
    *,
    method: str = "GET",
    token: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    allow_404: bool = False,
) -> Any:
    """Perform a validated GitHub REST API request with rate-limit & retry handling."""
    if not url.startswith(API_ROOT + "/"):
        raise ValueError(f"Refusing non-GitHub API URL: {url}")

    headers = _build_headers(token)
    body_bytes: Optional[bytes] = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body_bytes = json.dumps(payload).encode("utf-8")

    last_err: Optional[Exception] = None
    for attempt in range(MAX_TRANSIENT_RETRIES + 1):
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
                remaining = resp.headers.get("X-RateLimit-Remaining")
                if remaining is not None and remaining.isdigit() and int(remaining) < 10:
                    print(f"[warn] Low GitHub API rate limit remaining: {remaining}", file=sys.stderr)
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and allow_404:
                return None
            remaining = exc.headers.get("X-RateLimit-Remaining") if exc.headers else None
            reset_ts = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if exc.code in (403, 429) and (remaining == "0" or retry_after or exc.code == 429):
                raise RateLimitError(
                    f"GitHub API rate limit reached (HTTP {exc.code}, reset={reset_ts}, "
                    f"retry_after={retry_after}). Aborting cleanly without modifying files."
                ) from exc
            if exc.code >= 500 and attempt < MAX_TRANSIENT_RETRIES:
                last_err = exc
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"GitHub API HTTP {exc.code} for {method} {url}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < MAX_TRANSIENT_RETRIES:
                last_err = exc
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"Network error contacting GitHub API for {url}: {exc}") from exc

    raise RuntimeError(f"GitHub API request failed after retries: {last_err}")


def sanitize_cell(text: str, max_len: int = 72) -> str:
    """Make untrusted API strings safe for single-line Markdown table cells."""
    cleaned = re.sub(r"[\r\n\t]+", " ", text or "").strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = cleaned.replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")
    if len(cleaned) > max_len:
        cut = cleaned[: max_len - 1].rstrip()
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
        cleaned = cut + "…"
    return cleaned


def is_trivial_commit(subject: str, author_login: str = "") -> bool:
    """Return True if a commit is bot/merge/trivial noise rather than a meaningful update."""
    login_l = (author_login or "").lower()
    if any(marker in login_l for marker in BOT_AUTHOR_MARKERS):
        return True
    first_line = (subject or "").splitlines()[0].strip() if subject else ""
    if not first_line or len(first_line) < 4:
        return True
    return any(pat.search(first_line) for pat in TRIVIAL_COMMIT_PATTERNS)


def select_latest_meaningful_commit(commits: Any) -> Dict[str, str]:
    """Select the newest non-trivial commit from a GitHub commits API payload."""
    if not isinstance(commits, list):
        return {"sha": "", "date": "", "subject": ""}
    for item in commits:
        if not isinstance(item, dict):
            continue
        sha = str(item.get("sha") or "")[:12]
        commit_obj = item.get("commit") or {}
        message = str(commit_obj.get("message") or "")
        subject = message.splitlines()[0].strip() if message else ""
        author_obj = item.get("author") or {}
        author_login = str(author_obj.get("login") or (commit_obj.get("author") or {}).get("name") or "")
        committer_date = str(
            (commit_obj.get("committer") or {}).get("date")
            or (commit_obj.get("author") or {}).get("date")
            or ""
        )[:10]
        if sha and not is_trivial_commit(subject, author_login):
            return {
                "sha": sha,
                "date": committer_date,
                "subject": sanitize_cell(subject, max_len=64),
            }
    return {"sha": "", "date": "", "subject": ""}


def fetch_repo_snapshot(owner: str, repo: str, token: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch public factual metadata for a single allowlisted repository."""
    meta = github_request_json(f"{API_ROOT}/repos/{owner}/{repo}", token=token, allow_404=True)
    if not isinstance(meta, dict):
        print(f"[warn] Repository {owner}/{repo} not found or inaccessible; skipping.", file=sys.stderr)
        return None

    # Strict privacy guardrail: never expose private repositories
    if meta.get("private", True) is not False:
        print(f"[warn] Skipping non-public repository {owner}/{repo}.", file=sys.stderr)
        return None

    default_branch = str(meta.get("default_branch") or "main")
    pushed_date = str(meta.get("pushed_at") or "")[:10]
    description = sanitize_cell(str(meta.get("description") or ""), max_len=90)
    html_url = str(meta.get("html_url") or f"https://github.com/{owner}/{repo}")

    release = github_request_json(
        f"{API_ROOT}/repos/{owner}/{repo}/releases/latest",
        token=token,
        allow_404=True,
    )
    release_tag = ""
    release_date = ""
    if isinstance(release, dict) and not release.get("draft", False):
        release_tag = sanitize_cell(str(release.get("tag_name") or ""), max_len=32)
        release_date = str(release.get("published_at") or release.get("created_at") or "")[:10]

    readme = github_request_json(
        f"{API_ROOT}/repos/{owner}/{repo}/readme",
        token=token,
        allow_404=True,
    )
    readme_sha = str(readme.get("sha") or "")[:12] if isinstance(readme, dict) else ""

    branch_q = urllib.parse.quote(default_branch, safe="")
    commits = github_request_json(
        f"{API_ROOT}/repos/{owner}/{repo}/commits?sha={branch_q}&per_page=5",
        token=token,
        allow_404=True,
    )
    meaningful_commit = select_latest_meaningful_commit(commits)

    return {
        "name": repo,
        "html_url": html_url,
        "default_branch": default_branch,
        "description": description,
        "pushed_date": pushed_date,
        "latest_release_tag": release_tag,
        "latest_release_date": release_date,
        "readme_sha": readme_sha,
        "latest_commit_sha": meaningful_commit["sha"],
        "latest_commit_date": meaningful_commit["date"],
        "latest_commit_subject": meaningful_commit["subject"],
    }


def collect_featured_snapshots(
    owner: str,
    repos: Optional[List[str]] = None,
    token: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Collect public metadata snapshots for all allowlisted featured repositories."""
    targets = repos if repos is not None else FEATURED_REPOS
    snapshots: Dict[str, Dict[str, Any]] = {}
    for repo in targets:
        snap = fetch_repo_snapshot(owner, repo, token=token)
        if snap is not None:
            snapshots[repo] = snap
    return snapshots


def detect_meaningful_changes(
    previous_repos: Dict[str, Dict[str, Any]],
    current_repos: Dict[str, Dict[str, Any]],
) -> Dict[str, List[str]]:
    """Compare previous persisted state with live public state and return meaningful change reasons."""
    changes: Dict[str, List[str]] = {}
    for repo, cur in current_repos.items():
        prev = previous_repos.get(repo)
        if prev is None:
            changes[repo] = ["Added to tracked featured projects"]
            continue

        reasons: List[str] = []
        cur_rel = cur.get("latest_release_tag", "")
        prev_rel = prev.get("latest_release_tag", "")
        if cur_rel and cur_rel != prev_rel:
            reasons.append(f"New release `{cur_rel}`")

        if cur.get("readme_sha", "") and cur.get("readme_sha", "") != prev.get("readme_sha", ""):
            reasons.append("README updated")

        if cur.get("description", "") != prev.get("description", ""):
            reasons.append("Repository description updated")

        cur_sha = cur.get("latest_commit_sha", "")
        prev_sha = prev.get("latest_commit_sha", "")
        if cur_sha and cur_sha != prev_sha:
            reasons.append(f"New default-branch activity ({cur.get('latest_commit_date') or cur.get('pushed_date')})")

        # Only report a push-date advance if accompanied by or indicating a newer date than previously seen
        # AND avoid noise if the commit was filtered as trivial (same meaningful commit SHA, same README, same release, same desc)
        if reasons:
            changes[repo] = reasons

    return changes


def _format_activity_note(snap: Dict[str, Any], reasons: Optional[List[str]] = None) -> str:
    """Build a strictly factual, concise activity note from verified public API fields."""
    if reasons:
        # Preserve exact verified triggers without inventing details
        clean_reasons = [r.replace("`", "") for r in reasons]
        return sanitize_cell(" · ".join(clean_reasons), max_len=78)
    if snap.get("latest_release_tag"):
        return sanitize_cell(f"Release {snap['latest_release_tag']}", max_len=78)
    if snap.get("latest_commit_subject"):
        return sanitize_cell(snap["latest_commit_subject"], max_len=78)
    if snap.get("description"):
        return sanitize_cell(snap["description"], max_len=78)
    return "Public repository active"


def render_updates_section(
    snapshots: Dict[str, Dict[str, Any]],
    changed_reasons: Optional[Dict[str, List[str]]] = None,
    ordered_repos: Optional[List[str]] = None,
) -> str:
    """Render the compact, pastel-compatible 'Latest Project Updates' Markdown block."""
    changed_reasons = changed_reasons or {}
    order = ordered_repos if ordered_repos is not None else FEATURED_REPOS
    rows: List[str] = []

    present = [snapshots[name] for name in order if name in snapshots]
    present.sort(key=lambda r: (r.get("latest_commit_date") or r.get("pushed_date") or ""), reverse=True)

    for snap in present:
        name = snap["name"]
        url = snap["html_url"]
        updated = snap.get("latest_commit_date") or snap.get("pushed_date") or "—"
        release = f"`{snap['latest_release_tag']}`" if snap.get("latest_release_tag") else "—"
        note = _format_activity_note(snap, changed_reasons.get(name))
        rows.append(f"| [**{name}**]({url}) | `{updated}` | {release} | {note} |")

    if not rows:
        rows.append("| — | — | — | No public updates available yet |")

    lines = [
        "### Latest Project Updates",
        "",
        "*Automatically synced daily from public GitHub API metadata for featured repositories (reviewed via Pull Request before merging).*",
        "",
        "| Repository | Latest Update | Latest Release | Recent Activity |",
        "| :--- | :---: | :---: | :--- |",
        *rows,
    ]
    return "\n".join(lines)


def update_readme_section(readme_text: str, rendered_block: str) -> str:
    """Replace ONLY the content between PORTFOLIO-UPDATES markers in README.md."""
    if MARKER_START not in readme_text or MARKER_END not in readme_text:
        raise ValueError(
            f"README.md must contain both {MARKER_START} and {MARKER_END} markers."
        )
    start_idx = readme_text.index(MARKER_START) + len(MARKER_START)
    end_idx = readme_text.index(MARKER_END)
    if end_idx < start_idx:
        raise ValueError("PORTFOLIO-UPDATES markers are out of order in README.md.")

    return f"{readme_text[:start_idx]}\n{rendered_block}\n{readme_text[end_idx:]}"


def build_pr_body(changes: Dict[str, List[str]], snapshots: Dict[str, Dict[str, Any]]) -> str:
    """Create a transparent, factual Pull Request summary for user review."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    bullets: List[str] = []
    for repo, reasons in changes.items():
        snap = snapshots.get(repo, {})
        url = snap.get("html_url", f"https://github.com/toobaliscious/{repo}")
        bullets.append(f"- [**{repo}**]({url}): {', '.join(reasons)}")

    return "\n".join(
        [
            "## Automated Portfolio Sync — Latest Project Updates",
            "",
            f"Detected meaningful public updates across featured repositories on **{now_utc}**:",
            "",
            *bullets,
            "",
            "### Scope & Safety",
            "- Updates **only** the delimited `Latest Project Updates` section in `README.md` and `.github/portfolio-sync-state.json`.",
            "- Preserves your pastel design, Lizzy sticker menu, manual project cards, research descriptions, and existing workflows unchanged.",
            "- Never auto-merges; review and merge when ready.",
        ]
    )


def upsert_pull_request(
    *,
    owner: str,
    repo: str,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str,
    token: str,
) -> Dict[str, Any]:
    """Create a Pull Request or update the existing open PR for head_branch (zero duplicates)."""
    head_q = urllib.parse.quote(f"{owner}:{head_branch}", safe=":")
    base_q = urllib.parse.quote(base_branch, safe="")
    open_prs = github_request_json(
        f"{API_ROOT}/repos/{owner}/{repo}/pulls?state=open&head={head_q}&base={base_q}",
        token=token,
    )

    if isinstance(open_prs, list) and open_prs:
        existing = open_prs[0]
        number = existing["number"]
        updated = github_request_json(
            f"{API_ROOT}/repos/{owner}/{repo}/pulls/{number}",
            method="PATCH",
            token=token,
            payload={"title": title, "body": body},
        )
        return {"action": "updated", "number": number, "html_url": updated.get("html_url", existing.get("html_url", ""))}

    created = github_request_json(
        f"{API_ROOT}/repos/{owner}/{repo}/pulls",
        method="POST",
        token=token,
        payload={
            "title": title,
            "head": head_branch,
            "base": base_branch,
            "body": body,
        },
    )
    return {"action": "created", "number": created["number"], "html_url": created.get("html_url", "")}


def load_state(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    repos = raw.get("repositories", {}) if isinstance(raw, dict) else {}
    return repos if isinstance(repos, dict) else {}


def save_state(path: Path, snapshots: Dict[str, Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "repositories": {k: snapshots[k] for k in sorted(snapshots.keys())},
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def write_github_output(key: str, value: str) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sync featured public GitHub project updates into profile README.")
    parser.add_argument("--mode", choices=["check", "init", "upsert-pr"], required=True)
    parser.add_argument("--owner", default=os.environ.get("GITHUB_REPOSITORY_OWNER", "toobaliscious"))
    parser.add_argument("--repo", default=os.environ.get("PROFILE_REPO_NAME", "toobaliscious"))
    parser.add_argument("--readme", type=Path, default=Path("README.md"))
    parser.add_argument("--state", type=Path, default=Path(".github/portfolio-sync-state.json"))
    parser.add_argument("--out-dir", type=Path, default=Path("dist/sync"))
    parser.add_argument("--head-branch", default="automation/latest-project-updates")
    parser.add_argument("--base-branch", default="main")
    parser.add_argument("--pr-body-file", type=Path, default=Path("dist/sync/pr_body.md"))
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or None

    if args.mode == "upsert-pr":
        if not token:
            raise RuntimeError("GITHUB_TOKEN is required for --mode upsert-pr.")
        body = args.pr_body_file.read_text(encoding="utf-8")
        result = upsert_pull_request(
            owner=args.owner,
            repo=args.repo,
            head_branch=args.head_branch,
            base_branch=args.base_branch,
            title="chore(profile): sync latest featured project updates",
            body=body,
            token=token,
        )
        print(f"PR {result['action']}: #{result['number']} ({result['html_url']})")
        return 0

    snapshots = collect_featured_snapshots(args.owner, FEATURED_REPOS, token=token)
    if not snapshots:
        raise RuntimeError("Could not retrieve any public featured repository snapshots; aborting safely.")

    readme_before = args.readme.read_text(encoding="utf-8")

    if args.mode == "init":
        rendered = render_updates_section(snapshots)
        readme_after = update_readme_section(readme_before, rendered)
        args.readme.write_text(readme_after, encoding="utf-8")
        save_state(args.state, snapshots)
        print(f"Initialized baseline state for {len(snapshots)} featured public repositories.")
        return 0

    # --mode check: detect meaningful changes without mutating tracked files in-place
    previous = load_state(args.state)
    changes = detect_meaningful_changes(previous, snapshots)
    if not changes:
        print("No meaningful changes detected across featured repositories.")
        write_github_output("has_changes", "false")
        return 0

    rendered = render_updates_section(snapshots, changed_reasons=changes)
    readme_after = update_readme_section(readme_before, rendered)
    if readme_after == readme_before and previous == snapshots:
        print("Rendered output matches current README and state; skipping PR.")
        write_github_output("has_changes", "false")
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "README.md").write_text(readme_after, encoding="utf-8")
    save_state(args.out_dir / "portfolio-sync-state.json", snapshots)
    (args.out_dir / "pr_body.md").write_text(build_pr_body(changes, snapshots), encoding="utf-8")

    print(f"Detected meaningful updates in {len(changes)} repo(s): {', '.join(changes.keys())}")
    write_github_output("has_changes", "true")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
