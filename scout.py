import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


GITHUB_API_BASE = "https://api.github.com"
DEFAULT_LIMIT = 5
USER_AGENT = "scout-cli/0.1"


@dataclass
class Item:
    repo: str
    kind: str  # "commit" or "issue"
    title: str
    author: str
    date: datetime
    url: str


def _parse_iso8601(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _http_get_json(url: str, token: Optional[str]) -> List[Dict]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, headers=headers)
    with urlopen(req, timeout=20) as resp:
        data = resp.read().decode("utf-8")
        return json.loads(data)


def _get_repo_commits(repo: str, token: Optional[str], limit: int) -> List[Item]:
    url = f"{GITHUB_API_BASE}/repos/{repo}/commits?per_page={limit}"
    data = _http_get_json(url, token)
    items: List[Item] = []
    for entry in data:
        commit = entry.get("commit", {})
        author = commit.get("author", {}).get("name") or entry.get("author", {}).get("login") or "unknown"
        date_raw = commit.get("author", {}).get("date")
        if not date_raw:
            continue
        items.append(
            Item(
                repo=repo,
                kind="commit",
                title=commit.get("message", "").splitlines()[0].strip(),
                author=author,
                date=_parse_iso8601(date_raw),
                url=entry.get("html_url", ""),
            )
        )
    return items


def _get_repo_issues(repo: str, token: Optional[str], limit: int) -> List[Item]:
    url = f"{GITHUB_API_BASE}/repos/{repo}/issues?state=all&per_page={limit}"
    data = _http_get_json(url, token)
    items: List[Item] = []
    for entry in data:
        if "pull_request" in entry:
            continue
        date_raw = entry.get("created_at")
        if not date_raw:
            continue
        items.append(
            Item(
                repo=repo,
                kind="issue",
                title=entry.get("title", "").strip(),
                author=entry.get("user", {}).get("login") or "unknown",
                date=_parse_iso8601(date_raw),
                url=entry.get("html_url", ""),
            )
        )
    return items


KEYWORDS = {
    "perf": ["perf", "performance", "speed", "latency", "optimize", "optimization", "throughput"],
    "bugfix": ["fix", "bug", "regression", "crash", "error", "fault"],
    "infra": ["ci", "build", "pipeline", "deploy", "infra", "k8s", "docker"],
    "docs": ["doc", "docs", "readme", "guide", "tutorial"],
    "refactor": ["refactor", "cleanup", "rename", "restructure"],
    "feature": ["add", "introduce", "support", "feature", "new"],
    "security": ["security", "vuln", "cve", "auth", "encrypt"],
    "api": ["api", "endpoint", "schema", "contract", "rpc"],
    "ux": ["ui", "ux", "design", "layout", "theme", "visual"],
    "test": ["test", "coverage", "unit", "integration", "e2e"],
}


def _score_vibe(items: Iterable[Item]) -> List[Tuple[str, int]]:
    counts = {k: 0 for k in KEYWORDS}
    for item in items:
        text = f"{item.title}".lower()
        for tag, words in KEYWORDS.items():
            if any(word in text for word in words):
                counts[tag] += 1
    scored = sorted(((k, v) for k, v in counts.items() if v > 0), key=lambda x: x[1], reverse=True)
    return scored


def _summarize_vibe(items: List[Item]) -> List[str]:
    if not items:
        return ["No recent activity found."]
    scored = _score_vibe(items)
    if not scored:
        return ["Mixed maintenance work and incremental changes."]
    lines: List[str] = []
    for tag, count in scored[:3]:
        lines.append(f"{tag} emphasis ({count} mention{'s' if count != 1 else ''}).")
    return lines


def _load_config(path: str) -> Dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _combine_latest(items: List[Item], limit: int) -> List[Item]:
    return sorted(items, key=lambda x: x.date, reverse=True)[:limit]


def _format_item(item: Item, tracked_users: Iterable[str]) -> str:
    date_str = item.date.strftime("%Y-%m-%d")
    tracked = " [tracked]" if item.author.lower() in tracked_users else ""
    return f"- [{item.kind}] {date_str} {item.title} (by {item.author}){tracked}"


def _print_repo_section(repo: str, items: List[Item], tracked_users: Iterable[str]) -> None:
    print(f"{repo}")
    for line in _summarize_vibe(items):
        print(f"Vibe: {line}")
    for item in items:
        print(_format_item(item, tracked_users))
    print("")


def _summaries_to_markdown_table(summaries: List[Tuple[str, List[str]]]) -> str:
    lines = ["| Repo | Vibe Summary |", "| --- | --- |"]
    for repo, vibe_lines in summaries:
        summary = " ".join(vibe_lines) if vibe_lines else "No recent activity found."
        summary = summary.replace("|", "\\|")
        lines.append(f"| {repo} | {summary} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Scout GitHub activity.")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Number of items per repo")
    parser.add_argument(
        "--format",
        choices=["plain", "markdown"],
        default="plain",
        help="Output format. 'markdown' prints a Vibe Summaries table.",
    )
    args = parser.parse_args()

    config_path = os.path.abspath(args.config)
    try:
        config = _load_config(config_path)
    except FileNotFoundError:
        print(f"Config not found: {config_path}", file=sys.stderr)
        return 1

    repos = config.get("repos", [])
    tracked_users = {u.lower() for u in config.get("users", []) if isinstance(u, str)}
    if not repos:
        print("No repos configured.", file=sys.stderr)
        return 1

    token = os.getenv("GITHUB_TOKEN")
    if not token:
        print("Warning: GITHUB_TOKEN not set. You may hit low rate limits.", file=sys.stderr)

    summaries: List[Tuple[str, List[str]]] = []
    for repo in repos:
        try:
            commits = _get_repo_commits(repo, token, args.limit)
            issues = _get_repo_issues(repo, token, args.limit)
            combined = _combine_latest(commits + issues, args.limit)
            vibe_lines = _summarize_vibe(combined)
            summaries.append((repo, vibe_lines))
            if args.format == "plain":
                _print_repo_section(repo, combined, tracked_users)
            time.sleep(0.2)
        except HTTPError as e:
            print(f"{repo}: HTTP error {e.code}", file=sys.stderr)
        except URLError as e:
            print(f"{repo}: Network error {e.reason}", file=sys.stderr)

    if args.format == "markdown":
        print(_summaries_to_markdown_table(summaries))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
