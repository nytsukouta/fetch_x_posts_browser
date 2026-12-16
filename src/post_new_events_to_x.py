from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib import error, parse, request

from event_candidate_rules import is_schedule_eligible_event, parse_iso_date
from flyer_index import verified_flyer_rows
from github_models_client import load_dotenv
from atomic_io import atomic_open
from manual_event_overrides import split_source_tweet_urls


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = ROOT_DIR / ".env"
DEFAULT_EVENTS_CSV = ROOT_DIR / "data" / "output" / "event_cumulative.csv"
DEFAULT_POSTED_LOG_CSV = ROOT_DIR / "data" / "output" / "posted_events.csv"
CREATE_TWEET_URL = "https://api.x.com/2/tweets"
DEFAULT_HASHTAG = ""
DEFAULT_HEADER = "北陸＋αの演劇スケジュールに新しい公演が追加されましたジョキャ！"
URL_LENGTH = 23
MAX_TWEET_LENGTH = 280
JST = timezone(timedelta(hours=9))


class DuplicateTweetContentError(RuntimeError):
    def __init__(self, details: str):
        super().__init__(details)
        self.details = details


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Post newly discovered theater events to X")
    parser.add_argument("--events-csv", default=str(DEFAULT_EVENTS_CSV), help="event_cumulative.csv のパス")
    parser.add_argument("--posted-log-csv", default=str(DEFAULT_POSTED_LOG_CSV), help="投稿済みイベント記録CSVのパス")
    parser.add_argument("--dry-run", action="store_true", help="投稿せず、作成されるポスト本文だけを表示する")
    parser.add_argument("--limit", type=int, default=None, help="投稿または dry-run 表示する件数上限")
    parser.add_argument("--hashtag", default=DEFAULT_HASHTAG, help="末尾に付けるハッシュタグ。既定では付けない")
    parser.add_argument("--header", default=DEFAULT_HEADER, help="投稿1行目の文言")
    parser.add_argument("--site-url", default="", help="公開中の schedule ページ URL。未指定時は GitHub Pages URL を推定")
    parser.add_argument(
        "--allowed-event-ids-csv",
        default="",
        help="投稿候補をこの CSV の event_id 集合だけに限定し重複を防ぐ (例: schedule_list.csv)。空ならフィルターしない",
    )
    return parser.parse_args()


def load_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_posted_event_ids(path: Path) -> set[str]:
    posted_ids: set[str] = set()
    for row in load_csv_rows(path):
        event_id = (row.get("event_id") or "").strip()
        if event_id:
            posted_ids.add(event_id)
    return posted_ids


def has_posted_on_jst_date(posted_rows: list[dict[str, str]], day: date) -> bool:
    """day（日本時間）に実際にXへ投稿済みなら True。重複扱いで記録だけした行は数えない。"""
    for row in posted_rows:
        if not (row.get("posted_tweet_id") or "").strip():
            continue
        try:
            posted_at = datetime.fromisoformat((row.get("posted_at") or "").strip())
        except ValueError:
            continue
        if posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)
        if posted_at.astimezone(JST).date() == day:
            return True
    return False


def load_allowed_event_ids(path: Path) -> set[str]:
    allowed_ids: set[str] = set()
    for row in load_csv_rows(path):
        event_id = (row.get("event_id") or "").strip()
        if event_id:
            allowed_ids.add(event_id)
    return allowed_ids


def is_current_or_upcoming_event(row: dict[str, str]) -> bool:
    effective_end_date = parse_iso_date(row.get("end_date") or "") or parse_iso_date(row.get("start_date") or "")
    if effective_end_date is None:
        return True
    return effective_end_date >= date.today()


def build_date_range(row: dict[str, str]) -> str:
    start_date = (row.get("start_date") or "").strip()
    end_date = (row.get("end_date") or "").strip()
    start_time = (row.get("start_time") or "").strip()
    if start_date and end_date and start_date != end_date:
        if start_time:
            return f"{start_date} - {end_date} {start_time}"
        return f"{start_date} - {end_date}"
    if start_date:
        if start_time:
            return f"{start_date} {start_time}"
        return start_date
    return ""


def choose_event_url(row: dict[str, str]) -> str:
    primary = (row.get("tweet_url") or "").strip()
    if primary:
        return primary
    for candidate in str(row.get("source_tweet_urls") or "").split(" | "):
        cleaned = candidate.strip()
        if cleaned:
            return cleaned
    return ""


def parse_github_remote(value: str) -> tuple[str, str] | None:
    cleaned = value.strip()
    https_match = re.match(r"https://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", cleaned)
    if https_match:
        return https_match.group(1), https_match.group(2)

    ssh_match = re.match(r"git@github\.com:([^/]+)/([^/]+?)(?:\.git)?$", cleaned)
    if ssh_match:
        return ssh_match.group(1), ssh_match.group(2)

    return None


def infer_public_site_url() -> str:
    git_config_path = ROOT_DIR / ".git" / "config"
    if not git_config_path.exists():
        return ""

    remote_url = ""
    in_origin = False
    for raw_line in git_config_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("["):
            in_origin = line == '[remote "origin"]'
            continue
        if in_origin and line.startswith("url ="):
            remote_url = line.split("=", 1)[1].strip()
            break

    parsed_remote = parse_github_remote(remote_url)
    if parsed_remote is None:
        return ""

    owner, repo = parsed_remote
    if repo.lower() == f"{owner.lower()}.github.io":
        return f"https://{repo}/"
    return f"https://{owner}.github.io/{repo}/"


def resolve_public_site_url(explicit_value: str) -> str:
    candidate = explicit_value.strip()
    if not candidate:
        candidate = os.getenv("PUBLIC_SITE_URL", "").strip() or os.getenv("SITE_URL", "").strip()
    if not candidate:
        candidate = infer_public_site_url()
    return candidate


def build_schedule_page_url(site_url: str, row: dict[str, str]) -> str:
    base_url = site_url.strip()
    if not base_url:
        return choose_event_url(row)

    event_id = (row.get("event_id") or "").strip()
    if not event_id:
        return base_url

    parsed = parse.urlsplit(base_url)
    query_pairs = parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_pairs = [(key, value) for key, value in query_pairs if key != "event"]
    query_pairs.append(("event", event_id))
    new_query = parse.urlencode(query_pairs)
    return parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def build_schedule_batch_url(site_url: str, rows: list[dict[str, str]]) -> str:
    base_url = site_url.strip()
    if not base_url:
        return ""

    parsed = parse.urlsplit(base_url)
    query_pairs = [
        (key, value)
        for key, value in parse.parse_qsl(parsed.query, keep_blank_values=True)
        if key not in {"event", "events"}
    ]
    for row in rows:
        event_id = (row.get("event_id") or "").strip()
        if event_id:
            query_pairs.append(("events", event_id))
    new_query = parse.urlencode(query_pairs)
    return parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def count_tweet_length(text: str) -> int:
    total = 0
    position = 0
    for match in parse_re_urls(text):
        total += len(text[position:match.start()])
        total += URL_LENGTH
        position = match.end()
    total += len(text[position:])
    return total


def parse_re_urls(text: str):
    import re

    return re.finditer(r"https?://\S+", text)


def truncate_text(value: str, max_length: int) -> str:
    cleaned = value.strip()
    if max_length <= 0:
        return ""
    if count_tweet_length(cleaned) <= max_length:
        return cleaned
    if max_length == 1:
        return "…"
    trimmed = cleaned
    while trimmed and count_tweet_length(trimmed + "…") > max_length:
        trimmed = trimmed[:-1]
    return (trimmed + "…") if trimmed else cleaned[:max_length]


def _format_event_name_for_post(name: str) -> str:
    """投稿用に event_name を整形する。

    既に鉤括弧/二重鉤括弧/隅付き括弧などで主題が囲まれている場合は、
    二重括弧を避けるため外側に『』を付けない。
    """
    stripped = name.strip()
    if not stripped:
        return ""
    bracket_chars = "『「【〈《"
    if any(char in stripped for char in bracket_chars):
        return stripped
    return f"『{stripped}』"


def build_post_text(row: dict[str, str], hashtag: str, header_label: str, site_url: str) -> str:
    header = (header_label or DEFAULT_HEADER).strip() or DEFAULT_HEADER
    event_url = build_schedule_page_url(site_url, row)
    event_name = (row.get("event_name") or "").strip()
    hashtag = hashtag.strip().lstrip("#")

    def assemble(name: str) -> str:
        sections: list[list[str]] = [[header]]
        if name:
            sections.append([_format_event_name_for_post(name)])
        if event_url:
            sections.append(["詳しくはこちら↓", event_url])
        if hashtag:
            sections.append([f"#{hashtag}"])
        return "\n\n".join("\n".join(section) for section in sections)

    text = assemble(event_name)
    if count_tweet_length(text) <= MAX_TWEET_LENGTH:
        return text

    # event_name が長すぎる場合は他の固定要素ぶんを確保して切り詰める
    fixed_length = count_tweet_length(assemble(""))
    # 『』ぶん 2 文字 + 空行ぶん 2 文字を確保
    remaining = MAX_TWEET_LENGTH - fixed_length - 4
    if event_name and remaining > 0:
        truncated = truncate_text(event_name, remaining)
        text = assemble(truncated)
        if count_tweet_length(text) <= MAX_TWEET_LENGTH:
            return text

    fixed_lines = [header]
    if hashtag:
        fixed_lines.append(f"#{hashtag}")
    return "\n".join(fixed_lines)


def build_summary_post_text(rows: list[dict[str, str]], hashtag: str, header_label: str, site_url: str) -> str:
    if not rows:
        return ""
    if len(rows) == 1:
        return build_post_text(rows[0], hashtag, header_label, site_url)

    header = (header_label or DEFAULT_HEADER).strip() or DEFAULT_HEADER
    hashtag = hashtag.strip().lstrip("#")
    batch_url = build_schedule_batch_url(site_url, rows)
    url_section = ["詳しくはこちら↓", batch_url] if batch_url else []
    names = [
        (row.get("event_name") or row.get("organization") or "名称未設定").strip()
        for row in rows
    ]
    names = [f"・{name}" for name in names if name]

    def assemble(name_lines: list[str]) -> str:
        sections: list[list[str]] = [[header], [f"今回追加された公演（{len(rows)}件）"]]
        if name_lines:
            sections.append(name_lines)
        if url_section:
            sections.append(url_section)
        if hashtag:
            sections.append([f"#{hashtag}"])
        return "\n\n".join("\n".join(section) for section in sections)

    included_names: list[str] = []
    for name in names:
        candidate = assemble([*included_names, name])
        if count_tweet_length(candidate) > MAX_TWEET_LENGTH:
            break
        included_names.append(name)

    text = assemble(included_names)
    if count_tweet_length(text) <= MAX_TWEET_LENGTH:
        return text

    sections = [[header], [f"今回追加された公演（{len(rows)}件）"]]
    if url_section:
        sections.append(url_section)
    if hashtag:
        sections.append([f"#{hashtag}"])
    return "\n\n".join("\n".join(section) for section in sections)


def sort_key(row: dict[str, str]) -> tuple[date, str, str]:
    start_date = parse_iso_date(row.get("start_date") or "") or date.max
    created_at = (row.get("created_at") or "").strip()
    event_id = (row.get("event_id") or "").strip()
    return start_date, created_at, event_id


def select_candidate_rows(rows: list[dict[str, str]], posted_ids: set[str], limit: int | None) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    for row in rows:
        event_id = (row.get("event_id") or "").strip()
        if not event_id or event_id in posted_ids:
            continue
        if not is_current_or_upcoming_event(row):
            continue
        if not is_schedule_eligible_event(row):
            continue
        candidates.append(row)

    candidates.sort(key=sort_key)
    if limit is not None:
        candidates = candidates[:limit]
    return candidates


def get_required_env(name: str, *fallback_names: str) -> str:
    for key in (name, *fallback_names):
        value = os.getenv(key, "").strip()
        if value:
            return value
    return ""


def percent_encode(value: str) -> str:
    return parse.quote(value, safe="~-._")


def build_oauth1_header(consumer_key: str, consumer_secret: str, access_token: str, access_token_secret: str, method: str, url: str) -> str:
    oauth_params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": access_token,
        "oauth_version": "1.0",
    }

    encoded_items = [(percent_encode(key), percent_encode(value)) for key, value in oauth_params.items()]
    encoded_items.sort()
    normalized = "&".join(f"{key}={value}" for key, value in encoded_items)
    base_string = "&".join([
        method.upper(),
        percent_encode(url),
        percent_encode(normalized),
    ])
    signing_key = f"{percent_encode(consumer_secret)}&{percent_encode(access_token_secret)}"
    signature = base64.b64encode(
        hmac.new(signing_key.encode("utf-8"), base_string.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")
    oauth_params["oauth_signature"] = signature

    header_parts = ", ".join(
        f'{percent_encode(key)}="{percent_encode(value)}"' for key, value in sorted(oauth_params.items())
    )
    return f"OAuth {header_parts}"


def is_duplicate_content_response(details: str) -> bool:
    normalized = str(details or "").lower()
    return "duplicate content" in normalized


def post_tweet(text: str) -> str:
    consumer_key = get_required_env("X_API_KEY", "X_CONSUMER_KEY")
    consumer_secret = get_required_env("X_API_SECRET", "X_CONSUMER_SECRET")
    access_token = get_required_env("X_ACCESS_TOKEN")
    access_token_secret = get_required_env("X_ACCESS_TOKEN_SECRET")

    missing = [
        name
        for name, value in [
            ("X_API_KEY", consumer_key),
            ("X_API_SECRET", consumer_secret),
            ("X_ACCESS_TOKEN", access_token),
            ("X_ACCESS_TOKEN_SECRET", access_token_secret),
        ]
        if not value
    ]
    if missing:
        raise RuntimeError(f"投稿に必要な環境変数が不足しています: {', '.join(missing)}")

    payload = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    api_request = request.Request(
        CREATE_TWEET_URL,
        data=payload,
        headers={
            "Authorization": build_oauth1_header(
                consumer_key,
                consumer_secret,
                access_token,
                access_token_secret,
                "POST",
                CREATE_TWEET_URL,
            ),
            "Content-Type": "application/json",
            "User-Agent": "hokuriku-theater-poster",
        },
        method="POST",
    )

    try:
        with request.urlopen(api_request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        if exc.code == 403 and is_duplicate_content_response(details):
            raise DuplicateTweetContentError(details) from exc
        raise RuntimeError(f"X post API error {exc.code}: {details}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"X post API へ接続できません: {exc}") from exc

    tweet_id = str(payload.get("data", {}).get("id") or "").strip()
    if not tweet_id:
        raise RuntimeError(f"X post API の応答から tweet id を取得できませんでした: {payload}")
    return tweet_id


POST_LOG_FIELDS = [
    "event_id",
    "event_name",
    "organization",
    "venue_name",
    "performance_schedule",
    "posted_at",
    "posted_tweet_id",
    "source_tweet_url",
]


def build_post_log_row(row: dict[str, str], posted_tweet_id: str) -> dict[str, str]:
    return {
        "event_id": (row.get("event_id") or "").strip(),
        "event_name": (row.get("event_name") or "").strip(),
        "organization": (row.get("organization") or "").strip(),
        "venue_name": (row.get("normalized_venue_name") or row.get("venue_name") or "").strip(),
        "performance_schedule": build_date_range(row),
        "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "posted_tweet_id": posted_tweet_id,
        "source_tweet_url": choose_event_url(row),
    }


def append_post_log(path: Path, rows: list[dict[str, str]]) -> None:
    """投稿ログをevent_id単位で冪等にatomic置換する。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_rows = load_csv_rows(path)
    rows_by_event_id: dict[str, dict[str, str]] = {}
    rows_without_event_id: list[dict[str, str]] = []
    for existing in existing_rows:
        event_id = (existing.get("event_id") or "").strip()
        if event_id:
            rows_by_event_id[event_id] = existing
        else:
            rows_without_event_id.append(existing)
    for row in rows:
        event_id = (row.get("event_id") or "").strip()
        if event_id:
            rows_by_event_id[event_id] = row
        else:
            rows_without_event_id.append(row)

    merged_rows = [*rows_by_event_id.values(), *rows_without_event_id]
    with atomic_open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=POST_LOG_FIELDS)
        writer.writeheader()
        writer.writerows(merged_rows)


def run_dry(candidates: list[dict[str, str]], hashtag: str, header_label: str, site_url: str) -> int:
    if not candidates:
        print("dry-run: 投稿対象の新規公演はありません")
        return 0
    print(f"dry-run summary post: {len(candidates)} events")
    print(build_summary_post_text(candidates, hashtag, header_label, site_url))
    print(f"dry-run candidates: {len(candidates)}")
    return 0


def post_candidates(
    candidates: list[dict[str, str]],
    hashtag: str,
    header_label: str,
    site_url: str,
    posted_log_path: Path,
) -> tuple[int, int]:
    print(f"posting summary of {len(candidates)} events")
    try:
        tweet_id = post_tweet(build_summary_post_text(candidates, hashtag, header_label, site_url))
    except DuplicateTweetContentError:
        append_post_log(posted_log_path, [build_post_log_row(row, "") for row in candidates])
        print("skipping duplicate summary content")
        return 0, len(candidates)

    append_post_log(posted_log_path, [build_post_log_row(row, tweet_id) for row in candidates])
    return len(candidates), 0


def main() -> int:
    args = parse_args()
    load_dotenv(DEFAULT_ENV_FILE)

    event_rows = load_csv_rows(Path(args.events_csv))
    verified_rows = verified_flyer_rows(event_rows)
    if len(event_rows) != len(verified_rows):
        print(f"X投稿候補: チラシ未確認の {len(event_rows) - len(verified_rows)} 件を除外しました")
    event_rows = verified_rows
    posted_rows = load_csv_rows(Path(args.posted_log_csv))
    posted_ids = {row["event_id"].strip() for row in posted_rows if row.get("event_id")}
    posted_urls = {row["source_tweet_url"].strip() for row in posted_rows if row.get("source_tweet_url")}
    event_rows = [row for row in event_rows if not split_source_tweet_urls(row) & posted_urls]
    allowed_ids = load_allowed_event_ids(Path(args.allowed_event_ids_csv)) if args.allowed_event_ids_csv else None
    if allowed_ids is not None:
        before = len(event_rows)
        event_rows = [row for row in event_rows if (row.get("event_id") or "").strip() in allowed_ids]
        print(f"allowed-event-ids filter: {before} -> {len(event_rows)} rows")
    candidates = select_candidate_rows(event_rows, posted_ids, args.limit)
    site_url = resolve_public_site_url(args.site_url)

    if args.dry_run:
        return run_dry(candidates, args.hashtag, args.header, site_url)

    if not candidates:
        print("投稿対象の新規公演はありません")
        return 0

    if has_posted_on_jst_date(posted_rows, datetime.now(JST).date()):
        print(f"本日（日本時間）は投稿済みのため、{len(candidates)} 件は翌日以降のまとめ投稿に回します")
        return 0

    try:
        posted_count, duplicate_count = post_candidates(
            candidates,
            args.hashtag,
            args.header,
            site_url,
            Path(args.posted_log_csv),
        )
    except RuntimeError as exc:
        print(f"X投稿に失敗しました: {exc}", file=sys.stderr)
        return 1

    print(f"posted events: {posted_count}")
    print(f"duplicate content skipped: {duplicate_count}")
    print(f"logged events: {posted_count + duplicate_count}")
    print(f"posted log: {args.posted_log_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())