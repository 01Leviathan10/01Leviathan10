#!/usr/bin/env python3
"""Generate self-hosted GitHub Telemetry SVG cards for 01Leviathan10.

Zero external dependencies (Python 3.10+ stdlib only).
Reads METRICS_TOKEN (preferred, full public+private scope) or GITHUB_TOKEN
(public fallback) from environment variables, queries the GitHub GraphQL API,
and renders two pixel-aligned dark/radical SVG cards:

  - assets/github-stats.svg
  - assets/top-languages.svg

Privacy guarantee: never writes private repository names into any output file.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

USERNAME = os.environ.get("GITHUB_USERNAME", "01Leviathan10")
GRAPHQL_URL = "https://api.github.com/graphql"
REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = REPO_ROOT / "assets"
STATE_FILE = ASSETS_DIR / "telemetry-state.json"

# Exclude markup/stylesheet/template noise from the Active Language Stack card
# so engineering languages reflect actual application & infrastructure code.
EXCLUDED_LANGUAGES = {
    "HTML",
    "CSS",
    "SCSS",
    "Sass",
    "Less",
    "Mako",
    "Jinja",
    "Batchfile",
    "Makefile",
}

# Only aggregate repositories pushed within the last N years for the Active Stack
ACTIVE_YEARS_WINDOW = 3

# High-contrast dark-theme palette overrides (prevents dark Linguist hexes like
# PowerShell #012456 from blending into the #141321 dark card surface).
DARK_PALETTE_OVERRIDES = {
    "Python": "#4B8BBE",
    "TypeScript": "#3178C6",
    "JavaScript": "#F8D847",
    "HCL": "#A78BFA",
    "PowerShell": "#5391FE",
    "PLpgSQL": "#38BDF8",
    "Dockerfile": "#2496ED",
    "Shell": "#7EE787",
    "Go": "#00ADD8",
    "C++": "#F34B7D",
    "C": "#94A3B8",
    "Rust": "#DEA584",
}

DISPLAY_NAMES = {
    "HCL": "Terraform (HCL)",
    "PLpgSQL": "SQL / PLpgSQL",
}


def _build_ssl_context() -> ssl.SSLContext:
    cafile = os.environ.get("SSL_CERT_FILE")
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    try:
        return ssl.create_default_context()
    except ssl.SSLError:
        # Windows cert stores occasionally contain a single malformed entry that breaks
        # bulk loading; load valid root certificates individually while keeping full TLS verification.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        if hasattr(ssl, "enum_certificates"):
            for store in ("ROOT", "CA"):
                for cert_bytes, encoding, trust in ssl.enum_certificates(store):
                    if encoding == "x509_asn" and (trust is True or "1.3.6.1.5.5.7.3.1" in (trust or ())):
                        try:
                            ctx.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(cert_bytes))
                        except ssl.SSLError:
                            continue
            return ctx
        raise


def graphql_request(token: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"{USERNAME}-profile-telemetry",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=_build_ssl_context()) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub GraphQL HTTP {exc.code}: {detail}") from exc
    if "errors" in body:
        raise RuntimeError(f"GitHub GraphQL error: {body['errors']}")
    return body["data"]


def fetch_profile_data(token: str, use_viewer: bool) -> dict[str, Any]:
    root_field = "viewer" if use_viewer else f'user(login: "{USERNAME}")'
    query = f"""
    query {{
      {root_field} {{
        login
        createdAt
        followers {{ totalCount }}
        contributionsCollection {{
          contributionYears
          totalCommitContributions
          totalPullRequestContributions
          totalIssueContributions
          totalRepositoryContributions
          restrictedContributionsCount
          contributionCalendar {{
            totalContributions
            weeks {{
              contributionDays {{
                contributionCount
                date
              }}
            }}
          }}
        }}
        repositories(first: 100, ownerAffiliations: OWNER, isFork: false, orderBy: {{field: PUSHED_AT, direction: DESC}}) {{
          totalCount
          nodes {{
            isPrivate
            pushedAt
            stargazerCount
            languages(first: 10, orderBy: {{field: SIZE, direction: DESC}}) {{
              edges {{
                size
                node {{
                  name
                  color
                }}
              }}
            }}
          }}
        }}
      }}
    }}
    """
    data = graphql_request(token, query)
    entity = data["viewer"] if use_viewer else data["user"]
    if not entity:
        raise RuntimeError("Could not resolve GitHub user from GraphQL response")

    # Fetch all-time yearly contribution totals across all contribution years
    years: list[int] = entity["contributionsCollection"].get("contributionYears") or []
    all_time_contributions = 0
    if years:
        year_blocks = []
        for year in years:
            year_blocks.append(
                f'y{year}: contributionsCollection(from: "{year}-01-01T00:00:00Z", to: "{year}-12-31T23:59:59Z") '
                f"{{ contributionCalendar {{ totalContributions }} }}"
            )
        years_query = f"query {{ {root_field} {{ {' '.join(year_blocks)} }} }}"
        years_data = graphql_request(token, years_query)
        years_entity = years_data["viewer"] if use_viewer else years_data["user"]
        for year in years:
            block = years_entity.get(f"y{year}") or {}
            cal = block.get("contributionCalendar") or {}
            all_time_contributions += int(cal.get("totalContributions") or 0)
    else:
        all_time_contributions = int(
            entity["contributionsCollection"]["contributionCalendar"]["totalContributions"]
        )

    entity["allTimeContributions"] = all_time_contributions
    return entity


def format_number(n: int) -> str:
    return f"{n:,}"


def format_bytes(size_bytes: int) -> str:
    if size_bytes >= 1_000_000:
        return f"{size_bytes / 1_000_000:.2f} MB"
    if size_bytes >= 1_000:
        return f"{size_bytes / 1_000:.0f} KB"
    return f"{size_bytes} B"


def compute_metrics(entity: dict[str, Any]) -> dict[str, Any]:
    now = dt.datetime.now(dt.timezone.utc)
    cutoff_year = now.year - (ACTIVE_YEARS_WINDOW - 1)
    cutoff_iso = f"{cutoff_year}-01-01T00:00:00Z"

    cc = entity["contributionsCollection"]
    cal = cc["contributionCalendar"]
    rolling_12m = int(cal["totalContributions"])
    all_time = int(entity["allTimeContributions"])

    weeks = cal.get("weeks") or []
    weekly_totals = [
        sum(int(day["contributionCount"]) for day in week.get("contributionDays") or [])
        for week in weeks
    ]
    recent_16_weeks = weekly_totals[-16:] if len(weekly_totals) >= 16 else weekly_totals
    active_weeks_12m = sum(1 for w in weekly_totals if w > 0)

    repos = entity["repositories"]["nodes"] or []
    total_repos = int(entity["repositories"]["totalCount"])
    private_repos = sum(1 for r in repos if r.get("isPrivate"))
    active_repos = [r for r in repos if (r.get("pushedAt") or "") >= cutoff_iso]
    total_stars = sum(int(r.get("stargazerCount") or 0) for r in repos)

    # Aggregate active engineering languages across recent repos
    lang_bytes: dict[str, int] = {}
    lang_colors: dict[str, str] = {}
    total_active_bytes = 0

    for repo in active_repos:
        for edge in repo.get("languages", {}).get("edges") or []:
            size = int(edge.get("size") or 0)
            node = edge.get("node") or {}
            name = node.get("name") or ""
            color = DARK_PALETTE_OVERRIDES.get(name) or node.get("color") or "#8b949e"
            if not name or size <= 0:
                continue
            total_active_bytes += size
            if name in EXCLUDED_LANGUAGES:
                continue
            lang_bytes[name] = lang_bytes.get(name, 0) + size
            lang_colors[name] = color

    sorted_langs = sorted(lang_bytes.items(), key=lambda kv: -kv[1])[:6]
    shown_total = sum(size for _, size in sorted_langs) or 1
    languages = [
        {
            "name": DISPLAY_NAMES.get(name, name),
            "raw_name": name,
            "bytes": size,
            "pct": round((size / shown_total) * 100.0, 1),
            "color": DARK_PALETTE_OVERRIDES.get(name) or lang_colors.get(name, "#8b949e"),
        }
        for name, size in sorted_langs
    ]

    created_year = int((entity.get("createdAt") or "2015")[:4])
    years_on_github = max(1, now.year - created_year)

    return {
        "updated_at": now.strftime("%Y-%m-%d"),
        "window_label": f"{cutoff_year}–{now.year}",
        "all_time_contributions": all_time,
        "rolling_12m_contributions": rolling_12m,
        "total_repos": total_repos,
        "private_repos_visible": private_repos,
        "active_repos_count": len(active_repos),
        "active_codebase_bytes": total_active_bytes,
        "total_stars": total_stars,
        "years_on_github": years_on_github,
        "active_weeks_12m": active_weeks_12m,
        "recent_16_weeks": recent_16_weeks,
        "languages": languages,
    }


def render_stats_svg(metrics: dict[str, Any]) -> str:
    width, height = 435, 198

    rows = [
        ("All-Time Contributions", format_number(metrics["all_time_contributions"]), "#fe428e"),
        ("Contributions (Last 12m)", format_number(metrics["rolling_12m_contributions"]), "#f8d847"),
        ("Owned Repositories", format_number(metrics["total_repos"]), "#a9fef7"),
        (f"Active Repos ({metrics['window_label']})", format_number(metrics["active_repos_count"]), "#7ee787"),
        ("Active Codebase", format_bytes(metrics["active_codebase_bytes"]), "#79c0ff"),
    ]

    row_svg_parts: list[str] = []
    start_y = 66
    step_y = 24
    for idx, (label, value, dot_color) in enumerate(rows):
        y = start_y + idx * step_y
        row_svg_parts.append(
            f'  <circle cx="24" cy="{y - 4}" r="3.2" fill="{dot_color}" />\n'
            f'  <text x="35" y="{y}" class="label">{html.escape(label)}</text>\n'
            f'  <text x="262" y="{y}" text-anchor="end" class="value">{html.escape(value)}</text>'
        )

    # 16-week telemetry sparkline bar chart on the right panel
    weeks = metrics["recent_16_weeks"] or [0] * 16
    max_w = max(weeks) if any(weeks) else 1
    chart_x = 286
    chart_y = 62
    chart_w = 124
    chart_h = 84
    bar_gap = 2.5
    n_bars = len(weeks)
    bar_w = (chart_w - bar_gap * (n_bars - 1)) / max(1, n_bars)

    bar_parts: list[str] = []
    for i, count in enumerate(weeks):
        bx = chart_x + i * (bar_w + bar_gap)
        if count == 0:
            bh = 3.0
            fill = "#2a2742"
        else:
            ratio = count / max_w
            bh = max(7.0, ratio * (chart_h - 6))
            if ratio >= 0.7:
                fill = "#fe428e"
            elif ratio >= 0.35:
                fill = "#f8d847"
            else:
                fill = "#a9fef7"
        by = chart_y + chart_h - bh
        bar_parts.append(
            f'  <rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="2" fill="{fill}" />'
        )

    tenure_text = f"{metrics['years_on_github']} yrs on GitHub"
    updated_text = f"Synced {metrics['updated_at']}"

    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Marko Milicevic GitHub Telemetry">
  <defs>
    <linearGradient id="bgGrad" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#141321" />
      <stop offset="100%" stop-color="#1b1830" />
    </linearGradient>
    <linearGradient id="accentLine" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#fe428e" />
      <stop offset="50%" stop-color="#f8d847" />
      <stop offset="100%" stop-color="#a9fef7" />
    </linearGradient>
  </defs>
  <style>
    .title {{ font: 700 15px 'Segoe UI', Ubuntu, -apple-system, BlinkMacSystemFont, sans-serif; fill: #fe428e; }}
    .badge {{ font: 600 10px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #a9fef7; }}
    .label {{ font: 500 12px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #c9d1d9; }}
    .value {{ font: 700 12.5px 'Cascadia Code', 'JetBrains Mono', Consolas, monospace; fill: #f8d847; }}
    .subhead {{ font: 600 10px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #8b949e; letter-spacing: 0.4px; }}
    .footer {{ font: 500 10px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #7d8590; }}
  </style>

  <rect x="0.75" y="0.75" width="{width - 1.5}" height="{height - 1.5}" rx="10" fill="url(#bgGrad)" stroke="#2e2a4a" stroke-width="1.5" />
  <rect x="20" y="38" width="{width - 40}" height="1.5" rx="1" fill="url(#accentLine)" opacity="0.65" />

  <!-- Header -->
  <circle cx="25" cy="22" r="4" fill="#7ee787" />
  <text x="36" y="26.5" class="title">GitHub Telemetry</text>
  <rect x="319" y="13" width="96" height="18" rx="9" fill="#231f3b" stroke="#363059" stroke-width="1" />
  <text x="367" y="25" text-anchor="middle" class="badge">{html.escape(tenure_text)}</text>

  <!-- Left column metrics -->
{chr(10).join(row_svg_parts)}

  <!-- Divider -->
  <line x1="274" y1="50" x2="274" y2="168" stroke="#2e2a4a" stroke-width="1" />

  <!-- Right column: 16-week pulse -->
  <text x="286" y="56" class="subhead">16-WEEK PULSE</text>
  <line x1="{chart_x}" y1="{chart_y + chart_h + 1}" x2="{chart_x + chart_w}" y2="{chart_y + chart_h + 1}" stroke="#2e2a4a" stroke-width="1" />
{chr(10).join(bar_parts)}
  <text x="286" y="164" class="footer">{metrics['active_weeks_12m']} active wks / 12m</text>

  <!-- Footer -->
  <text x="20" y="185" class="footer">@{html.escape(USERNAME)} • Native SVG Telemetry</text>
  <text x="{width - 20}" y="185" text-anchor="end" class="footer">{html.escape(updated_text)}</text>
</svg>
'''


def render_languages_svg(metrics: dict[str, Any]) -> str:
    width, height = 435, 198
    languages = metrics["languages"]

    bar_x = 20
    bar_y = 54
    bar_w = width - 40
    bar_h = 11

    # Build stacked progress bar segments
    segments: list[str] = []
    cursor_x = float(bar_x)
    total_pct = sum(lang["pct"] for lang in languages) or 100.0
    for idx, lang in enumerate(languages):
        seg_w = (lang["pct"] / total_pct) * bar_w
        if idx == len(languages) - 1:
            seg_w = max(0.0, (bar_x + bar_w) - cursor_x)
        segments.append(
            f'    <rect x="{cursor_x:.2f}" y="{bar_y}" width="{seg_w:.2f}" height="{bar_h}" fill="{lang["color"]}" />'
        )
        cursor_x += seg_w

    # 2-column legend (up to 6 items, 3 rows x 2 cols)
    legend_parts: list[str] = []
    col_x = [22, 226]
    start_y = 92
    row_step = 28

    for idx, lang in enumerate(languages[:6]):
        col = idx % 2
        row = idx // 2
        x = col_x[col]
        y = start_y + row * row_step
        size_label = format_bytes(lang["bytes"])
        pct_label = f"{lang['pct']:.1f}%"

        legend_parts.append(
            f'  <circle cx="{x + 4}" cy="{y - 4}" r="4.5" fill="{lang["color"]}" />\n'
            f'  <text x="{x + 15}" y="{y}" class="lang-name">{html.escape(lang["name"])}</text>\n'
            f'  <text x="{x + 186}" y="{y}" text-anchor="end" class="lang-pct">{html.escape(pct_label)}</text>\n'
            f'  <text x="{x + 15}" y="{y + 12}" class="lang-meta">{html.escape(size_label)}</text>'
        )

    window_badge = metrics["window_label"]
    updated_text = f"Synced {metrics['updated_at']}"

    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Marko Milicevic Active Language Stack">
  <defs>
    <linearGradient id="bgGradLang" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#141321" />
      <stop offset="100%" stop-color="#1b1830" />
    </linearGradient>
    <linearGradient id="accentLineLang" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#a9fef7" />
      <stop offset="50%" stop-color="#f8d847" />
      <stop offset="100%" stop-color="#fe428e" />
    </linearGradient>
    <clipPath id="barClip">
      <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="5.5" />
    </clipPath>
  </defs>
  <style>
    .title {{ font: 700 15px 'Segoe UI', Ubuntu, -apple-system, BlinkMacSystemFont, sans-serif; fill: #fe428e; }}
    .badge {{ font: 600 10px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #a9fef7; }}
    .lang-name {{ font: 600 12px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #e6edf3; }}
    .lang-pct {{ font: 700 12px 'Cascadia Code', 'JetBrains Mono', Consolas, monospace; fill: #f8d847; }}
    .lang-meta {{ font: 500 9.5px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #7d8590; }}
    .footer {{ font: 500 10px 'Segoe UI', Ubuntu, -apple-system, sans-serif; fill: #7d8590; }}
  </style>

  <rect x="0.75" y="0.75" width="{width - 1.5}" height="{height - 1.5}" rx="10" fill="url(#bgGradLang)" stroke="#2e2a4a" stroke-width="1.5" />
  <rect x="20" y="38" width="{width - 40}" height="1.5" rx="1" fill="url(#accentLineLang)" opacity="0.65" />

  <!-- Header -->
  <text x="20" y="26.5" class="title">Active Language Stack</text>
  <rect x="342" y="13" width="73" height="18" rx="9" fill="#231f3b" stroke="#363059" stroke-width="1" />
  <text x="378.5" y="25" text-anchor="middle" class="badge">{html.escape(window_badge)}</text>

  <!-- Stacked Language Bar -->
  <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="5.5" fill="#231f3b" />
  <g clip-path="url(#barClip)">
{chr(10).join(segments)}
  </g>

  <!-- Legend -->
{chr(10).join(legend_parts)}

  <!-- Footer -->
  <text x="20" y="185" class="footer">Owned non-fork codebases • Auto-updated</text>
  <text x="{width - 20}" y="185" text-anchor="end" class="footer">{html.escape(updated_text)}</text>
</svg>
'''


def main() -> int:
    metrics_token = os.environ.get("METRICS_TOKEN", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()

    token = metrics_token or github_token
    if not token:
        print("Error: set METRICS_TOKEN or GITHUB_TOKEN environment variable.", file=sys.stderr)
        return 1

    use_viewer = bool(metrics_token) or os.environ.get("FORCE_VIEWER", "").lower() == "true"
    entity = fetch_profile_data(token, use_viewer=use_viewer)
    metrics = compute_metrics(entity)

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    current_scope = "full" if metrics["private_repos_visible"] > 0 else "public"

    previous_state: dict[str, Any] = {}
    if STATE_FILE.exists():
        try:
            previous_state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous_state = {}

    # Guardrail: if running with default public-only GITHUB_TOKEN while full-scope
    # private+public SVGs are already committed, avoid overwriting them with an
    # incomplete public-only snapshot that drops private Python/TS repos.
    if current_scope == "public" and previous_state.get("scope") == "full":
        print(
            "INFO: Running with public-only GITHUB_TOKEN while full-scope SVGs exist. "
            "Preserving existing full-scope cards. Set repository secret METRICS_TOKEN "
            "(read:user + repo) to refresh private repo metrics automatically in CI."
        )
        return 0

    stats_svg = render_stats_svg(metrics)
    langs_svg = render_languages_svg(metrics)

    (ASSETS_DIR / "github-stats.svg").write_text(stats_svg, encoding="utf-8")
    (ASSETS_DIR / "top-languages.svg").write_text(langs_svg, encoding="utf-8")
    STATE_FILE.write_text(
        json.dumps(
            {
                "scope": current_scope,
                "updated_at": metrics["updated_at"],
                "window_label": metrics["window_label"],
                "all_time_contributions": metrics["all_time_contributions"],
                "rolling_12m_contributions": metrics["rolling_12m_contributions"],
                "total_repos": metrics["total_repos"],
                "active_repos_count": metrics["active_repos_count"],
                "top_languages": [
                    {"name": l["name"], "pct": l["pct"]} for l in metrics["languages"]
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    lang_summary = [f"{lang['name']} {lang['pct']}%" for lang in metrics["languages"]]
    print(
        f"Generated SVGs (scope={current_scope}): "
        f"all_time={metrics['all_time_contributions']}, "
        f"12m={metrics['rolling_12m_contributions']}, "
        f"repos={metrics['total_repos']}, "
        f"langs={lang_summary}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
