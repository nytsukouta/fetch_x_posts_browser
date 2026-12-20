from __future__ import annotations

import argparse
import csv
import difflib
from datetime import date, datetime
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

from atomic_io import atomic_open
from event_candidate_rules import build_date_range, is_schedule_eligible_event
from flyer_index import has_flyer_verification, split_image_urls, verified_flyer_rows
from location_normalization import extract_prefecture
from venue_resolution import (
    DEFAULT_VENUE_ALIASES_CSV,
    VenueResolver,
    load_venue_resolver,
)


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_EVENTS_CSV = ROOT_DIR / "data" / "output" / "event_cumulative.csv"
DEFAULT_ORGANIZATION_MASTER_CSV = ROOT_DIR / "data" / "output" / "organization_master.csv"
DEFAULT_VENUE_MASTER_CSV = ROOT_DIR / "data" / "output" / "venue_master.csv"
DEFAULT_OUTPUT_CSV = ROOT_DIR / "data" / "output" / "schedule_list.csv"
DEFAULT_OUTPUT_JSON = ROOT_DIR / "data" / "output" / "schedule_list.json"
DEFAULT_PAGES_JSON = ROOT_DIR / "docs" / "data" / "schedule_list.json"
NON_ALNUM_RE = re.compile(r"[^0-9a-zA-Z\u3040-\u30ff\u3400-\u9fff]+")

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a schedule planning list from filtered theater events")
    parser.add_argument("--events-csv", default=str(DEFAULT_EVENTS_CSV), help="filtered events CSV のパス")
    parser.add_argument(
        "--organization-master-csv",
        default=str(DEFAULT_ORGANIZATION_MASTER_CSV),
        help="劇団マスターCSVのパス",
    )
    parser.add_argument(
        "--venue-master-csv",
        default=str(DEFAULT_VENUE_MASTER_CSV),
        help="劇場マスターCSVのパス",
    )
    parser.add_argument(
        "--venue-aliases-csv",
        default=str(DEFAULT_VENUE_ALIASES_CSV),
        help="会場名の明示別名CSVのパス",
    )
    parser.add_argument("--output-csv", default=str(DEFAULT_OUTPUT_CSV), help="スケジュール一覧CSVの保存先")
    parser.add_argument("--output-json", default=str(DEFAULT_OUTPUT_JSON), help="スケジュール一覧JSONの保存先")
    parser.add_argument(
        "--pages-json",
        default=str(DEFAULT_PAGES_JSON),
        help="GitHub Pages 用 JSON の保存先",
    )
    return parser.parse_args()


def load_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    if path.name == "organization_master.csv":
        for row in rows:
            normalized_name = (row.get("organization_name_normalized") or "").strip()
            if not normalized_name and (row.get("organization_name") or "").strip():
                row["organization_name_normalized"] = (row.get("organization_name") or "").strip()
    return rows


def index_master(rows: list[dict[str, str]], key_field: str) -> dict[str, dict[str, str]]:
    indexed: dict[str, dict[str, str]] = {}
    alias_fields = {
        "organization_name_normalized": ("organization_name",),
        "venue_name_normalized": ("venue_name",),
    }
    for row in rows:
        fields = (key_field, *alias_fields.get(key_field, ()))
        for field in fields:
            key = (row.get(field) or "").strip()
            if not key:
                continue
            indexed.setdefault(key, row)
            compacted = compact_text(key)
            if compacted:
                indexed.setdefault(compacted, row)
    return indexed


def lookup_master(index: dict[str, dict[str, str]], value: str) -> dict[str, str] | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    return index.get(cleaned) or index.get(compact_text(cleaned))


def _venue_index_rows(
    index: dict[str, dict[str, str]] | VenueResolver,
) -> list[dict[str, str]]:
    if isinstance(index, VenueResolver):
        return list(index.rows)
    unique_rows: dict[int, dict[str, str]] = {}
    for row in index.values():
        unique_rows[id(row)] = row
    return list(unique_rows.values())


def lookup_venue_master(
    index: dict[str, dict[str, str]] | VenueResolver,
    value: str,
    venue_id: str = "",
) -> dict[str, str] | None:
    """会場 ID を優先し、旧行では厳密な名前解決へフォールバックする。"""
    if isinstance(index, VenueResolver):
        return index.resolve(venue_id=venue_id, venue_name=value)

    explicit_id = venue_id.strip()
    if explicit_id:
        id_matches = {
            id(row): row
            for row in _venue_index_rows(index)
            if (row.get("venue_id") or "").strip() == explicit_id
        }
        if len(id_matches) == 1:
            return next(iter(id_matches.values()))
    return lookup_master(index, value)


def lookup_venue_master_for_location(
    index: dict[str, dict[str, str]] | VenueResolver,
    value: str,
) -> dict[str, str] | None:
    """所在地補完用の旧フォールバック。

    部分一致は公開行の `venue_location` を補う場合だけに使い、会場 ID の
    解決結果には戻さない。
    """
    exact = lookup_venue_master(index, value)
    if exact:
        return exact

    compact_value = compact_text(value)
    if len(compact_value) < 4:
        return None

    matches: dict[int, dict[str, str]] = {}
    for row in _venue_index_rows(index):
        compact_name = compact_text(row.get("venue_name") or "")
        if len(compact_name) < 4:
            continue
        if compact_name in compact_value or compact_value in compact_name:
            matches[id(row)] = row
    if len(matches) == 1:
        return next(iter(matches.values()))
    return None


def choose_reference_url(
    event_row: dict[str, str],
    organization_row: dict[str, str] | None,
    venue_row: dict[str, str] | None,
) -> tuple[str, str]:
    manual_reference_url = (event_row.get("manual_reference_url") or "").strip()
    if manual_reference_url:
        return manual_reference_url, "manual_reference_url"

    if organization_row:
        official_website = (organization_row.get("official_website") or "").strip()
        if official_website:
            return official_website, "organization_official_website"

        official_x = (organization_row.get("official_x") or "").strip()
        if official_x:
            return normalize_x_url(official_x), "organization_official_x"

    if venue_row:
        official_website = (venue_row.get("official_website") or "").strip()
        if official_website:
            return official_website, "venue_official_website"

    author_username = (event_row.get("author_username") or "").strip()
    if author_username:
        return f"https://x.com/{author_username}", "source_author_x_candidate"

    return "", ""


def normalize_x_url(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return cleaned
    if cleaned.startswith("@"):
        cleaned = cleaned[1:]
    return f"https://x.com/{cleaned}"


def choose_flyer_image_url(event_row: dict[str, str]) -> str:
    """公開画面に直接表示するチラシ画像。画像は複製せず X の配信 URL だけを使う。"""
    for url in split_image_urls(event_row.get("flyer_image_urls")):
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.hostname == "pbs.twimg.com" and parsed.path.startswith("/media/"):
            return url
    return ""


def compact_text(value: str) -> str:
    return NON_ALNUM_RE.sub("", value.strip().lower())


def compact_terms(value: str) -> list[str]:
    terms = [compact_text(part) for part in re.split(r"[\s|｜/／・,，（）()]+", value) if part.strip()]
    return [term for term in terms if len(term) >= 3]


def strip_parenthetical_text(value: str) -> str:
    return re.sub(r"[（(][^）)]*[）)]", "", value).strip()


def normalize_schedule_title_key(row: dict[str, str]) -> str:
    return compact_text((row.get("event_name") or row.get("normalized_event_name") or "").strip())


def normalize_schedule_venue_key(row: dict[str, str]) -> str:
    venue_name = (row.get("normalized_venue_name") or row.get("venue_name") or "").strip()
    return compact_text(strip_parenthetical_text(venue_name))


def texts_are_compatible(first: str, second: str, minimum_contained_length: int = 4) -> bool:
    if not first or not second:
        return False
    if first == second:
        return True

    shorter, longer = sorted([first, second], key=len)
    if len(shorter) >= minimum_contained_length and shorter in longer:
        return True

    return difflib.SequenceMatcher(None, first, second).ratio() >= 0.75


def build_schedule_identity_key(row: dict[str, str]) -> tuple[str, str, str, str, str, str]:
    event_name = compact_text((row.get("event_name") or row.get("normalized_event_name") or "").strip())
    organization_name = compact_text((row.get("organization") or "").strip())
    venue_name = compact_text((row.get("normalized_venue_name") or row.get("venue_name") or "").strip())
    start_date = (row.get("start_date") or "").strip()
    end_date = (row.get("end_date") or "").strip()
    category = (row.get("category") or "").strip()
    return (event_name, organization_name, venue_name, start_date, end_date, category)


def organization_match_score(event_row: dict[str, str]) -> int:
    organization_terms = compact_terms((event_row.get("organization") or "").strip())
    if not organization_terms:
        return 0

    event_name = normalize_schedule_title_key(event_row)
    source_text = compact_text((event_row.get("source_text") or "").strip())
    score = 0
    if any(term in event_name for term in organization_terms):
        score += 2
    if any(term in source_text for term in organization_terms):
        score += 1
    return score


def schedule_row_priority(event_row: dict[str, str], reference_url: str, performance_schedule: str) -> tuple[int, int, int, int, int, int, str]:
    organization_score = organization_match_score(event_row)
    has_reference_url = int(bool(reference_url))
    has_start_time = int(bool((event_row.get("start_time") or "").strip()))
    source_tweet_count = int(str(event_row.get("source_tweet_count") or "0") or "0")
    venue_name_length = -len((event_row.get("normalized_venue_name") or event_row.get("venue_name") or "").strip())
    event_name_length = len((event_row.get("event_name") or "").strip())
    created_at = (event_row.get("created_at") or "").strip()
    return (organization_score, has_reference_url, has_start_time, source_tweet_count, len(performance_schedule), venue_name_length, created_at)


def schedule_rows_look_same(existing_row: dict[str, Any], candidate_row: dict[str, Any]) -> bool:
    if existing_row["_category"] != candidate_row["_category"]:
        return False
    if existing_row["_start_date"] != candidate_row["_start_date"]:
        return False
    if existing_row["_end_date"] != candidate_row["_end_date"]:
        return False
    if not texts_are_compatible(existing_row["_title_key"], candidate_row["_title_key"]):
        return False

    existing_venue = existing_row["_venue_key"]
    candidate_venue = candidate_row["_venue_key"]
    if existing_venue and candidate_venue and texts_are_compatible(existing_venue, candidate_venue):
        return True

    existing_org = existing_row["_organization_key"]
    candidate_org = candidate_row["_organization_key"]
    return bool(existing_org and candidate_org and texts_are_compatible(existing_org, candidate_org, minimum_contained_length=3))


def build_schedule_rows(
    event_rows: list[dict[str, str]],
    organization_index: dict[str, dict[str, str]],
    venue_index: dict[str, dict[str, str]] | VenueResolver,
) -> list[dict[str, Any]]:
    candidate_rows: list[dict[str, str]] = []

    for event_row in event_rows:
        if str(event_row.get("is_noise") or "").lower() == "true":
            continue

        organization_name = (event_row.get("organization") or "").strip()
        venue_name = (event_row.get("normalized_venue_name") or event_row.get("venue_name") or "").strip()

        date_range = build_date_range(event_row)
        event_name = (event_row.get("event_name") or "").strip()

        if not is_schedule_candidate(event_name, organization_name, venue_name, date_range, event_row):
            continue

        candidate_rows.append(event_row)

    candidate_rows = [row for row in candidate_rows if has_flyer_verification(row)] + suppress_preview_like_duplicates(
        [row for row in candidate_rows if not has_flyer_verification(row)]
    )

    schedule_by_key: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = {}

    for event_row in candidate_rows:
        organization_name = (event_row.get("organization") or "").strip()
        venue_name = (event_row.get("normalized_venue_name") or event_row.get("venue_name") or "").strip()
        start_date = (event_row.get("start_date") or "").strip()
        end_date = (event_row.get("end_date") or "").strip()
        date_range = build_date_range(event_row)
        event_name = (event_row.get("event_name") or "").strip()

        verified = has_flyer_verification(event_row)
        event_id = (event_row.get("event_id") or "").strip()
        dedupe_key = (event_id, "", "", "", "", "") if verified else build_schedule_identity_key(event_row)

        organization_row = lookup_master(organization_index, organization_name)
        venue_row = lookup_venue_master(
            venue_index,
            venue_name,
            str(event_row.get("venue_id") or "").strip(),
        )
        reference_url, reference_source = choose_reference_url(event_row, organization_row, venue_row)
        location_venue_row = venue_row or lookup_venue_master_for_location(venue_index, venue_name)

        candidate_row = {
            "event_id": event_id,
            "event_name": event_name,
            "organization_id": (organization_row.get("organization_id") or "").strip() if organization_row else "",
            "organization_name": organization_name,
            "venue_name": venue_name,
            "performance_schedule": date_range,
            "official_reference_url": reference_url,
            "official_reference_type": reference_source,
            "normalized_location": (event_row.get("normalized_location") or "").strip(),
            "organization_location": (organization_row.get("location") or "").strip() if organization_row else "",
            "venue_location": (location_venue_row.get("location") or "").strip() if location_venue_row else "",
            "source_tweet_url": (event_row.get("tweet_url") or "").strip(),
            "flyer_image_url": choose_flyer_image_url(event_row) if verified else "",
            "_priority": schedule_row_priority(event_row, reference_url, date_range),
            "_title_key": normalize_schedule_title_key(event_row),
            "_venue_key": normalize_schedule_venue_key(event_row),
            "_organization_key": compact_text(organization_name),
            "_start_date": start_date,
            "_end_date": end_date,
            "_category": (event_row.get("category") or "").strip(),
            "_flyer_verified": verified,
        }

        existing_key = None
        if not verified:
            for key, existing_candidate in schedule_by_key.items():
                if not existing_candidate["_flyer_verified"] and schedule_rows_look_same(existing_candidate, candidate_row):
                    existing_key = key
                    break

        if existing_key is not None:
            dedupe_key = existing_key

        existing_row = schedule_by_key.get(dedupe_key)
        if existing_row is None or candidate_row["_priority"] > existing_row["_priority"]:
            if existing_row and not candidate_row["official_reference_url"]:
                candidate_row["official_reference_url"] = existing_row["official_reference_url"]
                candidate_row["official_reference_type"] = existing_row["official_reference_type"]
            schedule_by_key[dedupe_key] = candidate_row
            continue

        if not existing_row["official_reference_url"] and reference_url:
            existing_row["official_reference_url"] = reference_url
            existing_row["official_reference_type"] = reference_source

    rows = []
    for row in schedule_by_key.values():
        row.pop("_priority", None)
        row.pop("_title_key", None)
        row.pop("_venue_key", None)
        row.pop("_organization_key", None)
        row.pop("_start_date", None)
        row.pop("_end_date", None)
        row.pop("_category", None)
        row.pop("_flyer_verified", None)
        rows.append(row)
    rows.sort(key=lambda row: (row["performance_schedule"], row["organization_name"], row["venue_name"], row["event_name"]))
    return rows


def is_schedule_candidate(event_name: str, organization_name: str, venue_name: str, date_range: str, event_row: dict[str, str]) -> bool:
    return is_schedule_eligible_event(event_row)


def suppress_preview_like_duplicates(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    grouped_rows: dict[str, list[dict[str, str]]] = {}
    passthrough_rows: list[dict[str, str]] = []

    for row in rows:
        group_key = build_preview_group_key(row)
        if not group_key:
            passthrough_rows.append(row)
            continue
        grouped_rows.setdefault(group_key, []).append(row)

    filtered_rows = list(passthrough_rows)
    for group in grouped_rows.values():
        kept_rows: list[dict[str, str]] = []
        for row in sorted(group, key=preview_row_priority, reverse=True):
            if any(is_subsumed_preview_row(row, kept_row) for kept_row in kept_rows):
                continue
            kept_rows.append(row)
        filtered_rows.extend(kept_rows)

    return filtered_rows


def build_preview_group_key(row: dict[str, str]) -> str:
    event_name = (row.get("normalized_event_name") or row.get("event_name") or "").strip()
    if not event_name:
        return ""

    start_date = (row.get("start_date") or "").strip()
    month_bucket = start_date[:7] if len(start_date) >= 7 else ""
    organization_name = (row.get("organization") or "").strip()
    venue_name = (row.get("normalized_venue_name") or row.get("venue_name") or "").strip()

    if organization_name:
        return "|".join([event_name, organization_name, month_bucket])
    if venue_name:
        return "|".join([event_name, venue_name, month_bucket])
    return ""


def preview_row_priority(row: dict[str, str]) -> tuple[int, int, int, int, str]:
    venue_name = (row.get("normalized_venue_name") or row.get("venue_name") or "").strip()
    start_date = (row.get("start_date") or "").strip()
    end_date = (row.get("end_date") or "").strip()
    start_time = (row.get("start_time") or "").strip()
    source_tweet_count = int(str(row.get("source_tweet_count") or "0") or "0")
    has_multi_day_range = int(bool(start_date and end_date and start_date != end_date))
    has_venue = int(bool(venue_name))
    has_start_time = int(bool(start_time))
    return (has_venue, has_multi_day_range, has_start_time, source_tweet_count, start_date)


def is_subsumed_preview_row(candidate: dict[str, str], canonical: dict[str, str]) -> bool:
    candidate_venue = (candidate.get("normalized_venue_name") or candidate.get("venue_name") or "").strip()
    canonical_venue = (canonical.get("normalized_venue_name") or canonical.get("venue_name") or "").strip()

    if not candidate_venue and canonical_venue:
        return True
    if candidate_venue and canonical_venue and candidate_venue != canonical_venue:
        return False

    candidate_start = parse_iso_date((candidate.get("start_date") or "").strip())
    candidate_end = parse_iso_date((candidate.get("end_date") or "").strip()) or candidate_start
    canonical_start = parse_iso_date((canonical.get("start_date") or "").strip())
    canonical_end = parse_iso_date((canonical.get("end_date") or "").strip()) or canonical_start
    if not candidate_start or not candidate_end or not canonical_start or not canonical_end:
        return False

    if canonical_start <= candidate_start and canonical_end >= candidate_end:
        return preview_row_priority(canonical) > preview_row_priority(candidate)

    return False


def parse_iso_date(value: str) -> date | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def write_csv(rows: list[dict[str, Any]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "event_id",
        "event_name",
        "organization_id",
        "organization_name",
        "venue_name",
        "performance_schedule",
        "official_reference_url",
        "official_reference_type",
        "normalized_location",
        "organization_location",
        "venue_location",
        "source_tweet_url",
        "flyer_image_url",
    ]
    with atomic_open(output_path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def build_json_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    json_rows: list[dict[str, Any]] = []
    for row in rows:
        json_row = dict(row)
        # 公演の地域を優先し、判定できない場合だけ会場マスターの所在地で補う。劇団の拠点は使わない。
        json_row["prefecture"] = extract_prefecture(row.get("normalized_location")) or extract_prefecture(
            row.get("venue_location")
        )
        json_rows.append(json_row)
    return json_rows


def build_json_payload(rows: list[dict[str, Any]], generated_at: str | None = None) -> dict[str, Any]:
    json_rows = build_json_rows(rows)
    return {
        "generated_at": generated_at or datetime.now().astimezone().isoformat(timespec="seconds"),
        "count": len(json_rows),
        "items": json_rows,
    }


def serialize_json_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def write_json_text(output_path: Path, text: str) -> None:
    with atomic_open(output_path, "w", encoding="utf-8") as handle:
        handle.write(text)


def write_json(rows: list[dict[str, Any]], output_path: Path) -> None:
    """後方互換用の単一出力ヘルパー。複数出力時はpayloadを共有する。"""
    write_json_text(output_path, serialize_json_payload(build_json_payload(rows)))


def main() -> int:
    args = parse_args()
    event_rows = load_csv_rows(Path(args.events_csv))
    verified_rows = verified_flyer_rows(event_rows)
    if len(event_rows) != len(verified_rows):
        print(f"schedule: チラシ未確認の {len(event_rows) - len(verified_rows)} 件を除外しました")
    organization_rows = load_csv_rows(Path(args.organization_master_csv))

    organization_index = index_master(organization_rows, "organization_name_normalized")
    venue_index = load_venue_resolver(
        Path(args.venue_master_csv),
        Path(args.venue_aliases_csv),
    )
    schedule_rows = build_schedule_rows(verified_rows, organization_index, venue_index)
    write_csv(schedule_rows, Path(args.output_csv))
    json_text = serialize_json_payload(build_json_payload(schedule_rows))
    write_json_text(Path(args.output_json), json_text)
    write_json_text(Path(args.pages_json), json_text)

    print(f"saved schedule list: {args.output_csv}")
    print(f"saved schedule json: {args.output_json}")
    print(f"saved pages json: {args.pages_json}")
    print(f"rows: {len(schedule_rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())