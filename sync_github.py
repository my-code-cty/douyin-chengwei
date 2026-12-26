import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import boto3
import httpx

SEC_UID = os.getenv("DOUYIN_SEC_UID", "").strip()
WEB_RID = os.getenv("DOUYIN_WEB_RID", "").strip()
API_BASE = os.getenv("DOUYIN_API_BASE_URL", "").rstrip("/")
COOKIE = os.getenv("DOUYIN_COOKIE", "").strip()

# Cấu hình Backblaze B2 (S3-compatible, 10GB miễn phí không cần thẻ)
B2_ENDPOINT = os.getenv("B2_ENDPOINT", "").strip()  # VD: https://s3.us-west-004.backblazeb2.com
B2_KEY_ID = os.getenv("B2_KEY_ID", "").strip()
B2_APP_KEY = os.getenv("B2_APP_KEY", "").strip()
B2_BUCKET_NAME = os.getenv("B2_BUCKET_NAME", "").strip()
B2_PUBLIC_BASE_URL = os.getenv("B2_PUBLIC_BASE_URL", "").rstrip("/")  # VD: https://f004.backblazeb2.com/file/<bucket>

DATA_PATH = Path(__file__).parent / "data.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.douyin.com/",
}
if COOKIE:
    HEADERS["Cookie"] = COOKIE


def format_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".", ",")
    if n >= 10_000:
        return f"{n / 1_000:.1f}K".replace(".", ",")
    return f"{n:,}".replace(",", ".")


def get_b2_client():
    if not (B2_ENDPOINT and B2_KEY_ID and B2_APP_KEY and B2_BUCKET_NAME):
        return None
    endpoint = B2_ENDPOINT if B2_ENDPOINT.startswith("http") else f"https://{B2_ENDPOINT}"
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=B2_KEY_ID,
        aws_secret_access_key=B2_APP_KEY,
    )


def upload_b2(s3_client, key: str, data: bytes, content_type: str) -> str:
    s3_client.put_object(Bucket=B2_BUCKET_NAME, Key=key, Body=data, ContentType=content_type)
    return f"{B2_PUBLIC_BASE_URL}/{key}"


def extract_first_url(obj: Optional[Dict[str, Any]]) -> str:
    if not obj:
        return ""
    urls = obj.get("url_list") or []
    return urls[0] if urls else ""


def load_data() -> Dict[str, Any]:
    if DATA_PATH.exists():
        return json.loads(DATA_PATH.read_text(encoding="utf-8"))
    return {"profile": {}, "highlights": [], "posts": []}


def save_data(payload: Dict[str, Any]) -> None:
    DATA_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def sync_profile(client: httpx.Client, profile: Dict[str, Any]) -> Dict[str, Any]:
    if not (API_BASE and SEC_UID):
        return profile
    try:
        r = client.get(
            f"{API_BASE}/api/douyin/web/handler_user_profile",
            params={"sec_user_id": SEC_UID},
            headers=HEADERS,
            timeout=25.0,
        )
        r.raise_for_status()
        user = (r.json().get("data") or {}).get("user") or {}
        if user:
            profile["name"] = user.get("nickname") or profile.get("name", "")
            profile["id"] = user.get("unique_id") or user.get("short_id") or profile.get("id", "")
            profile["bio"] = user.get("signature") or profile.get("bio", "")
            profile["following"] = format_count(int(user.get("following_count") or 0))
            profile["followers"] = format_count(int(user.get("follower_count") or 0))
            profile["likes"] = format_count(int(user.get("total_favorited") or 0))
            avatar_url = extract_first_url(user.get("avatar_larger") or user.get("avatar_thumb"))
            if avatar_url:
                profile["avatar"] = avatar_url
            profile["douyinProfileUrl"] = f"https://www.douyin.com/user/{SEC_UID}"
            print(f"[Profile] Đã cập nhật: {profile['name']} (@{profile['id']})")
    except Exception as exc:
        print(f"[Profile] Lỗi: {exc}")
    return profile


def sync_live(client: httpx.Client, profile: Dict[str, Any]) -> Dict[str, Any]:
    if not (API_BASE and WEB_RID):
        return profile
    try:
        r = client.get(
            f"{API_BASE}/api/douyin/web/fetch_user_live_videos",
            params={"web_rid": WEB_RID},
            headers=HEADERS,
            timeout=20.0,
        )
        r.raise_for_status()
        rooms = (r.json().get("data") or {}).get("data") or []
        if rooms:
            room = rooms[0]
            profile["isLive"] = room.get("status") == 2
            profile["liveTitle"] = room.get("title") or ""
            profile["douyinLiveUrl"] = f"https://live.douyin.com/{WEB_RID}"
            print(f"[Live] {'ĐANG LIVE' if profile['isLive'] else 'Offline'}")
    except Exception as exc:
        print(f"[Live] Lỗi: {exc}")
    return profile


def sync_posts(client: httpx.Client, existing_posts: List[Dict[str, Any]], s3_client) -> List[Dict[str, Any]]:
    if not (API_BASE and SEC_UID):
        return existing_posts
    existing_ids = {p.get("id") for p in existing_posts}
    new_items: List[Dict[str, Any]] = []

    try:
        r = client.get(
            f"{API_BASE}/api/douyin/web/fetch_user_post_videos",
            params={"sec_user_id": SEC_UID, "max_cursor": 0, "count": 20},
            headers=HEADERS,
            timeout=30.0,
        )
        r.raise_for_status()
        aweme_list = (r.json().get("data") or {}).get("aweme_list") or []

        for item in aweme_list:
            aweme_id = str(item.get("aweme_id") or "")
            if not aweme_id or aweme_id in existing_ids:
                continue

            caption = item.get("desc") or ""
            published_at = int(item.get("create_time") or 0)
            stats = item.get("statistics") or {}
            views = format_count(int(stats.get("play_count") or stats.get("digg_count") or 0))
            source_url = f"https://www.douyin.com/video/{aweme_id}"
            images = item.get("images") or []

            if images:
                media_urls = []
                for idx, img in enumerate(images, start=1):
                    raw_url = extract_first_url(img)
                    if not raw_url:
                        continue
                    if s3_client:
                        b = client.get(raw_url, headers=HEADERS, follow_redirects=True, timeout=60.0).content
                        media_urls.append(upload_b2(s3_client, f"images/{aweme_id}_{idx}.jpg", b, "image/jpeg"))
                    else:
                        media_urls.append(raw_url)
                if not media_urls:
                    continue
                new_items.append({
                    "id": aweme_id,
                    "type": "image",
                    "views": views,
                    "cover": media_urls[0],
                    "media": media_urls,
                    "caption": caption,
                    "publishedAt": published_at,
                    "sourceUrl": source_url,
                })
            else:
                video = item.get("video") or {}
                play_url = extract_first_url(video.get("play_addr"))
                raw_cover = extract_first_url(video.get("cover"))
                if not play_url:
                    continue
                if s3_client:
                    vb = client.get(play_url, headers=HEADERS, follow_redirects=True, timeout=90.0).content
                    video_url = upload_b2(s3_client, f"videos/{aweme_id}.mp4", vb, "video/mp4")
                    cover_url = raw_cover
                    if raw_cover:
                        cb = client.get(raw_cover, headers=HEADERS, follow_redirects=True, timeout=60.0).content
                        cover_url = upload_b2(s3_client, f"covers/{aweme_id}.jpg", cb, "image/jpeg")
                else:
                    video_url = play_url
                    cover_url = raw_cover
                new_items.append({
                    "id": aweme_id,
                    "type": "video",
                    "views": views,
                    "cover": cover_url,
                    "media": [video_url],
                    "caption": caption,
                    "publishedAt": published_at,
                    "sourceUrl": source_url,
                })
            time.sleep(2)
    except Exception as exc:
        print(f"[Posts] Lỗi: {exc}")

    merged = new_items + existing_posts
    merged.sort(key=lambda x: x.get("publishedAt", 0), reverse=True)
    print(f"[Posts] Bài mới thêm: {len(new_items)}")
    return merged


def main() -> None:
    payload = load_data()
    profile = payload.get("profile", {})
    posts = payload.get("posts", [])
    s3_client = get_b2_client()

    with httpx.Client() as client:
        profile = sync_profile(client, profile)
        profile = sync_live(client, profile)
        posts = sync_posts(client, posts, s3_client)

    profile["updatedAt"] = datetime.now(timezone.utc).isoformat()
    payload["profile"] = profile
    payload["posts"] = posts
    save_data(payload)


if __name__ == "__main__":
    main()
