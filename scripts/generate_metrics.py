"""Generate a clean light-pastel GitHub Metrics SVG using only Python stdlib & public REST API.

Zero Personal Access Token (PAT) required:
- Reads public profile and public owned non-fork repository metadata via GitHub REST API.
- Runs unauthenticated against public endpoints; fails safely on rate limits without
  writing or overwriting the output SVG.
- Validates URLs, XML-escapes all dynamic text, validates generated XML, and writes atomically.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Tuple

API_ROOT = "https://api.github.com"
IGNORED_LANGUAGES = {"HTML", "CSS"}
MAX_LANGUAGES = 6
REQUEST_TIMEOUT_SEC = 15
MAX_TRANSIENT_RETRIES = 2

# Soft pastel academic palette (soft blue, lavender, pastel pink, muted companions)
LANG_COLORS = [
    "#8BBCEB",  # soft blue
    "#C9B8E8",  # lavender
    "#F2C6D2",  # pastel pink
    "#A6D4C9",  # soft sage-mint
    "#B6CEEA",  # periwinkle mist
    "#CBD5E1",  # soft slate
]

STAT_BORDERS = ["#DCE8F7", "#E4DCF0", "#F4D8E0", "#DCE8F7"]


def github_get_json(url: str) -> Any:
    """Perform an unauthenticated GET against https://api.github.com with rate-limit & retry handling."""
    if not url.startswith(API_ROOT + "/"):
        raise ValueError(f"Refusing unexpected API URL: {url}")

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "toobaliscious-profile-metrics-generator",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    last_err: Exception | None = None
    for attempt in range(MAX_TRANSIENT_RETRIES + 1):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
                remaining = resp.headers.get("X-RateLimit-Remaining")
                if remaining is not None and remaining.isdigit() and int(remaining) < 5:
                    print(f"[warn] Low GitHub API rate-limit remaining: {remaining}", file=sys.stderr)
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            remaining = exc.headers.get("X-RateLimit-Remaining") if exc.headers else None
            reset_ts = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if exc.code in (403, 429) and (remaining == "0" or retry_after):
                raise RuntimeError(
                    f"GitHub API rate limit reached (HTTP {exc.code}, reset={reset_ts}, retry_after={retry_after}). "
                    "Aborting cleanly without overwriting published SVG."
                ) from exc
            if exc.code >= 500 and attempt < MAX_TRANSIENT_RETRIES:
                last_err = exc
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"GitHub API HTTP {exc.code} for {url}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < MAX_TRANSIENT_RETRIES:
                last_err = exc
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"Network error contacting GitHub API for {url}: {exc}") from exc

    raise RuntimeError(f"GitHub API request failed after retries: {last_err}")


def fetch_public_repos(username: str) -> List[Dict[str, Any]]:
    """Fetch all public owned repositories (paginated)."""
    repos: List[Dict[str, Any]] = []
    page = 1
    while True:
        url = f"{API_ROOT}/users/{username}/repos?type=owner&sort=updated&per_page=100&page={page}"
        batch = github_get_json(url)
        if not isinstance(batch, list) or not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return repos


def collect_metrics(username: str) -> Dict[str, Any]:
    """Collect public profile summary and owned non-fork language breakdown."""
    user = github_get_json(f"{API_ROOT}/users/{username}")
    repos = fetch_public_repos(username)

    owned_original = [
        r for r in repos if not r.get("fork", False) and not r.get("private", False)
    ]

    total_stars = sum(int(r.get("stargazers_count", 0) or 0) for r in owned_original)
    total_forks = sum(int(r.get("forks_count", 0) or 0) for r in owned_original)

    lang_bytes: Dict[str, int] = {}
    for repo in owned_original:
        lang_url = repo.get("languages_url")
        if isinstance(lang_url, str) and lang_url.startswith(API_ROOT + "/"):
            repo_langs = github_get_json(lang_url)
            if isinstance(repo_langs, dict):
                for lang, count in repo_langs.items():
                    if lang in IGNORED_LANGUAGES:
                        continue
                    if isinstance(count, int) and count > 0:
                        lang_bytes[lang] = lang_bytes.get(lang, 0) + count

    total_bytes = sum(lang_bytes.values())
    sorted_langs: List[Tuple[str, float]] = []
    if total_bytes > 0:
        ranked = sorted(lang_bytes.items(), key=lambda kv: kv[1], reverse=True)
        top = ranked[:MAX_LANGUAGES]
        top_sum = sum(v for _, v in top)
        for lang, val in top:
            sorted_langs.append((lang, (val / top_sum) * 100.0))

    created_year = str(user.get("created_at", ""))[:4] or "N/A"
    return {
        "username": username,
        "public_repos": len(owned_original),
        "stars": total_stars,
        "forks": total_forks,
        "member_since": created_year,
        "languages": sorted_langs,
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d UTC"),
    }


def render_svg(data: Dict[str, Any]) -> str:
    """Render a warm-ivory & pastel editorial SVG summary card and validate XML."""
    user = html.escape(str(data["username"]))
    updated = html.escape(str(data["updated_utc"]))
    langs: List[Tuple[str, float]] = data["languages"]

    width = 760
    height = 258
    bar_x = 28
    bar_y = 156
    bar_w = width - 56
    bar_h = 11

    segments: List[str] = []
    cursor_x = float(bar_x)
    for idx, (lang, pct) in enumerate(langs):
        seg_w = (pct / 100.0) * bar_w
        color = LANG_COLORS[idx % len(LANG_COLORS)]
        segments.append(
            f'<rect x="{cursor_x:.2f}" y="{bar_y}" width="{max(seg_w, 2.0):.2f}" '
            f'height="{bar_h}" fill="{color}"><title>{html.escape(lang)}: {pct:.1f}%</title></rect>'
        )
        cursor_x += seg_w

    legend_items: List[str] = []
    col_w = (width - 56) / 3.0
    for idx, (lang, pct) in enumerate(langs):
        col = idx % 3
        row = idx // 3
        lx = bar_x + col * col_w
        ly = 192 + row * 22
        color = LANG_COLORS[idx % len(LANG_COLORS)]
        legend_items.append(
            f'<circle cx="{lx + 5:.1f}" cy="{ly - 4:.1f}" r="4.5" fill="{color}" />'
            f'<text x="{lx + 16:.1f}" y="{ly:.1f}" class="legend-name">{html.escape(lang)}</text>'
            f'<text x="{lx + col_w - 18:.1f}" y="{ly:.1f}" text-anchor="end" class="legend-pct">{pct:.1f}%</text>'
        )

    if not langs:
        legend_items.append(
            f'<text x="{bar_x}" y="192" class="muted">No public programming language data available yet.</text>'
        )

    cards = [
        ("Original Public Repos", str(data["public_repos"])),
        ("GitHub Stars", str(data["stars"])),
        ("Public Forks", str(data["forks"])),
        ("Member Since", str(data["member_since"])),
    ]
    stat_svg: List[str] = []
    card_gap = 12
    card_w = (width - 56 - card_gap * 3) / 4.0
    for idx, (label, value) in enumerate(cards):
        cx = bar_x + idx * (card_w + card_gap)
        border = STAT_BORDERS[idx % len(STAT_BORDERS)]
        stat_svg.append(
            f'<rect x="{cx:.1f}" y="66" width="{card_w:.1f}" height="58" rx="12" '
            f'fill="#FFFFFF" stroke="{border}" stroke-width="1.2" />'
            f'<text x="{cx + 14:.1f}" y="91" class="stat-val">{html.escape(value)}</text>'
            f'<text x="{cx + 14:.1f}" y="111" class="stat-lbl">{html.escape(label)}</text>'
        )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Public GitHub overview and top languages for {user}">
  <defs>
    <linearGradient id="m-top" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#F2C6D2"/>
      <stop offset="50%" stop-color="#C9B8E8"/>
      <stop offset="100%" stop-color="#8BBCEB"/>
    </linearGradient>
    <clipPath id="card-clip">
      <rect x="0.75" y="0.75" width="{width - 1.5}" height="{height - 1.5}" rx="18" />
    </clipPath>
    <clipPath id="bar-clip">
      <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="5.5" />
    </clipPath>
  </defs>
  <style>
    .title {{ font-family: Georgia, "Times New Roman", serif; font-size: 18px; fill: #344054; }}
    .sub {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; fill: #667085; }}
    .sec {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 10.5px; font-weight: 600; fill: #667085; letter-spacing: 0.6px; }}
    .stat-val {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Helvetica, Arial, sans-serif; font-size: 19px; font-weight: 700; fill: #344054; }}
    .stat-lbl {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Helvetica, Arial, sans-serif; font-size: 11px; fill: #667085; }}
    .legend-name {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Helvetica, Arial, sans-serif; font-size: 12px; font-weight: 500; fill: #344054; }}
    .legend-pct {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; fill: #667085; }}
    .muted {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Helvetica, Arial, sans-serif; font-size: 11px; fill: #667085; }}
  </style>

  <g clip-path="url(#card-clip)">
    <rect x="0" y="0" width="{width}" height="{height}" fill="#FAF9F6" />
    <rect x="0" y="0" width="{width}" height="4" fill="url(#m-top)" />
  </g>
  <rect x="0.75" y="0.75" width="{width - 1.5}" height="{height - 1.5}" rx="18" fill="none" stroke="#E4DCF0" stroke-width="1.2" />

  <path d="M36 27 L38 32 L43 34 L38 36 L36 41 L34 36 L29 34 L34 32 Z" fill="#C9B8E8" />
  <text x="52" y="39" class="title">Public GitHub Overview</text>
  <text x="{width - bar_x}" y="38" text-anchor="end" class="sub">@{user} · Public REST API</text>
  <line x1="{bar_x}" y1="52" x2="{width - bar_x}" y2="52" stroke="#ECE6F4" stroke-width="1" />

  {"".join(stat_svg)}

  <text x="{bar_x}" y="145" class="sec">TOP LANGUAGES (OWNED NON-FORK PUBLIC REPOS · EXCL. HTML/CSS)</text>
  <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="5.5" fill="#EDEAF2" />
  <g clip-path="url(#bar-clip)">
    {"".join(segments)}
  </g>

  {"".join(legend_items)}

  <text x="{width - bar_x}" y="{height - 14}" text-anchor="end" class="muted">Updated {updated} · Zero-PAT workflow</text>
</svg>
"""
    ET.fromstring(svg)
    return svg


def write_svg_atomic(svg: str, out_path: Path) -> None:
    """Write validated SVG atomically so partial files are never left behind."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(svg, encoding="utf-8")
    tmp_path.replace(out_path)


def main() -> int:
    username = os.environ.get("GITHUB_USERNAME", "toobaliscious").strip()
    if not username:
        raise ValueError("GITHUB_USERNAME must not be empty.")
    out_path = Path(os.environ.get("OUTPUT_SVG", "dist/github-metrics.svg"))

    data = collect_metrics(username=username)
    svg = render_svg(data)
    write_svg_atomic(svg, out_path)
    print(f"Generated {out_path} ({len(svg)} bytes) for @{username}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
