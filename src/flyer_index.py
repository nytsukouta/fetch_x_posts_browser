"""チラシ画像の判定結果と画像ハッシュを扱う共通ロジック。

投稿の添付画像（引用元の画像を含む）ごとに、チラシかどうかの判定結果と
知覚ハッシュ（dHash）を `data/output/_state/flyer_index.json` に保存する。
公演の採否と同一公演の判定は、この索引にあるチラシ画像だけを根拠にする。
"""
from __future__ import annotations

import io
import json
import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any

from atomic_io import atomic_write_text
from github_models_client import is_safe_image_url


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_FLYER_INDEX_JSON = ROOT_DIR / "data" / "output" / "_state" / "flyer_index.json"
DEFAULT_FLYER_APPROVALS_JSON = ROOT_DIR / "config" / "flyer_approvals.json"
FLYER_INDEX_VERSION = 1
DHASH_SIZE = 16
# 256bit dHash のハミング距離。実データでは同じ画像の再アップロードが 0〜24、
# 同じテンプレートの別公演・別券種の画像が 30 以上だったため、その間で区切る。
FLYER_HASH_MAX_DISTANCE = 28

STATUS_OK = "ok"
STATUS_UNAVAILABLE = "unavailable"

ROW_FLYER = "flyer"
ROW_PENDING = "pending"
ROW_NONE = "none"


def empty_index() -> dict[str, Any]:
    return {"version": FLYER_INDEX_VERSION, "images": {}}


def load_flyer_index(path: Path) -> dict[str, Any]:
    if not path.exists():
        return empty_index()
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or not isinstance(payload.get("images"), dict):
        raise ValueError(f"flyer index の形式が不正です: {path}")
    return payload


def save_flyer_index(index: dict[str, Any], path: Path) -> None:
    atomic_write_text(path, json.dumps(index, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def split_image_urls(value: Any) -> list[str]:
    urls: list[str] = []
    for item in str(value or "").split("|"):
        cleaned = item.strip()
        if cleaned.startswith("https://") and cleaned not in urls:
            urls.append(cleaned)
    return urls


def row_image_urls(row: dict[str, Any]) -> list[str]:
    """投稿本体と引用元の画像URL。引用したチラシもその投稿のチラシとして扱う。"""
    urls = split_image_urls(row.get("source_media_image_urls") or row.get("media_image_urls"))
    for url in split_image_urls(row.get("source_quoted_media_image_urls") or row.get("quoted_media_image_urls")):
        if url not in urls:
            urls.append(url)
    return urls


def image_needs_hash(entry: dict[str, Any] | None) -> bool:
    return entry is None


def image_needs_classification(entry: dict[str, Any] | None) -> bool:
    if entry is None:
        return True
    return entry.get("status") == STATUS_OK and (
        entry.get("is_flyer") is None
        or (entry.get("is_flyer") is True and not isinstance(entry.get("events"), list))
    )


def normalize_flyer_event(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None

    def text(key: str) -> str:
        value = raw.get(key)
        return value.strip() if isinstance(value, str) else ""

    start = text("start_date")
    end = text("end_date")
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start) or not text("event_name") or not text("venue_name"):
            return None
        first_date = date.fromisoformat(start)
        if end and (not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", end) or date.fromisoformat(end) < first_date):
            return None
    except ValueError:
        return None
    start_time = text("start_time")
    return {
        "event_name": text("event_name"),
        "venue_name": text("venue_name"),
        "start_date": start,
        "end_date": end if end != start else "",
        "start_time": start_time if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", start_time) else "",
        "organization": text("organization"),
        "location": text("location"),
        "category": text("category"),
    }


def load_flyer_approvals(path: Path) -> dict[str, list[dict[str, str]]]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or set(payload) != {"images"} or not isinstance(payload["images"], dict):
        raise ValueError(f"チラシ承認ファイルの形式が不正です: {path}")
    approvals: dict[str, list[dict[str, str]]] = {}
    for url, raw_events in payload["images"].items():
        if url != url.strip() or not is_safe_image_url(url) or not isinstance(raw_events, list):
            raise ValueError(f"チラシ承認の画像URLまたは公演一覧が不正です: {path}: {url}")
        events = []
        for number, raw in enumerate(raw_events, 1):
            event = normalize_flyer_event(raw)
            if event is None or any(key not in event or event[key] != value for key, value in raw.items()):
                raise ValueError(f"チラシ承認の公演情報が不正です: {path}: {url} #{number}")
            events.append(event)
        approvals[url] = events
    return approvals


def flyer_event_key(event: dict[str, str]) -> tuple[str, str, str, str]:
    def identity_text(value: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", value).casefold().split())

    return (
        identity_text(event["event_name"]),
        identity_text(event["venue_name"]),
        event["start_date"],
        event["end_date"],
    )


def normalize_flyer_location(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split())


def independently_verified_events(entry: dict[str, Any] | None) -> list[dict[str, str]]:
    if not entry or entry.get("status") != STATUS_OK or entry.get("is_flyer") is not True:
        return []
    review = entry.get("independent_review")
    model = entry.get("classification_model")
    if not isinstance(review, dict) or not isinstance(model, str) or not model:
        return []
    verifier = review.get("model")
    if not isinstance(verifier, str) or not verifier or verifier.casefold() == model.casefold():
        return []
    candidates, checks = entry.get("events"), review.get("events")
    if not isinstance(candidates, list) or not isinstance(checks, list):
        return []
    by_slot: dict[tuple[str, str, str], list[tuple[str, dict[str, str]]]] = {}
    for raw in checks:
        if (event := normalize_flyer_event(raw)) is not None:
            name, *slot = flyer_event_key(event)
            by_slot.setdefault(tuple(slot), []).append((name, event))
    verified = []
    for raw in candidates:
        event = normalize_flyer_event(raw)
        if event is None:
            continue
        name, *slot = flyer_event_key(event)
        # 「ヴェルディ／歌劇「…」」のような前置きの差は、会場・日付が同じなら同一公演とみなす
        matches = [
            check for check_name, check in by_slot.get(tuple(slot), [])
            if check_name == name or (
                min(len(check_name), len(name)) >= 3 and (check_name in name or name in check_name)
            )
        ]
        if not matches:
            continue
        time_matches = [match for match in matches if match["start_time"] == event["start_time"]]
        for field in ("organization", "location", "start_time", "category"):
            candidates = time_matches or matches
            if field == "location":
                agrees = any(
                    normalize_flyer_location(match[field]) == normalize_flyer_location(event[field])
                    for match in candidates
                )
            else:
                agrees = any(match[field] == event[field] for match in candidates)
            if not agrees:
                event[field] = ""
        verified.append(event)
    return verified


def has_flyer_verification(row: dict[str, Any]) -> bool:
    return row.get("flyer_verified") in ("true", "auto")


def verified_flyer_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    return [
        row for row in rows
        if has_flyer_verification(row) and split_image_urls(row.get("flyer_image_urls"))
        and normalize_flyer_event(row) is not None
    ]


def row_flyer_status(row: dict[str, Any], index: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    """投稿のチラシ状態と、チラシ画像の (URL, ハッシュ) 一覧を返す。

    - flyer: 判定済みのチラシ画像が1枚以上ある
    - pending: チラシは見つかっていないが、未判定の画像が残っている
    - none: 画像がない、またはすべてチラシではない
    """
    images = index.get("images", {})
    flyers: list[tuple[str, str]] = []
    pending = False
    for url in row_image_urls(row):
        entry = images.get(url)
        if image_needs_classification(entry):
            pending = True
            continue
        if entry.get("is_flyer") is True and entry.get("dhash"):
            flyers.append((url, str(entry["dhash"])))
    if flyers:
        return ROW_FLYER, flyers
    if pending:
        return ROW_PENDING, []
    return ROW_NONE, []


def select_flyer_rows(
    rows: list[dict[str, Any]],
    index: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, list[tuple[str, str]]], dict[str, int]]:
    """チラシ付き投稿だけを残し、tweet_url ごとのチラシ一覧も返す。"""
    kept: list[dict[str, Any]] = []
    flyers_by_tweet: dict[str, list[tuple[str, str]]] = {}
    stats = {ROW_FLYER: 0, ROW_PENDING: 0, ROW_NONE: 0}
    for row in rows:
        status, flyers = row_flyer_status(row, index)
        stats[status] += 1
        if status != ROW_FLYER:
            continue
        kept.append(row)
        tweet_url = str(row.get("tweet_url") or "").strip()
        if tweet_url:
            flyers_by_tweet[tweet_url] = flyers
    return kept, flyers_by_tweet, stats


def compute_dhash(image_bytes: bytes, size: int = DHASH_SIZE) -> str:
    """横方向の差分ハッシュ。縮小・再圧縮に強く、同じチラシの別アップロードを近い値にする。"""
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as image:
        source = image.convert("RGBA") if image.mode == "P" else image
        grayscale = source.convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
        pixels = grayscale.tobytes()
    bits = 0
    for row_index in range(size):
        offset = row_index * (size + 1)
        for column in range(size):
            bits = (bits << 1) | int(pixels[offset + column] > pixels[offset + column + 1])
    return f"{bits:0{size * size // 4}x}"


def hash_distance(left: str, right: str) -> int:
    if len(left) != len(right):
        return 10**6
    return (int(left, 16) ^ int(right, 16)).bit_count()


def hashes_match(left: str, right: str, max_distance: int = FLYER_HASH_MAX_DISTANCE) -> bool:
    return hash_distance(left, right) <= max_distance


def _record_tweet_urls(record: dict[str, Any]) -> list[str]:
    value = str(record.get("source_tweet_urls") or record.get("tweet_url") or "")
    return [part.strip() for part in value.split("|") if part.strip()]


def record_flyers(record: dict[str, Any], flyers_by_tweet: dict[str, list[tuple[str, str]]]) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for tweet_url in _record_tweet_urls(record):
        for flyer in flyers_by_tweet.get(tweet_url, []):
            if flyer not in result:
                result.append(flyer)
    return result


def _date_range(record: dict[str, Any]) -> tuple[date, date] | None:
    try:
        start = date.fromisoformat(str(record.get("start_date") or "").strip())
    except ValueError:
        return None
    try:
        end = date.fromisoformat(str(record.get("end_date") or "").strip())
    except ValueError:
        end = start
    return (start, end) if start <= end else (end, start)


def dates_compatible(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """同じチラシでも再演・シリーズで日程が異なる場合は別公演として扱う。"""
    left_range = _date_range(left)
    right_range = _date_range(right)
    if left_range is None or right_range is None:
        return True
    return left_range[0] <= right_range[1] and right_range[0] <= left_range[1]


def find_flyer_groups(
    records: list[dict[str, Any]],
    flyers_by_tweet: dict[str, list[tuple[str, str]]],
    max_distance: int = FLYER_HASH_MAX_DISTANCE,
) -> list[list[int]]:
    """同じチラシを共有する公演の index グループを返す。日程が矛盾する組は統合しない。"""
    hashes = [[flyer_hash for _, flyer_hash in record_flyers(record, flyers_by_tweet)] for record in records]
    group_of = list(range(len(records)))
    members: dict[int, list[int]] = {index: [index] for index in range(len(records))}

    for left in range(len(records)):
        if not hashes[left]:
            continue
        for right in range(left + 1, len(records)):
            if not hashes[right] or group_of[left] == group_of[right]:
                continue
            if not any(hashes_match(a, b, max_distance) for a in hashes[left] for b in hashes[right]):
                continue
            left_group = group_of[left]
            right_group = group_of[right]
            if not all(
                dates_compatible(records[a], records[b])
                for a in members[left_group]
                for b in members[right_group]
            ):
                continue
            for member in members[right_group]:
                group_of[member] = left_group
            members[left_group].extend(members.pop(right_group))

    return [sorted(group) for group in members.values()]
