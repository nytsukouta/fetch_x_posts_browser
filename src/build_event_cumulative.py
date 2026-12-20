"""filtered_cumulative CSV からイベント単位の累積 CSV を組み立てる CLI。

純粋ロジックは event_cumulative_core.py、LLM 二次統合は event_cumulative_llm.py に分離。
ここでは I/O と CLI のみを扱う。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from atomic_io import atomic_open
from event_candidate_rules import is_site_update_notification
from flyer_index import (
    DEFAULT_FLYER_APPROVALS_JSON,
    DEFAULT_FLYER_INDEX_JSON,
    flyer_event_key,
    image_needs_classification,
    independently_verified_events,
    load_flyer_approvals,
    load_flyer_index,
    normalize_flyer_event,
    row_image_urls,
)
from manual_event_overrides import apply_manual_event_overrides, load_manual_event_overrides
from venue_resolution import (
    DEFAULT_VENUE_ALIASES_CSV,
    DEFAULT_VENUE_MASTER_CSV,
    load_venue_resolver,
    resolve_event_venue_ids,
)

# 後方互換: 既存の import 元 (tests など) のため core を再エクスポート
from event_cumulative_core import (  # noqa: F401
    MERGE_FIELDS,
    NON_ALNUM_RE,
    PLACEHOLDER_TITLE_PATTERNS,
    TITLE_SIMILARITY_THRESHOLD,
    VENUE_GROUP_ALIASES,
    apply_event_aliases,
    apply_organization_canonicalization,
    attach_event_updates,
    attach_flyer_image_urls,
    bool_to_csv,
    build_event_key,
    build_event_records,
    build_organization_lookup,
    build_preview_group_key,
    build_similarity_clusters,
    canonicalize_organization,
    choose_canonical_name,
    choose_group_posting_recommendation,
    choose_value,
    compact_text,
    is_placeholder_title,
    is_event_update_record,
    event_update_match_score,
    is_preview_subsumed,
    merge_date_range,
    merge_event_group,
    merge_placeholder_records,
    merge_records_by_event_id,
    merge_records_by_flyer,
    normalize_handle,
    normalize_venue_group_key,
    parse_bool,
    parse_created_at_date,
    parse_iso_date,
    preview_record_priority,
    recommendation_rank,
    renumber_records,
    row_quality,
    secondary_group_key,
    slugify,
    suppress_preview_like_records,
    title_similarity,
    titles_are_similar,
)
from event_cumulative_llm import (  # noqa: F401
    DEFAULT_MODEL,
    SECONDARY_DEDUPE_SYSTEM_PROMPT,
    build_dedupe_prompt,
    call_dedupe_model,
    extract_json_content,
    secondary_dedupe,
)


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_INPUT_CSV = ROOT_DIR / "data" / "output" / "structured_events_filtered_cumulative.csv"
DEFAULT_OUTPUT_CSV = ROOT_DIR / "data" / "output" / "event_cumulative.csv"
DEFAULT_BASE_OUTPUT_CSV = ROOT_DIR / "data" / "output" / "event_cumulative_base.csv"
DEFAULT_ALIASES_CSV = ROOT_DIR / "config" / "event_aliases.csv"
DEFAULT_MANUAL_OVERRIDES_JSON = ROOT_DIR / "config" / "manual_event_overrides.json"
DEFAULT_ORGANIZATION_MASTER_CSV = ROOT_DIR / "data" / "output" / "organization_master.csv"

OUTPUT_FIELDS = [
    "event_id",
    "event_key",
    "tweet_url",
    "created_at",
    "author_name",
    "author_username",
    "event_name",
    "normalized_event_name",
    "organization",
    "venue_name",
    "venue_id",
    "location",
    "normalized_venue_name",
    "normalized_location",
    "start_date",
    "end_date",
    "start_time",
    "category",
    "is_recruitment",
    "is_event_announcement",
    "is_impression_or_review",
    "is_past_event_reference",
    "has_actionable_schedule_info",
    "requires_link_or_image_context",
    "posting_recommendation",
    "posting_reason",
    "confidence",
    "reasoning",
    "source_text",
    "source_tweet_count",
    "source_tweet_urls",
    "source_author_usernames",
    "first_seen_created_at",
    "last_seen_created_at",
    "manual_reference_url",
    "manual_publish_status",
    "manual_override_updated_at",
    "flyer_image_urls",
    "flyer_verified",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build event-level cumulative records from filtered cumulative tweet records")
    parser.add_argument("--input-csv", default=str(DEFAULT_INPUT_CSV), help="filtered cumulative CSV のパス")
    parser.add_argument("--output-csv", default=str(DEFAULT_OUTPUT_CSV), help="イベント累積CSVの保存先")
    parser.add_argument("--base-output-csv", default=str(DEFAULT_BASE_OUTPUT_CSV), help="手動補正前イベント累積CSVの保存先")
    parser.add_argument("--aliases-csv", default=str(DEFAULT_ALIASES_CSV), help="互換用。チラシ確認済みの公演には手動統合しない")
    parser.add_argument(
        "--manual-overrides-json",
        default=str(DEFAULT_MANUAL_OVERRIDES_JSON),
        help="公演単位の手動補正JSON",
    )
    parser.add_argument(
        "--organization-master-csv",
        default=str(DEFAULT_ORGANIZATION_MASTER_CSV),
        help="劇団マスターCSVのパス (組織名の正規化に使用)",
    )
    parser.add_argument(
        "--venue-master-csv",
        default=str(DEFAULT_VENUE_MASTER_CSV),
        help="会場マスターCSVのパス (venue_id の解決に使用)",
    )
    parser.add_argument(
        "--venue-aliases-csv",
        default=str(DEFAULT_VENUE_ALIASES_CSV),
        help="会場名の明示別名CSVのパス",
    )
    parser.add_argument(
        "--flyer-index-json",
        default=str(DEFAULT_FLYER_INDEX_JSON),
        help="AI候補と未判定の件数を把握するためのチラシ索引JSON",
    )
    parser.add_argument("--flyer-approvals-json", default=str(DEFAULT_FLYER_APPROVALS_JSON))
    parser.add_argument("--model", default=os.getenv("AZURE_OPENAI_DEPLOYMENT", DEFAULT_MODEL), help="互換用。公演統合では AI を呼び出さない")
    return parser.parse_args()


def load_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_organization_master_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_event_aliases(path: Path) -> list[tuple[str, str]]:
    if not path.exists():
        return []
    pairs: list[tuple[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            canonical = (row.get("canonical_event_id") or "").strip()
            alias = (row.get("alias_event_id") or "").strip()
            if canonical and alias:
                pairs.append((canonical, alias))
    return pairs


def write_csv(records: list[dict[str, Any]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_open(output_path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(records)


def build_verified_flyer_records(
    rows: list[dict[str, str]], index: dict[str, Any], organization_names: dict[str, str],
    *, approvals: dict[str, list[dict[str, str]]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    groups: dict[tuple[str, ...], list[tuple[dict[str, str], str, str, str, bool]]] = {}
    seen_images = set()
    pending_images = set()
    unreviewed_images = set()
    for row in rows:
        tweet_url = (row.get("tweet_url") or "").strip()
        if not tweet_url or is_site_update_notification(row):
            continue
        for url in row_image_urls(row):
            manual = url in approvals
            if manual:
                events = approvals[url]
            else:
                entry = index["images"].get(url)
                events = independently_verified_events(entry)
                if image_needs_classification(entry):
                    pending_images.add(url)
                elif not events and entry and entry.get("events"):
                    unreviewed_images.add(url)
            if not events:
                continue
            seen_images.add(url)
            for raw in events:
                event = normalize_flyer_event(raw)
                if event is None:
                    continue
                organization = event["organization"]
                event["organization"] = organization_names.get(compact_text(organization), organization)
                key = flyer_event_key(event)
                groups.setdefault(key, []).append((event, url, tweet_url, row.get("created_at") or "", manual))

    records: list[dict[str, Any]] = []
    used_ids = set()
    preferred = [(key, [source for source in sources if source[4]] or sources) for key, sources in groups.items()]
    for key, sources in sorted(
        preferred, key=lambda item: (not item[1][0][4], min(source[3] for source in item[1]), item[0]),
    ):
        manual = sources[0][4]
        sources.sort(key=lambda source: (source[3], source[2], source[1]))
        event = dict(sources[0][0])
        for field in ("organization", "location", "start_time", "category"):
            values = {source[0][field] for source in sources if source[0][field]}
            event[field] = next(iter(values)) if len(values) == 1 else ""

        tweets = sorted({source[2] for source in sources})
        images = sorted({source[1] for source in sources})
        event_id = f"event-{slugify(event['event_name'], 'event', 1)}"
        if event_id in used_ids:
            digest = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
            event_id = f"{event_id}-{digest}"
        used_ids.add(event_id)
        records.append({
            **event,
            "event_id": event_id,
            "event_key": "|".join(key),
            "tweet_url": sources[0][2],
            "created_at": sources[-1][3],
            "normalized_event_name": event["event_name"],
            "normalized_venue_name": event["venue_name"],
            "normalized_location": event["location"],
            "is_event_announcement": "true",
            "has_actionable_schedule_info": "true",
            "posting_recommendation": "post",
            "source_tweet_count": len(tweets),
            "source_tweet_urls": " | ".join(tweets),
            "first_seen_created_at": sources[0][3],
            "last_seen_created_at": sources[-1][3],
            "flyer_image_urls": " | ".join(images),
            "flyer_verified": "true" if manual else "auto",
        })
    return records, {
        "checked_flyers": len(seen_images),
        "pending_images": len(pending_images),
        "unreviewed_images": len(unreviewed_images),
    }


def main() -> int:
    args = parse_args()
    rows = load_rows(Path(args.input_csv))
    master_rows = load_organization_master_rows(Path(args.organization_master_csv))
    name_lookup, _ = build_organization_lookup(master_rows)
    venue_resolver = load_venue_resolver(
        Path(args.venue_master_csv),
        Path(args.venue_aliases_csv),
    )
    flyer_index = load_flyer_index(Path(args.flyer_index_json))
    approvals = load_flyer_approvals(Path(args.flyer_approvals_json))
    records, flyer_stats = build_verified_flyer_records(rows, flyer_index, name_lookup, approvals=approvals)
    records = resolve_event_venue_ids(records, venue_resolver)
    write_csv(records, Path(args.base_output_csv))

    override_payload = load_manual_event_overrides(
        Path(args.manual_overrides_json),
        known_venue_ids=venue_resolver.venue_ids,
    )
    effective_records, override_stats = apply_manual_event_overrides(
        records,
        override_payload["overrides"],
        known_venue_ids=venue_resolver.venue_ids,
    )
    write_csv(effective_records, Path(args.output_csv))

    print(f"saved event cumulative base: {args.base_output_csv}")
    print(f"saved event cumulative: {args.output_csv}")
    print(f"rows: {len(effective_records)}")
    print("verified flyers:", " ".join(f"{key}={value}" for key, value in flyer_stats.items()))
    print(
        "manual overrides:",
        f"applied={override_stats['applied']}",
        f"orphan={len(override_stats['orphan'])}",
        f"ambiguous={len(override_stats['ambiguous'])}",
        f"unverified_changes_ignored={len(override_stats['unverified_changes_ignored'])}",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
