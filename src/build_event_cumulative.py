"""filtered_cumulative CSV からイベント単位の累積 CSV を組み立てる CLI。

純粋ロジックは event_cumulative_core.py、LLM 二次統合は event_cumulative_llm.py に分離。
ここでは I/O と CLI のみを扱う。
"""
from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path
from typing import Any

from atomic_io import atomic_open
from event_candidate_rules import is_site_update_notification
from flyer_index import DEFAULT_FLYER_INDEX_JSON, ROW_FLYER, ROW_NONE, ROW_PENDING, load_flyer_index, select_flyer_rows
from manual_event_overrides import apply_manual_event_overrides, load_manual_event_overrides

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
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build event-level cumulative records from filtered cumulative tweet records")
    parser.add_argument("--input-csv", default=str(DEFAULT_INPUT_CSV), help="filtered cumulative CSV のパス")
    parser.add_argument("--output-csv", default=str(DEFAULT_OUTPUT_CSV), help="イベント累積CSVの保存先")
    parser.add_argument("--base-output-csv", default=str(DEFAULT_BASE_OUTPUT_CSV), help="手動補正前イベント累積CSVの保存先")
    parser.add_argument("--aliases-csv", default=str(DEFAULT_ALIASES_CSV), help="手動マージ対応表 CSV (canonical_event_id,alias_event_id)")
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
        "--flyer-index-json",
        default=str(DEFAULT_FLYER_INDEX_JSON),
        help="チラシ索引JSON。チラシ付き投稿だけを公演の根拠にする",
    )
    parser.add_argument("--model", default=os.getenv("AZURE_OPENAI_DEPLOYMENT", DEFAULT_MODEL), help="二次統合で使う Azure OpenAI のデプロイ名")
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


def main() -> int:
    args = parse_args()
    rows = [row for row in load_rows(Path(args.input_csv)) if not is_site_update_notification(row)]
    master_rows = load_organization_master_rows(Path(args.organization_master_csv))
    name_lookup, handle_lookup = build_organization_lookup(master_rows)
    rows = apply_organization_canonicalization(rows, name_lookup, handle_lookup)
    flyer_index = load_flyer_index(Path(args.flyer_index_json))
    rows, flyers_by_tweet, flyer_stats = select_flyer_rows(rows, flyer_index)
    records = build_event_records(rows)
    records = secondary_dedupe(records, args.model)
    records = attach_event_updates(records, handle_lookup)
    alias_pairs = load_event_aliases(Path(args.aliases_csv))
    records = apply_event_aliases(records, alias_pairs)
    records = merge_placeholder_records(records)
    records = merge_records_by_event_id(records)
    records = merge_records_by_flyer(records, flyers_by_tweet)
    records = attach_flyer_image_urls(records, flyers_by_tweet)
    write_csv(records, Path(args.base_output_csv))

    override_payload = load_manual_event_overrides(Path(args.manual_overrides_json))
    effective_records, override_stats = apply_manual_event_overrides(records, override_payload["overrides"])
    write_csv(effective_records, Path(args.output_csv))

    print(f"saved event cumulative base: {args.base_output_csv}")
    print(f"saved event cumulative: {args.output_csv}")
    print(f"rows: {len(effective_records)}")
    print(
        "flyer posts:",
        f"flyer={flyer_stats[ROW_FLYER]}",
        f"pending={flyer_stats[ROW_PENDING]}",
        f"no_flyer={flyer_stats[ROW_NONE]}",
    )
    print(
        "manual overrides:",
        f"applied={override_stats['applied']}",
        f"orphan={len(override_stats['orphan'])}",
        f"ambiguous={len(override_stats['ambiguous'])}",
    )
    if alias_pairs:
        print(f"applied event aliases: {len(alias_pairs)} pair(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
