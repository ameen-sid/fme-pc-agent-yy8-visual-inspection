"""LAN PC agent for YY8 Line Keyence IV4 Visual Inspection images (.txt + .jpeg).

Watches <iv4_image_dir>/<P00x>/<MmmDDYYYY>/<IVxxxxx>/0000/IV4_*.txt + .jpeg,
parses capture timestamp, Program No., Trigger No., TIME[ms], and Total Status (OK/NG),
and uploads new images in batches over HTTP to the LMS backend for timestamp matching.
Uses only Python standard library modules.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

AGENT_STATE_VERSION = 1
MAX_TRACKED_FILES = 100000

RE_DATE_FOLDER = re.compile(r"^([A-Za-z]{3})(\d{2})(\d{4})$")


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_state(state_path: Path) -> dict[str, Any]:
    empty = {"version": AGENT_STATE_VERSION, "uploaded_files": []}
    if not state_path.exists():
        return empty
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != AGENT_STATE_VERSION:
            return empty
        data.setdefault("uploaded_files", [])
        return data
    except (OSError, ValueError):
        return empty


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    files = state.get("uploaded_files", [])
    if len(files) > MAX_TRACKED_FILES:
        state["uploaded_files"] = files[-MAX_TRACKED_FILES:]
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def parse_folder_date(folder_name: str) -> str | None:
    """Converts 'Dec142026' -> '2026-12-14', or None if not matching."""
    m = RE_DATE_FOLDER.match(folder_name.strip())
    if not m:
        return None
    try:
        dt = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%b %d %Y")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def read_iv4_text(txt_path: Path) -> str | None:
    try:
        raw = txt_path.read_bytes()
    except OSError:
        return None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:64]:
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8-sig", errors="replace")


def parse_iv4_txt(txt_path: Path) -> dict[str, Any] | None:
    content = read_iv4_text(txt_path)
    if content is None:
        return None

    meta: dict[str, Any] = {}
    for line in content.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        key = parts[0].strip()
        if key == "Time and Date" and len(parts) >= 3:
            raw_dt = f"{parts[1].strip()} {parts[2].strip()}"
            try:
                dt = datetime.strptime(raw_dt, "%b/%d/%Y %H:%M:%S")
                meta["captureTime"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                meta["captureDate"] = dt.strftime("%Y-%m-%d")
            except ValueError:
                return None
        elif key == "Program No.":
            meta["programNum"] = parts[1].strip()
        elif key == "Trigger No.":
            meta["triggerNo"] = parts[1].strip()
        elif key == "TIME[ms]":
            try:
                meta["inspectionMs"] = int(parts[1].strip())
            except ValueError:
                meta["inspectionMs"] = None
        elif key == "Total Status":
            meta["totalStatus"] = parts[1].strip().upper()

    if "captureTime" not in meta or "totalStatus" not in meta:
        return None
    return meta


def find_matching_image(txt_path: Path) -> Path | None:
    for ext in (".jpeg", ".jpg", ".png", ".JPEG", ".JPG", ".PNG"):
        candidate = txt_path.with_suffix(ext)
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def post_batch(server_url: str, images: list[dict[str, Any]], timeout_sec: float) -> dict[str, Any]:
    payload = json.dumps({"images": images}).encode("utf-8")
    req = urllib.request.Request(
        server_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return json.loads(body) if body else {"ok": True}


def collect_pending_images(
    root_dir: Path,
    allowed_programs: set[str],
    min_date: str,
    uploaded_set: set[str],
) -> list[tuple[str, dict[str, Any]]]:
    if not root_dir.exists():
        return []

    pending: list[tuple[str, dict[str, Any]]] = []

    for prog_dir in sorted(root_dir.iterdir()):
        if not prog_dir.is_dir():
            continue
        prog_name = prog_dir.name
        if allowed_programs and prog_name not in allowed_programs:
            continue

        for date_dir in sorted(prog_dir.iterdir()):
            if not date_dir.is_dir():
                continue
            folder_iso = parse_folder_date(date_dir.name)
            if folder_iso and min_date and folder_iso < min_date:
                continue

            for txt_path in sorted(date_dir.rglob("IV4_*.txt")):
                rel_key = txt_path.relative_to(root_dir).as_posix()
                if rel_key in uploaded_set:
                    continue

                img_path = find_matching_image(txt_path)
                if img_path is None:
                    continue

                meta = parse_iv4_txt(txt_path)
                if meta is None:
                    continue

                if min_date and meta["captureDate"] < min_date:
                    continue

                try:
                    raw_bytes = img_path.read_bytes()
                except OSError:
                    continue

                # Determine IVxxxxx batch folder (e.g. P006/Dec142026/IV00009/0000/IV4_00081.txt)
                rel_parts = txt_path.relative_to(date_dir).parts
                batch_folder = rel_parts[0] if len(rel_parts) >= 2 else "IV00000"

                record = {
                    "programNo": prog_name,
                    "triggerNo": meta.get("triggerNo"),
                    "captureTime": meta["captureTime"],
                    "captureDate": meta["captureDate"],
                    "totalStatus": meta["totalStatus"],
                    "inspectionMs": meta.get("inspectionMs"),
                    "dateFolder": date_dir.name,
                    "batchFolder": batch_folder,
                    "image": {
                        "filename": img_path.name,
                        "dataBase64": base64.b64encode(raw_bytes).decode("ascii"),
                    },
                }
                pending.append((rel_key, record))

    return pending


def run_sync_cycle(cfg: dict[str, Any], state_path: Path, state: dict[str, Any]) -> tuple[int, int]:
    root_dir = Path(cfg["iv4_image_dir"])
    server_url = str(cfg["server_url"]).strip()
    allowed_programs = {str(p).strip() for p in cfg.get("programs", []) if str(p).strip()}
    min_date = str(cfg.get("min_date") or "2026-12-01").strip()
    batch_size = max(1, int(cfg.get("batch_size", 20)))
    max_payload_bytes = max(100000, int(cfg.get("max_payload_bytes", 4000000)))
    timeout_sec = float(cfg.get("request_timeout_sec", 20.0))

    uploaded_list: list[str] = state.setdefault("uploaded_files", [])
    uploaded_set = set(uploaded_list)

    pending = collect_pending_images(root_dir, allowed_programs, min_date, uploaded_set)
    if not pending:
        return 0, 0

    total_sent = 0
    total_matched = 0
    current_batch: list[dict[str, Any]] = []
    current_keys: list[str] = []
    current_bytes = 0

    def flush_batch() -> None:
        nonlocal total_sent, total_matched, current_batch, current_keys, current_bytes
        if not current_batch:
            return
        t0 = time.monotonic()
        resp = post_batch(server_url, current_batch, timeout_sec)
        if not resp.get("ok"):
            raise RuntimeError(f"Server rejected batch: {resp}")
        batch_len = len(current_batch)
        batch_matched = int(resp.get("matched", 0))
        total_sent += batch_len
        total_matched += batch_matched
        uploaded_list.extend(current_keys)
        save_state(state_path, state)
        elapsed = time.monotonic() - t0
        print(
            f"[yy8_visual_agent] Batch uploaded {batch_len} image(s), "
            f"matched {batch_matched} in {elapsed:.1f}s"
        )
        current_batch = []
        current_keys = []
        current_bytes = 0

    for rel_key, rec in pending:
        est_size = len(rec["image"]["dataBase64"]) + 512
        if current_batch and (len(current_batch) >= batch_size or current_bytes + est_size > max_payload_bytes):
            flush_batch()
        current_batch.append(rec)
        current_keys.append(rel_key)
        current_bytes += est_size

    flush_batch()
    return total_sent, total_matched


def main() -> int:
    parser = argparse.ArgumentParser(description="YY8 Visual Inspection IV4 Image LAN Agent")
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parent / "config.json"),
        help="Path to config.json",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single sync cycle and exit",
    )
    args = parser.parse_args()

    config_path = Path(args.config).resolve()
    cfg = load_config(config_path)
    state_path = config_path.parent / str(cfg.get("state_file") or "yy8_visual_state.json")
    state = load_state(state_path)
    poll_sec = max(1.0, float(cfg.get("poll_interval_sec", 3.0)))

    print(f"[yy8_visual_agent] Watching: {cfg['iv4_image_dir']}")
    print(f"[yy8_visual_agent] Server:   {cfg['server_url']}")

    while True:
        try:
            sent, matched = run_sync_cycle(cfg, state_path, state)
            if sent > 0:
                print(f"[yy8_visual_agent] Uploaded {sent} image(s), matched {matched} record(s)")
        except (urllib.error.URLError, urllib.error.HTTPError, RuntimeError, OSError) as exc:
            print(f"[yy8_visual_agent] Sync warning: {exc}", file=sys.stderr)

        if args.once:
            break
        time.sleep(poll_sec)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
