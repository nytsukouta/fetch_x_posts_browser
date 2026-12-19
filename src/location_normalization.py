from __future__ import annotations

from typing import Any


PREFECTURES = (
    "北海道",
    "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県",
    "茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県",
    "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県",
    "岐阜県", "静岡県", "愛知県", "三重県",
    "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県",
    "鳥取県", "島根県", "岡山県", "広島県", "山口県",
    "徳島県", "香川県", "愛媛県", "高知県",
    "福岡県", "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
)

# 都道府県名を含まない地域値を救済する。一意に決まる市名だけを登録する。
MUNICIPALITY_PREFECTURES = {
    "金沢市": "石川県",
    "七尾市": "石川県",
    "白山市": "石川県",
    "小松市": "石川県",
    "加賀市": "石川県",
    "野々市市": "石川県",
    "輪島市": "石川県",
    "珠洲市": "石川県",
    "羽咋市": "石川県",
    "富山市": "富山県",
    "高岡市": "富山県",
    "射水市": "富山県",
    "黒部市": "富山県",
    "砺波市": "富山県",
    "魚津市": "富山県",
    "氷見市": "富山県",
    "南砺市": "富山県",
    "福井市": "福井県",
    "鯖江市": "福井県",
    "越前市": "福井県",
    "坂井市": "福井県",
    "敦賀市": "福井県",
    "大野市": "福井県",
    "勝山市": "福井県",
    "小浜市": "福井県",
    "札幌市": "北海道",
    "盛岡市": "岩手県",
    "滝沢市": "岩手県",
    "仙台市": "宮城県",
    "足利市": "栃木県",
    "東金市": "千葉県",
    "横浜市": "神奈川県",
    "名古屋市": "愛知県",
    "大垣市": "岐阜県",
    "鈴鹿市": "三重県",
    "伊勢市": "三重県",
    "松江市": "島根県",
    "浜田市": "島根県",
    "倉敷市": "岡山県",
    "福山市": "広島県",
    "尾道市": "広島県",
    "宇部市": "山口県",
    "高松市": "香川県",
    "坂出市": "香川県",
    "松山市": "愛媛県",
    "東温市": "愛媛県",
    "八幡浜市": "愛媛県",
}

# 「市」を省いて書かれることが多く、他地域の地名と紛れにくい都市名だけを登録する。
CITY_SHORT_NAME_PREFECTURES = {
    "札幌": "北海道",
    "盛岡": "岩手県",
    "仙台": "宮城県",
    "金沢": "石川県",
    "名古屋": "愛知県",
}

# 「富山」「岐阜」のように都府県の接尾辞を省いた表記。北海道は正式名と同じなので含めない。
PREFECTURE_SHORT_NAMES = {
    prefecture[:-1]: prefecture
    for prefecture in PREFECTURES
    if prefecture != "北海道"
}


def extract_prefecture(value: Any) -> str:
    """地域・住所文字列から、一意に確定できる都道府県名を返す。"""
    text = str(value or "").strip()
    if not text:
        return ""

    explicit_matches = {prefecture for prefecture in PREFECTURES if prefecture in text}
    if len(explicit_matches) == 1:
        return next(iter(explicit_matches))
    if len(explicit_matches) > 1:
        return ""

    municipality_matches = {
        prefecture
        for municipality, prefecture in MUNICIPALITY_PREFECTURES.items()
        if municipality in text
    }
    if len(municipality_matches) == 1:
        return next(iter(municipality_matches))
    if len(municipality_matches) > 1:
        return ""

    # 略称は「見奈良」のような地名にも部分一致するため、正式な市名で決まらない場合だけ使う。
    short_name_matches = {
        prefecture
        for mapping in (CITY_SHORT_NAME_PREFECTURES, PREFECTURE_SHORT_NAMES)
        for name, prefecture in mapping.items()
        if name in text
    }
    if len(short_name_matches) == 1:
        return next(iter(short_name_matches))
    return ""