#!/usr/bin/env python3
"""Migrate YouTube subscriptions and playlists from Google Takeout to a new account."""

import argparse
import csv
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/youtube"]
CHANNEL_ID_RE = re.compile(r"(UC[A-Za-z0-9_-]{22})")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
DEFAULT_STATE_FILE = "migration_state.json"
DEFAULT_TOKEN_FILE = "token.json"
REQUEST_DELAY_SEC = 0.5


class QuotaExceededError(Exception):
    """Raised when the YouTube Data API daily quota is exhausted."""


def load_state(state_path: Path) -> dict[str, Any]:
    """Load migration checkpoint state from disk."""
    if state_path.exists():
        with state_path.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {"subscribed_channels": [], "playlists": {}}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    """Persist migration checkpoint state to disk."""
    with state_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_youtube_client(client_secret_path: Path, token_path: Path):
    """Authenticate via OAuth2 and return a YouTube Data API v3 client."""
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not client_secret_path.exists():
                raise FileNotFoundError(
                    f"Không tìm thấy file OAuth client secret: {client_secret_path}\n"
                    "Hãy xem README.md để tạo client_secret.json từ Google Cloud Console."
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(client_secret_path), SCOPES
            )
            creds = flow.run_local_server(port=0)
        with token_path.open("w", encoding="utf-8") as f:
            f.write(creds.to_json())

    return build("youtube", "v3", credentials=creds)


def find_youtube_takeout_root(takeout_dir: Path) -> Path:
    """Locate the YouTube folder inside an extracted Google Takeout directory."""
    if not takeout_dir.exists():
        raise FileNotFoundError(f"Thư mục Takeout không tồn tại: {takeout_dir}")

    # Direct match or nested inside Takeout/
    candidates = [takeout_dir]
    if (takeout_dir / "Takeout").is_dir():
        candidates.append(takeout_dir / "Takeout")

    for base in candidates:
        for child in base.iterdir():
            if child.is_dir() and "youtube" in child.name.lower():
                return child

    return takeout_dir


def parse_subscriptions(youtube_root: Path) -> list[tuple[str, str]]:
    """Extract (channel_id, channel_title) pairs from Takeout subscriptions CSV."""
    channels: list[tuple[str, str]] = []
    seen: set[str] = set()

    for csv_path in youtube_root.rglob("*.csv"):
        parent_name = csv_path.parent.name.lower()
        file_name = csv_path.stem.lower()
        if "subscri" not in parent_name and "subscri" not in file_name and "đăng ký" not in parent_name and "đăng ký" not in file_name:
            continue

        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            for idx, row in enumerate(reader):
                if not row:
                    continue
                row_text = ",".join(row)
                match = CHANNEL_ID_RE.search(row_text)
                if not match:
                    continue
                # Skip header row if somehow matched
                if idx == 0 and "channel" in row_text.lower() and "http" not in row_text.lower():
                    continue
                channel_id = match.group(1)
                if channel_id in seen:
                    continue
                seen.add(channel_id)
                title = row[-1].strip() if len(row) >= 3 else channel_id
                channels.append((channel_id, title))

    return channels


def parse_playlist_metadata_index(youtube_root: Path) -> dict[str, str]:
    """Read privacy status per playlist title from playlists.csv / danh sách phát.csv."""
    privacy_map: dict[str, str] = {}
    vi_to_api = {
        "riêng tư": "private",
        "private": "private",
        "không công khai": "unlisted",
        "unlisted": "unlisted",
        "công khai": "public",
        "public": "public",
    }
    for csv_path in youtube_root.rglob("*.csv"):
        if csv_path.stem.lower() not in ("playlists", "danh sách phát"):
            continue
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                title = (
                    row.get("Tiêu đề gốc của danh sách phát")
                    or row.get("Playlist Title (Original)")
                    or ""
                ).strip()
                vis = (
                    row.get("Chế độ hiển thị của danh sách phát")
                    or row.get("Playlist Visibility")
                    or ""
                ).strip().lower()
                if title and vis in vi_to_api:
                    privacy_map[title] = vi_to_api[vis]
    return privacy_map


def clean_playlist_title(stem: str) -> str:
    """Strip Takeout filename prefixes like 'Video trong danh sách phát ' or '-videos'."""
    for prefix in ("Video trong danh sách phát ", "Videos in "):
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
    if stem.endswith("-videos"):
        stem = stem[:-7]
    return stem.strip()


def parse_single_playlist_csv(
    csv_path: Path, privacy_map: dict[str, str] | None = None
) -> tuple[str, str, str, list[str]]:
    """Parse a Takeout playlist CSV into (title, description, privacy, video_ids)."""
    title = clean_playlist_title(csv_path.stem)
    description = ""
    privacy = (privacy_map or {}).get(title, "private")
    video_ids: list[str] = []
    seen_videos: set[str] = set()

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))

    # Detect metadata block (Format A: metadata header followed by blank line)
    if len(rows) >= 2 and any("playlist" in cell.lower() for cell in rows[0]):
        if len(rows[1]) >= 2 and rows[1][1].strip():
            title = rows[1][1].strip()
        if len(rows[1]) >= 3 and rows[1][2].strip():
            description = rows[1][2].strip()
        if len(rows[1]) >= 4:
            vis = rows[1][3].strip().lower()
            if vis in ("public", "unlisted", "private"):
                privacy = vis

    for row in rows:
        for cell in row:
            candidate = cell.strip()
            if VIDEO_ID_RE.match(candidate) and candidate not in seen_videos:
                seen_videos.add(candidate)
                video_ids.append(candidate)
                break

    return title, description, privacy, video_ids


def parse_playlists(youtube_root: Path) -> list[tuple[str, str, str, list[str]]]:
    """Extract all playlists from Takeout playlists directory."""
    playlists: list[tuple[str, str, str, list[str]]] = []
    privacy_map = parse_playlist_metadata_index(youtube_root)

    for csv_path in sorted(youtube_root.rglob("*.csv")):
        parent_name = csv_path.parent.name.lower()
        if "playlist" not in parent_name and "danh sách phát" not in parent_name:
            continue
        if csv_path.stem.lower() in ("playlists", "danh sách phát"):
            continue
        title, description, privacy, video_ids = parse_single_playlist_csv(
            csv_path, privacy_map
        )
        if video_ids:
            playlists.append((title, description, privacy, video_ids))

    return playlists


def is_quota_error(err: HttpError) -> bool:
    """Check whether an HttpError indicates YouTube API quota exhaustion."""
    if err.resp.status != 403:
        return False
    content = err.content.decode("utf-8", errors="ignore").lower()
    return "quotaexceeded" in content or "dailylimitexceeded" in content


def fetch_existing_subscriptions(youtube) -> set[str]:
    """Fetch all channel IDs already subscribed to on the target account."""
    existing: set[str] = set()
    page_token = None
    while True:
        resp = (
            youtube.subscriptions()
            .list(part="snippet", mine=True, maxResults=50, pageToken=page_token)
            .execute()
        )
        for item in resp.get("items", []):
            cid = item.get("snippet", {}).get("resourceId", {}).get("channelId")
            if cid:
                existing.add(cid)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return existing


def migrate_subscriptions(
    youtube,
    channels: list[tuple[str, str]],
    state: dict[str, Any],
    state_path: Path,
) -> None:
    """Subscribe the target account to each channel, skipping already-done ones."""
    done_set = set(state.get("subscribed_channels", []))
    print("\nĐang kiểm tra các kênh đã đăng ký sẵn trên tài khoản mới...")
    existing_on_account = fetch_existing_subscriptions(youtube)
    done_set.update(existing_on_account)
    state["subscribed_channels"] = sorted(done_set)
    save_state(state_path, state)

    pending = [(cid, title) for cid, title in channels if cid not in done_set]
    print(
        f"Tổng kênh từ Takeout: {len(channels)} | "
        f"Đã có/đã chuyển: {len(channels) - len(pending)} | "
        f"Cần đăng ký mới: {len(pending)}"
    )

    for idx, (cid, title) in enumerate(pending, start=1):
        try:
            youtube.subscriptions().insert(
                part="snippet",
                body={
                    "snippet": {
                        "resourceId": {
                            "kind": "youtube#channel",
                            "channelId": cid,
                        }
                    }
                },
            ).execute()
            print(f"  [{idx}/{len(pending)}] + Đã đăng ký: {title} ({cid})")
        except HttpError as err:
            if is_quota_error(err):
                save_state(state_path, state)
                raise QuotaExceededError() from err
            content = err.content.decode("utf-8", errors="ignore")
            if "subscriptionDuplicate" in content:
                print(f"  [{idx}/{len(pending)}] = Đã đăng ký từ trước: {title}")
            elif err.resp.status == 404 or "channelNotFound" in content:
                print(f"  [{idx}/{len(pending)}] ! Bỏ qua (kênh không còn tồn tại): {title} ({cid})")
            else:
                print(f"  [{idx}/{len(pending)}] ! Lỗi ({err.resp.status}) với {title}: {content}")
                continue

        done_set.add(cid)
        state["subscribed_channels"] = sorted(done_set)
        save_state(state_path, state)
        time.sleep(REQUEST_DELAY_SEC)


def migrate_playlists(
    youtube,
    playlists: list[tuple[str, str, str, list[str]]],
    state: dict[str, Any],
    state_path: Path,
) -> None:
    """Create playlists on the target account and populate them with videos."""
    pl_state = state.setdefault("playlists", {})
    print(f"\nBắt đầu chuyển {len(playlists)} danh sách phát...")

    for p_idx, (title, description, privacy, video_ids) in enumerate(playlists, start=1):
        entry = pl_state.get(title)
        if not entry:
            try:
                created = (
                    youtube.playlists()
                    .insert(
                        part="snippet,status",
                        body={
                            "snippet": {
                                "title": title[:150],
                                "description": description[:5000],
                            },
                            "status": {"privacyStatus": privacy},
                        },
                    )
                    .execute()
                )
                entry = {"playlist_id": created["id"], "added_videos": []}
                pl_state[title] = entry
                save_state(state_path, state)
                print(f"\n[{p_idx}/{len(playlists)}] Đã tạo playlist: '{title}' ({len(video_ids)} video)")
                time.sleep(REQUEST_DELAY_SEC)
            except HttpError as err:
                if is_quota_error(err):
                    save_state(state_path, state)
                    raise QuotaExceededError() from err
                print(f"\n[{p_idx}/{len(playlists)}] ! Không tạo được playlist '{title}': {err}")
                continue
        else:
            print(f"\n[{p_idx}/{len(playlists)}] Tiếp tục playlist: '{title}'")

        target_playlist_id = entry["playlist_id"]
        added_set = set(entry.get("added_videos", []))
        pending_videos = [vid for vid in video_ids if vid not in added_set]

        for v_idx, vid in enumerate(pending_videos, start=1):
            try:
                youtube.playlistItems().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "playlistId": target_playlist_id,
                            "resourceId": {
                                "kind": "youtube#video",
                                "videoId": vid,
                            },
                        }
                    },
                ).execute()
                print(f"    [{v_idx}/{len(pending_videos)}] + Video {vid}")
            except HttpError as err:
                if is_quota_error(err):
                    save_state(state_path, state)
                    raise QuotaExceededError() from err
                content = err.content.decode("utf-8", errors="ignore")
                if err.resp.status in (400, 404) or "videoNotFound" in content:
                    print(f"    [{v_idx}/{len(pending_videos)}] ! Bỏ qua video lỗi/đã xóa: {vid}")
                else:
                    print(f"    [{v_idx}/{len(pending_videos)}] ! Lỗi ({err.resp.status}) video {vid}: {content}")
                    continue

            added_set.add(vid)
            entry["added_videos"] = list(added_set)
            save_state(state_path, state)
            time.sleep(REQUEST_DELAY_SEC)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Chuyển kênh đăng ký & danh sách phát YouTube từ Google Takeout sang tài khoản mới."
    )
    parser.add_argument(
        "--takeout-dir",
        required=True,
        type=Path,
        help="Đường dẫn tới thư mục đã giải nén từ Google Takeout.",
    )
    parser.add_argument(
        "--client-secret",
        default=Path("client_secret.json"),
        type=Path,
        help="Đường dẫn tới file client_secret.json (mặc định: ./client_secret.json).",
    )
    parser.add_argument(
        "--state-file",
        default=Path(DEFAULT_STATE_FILE),
        type=Path,
        help=f"File lưu tiến độ để chạy tiếp nếu hết quota (mặc định: {DEFAULT_STATE_FILE}).",
    )
    parser.add_argument(
        "--token-file",
        default=Path(DEFAULT_TOKEN_FILE),
        type=Path,
        help=f"File lưu OAuth token (mặc định: {DEFAULT_TOKEN_FILE}).",
    )
    parser.add_argument(
        "--skip-subscriptions",
        action="store_true",
        help="Bỏ qua phần chuyển kênh đã đăng ký.",
    )
    parser.add_argument(
        "--skip-playlists",
        action="store_true",
        help="Bỏ qua phần chuyển danh sách phát.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chỉ đọc và thống kê dữ liệu Takeout, không gọi API ghi lên YouTube.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    youtube_root = find_youtube_takeout_root(args.takeout_dir)
    print(f"Đang đọc dữ liệu YouTube tại: {youtube_root}")

    channels = [] if args.skip_subscriptions else parse_subscriptions(youtube_root)
    playlists = [] if args.skip_playlists else parse_playlists(youtube_root)

    total_playlist_videos = sum(len(pl[3]) for pl in playlists)
    estimated_units = (len(channels) + len(playlists) + total_playlist_videos) * 50
    estimated_days = max(1, (estimated_units + 9999) // 10000)

    print(f"- Số kênh đăng ký tìm thấy: {len(channels)}")
    print(f"- Số danh sách phát tìm thấy: {len(playlists)} (tổng {total_playlist_videos} video)")
    print(f"- Ước tính quota YouTube API cần dùng: ~{estimated_units:,} units (~{estimated_days} ngày với mức 10,000 units/ngày)")

    if args.dry_run:
        print("\n[DRY RUN] Hoàn tất kiểm tra. Không có thay đổi nào được thực hiện.")
        return 0

    if not channels and not playlists:
        print("Không tìm thấy dữ liệu kênh hoặc playlist nào để chuyển.")
        return 0

    state = load_state(args.state_file)
    youtube = get_youtube_client(args.client_secret, args.token_file)

    try:
        if channels:
            migrate_subscriptions(youtube, channels, state, args.state_file)
        if playlists:
            migrate_playlists(youtube, playlists, state, args.state_file)
    except QuotaExceededError:
        print(
            "\n[TẠM DỪNG] Đã hết quota YouTube API trong ngày (10,000 units/ngày).\n"
            f"Tiến độ đã được lưu vào '{args.state_file}'.\n"
            "Bạn chỉ cần chạy lại đúng câu lệnh này vào ngày mai để tiếp tục phần còn lại!"
        )
        return 2
    except KeyboardInterrupt:
        save_state(args.state_file, state)
        print(f"\nĐã dừng bởi người dùng. Tiến độ được lưu tại '{args.state_file}'.")
        return 130

    print("\nHoàn tất toàn bộ quá trình chuyển dữ liệu!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
