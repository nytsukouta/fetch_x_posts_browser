"""累積投稿の添付画像をハッシュ化し、チラシかどうかを Azure OpenAI で判定して索引に保存する。

- 画像のダウンロードとハッシュ計算は無料なので、未処理の画像はすべて処理する
- AI 判定は1回の実行あたり投稿数の上限を設け、新しい投稿から優先して判定する
- 判定済みの画像URLは再判定しない（引用投稿は引用元と同じURLなので結果を共有する）
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib import error, request
from urllib.parse import urlparse

from flyer_index import (
    DEFAULT_FLYER_INDEX_JSON,
    STATUS_OK,
    STATUS_UNAVAILABLE,
    compute_dhash,
    image_needs_classification,
    image_needs_hash,
    load_flyer_index,
    row_image_urls,
    save_flyer_index,
)
from github_models_client import (
    DEFAULT_API_VERSION,
    DEFAULT_MODEL,
    AzureOpenAIContentPolicyViolation,
    call_chat_completion,
    get_azure_openai_api_key,
    is_safe_image_url,
    load_dotenv,
)


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = ROOT_DIR / ".env"
DEFAULT_INPUT_CSV = ROOT_DIR / "data" / "output" / "structured_events_filtered_cumulative.csv"
DEFAULT_CLASSIFY_LIMIT = 150
MAX_IMAGES_PER_CALL = 8
MAX_CONSECUTIVE_FAILURES = 3
PROGRESS_SAVE_INTERVAL = 20
PERMANENT_DOWNLOAD_ERRORS = {400, 403, 404, 410}

FLYER_SYSTEM_PROMPT = """あなたはX投稿に添付された画像が、演劇などの公演のチラシかどうかを判定するアシスタントです。
チラシとは、公演・朗読劇・ワークショップなどを告知するために作られた宣伝用の画像です。
フライヤー、ポスター、告知画像を含み、チラシの表面・裏面のどちらもチラシとして扱います。
次のものはチラシではありません: 出演者や稽古・舞台の写真、タイムテーブルや座席表だけの画像、
文章のスクリーンショット、チケット画面、グッズ、風景、その他の宣伝目的ではない画像。
出力は {"images": [{"index": 1, "is_flyer": true}]} 形式のJSONオブジェクトのみで返してください。
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="累積投稿の画像をハッシュ化し、チラシ判定を索引に保存する")
    parser.add_argument("--input-csv", default=str(DEFAULT_INPUT_CSV), help="判定対象の累積 filtered CSV")
    parser.add_argument("--index-json", default=str(DEFAULT_FLYER_INDEX_JSON), help="チラシ索引 JSON の保存先")
    parser.add_argument(
        "--classify-limit",
        type=int,
        default=DEFAULT_CLASSIFY_LIMIT,
        help="1回の実行で AI 判定する投稿数の上限。0 ならハッシュ計算だけ行う",
    )
    parser.add_argument("--model", default=os.getenv("AZURE_OPENAI_DEPLOYMENT", DEFAULT_MODEL), help="Azure OpenAI のデプロイ名")
    parser.add_argument("--workers", type=int, default=4, help="画像ダウンロードの並列数（AI 判定は1件ずつ）")
    return parser.parse_args()


def load_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def download_url(image_url: str) -> str:
    """X のメディア画像は中サイズで取得する（判定・ハッシュには十分で転送量が少ない）。"""
    parsed = urlparse(image_url)
    if parsed.hostname == "pbs.twimg.com" and parsed.path.startswith("/media/") and not parsed.query:
        return f"{image_url}?name=small"
    return image_url


def fetch_image(image_url: str, timeout: float = 20.0) -> bytes:
    api_request = request.Request(download_url(image_url), headers={"User-Agent": "hokuriku-theater-pipeline"})
    with request.urlopen(api_request, timeout=timeout) as response:
        return response.read()


def hash_image(image_url: str) -> dict[str, Any] | None:
    """索引エントリを返す。一時的な失敗は None を返し、次回に再試行する。"""
    if not is_safe_image_url(image_url):
        return {"status": STATUS_UNAVAILABLE, "is_flyer": False, "dhash": "", "reason": "unsafe_url", "checked_at": now_iso()}
    try:
        image_bytes = fetch_image(image_url)
    except error.HTTPError as exc:
        if exc.code in PERMANENT_DOWNLOAD_ERRORS:
            return {"status": STATUS_UNAVAILABLE, "is_flyer": False, "dhash": "", "reason": f"http_{exc.code}", "checked_at": now_iso()}
        print(f"image download failed (retry later): {image_url}: HTTP {exc.code}", file=sys.stderr)
        return None
    except (error.URLError, TimeoutError, OSError) as exc:
        print(f"image download failed (retry later): {image_url}: {exc}", file=sys.stderr)
        return None
    try:
        dhash = compute_dhash(image_bytes)
    except Exception as exc:  # 壊れた画像・非対応形式
        return {"status": STATUS_UNAVAILABLE, "is_flyer": False, "dhash": "", "reason": f"decode_error: {exc}", "checked_at": now_iso()}
    return {"status": STATUS_OK, "is_flyer": None, "dhash": dhash, "checked_at": now_iso()}


def build_classification_messages(row: dict[str, str], image_urls: list[str]) -> list[dict[str, Any]]:
    text = str(row.get("source_text") or "").strip()[:400]
    content: list[dict[str, Any]] = [{"type": "text", "text": f"投稿本文（参考）:\n{text}"}]
    for number, image_url in enumerate(image_urls, start=1):
        content.append({"type": "text", "text": f"image {number}"})
        content.append({"type": "image_url", "image_url": {"url": image_url, "detail": "low"}})
    return [
        {"role": "system", "content": FLYER_SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]


def parse_classification(response_payload: dict[str, Any], image_count: int) -> dict[int, bool]:
    content = response_payload["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(item.get("text", "") for item in content if isinstance(item, dict))
    payload = json.loads(content)
    result: dict[int, bool] = {}
    for item in payload.get("images", []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if 1 <= number <= image_count and isinstance(item.get("is_flyer"), bool):
            result[number] = item["is_flyer"]
    return result


def classify_post(
    row: dict[str, str],
    image_urls: list[str],
    api_key: str,
    api_version: str,
    model: str,
) -> dict[str, bool | None]:
    """画像URL→チラシか。判定できなかった画像は None（次回に再判定）。"""
    try:
        response_payload = call_chat_completion(
            token=api_key,
            api_version=api_version,
            model=model,
            messages=build_classification_messages(row, image_urls),
            response_format={"type": "json_object"},
            temperature=0,
            retry_label="flyer",
        )
    except AzureOpenAIContentPolicyViolation:
        # 判定できない画像は公開根拠にしない。
        return {image_url: False for image_url in image_urls}
    decisions = parse_classification(response_payload, len(image_urls))
    return {image_url: decisions.get(number) for number, image_url in enumerate(image_urls, start=1)}


def update_hashes(rows: list[dict[str, str]], index: dict[str, Any], workers: int) -> dict[str, int]:
    images = index["images"]
    targets: list[str] = []
    for row in rows:
        for image_url in row_image_urls(row):
            if image_needs_hash(images.get(image_url)) and image_url not in targets:
                targets.append(image_url)
    stats = {"hash_targets": len(targets), "hashed": 0, "unavailable": 0, "retry_later": 0}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        for image_url, entry in zip(targets, executor.map(hash_image, targets)):
            if entry is None:
                stats["retry_later"] += 1
                continue
            images[image_url] = entry
            stats["hashed" if entry["status"] == STATUS_OK else "unavailable"] += 1
    return stats


def posts_needing_classification(rows: list[dict[str, str]], index: dict[str, Any]) -> list[tuple[dict[str, str], list[str]]]:
    images = index["images"]
    claimed: set[str] = set()
    posts: list[tuple[dict[str, str], list[str]]] = []
    for row in sorted(rows, key=lambda item: str(item.get("created_at") or ""), reverse=True):
        urls = [
            image_url
            for image_url in row_image_urls(row)
            if image_url in images and image_needs_classification(images[image_url]) and image_url not in claimed
        ]
        if not urls:
            continue
        urls = urls[:MAX_IMAGES_PER_CALL]
        claimed.update(urls)
        posts.append((row, urls))
    return posts


def update_classifications(
    rows: list[dict[str, str]],
    index: dict[str, Any],
    *,
    limit: int,
    api_key: str,
    api_version: str,
    model: str,
    on_progress: Callable[[], None] | None = None,
) -> dict[str, int]:
    """レート制限を避けるため1件ずつ判定する。連続して失敗したら残りは次回に回す。"""
    posts = posts_needing_classification(rows, index)
    stats = {"classify_pending_posts": len(posts), "classified_posts": 0, "flyer_images": 0, "failed_posts": 0}
    selected = posts[: max(0, limit)]
    images = index["images"]
    consecutive_failures = 0
    for position, (row, urls) in enumerate(selected, start=1):
        try:
            decisions = classify_post(row, urls, api_key, api_version, model)
        except Exception as exc:
            print(f"flyer classification failed (retry later): {row.get('tweet_url', '')}: {exc}", file=sys.stderr)
            stats["failed_posts"] += 1
            consecutive_failures += 1
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                print("flyer classification stopped: 連続して失敗したため残りは次回に判定します", file=sys.stderr)
                break
            continue
        consecutive_failures = 0
        stats["classified_posts"] += 1
        for image_url, is_flyer in decisions.items():
            if is_flyer is None:
                continue
            images[image_url]["is_flyer"] = is_flyer
            images[image_url]["classified_at"] = now_iso()
            stats["flyer_images"] += int(is_flyer)
        if on_progress is not None and position % PROGRESS_SAVE_INTERVAL == 0:
            on_progress()
    return stats


def main() -> int:
    load_dotenv(DEFAULT_ENV_FILE)
    args = parse_args()
    index_path = Path(args.index_json)
    rows = load_rows(Path(args.input_csv))
    index = load_flyer_index(index_path)

    hash_stats = update_hashes(rows, index, args.workers)
    save_flyer_index(index, index_path)

    api_key = get_azure_openai_api_key()
    classify_limit = args.classify_limit
    if classify_limit > 0 and not (api_key and os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()):
        print("flyer classification skipped: AZURE_OPENAI_API_KEY / AZURE_OPENAI_ENDPOINT が未設定です", file=sys.stderr)
        classify_limit = 0
    api_version = os.getenv("AZURE_OPENAI_API_VERSION", DEFAULT_API_VERSION).strip() or DEFAULT_API_VERSION
    classify_stats = update_classifications(
        rows,
        index,
        limit=classify_limit,
        api_key=api_key,
        api_version=api_version,
        model=args.model,
        on_progress=lambda: save_flyer_index(index, index_path),
    )
    save_flyer_index(index, index_path)

    remaining = len(posts_needing_classification(rows, index))
    print(f"saved flyer index: {index_path}")
    print("flyer hashes:", " ".join(f"{key}={value}" for key, value in hash_stats.items()))
    print("flyer classification:", " ".join(f"{key}={value}" for key, value in classify_stats.items()))
    print(f"flyer classification remaining posts: {remaining}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
