#!/usr/bin/env python3
"""Queue finished camera sessions and hand them over to AMBIT's data directory.

The uploader copies each extracted session's processed files into
HANDOFF_ROOT (AMBIT/data, mounted at /handoff): first into staging/, then,
after every copied file matched SHA256SUMS, an atomic rename into
incoming/<SESSION_ID>/ with a .transfer_complete receipt. The dashboard's
reconcile then verifies the copy and asks the controller to clean up the
camera session's raw videos and frames.
"""

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time


LOG = logging.getLogger("ambit_handoff")
SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
REQUIRED_FILES = (
    "capture.json", "frames.csv", "pairs.csv", "sync_report.json",
    ".capture_complete", ".extraction_complete",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def transfer_files(session_dir: Path, include_video: bool = False) -> list[Path]:
    session_dir = session_dir.resolve(strict=True)
    if not SESSION_RE.fullmatch(session_dir.name):
        raise ValueError(f"Invalid session ID: {session_dir.name}")
    if not (session_dir / ".capture_complete").is_file():
        raise ValueError("Session capture is not complete")
    if not (session_dir / ".extraction_complete").is_file():
        raise ValueError("Session extraction is not complete")

    files = []
    for relative in REQUIRED_FILES:
        path = session_dir / relative
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Required regular file is missing: {relative}")
        files.append(path)
    imu_path = session_dir / "imu.csv"
    if imu_path.is_file() and not imu_path.is_symlink():
        files.append(imu_path)
    light_path = session_dir / "light.csv"
    if light_path.is_file() and not light_path.is_symlink() and light_path.stat().st_size:
        files.append(light_path)
    capture_meta = json.loads((session_dir / "capture.json").read_text(encoding="utf-8"))
    if capture_meta.get("thermal_enabled"):
        for relative in ("thermal.csv", "thermal.json"):
            path = session_dir / relative
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"Thermal manifest missing: {relative}")
            files.append(path)
        with (session_dir / "thermal.csv").open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        with (session_dir / "pairs.csv").open(newline="") as stream:
            pair_count = sum(1 for _ in csv.DictReader(stream))
        if len(rows) != pair_count:
            raise ValueError("Thermal manifest row count does not match stereo pairs")
        for row in rows:
            present = row.get("thermal_status") in ("ok", "skew")
            has_color_column = "color_file" in row
            if (present != bool(row.get("raw_file")) or present != bool(row.get("preview_file"))
                    or (has_color_column and present != bool(row.get("color_file")))):
                raise ValueError("Thermal row status and files disagree")
            for key in ("raw_file", "preview_file", "color_file"):
                relative = row.get(key, "")
                if not relative:
                    continue
                pattern = (r"frames/thermal/frame_[0-9]{6}_color\.png" if key == "color_file"
                           else r"frames/thermal/frame_[0-9]{6}\.(raw|png)")
                if not re.fullmatch(pattern, relative):
                    raise ValueError(f"Invalid thermal file path: {relative}")
                path = session_dir / relative
                if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
                    raise ValueError(f"Thermal file missing or empty: {relative}")
                if key == "raw_file" and path.stat().st_size != 256 * 192 * 2:
                    raise ValueError(f"Thermal grid has wrong size: {relative}")
                files.append(path)
    for side in ("left", "right"):
        frames_dir = session_dir / "frames" / side
        images = sorted(frames_dir.glob("frame_*.jpg"))
        if not images:
            raise ValueError(f"No extracted JPEG frames in frames/{side}")
        for image in images:
            if image.is_symlink() or not image.is_file() or image.stat().st_size == 0:
                raise ValueError(f"Invalid image file: {image.relative_to(session_dir)}")
            files.append(image)
    if include_video:
        for side in ("left", "right"):
            video = session_dir / "video" / f"{side}.mkv"
            if not video.is_file() or video.is_symlink():
                raise ValueError(f"Video missing: {video.relative_to(session_dir)}")
            files.append(video)
    return sorted(files, key=lambda path: path.relative_to(session_dir).as_posix())


def build_transfer_manifest(session_dir: Path, files: list[Path]) -> bytes:
    lines = [f"{sha256_file(path)}  {path.relative_to(session_dir).as_posix()}\n" for path in files]
    return "".join(lines).encode("utf-8")


class HandoffError(RuntimeError):
    """The local handoff could not commit a verified copy."""


def write_progress(root: Path, session_id: str, state: str, done: int, total: int,
                   started: float, error: str = "") -> None:
    """Publish handoff progress in metrics/<SESSION_ID>.json for the dashboard."""
    metrics = root / "metrics"
    metrics.mkdir(parents=True, exist_ok=True)
    now = time.time()
    elapsed = max(now - started, 0.001)
    path = metrics / f"{session_id}.json"
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    if previous.get("state") in ("receiving", "verifying") and done >= previous.get("bytes_received", 0):
        interval = max(now - previous.get("updated_at", now), 0.001)
        rate = (done - previous.get("bytes_received", 0)) / interval
    else:
        rate = 0.0
    payload = {"session_id": session_id, "state": state, "bytes_received": done,
               "bytes_expected": total, "elapsed_seconds": elapsed, "bytes_per_second": rate,
               "average_bytes_per_second": done / elapsed, "updated_at": now, "error": error,
               "handoff": "local"}
    temporary = metrics / f".{session_id}.json.tmp"
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(path)


def _place_file(source: Path, target: Path) -> None:
    """Copy one session file. A copy, not a hardlink: the verified copy must
    not change if a camera session file is rewritten later."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def handoff_local(session_dir: Path, root: Path, include_video: bool = False,
                  min_free_bytes: int = 2 * 1024**3) -> dict:
    """Commit a verified copy of the session to HANDOFF_ROOT/incoming/<SESSION_ID>/.

    Every placed file is checked against SHA256SUMS before the staged folder
    is renamed into incoming/. The receipt's archive_sha256 is the SHA-256 of
    SHA256SUMS (the name dates from TAR uploads); the controller's cleanup
    compares it.
    """
    session_dir = session_dir.resolve(strict=True)
    session_id = session_dir.name
    root = root.resolve()
    files = transfer_files(session_dir, include_video=include_video)
    manifest = build_transfer_manifest(session_dir, files)
    digest = hashlib.sha256(manifest).hexdigest()
    incoming = root / "incoming"
    staging = root / "staging"
    final = incoming / session_id
    incoming.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)

    if final.exists():
        try:
            existing = json.loads((final / ".transfer_complete").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        if existing.get("state") == "committed" and existing.get("archive_sha256") == digest:
            return existing
        raise HandoffError(f"incoming/{session_id} already exists with different content")

    total = sum(path.stat().st_size for path in files) + len(manifest)
    if shutil.disk_usage(staging).free < total + min_free_bytes:
        raise HandoffError("Not enough free space for the handoff")

    started = time.time()
    work = staging / f".{session_id}.handoff"
    try:
        if work.exists():
            shutil.rmtree(work)
        work.mkdir()
        write_progress(root, session_id, "receiving", 0, total, started)
        done = 0
        last_progress = time.time()
        for path in files:
            _place_file(path, work / path.relative_to(session_dir))
            done += path.stat().st_size
            if time.time() - last_progress >= 1:
                write_progress(root, session_id, "receiving", done, total, started)
                last_progress = time.time()
        (work / "SHA256SUMS").write_bytes(manifest)
        write_progress(root, session_id, "verifying", total, total, started)
        for line in manifest.decode("utf-8").splitlines():
            expected, relative = line.split("  ", 1)
            if sha256_file(work / relative) != expected:
                raise HandoffError(f"Copied file does not match its checksum: {relative}")
        receipt = {"state": "committed", "session_id": session_id, "archive_sha256": digest,
                   "manifest_sha256": digest, "handoff": "local",
                   "transferred_at_utc": datetime.now(timezone.utc).isoformat()}
        (work / ".transfer_complete").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        os.rename(work, final)
    except Exception as exc:
        shutil.rmtree(work, ignore_errors=True)
        write_progress(root, session_id, "failed", 0, total, started, str(exc)[:200])
        raise
    write_progress(root, session_id, "committed", total, total, started)
    return receipt


def commit_local_receipt(session_dir: Path, receipt: dict, archive_sha256: str, status: int = 201) -> None:
    local_receipt = {
        **receipt,
        "archive_sha256": archive_sha256,
        "http_status": status,
        "confirmed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    temporary = session_dir / ".transfer_complete.partial"
    temporary.write_text(json.dumps(local_receipt, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, session_dir / ".transfer_complete")
    (session_dir / ".transfer_pending").unlink(missing_ok=True)


def handoff_root() -> Path:
    return Path(os.environ.get("HANDOFF_ROOT", "/handoff"))


def process_session(session_dir: Path, include_video: bool = False) -> None:
    if (session_dir / ".transfer_complete").is_file():
        (session_dir / ".transfer_pending").unlink(missing_ok=True)
        return
    receipt = handoff_local(session_dir, handoff_root(), include_video=include_video)
    commit_local_receipt(session_dir, receipt, receipt["archive_sha256"], status=201)
    LOG.info("Handoff committed for %s (%s)", session_dir.name, receipt["archive_sha256"])


ACTIVE_PARTIAL_MAX_AGE_SECONDS = 30.0


def _partial_dir_latest_mtime(partial_dir: Path) -> float:
    latest = 0.0
    try:
        latest = max(latest, partial_dir.stat().st_mtime)
    except OSError:
        return 0.0
    for sub in (partial_dir, partial_dir / "video", partial_dir / "logs"):
        if not sub.is_dir():
            continue
        try:
            for item in sub.iterdir():
                try:
                    latest = max(latest, item.stat().st_mtime)
                except OSError:
                    continue
        except OSError:
            continue
    return latest


def has_active_partial_session(data_root: Path, max_age_seconds: float = ACTIVE_PARTIAL_MAX_AGE_SECONDS) -> bool:
    """Return True only when a .partial session directory is actively being written."""
    sessions_dir = data_root / "sessions"
    if not sessions_dir.is_dir():
        return False
    now = time.time()
    for entry in sessions_dir.iterdir():
        if not (entry.is_dir() and entry.name.startswith(".") and entry.name.endswith(".partial")):
            continue
        if (entry / ".capture_aborted").exists():
            continue
        if now - _partial_dir_latest_mtime(entry) <= max_age_seconds:
            return True
    return False


def worker(data_root: Path, scan_seconds: int, include_video: bool) -> int:
    if scan_seconds < 1:
        raise ValueError("Upload scan interval must be at least one second")
    LOG.info("Uploader started; handoff into %s", handoff_root())
    while True:
        if has_active_partial_session(data_root):
            time.sleep(min(scan_seconds, 2))
            continue
        sessions_dir = data_root / "sessions"
        for session_dir in sorted(sessions_dir.iterdir()) if sessions_dir.is_dir() else []:
            if has_active_partial_session(data_root):
                break
            if not session_dir.is_dir() or not (session_dir / ".transfer_pending").is_file():
                continue
            if not (session_dir / ".extraction_complete").is_file():
                continue
            try:
                process_session(session_dir, include_video=include_video)
            except Exception as exc:  # keep durable pending marker and retry on the next scan
                LOG.error("Handoff of %s failed; will retry: %s", session_dir.name, exc)
                time.sleep(min(scan_seconds, 30))
        time.sleep(scan_seconds)


def request_session(data_root: Path, session_id: str) -> int:
    if not SESSION_RE.fullmatch(session_id):
        raise ValueError(f"Invalid session ID: {session_id}")
    session = (data_root / "sessions" / session_id).resolve(strict=True)
    if session.parent != (data_root / "sessions").resolve():
        raise ValueError("Session must be a direct child of DATA_ROOT/sessions")
    if not (session / ".extraction_complete").is_file():
        raise ValueError("Only fully extracted sessions can be queued for handoff")
    if (session / ".transfer_complete").is_file():
        LOG.info("Session already has a handoff receipt: %s", session_id)
        return 0
    (session / ".transfer_pending").touch(exist_ok=True)
    LOG.info("Queued session for handoff: %s", session_id)
    return 0


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("worker", "request"), nargs="?", default="worker")
    parser.add_argument("session_id", nargs="?")
    args = parser.parse_args()
    data_root = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
    include_video = os.environ.get("UPLOAD_INCLUDE_VIDEO", "false").lower() == "true"
    try:
        if args.command == "request":
            if not args.session_id:
                parser.error("request requires SESSION_ID")
            return request_session(data_root, args.session_id)
        return worker(data_root, int(os.environ.get("UPLOAD_SCAN_SECONDS", "10")), include_video)
    except (OSError, ValueError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
