#!/usr/bin/env python3
"""Replay YouTube watch history from Google Takeout onto a new account using yt-dlp."""

import argparse
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import yt_dlp

VIDEO_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com/watch\?v=|youtu\.be/)([A-Za-z0-9_-]{11})"
)
DEFAULT_STATE_FILE = "history_state.json"

_thread_local = threading.local()


def find_watch_history_file(takeout_dir: Path) -> Path:
    """Locate watch-history.json or watch-history.html inside a Takeout directory."""
    if not takeout_dir.exists():
        raise FileNotFoundError(f"Thư mục Takeout không tồn tại: {takeout_dir}")

    for pattern in (
        "*watch-history*.json",
        "*nhật ký xem*.json",
        "*lịch sử xem*.json",
        "*watch-history*.html",
        "*nhật ký xem*.html",
        "*lịch sử xem*.html",
    ):
        matches = sorted(takeout_dir.rglob(pattern))
        if matches:
            return matches[0]

    raise FileNotFoundError(
        f"Không tìm thấy file watch-history.json hoặc watch-history.html trong: {takeout_dir}"
    )


def extract_video_ids_from_json(history_path: Path) -> list[str]:
    """Parse watch-history.json and return deduplicated video IDs (newest first)."""
    with history_path.open("r", encoding="utf-8") as f:
        items = json.load(f)

    video_ids: list[str] = []
    seen: set[str] = set()

    for item in items:
        details = item.get("details", [])
        if any("ads" in str(d.get("name", "")).lower() for d in details):
            continue

        title_url = item.get("titleUrl", "")
        if not title_url:
            continue

        match = VIDEO_URL_RE.search(title_url)
        if not match:
            continue

        vid = match.group(1)
        if vid not in seen:
            seen.add(vid)
            video_ids.append(vid)

    return video_ids


def extract_video_ids_from_html(history_path: Path) -> list[str]:
    """Parse watch-history.html and return deduplicated video IDs (newest first)."""
    content = history_path.read_text(encoding="utf-8", errors="ignore")
    video_ids: list[str] = []
    seen: set[str] = set()

    for match in VIDEO_URL_RE.finditer(content):
        vid = match.group(1)
        if vid not in seen:
            seen.add(vid)
            video_ids.append(vid)

    return video_ids


def load_video_ids(history_path: Path, limit: int | None) -> list[str]:
    """Load video IDs in chronological order (oldest first, newest last)."""
    if history_path.suffix.lower() == ".json":
        newest_first = extract_video_ids_from_json(history_path)
    else:
        newest_first = extract_video_ids_from_html(history_path)

    if limit and limit > 0:
        newest_first = newest_first[:limit]

    newest_first.reverse()
    return newest_first


def load_state(state_path: Path) -> dict[str, Any]:
    """Load processed video IDs from checkpoint file."""
    if state_path.exists():
        with state_path.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {"marked_videos": [], "failed_videos": []}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    """Persist checkpoint state atomically to avoid corruption on interrupt."""
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, state_path)


def build_ydl_cookie_opts(browser_or_file: str) -> dict[str, Any]:
    """Return yt-dlp cookie options for either a cookies.txt file or browser name."""
    if browser_or_file.endswith(".txt") or Path(browser_or_file).is_file():
        return {"cookiefile": browser_or_file}
    return {"cookiesfrombrowser": (browser_or_file,)}


class _YdlLogger:
    """Capture yt-dlp warnings/errors per thread without printing noisy output."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def reset(self) -> None:
        self.warnings.clear()
        self.errors.clear()

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)

    def error(self, msg: str) -> None:
        self.errors.append(msg)


def get_worker_ydl(browser_or_file: str) -> tuple[yt_dlp.YoutubeDL, _YdlLogger]:
    """Get or initialize a per-thread YoutubeDL instance (loads cookies once)."""
    ydl = getattr(_thread_local, "ydl", None)
    logger = getattr(_thread_local, "logger", None)
    if ydl is None or logger is None:
        logger = _YdlLogger()
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": False,
            "ignore_no_formats_error": True,
            "mark_watched": True,
            "simulate": True,
            "logger": logger,
            **build_ydl_cookie_opts(browser_or_file),
        }
        ydl = yt_dlp.YoutubeDL(opts)
        _thread_local.ydl = ydl
        _thread_local.logger = logger
    return ydl, logger


def mark_video_watched(browser_or_file: str, video_id: str) -> tuple[str, str]:
    """Mark a video as watched. Returns ('ok' | 'unavailable' | 'error', detail)."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    ydl, logger = get_worker_ydl(browser_or_file)
    logger.reset()
    try:
        ydl.extract_info(url, download=False)
    except Exception as exc:
        msg = str(exc).strip()
        low = msg.lower()
        if "unavailable" in low or "private" in low or "removed" in low:
            return "unavailable", msg
        return "error", msg

    joined = " | ".join(logger.warnings + logger.errors)
    low_warn = joined.lower()
    if "unable to mark watched" in low_warn or "video unavailable" in low_warn or "this video is private" in low_warn or "live stream recording is not available" in low_warn:
        return "unavailable", joined
    return "ok", ""


def fetch_recent_history_ids(browser_or_file: str, count: int = 20) -> list[str]:
    """Fetch the most recent video IDs currently visible in YouTube watch history."""
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": count,
        **build_ydl_cookie_opts(browser_or_file),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info("https://www.youtube.com/feed/history", download=False)
            return [
                e["id"]
                for e in (info or {}).get("entries", [])
                if e and e.get("id")
            ]
    except Exception:
        return []


def is_cookie_valid(browser_or_file: str) -> bool:
    """Verify YouTube login cookies can still read the account watch history feed."""
    return bool(fetch_recent_history_ids(browser_or_file, count=1))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Đánh dấu lại lịch sử xem YouTube từ Google Takeout bằng yt-dlp."
    )
    parser.add_argument(
        "--takeout-dir",
        required=True,
        type=Path,
        help="Đường dẫn tới thư mục đã giải nén từ Google Takeout.",
    )
    parser.add_argument(
        "--browser",
        default="chrome",
        help="Trình duyệt (chrome, firefox, brave...) hoặc file cookies.txt. Mặc định: chrome.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Chỉ chuyển N video gần nhất (mặc định: 0 = chuyển toàn bộ).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Thời gian nghỉ (giây) giữa mỗi video trên mỗi luồng (mặc định: 1.5s).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Số luồng chạy song song (khuyên dùng 1 hoặc 2 để tránh bị YouTube chặn; mặc định: 1).",
    )
    parser.add_argument(
        "--state-file",
        default=Path(DEFAULT_STATE_FILE),
        type=Path,
        help=f"File lưu tiến độ (mặc định: {DEFAULT_STATE_FILE}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chỉ đọc và thống kê số video sẽ chuyển, không gọi yt-dlp.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    history_file = find_watch_history_file(args.takeout_dir)
    print(f"Đang đọc lịch sử xem từ: {history_file}")

    limit = None if args.limit <= 0 else args.limit
    video_ids = load_video_ids(history_file, limit=limit)

    state = load_state(args.state_file)
    done_set = set(state.get("marked_videos", []))
    failed_set = set(state.get("failed_videos", []))
    pending = [vid for vid in video_ids if vid not in done_set and vid not in failed_set]

    workers = max(1, args.workers)
    est_minutes = (len(pending) * (args.delay + 0.8)) / (60 * workers)
    print(f"- Số video hợp lệ (sau khi lọc trùng & quảng cáo): {len(video_ids)}")
    print(f"- Đã chuyển trước đó: {len(video_ids) - len(pending)} | Còn lại: {len(pending)}")
    print(f"- Cấu hình: {workers} luồng, delay {args.delay}s | Ước tính: ~{est_minutes:.1f} phút")

    if args.dry_run:
        print("\n[DRY RUN] Hoàn tất kiểm tra. Không có thay đổi nào được thực hiện.")
        return 0

    if not pending:
        print("Không còn video nào cần chuyển!")
        return 0

    if not is_cookie_valid(args.browser):
        print("\n[DỪNG] Cookie đã hết hạn hoặc chưa đăng nhập YouTube!")
        return 3

    print(f"\nBắt đầu đánh dấu đã xem từ '{args.browser}' ({workers} luồng)...")
    print("(Lưu ý: Hãy đảm bảo trình duyệt/cookie đang đăng nhập đúng mail mới rellizisme98@gmail.com)\n")

    state_lock = threading.Lock()
    stop_event = threading.Event()
    exit_code = 0
    processed = 0
    consecutive_errors = 0
    unverified_batch: list[str] = []

    def flush_verified_batch(latest_vid: str, check_count: int = 120) -> bool:
        """Verify recent videos actually appeared on feed/history before saving to state."""
        recent_ids = set(fetch_recent_history_ids(args.browser, count=check_count))
        if not recent_ids:
            print(f"\n[DỪNG] Cookie hết hạn ở video thứ {processed}! Hãy kiểm tra lại đăng nhập/cookie.")
            return False

        confirmed = [v for v in unverified_batch if v in recent_ids]
        unverified_batch.clear()
        if confirmed:
            done_set.update(confirmed)
            state["marked_videos"] = list(done_set)
            save_state(args.state_file, state)

        if latest_vid not in recent_ids:
            print(
                f"\n[TẠM DỪNG] YouTube đang âm thầm bỏ qua không ghi nhận lịch sử (video {latest_vid} không hiện trên feed/history).\n"
                f"Đã giữ lại {len(confirmed)} video xác nhận thành công, không trừ oan các video bị bỏ qua.\n"
                "Hãy đợi một lúc rồi chạy lại."
            )
            return False
        return True

    verified_first_ok = False

    def process_one(vid: str) -> None:
        nonlocal processed, consecutive_errors, exit_code, verified_first_ok
        if stop_event.is_set():
            return

        status, err_msg = mark_video_watched(args.browser, vid)

        with state_lock:
            if stop_event.is_set():
                return
            processed += 1
            idx = processed

            if status == "ok":
                consecutive_errors = 0
                unverified_batch.append(vid)
                print(f"  [{idx}/{len(pending)}] + Đã gửi: {vid}")
            elif status == "unavailable":
                consecutive_errors = 0
                failed = state.setdefault("failed_videos", [])
                if vid not in failed:
                    failed.append(vid)
                save_state(args.state_file, state)
                print(f"  [{idx}/{len(pending)}] - Bỏ qua (video ẩn/xóa/không khả dụng): {vid}")
            else:
                consecutive_errors += 1
                failed = state.setdefault("failed_videos", [])
                if vid not in failed:
                    failed.append(vid)
                save_state(args.state_file, state)
                print(f"  [{idx}/{len(pending)}] ! Lỗi video {vid}: {err_msg[:180]}")

                if "not a bot" in err_msg.lower() or consecutive_errors >= 10:
                    print(
                        "\n[TẠM DỪNG] YouTube đang yêu cầu xác minh hoặc lỗi liên tiếp 10 lần.\n"
                        f"Tiến độ đã lưu vào '{args.state_file}'. Hãy đợi một lúc rồi chạy lại."
                    )
                    exit_code = 2
                    stop_event.set()
                    return

            if status == "ok" and (not verified_first_ok or len(unverified_batch) >= 50):
                if not flush_verified_batch(vid, check_count=120):
                    exit_code = 2
                    stop_event.set()
                    return
                verified_first_ok = True

        if not stop_event.is_set() and args.delay > 0:
            time.sleep(args.delay)

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(process_one, vid) for vid in pending]
            for fut in as_completed(futures):
                if stop_event.is_set():
                    for pending_fut in futures:
                        pending_fut.cancel()
                    break
                fut.result()
    except KeyboardInterrupt:
        stop_event.set()
        with state_lock:
            if unverified_batch:
                flush_verified_batch(unverified_batch[-1], check_count=120)
        print(f"\nĐã dừng bởi người dùng. Tiến độ được lưu tại '{args.state_file}'.")
        return 130

    if exit_code == 0:
        with state_lock:
            if unverified_batch:
                flush_verified_batch(unverified_batch[-1], check_count=120)
        print("\nHoàn tất chuyển lịch sử xem!")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
