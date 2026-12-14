from __future__ import annotations

import io
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from ai_client import OllamaClient, text_ai_status
from automation_health import (
    collect_auto_post_health,
    windows_task_status,
)
from native_models.lab import migration_summary
from mirai_engines.evolution_controller import evolution_status
from autonomy_policy import autonomy_state, resolve_approval
from autopilot_controller import (
    autopilot_status,
    heal_autopilot,
    production_autonomy_armed,
    start_autopilot,
    stop_autopilot,
)
from config import settings
from execution_provider import execution_status
from delivery_supervisor import (
    arm_production_autonomy,
    disarm_production_autonomy,
    self_heal_delivery_controls,
)
from growth_engine import show_growth_state
from gpu_manager import gpu_snapshot
from guest_manager import create_guest_now
from main import run_cleanup_uploaded, run_generation, run_private_upload_test
from maintenance import compact_runtime_storage, rotate_log, storage_snapshot
from quick_test import run_quick_diagnostics
from paths import VIDEO_DIR
from product_core import product_status, safe_support_snapshot
from mobile_pairing import (
    bearer_token,
    create_pairing_token,
    pairing_status,
    revoke_pairing_token,
    verify_pairing_token,
)
from runtime_control import (
    ai_video_backend_name,
    ai_video_enabled,
    ai_video_license_confirmed,
    apply_daily_auto_preset,
    auto_upload_enabled,
    automation_enabled,
    daily_auto_status,
    disable_daily_auto,
    execution_mode,
    guest_appearance_every,
    guest_image_auto_enabled,
    guest_new_every,
    post_times,
    posts_per_day,
    set_ai_video_backend_name,
    set_execution_mode,
    set_cloud_execution_fallback_local,
    set_ai_video_enabled,
    set_ai_video_license_confirmed,
    set_auto_upload_enabled,
    set_automation_enabled,
    set_visual_background_candidates,
    set_visual_candidate_count,
    set_visual_min_score,
    set_visual_retry_rounds,
    set_visual_video_min_score,
    set_visual_highres_enabled,
    set_guest_appearance_every,
    set_guest_image_auto_enabled,
    set_guest_new_every,
    set_post_times,
    set_posts_per_day,
    set_upload_privacy,
    set_voice_provider_name,
    request_runtime_cancel,
    set_web_interval_seconds,
    upload_privacy,
    voice_provider_name,
    visual_runtime_settings,
    web_interval_seconds,
)
from resource_governor import resource_snapshot
from runtime_bootstrap import bootstrap_runtime
from scheduler import (
    abort_full_test,
    full_test_status,
    prepare_upcoming,
    run_due,
    start_today_full_test,
    tick,
    upload_saved_video_now,
)
from storage import (
    active_guests,
    analytics_history,
    dashboard_videos,
    get_channel_state,
    init_db,
    queued_items,
    set_channel_state,
    upload_history,
    video_by_id,
)
from voice.provider import voice_attribution_status, voice_provider_status
from voice.model_manager import native_voice_status, prepare_training_manifest
from studio.asset_store import GENERATED_ROOT, list_assets
from studio.image_generator import (
    generate_background_image,
    generate_guest_image,
    generate_mirai_image,
    ensure_comfyui_ready,
    studio_status,
)
from studio.video_generator import (
    ai_video_status,
    generate_animatediff_clip,
)
from studio.google_video_generator import paid_google_video_unlocked
from self_improvement import improvement_state, run_improvement_review
from youtube.auth import get_credentials
from mirai_engines.quality_engine import MiraiQualityEngine
from mirai_engines.debug_engine import MiraiDebugEngine
from mirai_engines.visual_learning import VisualLearningMemory

HOST = "127.0.0.1"
PORT = 8765
ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "webapp.log"

_job_lock = threading.Lock()
_state_lock = threading.Lock()
_last_cycle_at: str | None = None
_last_cycle_result = "未実行"
_current_job = ""
_current_job_started_at: str | None = None
_stop_event = threading.Event()
_wake_event = threading.Event()
_http_server: ThreadingHTTPServer | None = None
_storage_cache_at = 0.0
_storage_cache: dict = {}
_native_voice_cache_at = 0.0
_native_voice_cache: dict = {}
_process_git_sha = ""
_auto_post_health_cache_at = 0.0
_auto_post_health_cache: dict = {}
_last_platform_autonomy_heal_at = 0.0
_dashboard_cache_lock = threading.Lock()
_dashboard_cache: dict[str, tuple[float, object]] = {}


def _cached_dashboard_block(
    key: str,
    ttl_seconds: float,
    builder,
):
    now = time.time()
    with _dashboard_cache_lock:
        cached = _dashboard_cache.get(key)
        if cached and now - cached[0] < max(1.0, ttl_seconds):
            return cached[1]

    value = builder()
    with _dashboard_cache_lock:
        _dashboard_cache[key] = (now, value)
    return value


def _cached_auto_post_health(*, force: bool = False) -> dict:
    global _auto_post_health_cache_at, _auto_post_health_cache
    now = time.time()
    if (
        force
        or not _auto_post_health_cache
        or now - _auto_post_health_cache_at >= 30
    ):
        _auto_post_health_cache = collect_auto_post_health(ROOT)
        _auto_post_health_cache_at = now
    return dict(_auto_post_health_cache)


def _cached_storage_snapshot() -> dict:
    global _storage_cache_at, _storage_cache
    now = time.time()
    if not _storage_cache or now - _storage_cache_at >= 30:
        _storage_cache = storage_snapshot()
        _storage_cache_at = now
    return dict(_storage_cache)


def _cached_native_voice_status() -> dict:
    global _native_voice_cache_at, _native_voice_cache
    now = time.time()
    if (
        not _native_voice_cache
        or now - _native_voice_cache_at >= 60
    ):
        _native_voice_cache = native_voice_status()
        _native_voice_cache_at = now
    return dict(_native_voice_cache)


def _append_log(text: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    rotate_log(LOG_FILE)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(f"\n[{stamp}]\n{text.rstrip()}\n")


def _run_captured(label: str, func) -> dict:
    global _current_job, _current_job_started_at

    if not _job_lock.acquire(blocking=False):
        return {"ok": False, "message": "別の処理を実行中です。"}

    with _state_lock:
        _current_job = label
        _current_job_started_at = datetime.now().isoformat(timespec="seconds")

    buf = io.StringIO()
    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            print(f"[WEB] {label} start")
            func()
            print(f"[WEB] {label} end")
        output = buf.getvalue()
        _append_log(output)
        return {"ok": True, "message": f"{label} 完了", "output": output}
    except Exception as exc:
        traceback.print_exc(file=buf)
        output = buf.getvalue()
        _append_log(output)
        return {
            "ok": False,
            "message": f"{label} 失敗: {exc}",
            "output": output,
        }
    finally:
        with _state_lock:
            _current_job = ""
            _current_job_started_at = None
        _job_lock.release()


def _run_three_video_offline_acceptance() -> dict:
    return _run_local_acceptance(3)


def _run_local_acceptance(target: int) -> dict:
    """Create local videos without invoking any YouTube upload path."""
    if target not in (1, 3):
        raise ValueError("LOCAL_ACCEPTANCE_INVALID_TARGET")
    if execution_mode() != "local":
        raise RuntimeError(
            "LOCAL_ACCEPTANCE_REQUIRES_LOCAL_EXECUTION; cloud execution is disabled."
        )
    if paid_google_video_unlocked():
        raise RuntimeError(
            "LOCAL_ACCEPTANCE_PAID_API_UNLOCKED; restore the default paid-API lock first."
        )
    print("[LOCAL-ACCEPTANCE] YOUTUBE_UPLOAD=DISABLED")
    print("[LOCAL-ACCEPTANCE] PAID_APIS=LOCKED")
    results = run_generation(
        render=True,
        upload=False,
        target_override=target,
    )
    report = []
    for item in results:
        output_raw = str(item.get("output_path") or "")
        output = Path(output_raw) if output_raw else None
        report.append({
            "video_id": int(item.get("id") or 0),
            "title": str(item.get("title") or ""),
            "output_exists": bool(output and output.is_file()),
            "quality_passed": item.get("quality_passed") is True,
            "output_path": output_raw,
        })
    passed = (
        len(report) == target
        and all(row["output_exists"] and row["quality_passed"] for row in report)
    )
    print(json.dumps({
        "target": target,
        "generated": len(report),
        "youtube_upload": False,
        "videos": report,
        "passed": passed,
    }, ensure_ascii=False, indent=2))
    if not passed:
        raise RuntimeError(
            f"{target}本ローカル制作テスト未達: {target}件すべてのMP4実在と品質PASSが必要です。"
        )
    print("THREE_VIDEO_LOCAL_ACCEPTANCE=PASS" if target == 3 else "ONE_VIDEO_LOCAL_ACCEPTANCE=PASS")
    return {"passed": True, "videos": report}


def _current_git_sha() -> str:
    git = shutil.which("git")
    if not git or not (ROOT / ".git").exists():
        return ""
    try:
        completed = subprocess.run(
            [git, "rev-parse", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
        if completed.returncode == 0:
            return completed.stdout.strip()
    except Exception:
        pass
    return ""


def _restart_for_external_code_update() -> None:
    global _http_server

    helper = ROOT / "restart_helper.pyw"
    if not helper.exists():
        _append_log(
            "[UPDATE] restart_helper.pyw がないため"
            "外部更新後の自動再起動を実行できません。"
        )
        return

    executable = Path(sys.executable)
    if os.name == "nt":
        pythonw = executable.with_name("pythonw.exe")
        if pythonw.exists():
            executable = pythonw

    _stop_event.set()
    subprocess.Popen(
        [str(executable), str(helper)],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(
            subprocess.CREATE_NO_WINDOW
            if os.name == "nt" else 0
        ),
    )
    if _http_server is not None:
        threading.Timer(0.5, _http_server.shutdown).start()


def _candidate_voicevox_paths() -> list[Path]:
    candidates: list[Path] = []
    if settings.voicevox_exe:
        candidates.append(Path(settings.voicevox_exe))

    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        candidates.extend([
            local / "Programs" / "VOICEVOX" / "VOICEVOX.exe",
            local / "VOICEVOX" / "VOICEVOX.exe",
            program_files / "VOICEVOX" / "VOICEVOX.exe",
        ])

    return [p for p in candidates if str(p) and p.exists()]

def _ensure_local_services() -> None:
    try:
        result = bootstrap_runtime()
        blockers = list(result.get("blockers") or [])
        if blockers:
            _append_log(
                "[SERVICE] 自動復旧後も未準備: "
                + ", ".join(blockers)
            )
        else:
            actions = []
            for key in ("ollama", "voice"):
                value = result.get(key) or {}
                action = str(value.get("action") or "")
                if action and action not in {"already_running", "not_required"}:
                    actions.append(f"{key}={action}")
            if actions:
                _append_log(
                    "[SERVICE] 自動復旧: " + " / ".join(actions)
                )
    except Exception as exc:
        _append_log(f"[SERVICE] runtime bootstrap失敗: {exc}")

def _cycle_worker() -> None:
    global _last_cycle_at, _last_cycle_result
    while not _stop_event.is_set():
        _wake_event.clear()
        try:
            current_head = _current_git_sha()
            if (
                _process_git_sha
                and current_head
                and current_head != _process_git_sha
            ):
                _append_log(
                    "[UPDATE] Git HEAD更新を検出。"
                    "旧コードで次サイクルを実行せず自動再起動します。"
                )
                _restart_for_external_code_update()
                return

            # production armが残っている限り、automation/uploadの
            # 設定ずれを先に直す。automation_enabled()を先に判定すると
            # OFFへ崩れた時に自己修復へ到達できないため順序が重要。
            if production_autonomy_armed():
                healed = heal_autopilot()
                last = healed.get("last_event") or {}
                if str(last.get("status") or "") == "repaired":
                    _append_log(
                        "[AUTOPILOT] "
                        + str(last.get("detail") or "設定ずれを修復")
                    )
                _platform_autonomy_repair()

            if automation_enabled():
                # Web常駐中も期限投稿をAIサービス起動より先に処理する。
                # VOICEVOX等の起動待ちで投稿時刻が遅れるのを防ぐ。
                due_result = _run_captured("期限投稿優先", run_due)
                if not due_result.get("ok"):
                    _append_log(
                        "[AUTO-POST] due-first error: "
                        + str(due_result.get("message") or "")
                    )

                # AIサービスはschedulerが「生成が必要」と判断した時だけ起動する。
                # 常駐時は軽量な投稿確認・状態管理だけで待機する。
                result = _run_captured("自動サイクル", tick)
                with _state_lock:
                    _last_cycle_at = datetime.now().isoformat(timespec="seconds")
                    _last_cycle_result = result["message"]
        except Exception as exc:
            _append_log(f"[WEB] background cycle error: {exc}")

        wait_for = web_interval_seconds()
        _wake_event.wait(wait_for)


def _read_log_tail(max_chars: int = 12000) -> str:
    if not LOG_FILE.exists():
        return "まだログはありません。"
    text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    return text[-max_chars:]


def _youtube_auth_ready() -> bool:
    try:
        get_credentials(interactive=False)
        return True
    except Exception:
        return False


def _service_status() -> dict:
    voice_status = voice_provider_status()
    selected_voice = voice_provider_name()
    return {
        "ollama": OllamaClient().available(),
        "voice": bool(voice_status["available"]),
        "voicevox": (
            bool(voice_status["available"])
            if selected_voice == "voicevox"
            else True
        ),
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "youtube_token": _youtube_auth_ready(),
    }


def _engine_status() -> dict:
    voice = voice_provider_status()
    quality_rows = MiraiQualityEngine().recent(1)
    debug_rows = MiraiDebugEngine().recent(1)
    native_voice = _cached_native_voice_status()
    native_model = native_voice.get("model") or {}
    native_dataset = native_voice.get("dataset") or {}
    return {
        "voice": {
            "name": "Mirai Voice Engine",
            "available": bool(voice["available"]),
            "detail": f"provider={voice['name']}",
        },
        "native_voice": {
            "name": "Mirai Native Voice",
            "available": bool(native_model.get("ready")),
            "detail": (
                f"学習素材 {native_dataset.get('valid_count', 0)}件 / "
                f"{native_dataset.get('total_minutes', 0)}分 / "
                f"{native_model.get('detail') or '準備中'}"
            ),
        },
        "composer": {
            "name": "Mirai Composer",
            "available": True,
            "detail": "自作構成・字幕・モーション計画",
        },
        "quality": {
            "name": "Mirai Quality Engine",
            "available": bool(shutil.which("ffprobe")),
            "detail": (
                f"直近 {quality_rows[0].get('score')}点"
                if quality_rows else "品質履歴なし"
            ),
        },
        "debug": {
            "name": "Mirai Debug Engine",
            "available": True,
            "detail": (
                str(debug_rows[0].get("category") or "診断履歴あり")
                if debug_rows else "診断履歴なし"
            ),
        },
        "improvement": {
            "name": "Mirai Improvement Engine",
            "available": True,
            "detail": (
                "自作ロジック + Ollama補助"
                if OllamaClient().available()
                else "自作ロジックのみ"
            ),
        },
        "visual": {
            "name": "Mirai Visual Evolution",
            "available": True,
            "detail": (
                lambda state: (
                    "候補比較・品質ゲート・視聴学習 / "
                    f"memory={state.get('memory_count', 0)} / "
                    f"avg={state.get('avg_score') if state.get('avg_score') is not None else '-'} / "
                    f"profile={state.get('preferred_profile') or '-'}"
                )
            )(VisualLearningMemory().dashboard_state()),
        },
    }


def _rights_status() -> dict:
    voice_credit = voice_attribution_status()
    bgm_configured = bool(str(settings.bgm_file or "").strip())
    return {
        "publish_guard": True,
        "ai_disclosure": True,
        "voice_credit_required": bool(voice_credit["required"]),
        "voice_credit_resolved": bool(voice_credit["resolved"]),
        "voice_credit": str(voice_credit["credit"] or ""),
        "bgm_configured": bgm_configured,
        "bgm_license_ok": (
            (not bgm_configured)
            or bool(settings.bgm_license_confirmed)
        ),
        "ai_video_enabled": bool(ai_video_enabled()),
        "ai_video_license_ok": (
            (not ai_video_enabled())
            or str(settings.ai_video_backend or "").strip().lower() == "native"
            or ai_video_license_confirmed()
        ),
    }


def _queue_status() -> list[dict]:
    rows = queued_items()
    return [
        {
            "video_id": row["video_id"],
            "scheduled_for": row["scheduled_for"],
            "title": row["title"],
            "attempts": row["attempts"],
            "status": row.get("status"),
            "error": row.get("error"),
        }
        for row in rows[:20]
    ]


def _gallery_thumbnail_url(raw_path: str | None) -> str | None:
    """Reuse only an existing raster thumbnail under the served asset root."""
    if not raw_path:
        return None
    try:
        candidate = Path(raw_path).resolve()
        root = (GENERATED_ROOT / "thumbnails").resolve()
        candidate.relative_to(root)
        relative = candidate.relative_to(GENERATED_ROOT.resolve())
        if candidate.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            return None
        if not candidate.is_file():
            return None
        return "/studio-assets/" + quote(relative.as_posix(), safe="/")
    except (OSError, ValueError, RuntimeError):
        return None


def _video_status() -> list[dict]:
    rows = dashboard_videos(40)
    quality_map: dict[int, dict] = {}
    for report in MiraiQualityEngine().recent(100):
        raw_id = report.get("video_id")
        if raw_id is None:
            continue
        video_id = int(raw_id)
        if video_id not in quality_map:
            quality_map[video_id] = report

    items: list[dict] = []
    for row in rows:
        raw_path = row.get("output_path")
        local_path = Path(raw_path).resolve() if raw_path else None
        file_exists = bool(local_path and local_path.is_file())
        items.append(
            {
                "id": row["id"],
                "created_at": row.get("created_at"),
                "title": row["title"],
                "status": row["status"],
                "queue_status": row.get("queue_status"),
                "scheduled_for": row.get("scheduled_for"),
                "youtube_video_id": row.get("youtube_video_id"),
                "guest_name": row.get("guest_name"),
                "views": row.get("views") or 0,
                "error": row.get("queue_error"),
                "upload_history": upload_history(int(row["id"]), 10),
                "quality_score": (
                    quality_map.get(int(row["id"]), {}).get("score")
                ),
                "quality_passed": (
                    quality_map.get(int(row["id"]), {}).get("passed")
                ),
                "has_local_file": file_exists,
                "thumbnail_url": _gallery_thumbnail_url(row.get("thumbnail_path")),
                "preview_url": (
                    f"/media/videos/{int(row['id'])}"
                    if file_exists else None
                ),
            }
        )
    return items

def _studio_assets() -> list[dict]:
    assets = []
    prefix = "assets/generated/"
    for row in list_assets(limit=24):
        item = dict(row)
        relative = str(item.get("path") or "").replace("\\", "/")
        if relative.startswith(prefix):
            relative = relative[len(prefix):]
            item["url"] = "/studio-assets/" + relative
        else:
            item["url"] = None
        assets.append(item)
    return assets


def _guest_status() -> list[dict]:
    rows = active_guests(20)
    return [
        {
            "id": row["id"],
            "name": row["name"],
            "appearances": row["appearances"],
            "has_image": bool(row.get("image_path")),
        }
        for row in rows
    ]


def _growth_status() -> dict:
    history = analytics_history(8)
    return {
        "strategy": get_channel_state(
            "growth_strategy",
            "まだ十分な学習データがありません。",
        ),
        "recent": [
            {
                "video_id": row["video_id"],
                "checkpoint_hours": row["checkpoint_hours"],
                "score": row["score"],
                "views": row["views"],
                "retention": row["avg_view_percentage"],
                "title": row["title"],
            }
            for row in history
        ],
    }


def _windows_autostart_enabled() -> bool:
    if os.name != "nt":
        return False

    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_READ,
        ) as key:
            winreg.QueryValueEx(key, "AIYouTuberGrowthWeb")
        return True
    except (FileNotFoundError, OSError):
        return False

def _status_payload() -> dict:
    with _state_lock:
        last_cycle_at = _last_cycle_at
        last_cycle_result = _last_cycle_result
        current_job = _current_job
        current_job_started_at = _current_job_started_at

    services = _cached_dashboard_block(
        "services",
        20,
        _service_status,
    )
    auto_post_health = _cached_auto_post_health()

    execution = execution_status()
    if execution.get("mode") == "cloud":
        system_ready = bool(
            services.get("ollama")
            and services.get("youtube_token")
            and execution.get("cloud_configured")
        )
    else:
        system_ready = all(services.values())

    return {
        "automation_enabled": automation_enabled(),
        "auto_upload_enabled": auto_upload_enabled(),
        "dry_run": bool(settings.dry_run),
        "privacy": upload_privacy(),
        "interval_seconds": web_interval_seconds(),
        "posts_per_day": posts_per_day(),
        "post_times": post_times(),
        "daily_auto": daily_auto_status(),
        "autopilot": autopilot_status(),
        "execution": execution,
        "guest_every": guest_appearance_every(),
        "guest_new_every": guest_new_every(),
        "guest_image_auto_enabled": guest_image_auto_enabled(),
        "ai_video_enabled": ai_video_enabled(),
        "ai_video_license_confirmed": ai_video_license_confirmed(),
        "ai_video": _cached_dashboard_block(
            "ai_video",
            90,
            ai_video_status,
        ),
        "improvement": improvement_state(),
        "autonomy": autonomy_state(),
        "resource": _cached_dashboard_block(
            "resource",
            15,
            resource_snapshot,
        ),
        "studio": _cached_dashboard_block(
            "studio",
            90,
            studio_status,
        ),
        "gpu": _cached_dashboard_block(
            "gpu",
            15,
            gpu_snapshot,
        ),
        "studio_assets": _cached_dashboard_block(
            "studio_assets",
            45,
            _studio_assets,
        ),
        "visual_runtime": visual_runtime_settings(),
        "storage": _cached_storage_snapshot(),
        "quick_diagnostics_last": get_channel_state(
            "quick_diagnostics_last",
            "",
        ),
        "services": services,
        "voice_provider": {
            **voice_provider_status(),
            "selected": voice_provider_name(),
        },
        "native_voice": _cached_native_voice_status(),
        "text_ai": text_ai_status(),
        "native_models": _cached_dashboard_block(
            "native_models",
            120,
            migration_summary,
        ),
        "evolution": _cached_dashboard_block(
            "evolution",
            60,
            evolution_status,
        ),
        "engines": _cached_dashboard_block(
            "engines",
            60,
            _engine_status,
        ),
        "rights": _rights_status(),
        "system_ready": system_ready,
        "queue": _queue_status(),
        "videos": _cached_dashboard_block(
            "videos",
            30,
            _video_status,
        ),
        "guests": _guest_status(),
        "growth": _cached_dashboard_block(
            "growth",
            60,
            _growth_status,
        ),
        "full_test": full_test_status(),
        "product": _cached_dashboard_block(
            "product",
            120,
            lambda: product_status(ROOT),
        ),
        "auto_post_health": auto_post_health,
        "last_cycle_at": last_cycle_at,
        "last_cycle_result": last_cycle_result,
        "current_job": current_job,
        "current_job_started_at": current_job_started_at,
        "autostart_enabled": _windows_autostart_enabled(),
        "wake_task_enabled": (
            bool(
                (auto_post_health.get("windows_task") or {}).get(
                    "registered"
                )
            )
            and bool(
                (auto_post_health.get("windows_task") or {}).get(
                    "wake_to_run"
                )
            )
            if os.name == "nt"
            else (
                get_channel_state("wake_task_enabled", "false")
                .strip()
                .lower()
                == "true"
            )
        ),
        "remote_access_status": get_channel_state(
            "remote_access_status",
            "未確認",
        ),
        "remote_access_url": get_channel_state(
            "remote_access_url",
            "",
        ),
        "log_tail": _read_log_tail(),
        "mobile_pairing": pairing_status(),
    }


def _mobile_status_payload() -> dict:
    health = _cached_auto_post_health()
    next_queue = health.get("next_queue") or {}
    last_post = health.get("last_post_event") or {}
    problems = health.get("problems") or []
    with _state_lock:
        current_job = _current_job
        current_job_started_at = _current_job_started_at
    return {
        "ok": True,
        "product": product_status(ROOT),
        "autopilot": autopilot_status(),
        "automation_enabled": automation_enabled(),
        "auto_upload_enabled": auto_upload_enabled(),
        "privacy": upload_privacy(),
        "posts_per_day": posts_per_day(),
        "post_times": post_times(),
        "execution": execution_status(),
        "next_queue": next_queue,
        "last_post": last_post,
        "problems": problems[:5],
        "current_job": current_job,
        "current_job_started_at": current_job_started_at,
        "pairing": pairing_status(),
    }


def _mobile_control(action: str) -> dict:
    action = str(action or "").strip().lower()
    if action == "start":
        result = _start_full_autopilot()
        return {
            "ok": True,
            "message": "完全自動運用を開始しました。",
            "autopilot": result["status"],
        }
    if action == "stop":
        result = _stop_full_autopilot()
        return {
            "ok": True,
            "message": "完全自動運用を停止しました。",
            "autopilot": result["status"],
        }
    if action == "due":
        result = _run_captured("スマホ投稿判定", run_due)
        _cached_auto_post_health(force=True)
        return {
            "ok": bool(result.get("ok")),
            "message": str(result.get("message") or ""),
            "status": _mobile_status_payload(),
        }
    if action == "wake":
        _wake_event.set()
        return {
            "ok": True,
            "message": "自動運転を今すぐ確認します。",
        }
    raise ValueError("unknown mobile action")


def _install_windows_autostart() -> str:
    if os.name != "nt":
        return "Windows以外ではこの自動起動登録は使えません。"

    import winreg

    pythonw = Path(sys.executable).with_name("pythonw.exe")
    launcher = ROOT / "web_background.pyw"
    if not launcher.is_file():
        launcher = ROOT / "web_launcher.pyw"
    command = f'"{pythonw}" "{launcher}"'

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        key_path,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        winreg.SetValueEx(
            key,
            "AIYouTuberGrowthWeb",
            0,
            winreg.REG_SZ,
            command,
        )

    return "PC起動時のWebアプリ自動起動を登録しました。"



def _platform_autonomy_repair(*, force: bool = False) -> list[str]:
    """完全自動運用中のWindows常駐/Wake設定だけ自己修復する。"""
    global _last_platform_autonomy_heal_at

    if not production_autonomy_armed() or os.name != "nt":
        return []

    now = time.time()
    if (
        not force
        and _last_platform_autonomy_heal_at
        and now - _last_platform_autonomy_heal_at < 1800
    ):
        return []
    _last_platform_autonomy_heal_at = now

    repairs: list[str] = []
    if not _windows_autostart_enabled():
        try:
            repairs.append(_install_windows_autostart())
        except Exception as exc:
            _append_log(
                "[AUTOPILOT] Windows自動起動の自己修復失敗: "
                + str(exc)
            )

    try:
        task = windows_task_status(ROOT)
        task_ok = bool(
            task.get("registered")
            and task.get("wake_to_run")
            and task.get("start_when_available")
            and task.get("enabled", True)
        )
        if not task_ok:
            repairs.append(_install_wake_task(15))
    except Exception as exc:
        _append_log(
            "[AUTOPILOT] Wakeタスクの自己修復失敗: "
            + str(exc)
        )

    if repairs:
        set_channel_state(
            "autopilot_platform_last_repair",
            datetime.now().astimezone().isoformat(
                timespec="seconds"
            ),
        )
    return repairs


def _start_full_autopilot() -> dict:
    """一度押せば、以後はarm状態を正本にして自動復帰する。"""
    # 起動処理は即返し、Ollama/VOICEVOX等はwake後のworkerが
    # バックグラウンドで準備する。ボタン押下を重くしない。
    status = start_autopilot()
    notes: list[str] = []

    if os.name == "nt":
        try:
            notes.append(_install_windows_autostart())
        except Exception as exc:
            notes.append(
                "PC自動起動の登録は要確認: " + str(exc)
            )
        try:
            notes.append(_install_wake_task(15))
        except Exception as exc:
            notes.append(
                "スリープ復帰タスクは要確認: " + str(exc)
            )

    _wake_event.set()
    _cached_auto_post_health(force=True)
    return {"status": status, "notes": notes}


def _stop_full_autopilot() -> dict:
    status = stop_autopilot()
    _wake_event.set()
    _cached_auto_post_health(force=True)
    return {"status": status}


def _run_automation_script(
    script_name: str,
    *args: str,
) -> str:
    if os.name != "nt":
        raise RuntimeError("Windows専用機能です。")

    script = ROOT / "automation" / script_name
    if not script.exists():
        raise FileNotFoundError(str(script))

    powershell = shutil.which("powershell")
    if not powershell:
        raise RuntimeError("powershell.exe が見つかりません。")

    process = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *[str(arg) for arg in args],
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=(
            subprocess.CREATE_NO_WINDOW
            if os.name == "nt" else 0
        ),
    )
    output = ((process.stdout or "") + "\n" + (process.stderr or "")).strip()
    if process.returncode != 0:
        raise RuntimeError(
            output[-3000:]
            or f"{script_name} の実行に失敗しました。"
        )
    return output or "完了"


def _install_wake_task(interval_minutes: int = 60) -> str:
    output = _run_automation_script(
        "install_windows_task.ps1",
        "-IntervalMinutes",
        str(max(15, int(interval_minutes))),
    )
    diagnostic = windows_task_status(ROOT)
    if not diagnostic.get("registered"):
        set_channel_state("wake_task_enabled", "false")
        raise RuntimeError(
            "Windowsタスク登録後の確認でタスクを検出できません。"
            + str(diagnostic.get("error") or "")
        )
    if not diagnostic.get("wake_to_run"):
        set_channel_state("wake_task_enabled", "false")
        raise RuntimeError(
            "WindowsタスクはありますがWakeToRunが無効です。"
        )
    if not diagnostic.get("start_when_available"):
        set_channel_state("wake_task_enabled", "false")
        raise RuntimeError(
            "WindowsタスクのStartWhenAvailableが無効です。"
        )
    set_channel_state("wake_task_enabled", "true")
    _cached_auto_post_health(force=True)
    note = ""
    if not diagnostic.get("wake_timer_present"):
        note = (
            "\n[WARN] powercfgでは現在Wake Timerを確認できません。"
            " PC/BIOS側のWake Timer設定も確認対象です。"
        )
    return output + note


def _remove_wake_task() -> str:
    output = _run_automation_script(
        "remove_windows_task.ps1",
    )
    set_channel_state("wake_task_enabled", "false")
    return output


def _night_test_mode() -> str:
    # 無料・安全なローカルテスト。YouTubeには自動投稿しない。
    disarm_production_autonomy()
    set_automation_enabled(True)
    set_auto_upload_enabled(False)
    set_upload_privacy("private")
    set_ai_video_enabled(False)
    wake_output = _install_wake_task(60)
    return (
        "夜間テスト運用を有効化しました。\n"
        "・自動運転: ON\n"
        "・YouTube自動投稿: OFF\n"
        "・公開設定: private\n"
        "・AI動画実験: OFF\n"
        "・スリープ復帰チェック: 60分ごと\n\n"
        + wake_output
    )


def _run_today_full_test() -> dict:
    wake_message = ""
    try:
        wake_message = _install_wake_task(30)
    except Exception as exc:
        wake_message = (
            "WakeToRun登録は失敗しましたが、"
            f"Webアプリ稼働中のテストは続行します: {exc}"
        )
        _append_log("[FULL-TEST] " + wake_message)

    result = start_today_full_test(
        target=3,
        end_hour=18,
    )
    print("[FULL-TEST] " + wake_message)
    print(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2,
        )
    )
    return result


def _consume_full_test_request() -> None:
    request_path = ROOT / "automation" / "full_test_request.json"
    if not request_path.exists():
        return

    try:
        request = json.loads(
            request_path.read_text(
                encoding="utf-8",
            )
        )
    except Exception as exc:
        _append_log(
            f"[FULL-TEST] request読込失敗: {exc}"
        )
        return

    request_id = str(request.get("request_id") or "").strip()
    if not request_id:
        return

    consumed = get_channel_state(
        "full_test_consumed_request_id",
        "",
    ).strip()
    if consumed == request_id:
        return

    today = datetime.now().strftime("%Y-%m-%d")
    if str(request.get("date") or "") != today:
        return

    end_hour = int(request.get("end_hour") or 18)
    if datetime.now().hour >= end_hour:
        set_channel_state(
            "full_test_consumed_request_id",
            request_id,
        )
        _append_log(
            "[FULL-TEST] requestは終了時刻後のため"
            "開始せず消化扱いにしました。"
        )
        return

    # 二重起動防止を先に記録。
    set_channel_state(
        "full_test_consumed_request_id",
        request_id,
    )

    def runner():
        result = _run_captured(
            "今日18時まで3本完全テスト",
            _run_today_full_test,
        )
        _append_log(result.get("message", ""))

    threading.Thread(
        target=runner,
        name="full-test-request",
        daemon=True,
    ).start()


def _remote_access_enable() -> str:
    output = _run_automation_script(
        "remote_access_enable.ps1",
    )
    remote_url = ""
    for line in output.splitlines():
        if line.startswith("REMOTE_URL="):
            remote_url = line.split("=", 1)[1].strip()
            break

    set_channel_state("remote_access_status", "enabled")
    if remote_url:
        set_channel_state("remote_access_url", remote_url)
    return (
        "プライベートリモート管理を有効化しました。\n"
        + (f"{remote_url}\n" if remote_url else "")
        + "Tailscale tailnet内からのみアクセスできます。"
    )


def _remote_access_disable() -> str:
    output = _run_automation_script(
        "remote_access_disable.ps1",
    )
    set_channel_state("remote_access_status", "disabled")
    set_channel_state("remote_access_url", "")
    return output


def _remote_access_refresh() -> str:
    output = _run_automation_script(
        "remote_access_status.ps1",
    )
    remote_url = ""
    state = "not_installed"
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("CONNECTED="):
            state = "enabled"
            remote_url = line.split("=", 1)[1].strip()
            break
        if line == "CONNECTED":
            state = "enabled"
        elif line == "NOT_CONNECTED":
            state = "not_connected"
        elif line == "NOT_INSTALLED":
            state = "not_installed"
        elif line.startswith("STATE="):
            state = line.lower()

    set_channel_state("remote_access_status", state)
    if remote_url:
        set_channel_state("remote_access_url", remote_url)
    elif state != "enabled":
        set_channel_state("remote_access_url", "")

    return output


def _update_and_restart() -> None:
    """
    ユーザー操作としての再起動は不要。
    設定変更はDBから即時反映し、Pythonコード更新時だけ裏で
    新プロセスへ自動引継ぎする。
    """
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Gitが見つかりません")

    status = subprocess.run(
        [git, "status", "--porcelain"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    if status.stdout.strip():
        raise RuntimeError(
            "ローカル変更があるため自動更新を中止しました。"
            "未保存の変更を確認してください。"
        )

    before = subprocess.run(
        [git, "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    pull = subprocess.run(
        [git, "pull", "--ff-only"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    print(pull.stdout.strip() or "Already up to date.")

    after = subprocess.run(
        [git, "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    if before == after:
        print("[UPDATE] すでに最新版です。プロセス入替は不要です。")
        return

    changed = subprocess.run(
        [git, "diff", "--name-only", before, after],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    needs_process_swap = any(
        Path(name).suffix.lower() in {".py", ".pyw"}
        for name in changed
    )
    print("[UPDATE] 変更: " + ", ".join(changed[:30]))

    if not needs_process_swap:
        print("[UPDATE] Pythonコード変更なし。再起動なしで更新完了。")
        return

    print("[UPDATE] Pythonコードを安全に自動引継ぎします。手動再起動は不要です。")
    helper = ROOT / "restart_helper.pyw"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    subprocess.Popen(
        [str(pythonw), str(helper)],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(
            subprocess.CREATE_NO_WINDOW
            if os.name == "nt" else 0
        ),
    )

    if _http_server is not None:
        threading.Timer(0.8, _http_server.shutdown).start()

def _install_studio_dependencies() -> None:
    requirements = ROOT / "requirements-studio.txt"
    if not requirements.exists():
        raise FileNotFoundError("requirements-studio.txt が見つかりません")

    python = Path(sys.executable)
    if os.name == "nt" and python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")

    _append_log("[STUDIO-INSTALL] AIスタジオ依存関係の導入を開始")
    process = subprocess.Popen(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "-r",
            str(requirements),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    if process.stdout is not None:
        for line in process.stdout:
            line = line.rstrip()
            if line:
                _append_log("[STUDIO-INSTALL] " + line)

    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(
            "AIスタジオの導入に失敗しました。ログを確認してください。"
        )
    _append_log("[STUDIO-INSTALL] 導入完了。画像生成を実行できます。")
    print("[STUDIO] 導入完了。画像生成を実行できます。")


def _remove_windows_autostart() -> str:
    if os.name != "nt":
        return "Windows以外ではこの自動起動解除は使えません。"

    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.DeleteValue(key, "AIYouTuberGrowthWeb")
        return "PC起動時の自動起動を解除しました。"
    except FileNotFoundError:
        return "自動起動登録はありません。"


HTML = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0b1020">
<title>ミライ | Creator Studio</title>
<style>
:root{font-family:Inter,"Yu Gothic UI",Meiryo,sans-serif;color:#eef5ff;background:#08111f}
*{box-sizing:border-box}body{margin:0;background:linear-gradient(135deg,#07111f,#10223c 55%,#151a36);min-height:100vh}
.wrap{max-width:1280px;margin:auto;padding:20px}.top{display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap}
h1{margin:0;font-size:28px}.sub{color:#a8bad2;font-size:14px}.grid{display:grid;grid-template-columns:repeat(12,1fr);gap:14px;margin-top:18px;grid-auto-flow:dense}
.card{grid-column:span 4;background:rgba(14,27,48,.88);border:1px solid #263d5d;border-radius:18px;padding:18px;box-shadow:0 18px 50px rgba(0,0,0,.22)}
.card.wide{grid-column:span 8}.card.half{grid-column:span 6}.card.full{grid-column:span 12}.card h2{font-size:17px;margin:0 0 14px}
.row{display:flex;gap:10px;align-items:center;justify-content:space-between;padding:8px 0;border-bottom:1px solid #20344e}.row:last-child{border:0}
.badge{padding:5px 9px;border-radius:999px;font-size:12px;background:#233b59}.ok{background:#124d3c}.ng{background:#5b2630}
button,select,input{border:1px solid #355275;background:#102844;color:#fff;border-radius:10px;padding:10px 12px}
button{cursor:pointer;font-weight:700}button.primary{background:#2274db}button.danger{background:#8b3041}.actions{display:flex;gap:8px;flex-wrap:wrap}
.queue{display:grid;gap:9px}.q{padding:11px;border-radius:12px;background:#0b1b30}.small{font-size:12px;color:#9cb0c9}.strategy{line-height:1.7;background:#0b1b30;padding:13px;border-radius:12px}
pre{white-space:pre-wrap;word-break:break-word;background:#06101c;padding:14px;border-radius:12px;max-height:330px;overflow:auto;color:#bcd0e7}
.toggle{display:flex;align-items:center;gap:8px}.hero{display:flex;gap:12px;align-items:center}.orb{width:52px;height:52px;border-radius:50%;background:radial-gradient(circle at 30% 30%,#c4dcff,#6598ef 45%,#243c7c);box-shadow:0 0 30px #4c82e855}
.studio-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px;margin-top:14px}.asset{background:#0b1b30;border-radius:12px;overflow:hidden;border:1px solid #20344e}.asset img{display:block;width:100%;aspect-ratio:2/3;object-fit:cover;background:#06101c}.asset video{display:block;width:100%;aspect-ratio:9/16;object-fit:contain;background:#000}.asset .meta{padding:9px}.studio-status{margin:8px 0 14px;padding:10px;border-radius:12px;background:#0b1b30}
.library-list{display:grid;gap:12px}.library-item{background:#0b1b30;border:1px solid #20344e;border-radius:14px;padding:14px}.library-head{display:flex;gap:12px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap}.library-meta{display:flex;gap:7px;flex-wrap:wrap;margin-top:8px}.library-item details{margin-top:12px}.library-item summary{cursor:pointer;font-weight:700;color:#dcecff}.library-item video{display:block;width:min(100%,360px);max-height:640px;margin-top:10px;border-radius:12px;background:#000}.library-images{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:10px;margin-top:12px}.library-images img{width:100%;aspect-ratio:2/3;object-fit:cover;border-radius:10px;background:#06101c}.linkbtn{display:inline-block;text-decoration:none;border:1px solid #355275;background:#102844;color:#fff;border-radius:10px;padding:8px 10px;font-size:12px;font-weight:700}
.app-nav{display:flex;gap:8px;position:sticky;top:10px;z-index:30;margin:14px 0 6px;padding:7px;background:rgba(7,17,31,.9);border:1px solid #263d5d;border-radius:16px;backdrop-filter:blur(14px)}
.app-nav button{flex:1;background:transparent;border:0;color:#9cb0c9;padding:10px 8px}
.app-nav button.active{background:#1c5fb3;color:#fff;box-shadow:0 8px 20px rgba(0,0,0,.18)}
.autopilot-panel{display:flex;gap:16px;align-items:center;justify-content:space-between;margin-top:14px;padding:20px;border:1px solid #2d5f8f;border-radius:20px;background:linear-gradient(135deg,rgba(21,62,103,.94),rgba(13,35,62,.94));box-shadow:0 16px 45px rgba(0,0,0,.2)}
.autopilot-copy{min-width:0}.autopilot-copy b{display:block;font-size:22px;margin:5px 0}.autopilot-main{min-width:260px;font-size:16px;padding:14px 18px}
.app-overview{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-top:12px}
.app-stat{background:rgba(14,27,48,.88);border:1px solid #263d5d;border-radius:16px;padding:14px;min-height:88px}
.app-stat b{display:block;font-size:20px;margin-top:6px}.app-stat .small{line-height:1.45}
body.app-ready .grid>.card{display:none}
body.app-ready .grid>.card.app-active{display:block}
.page-title{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:14px 0 0}.page-title h2{font-size:14px;color:#9cb0c9;margin:0;font-weight:600}
.resilience-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:10px 0}.resilience-box{background:#0b1b30;border-radius:12px;padding:10px}
@media(max-width:900px){
  .card,.card.wide,.card.half{grid-column:span 12}.wrap{padding:12px 12px 94px}h1{font-size:22px}button,select,input{max-width:100%}.actions input,.actions select{min-width:0!important;flex:1 1 180px}
  .app-nav{position:fixed;left:8px;right:8px;top:auto;bottom:8px;margin:0;border-radius:18px}.app-nav button{font-size:12px;padding:11px 4px}
  .autopilot-panel{align-items:stretch;flex-direction:column}.autopilot-main{width:100%;min-width:0;font-size:16px}
  .app-overview{grid-template-columns:repeat(2,minmax(0,1fr))}.app-stat{min-height:82px}.resilience-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
}


/* MIRAI APP DESIGN SYSTEM — desktop, tablet and mobile */
:root{
  color-scheme:dark;
  --app-bg:#0b1020;
  --app-bg-soft:#11182b;
  --app-surface:#151d32;
  --app-surface-raised:#1b2540;
  --app-surface-muted:#10182b;
  --app-border:rgba(164,178,220,.14);
  --app-border-strong:rgba(164,178,220,.24);
  --app-text:#f2f4ff;
  --app-muted:#a4afca;
  --app-subtle:#7f8ba9;
  --app-accent:#8b7cff;
  --app-accent-strong:#7162f5;
  --app-blue:#65a9ff;
  --app-cyan:#63e6df;
  --app-success:#40d6a2;
  --app-warning:#f7c66a;
  --app-danger:#ff718e;
  font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI","Yu Gothic UI",Meiryo,sans-serif;
  color:var(--app-text);
  background:var(--app-bg);
}
html{min-height:100%;scroll-behavior:smooth}
body{
  min-height:100vh;
  background:
    radial-gradient(ellipse at 82% -12%,rgba(108,93,255,.17),transparent 38%),
    radial-gradient(ellipse at 18% 18%,rgba(50,177,210,.09),transparent 32%),
    linear-gradient(145deg,#0b1020 0%,#0d1426 58%,#11152b 100%);
  color:var(--app-text);
}
.wrap{max-width:none;margin:0;padding:22px 34px 64px 292px}
.top{
  position:sticky;top:0;z-index:25;
  display:flex;gap:16px;align-items:center;justify-content:space-between;
  flex-wrap:wrap;margin:-22px -34px 20px -292px;padding:18px 34px 16px 292px;
  background:linear-gradient(180deg,rgba(11,16,32,.97),rgba(11,16,32,.82));
  border-bottom:1px solid var(--app-border);backdrop-filter:blur(18px);
}
.hero{display:flex;gap:13px;align-items:center}
.hero .orb{
  display:grid;place-items:center;width:46px;height:46px;border-radius:15px;
  background:linear-gradient(145deg,#a99cff 0%,#7868f8 48%,#45c8d6 100%);
  box-shadow:0 8px 26px rgba(117,100,245,.28);color:#fff;
}
.hero .orb span{font-size:19px;font-weight:900;letter-spacing:-.06em}
h1{margin:0;font-size:23px;font-weight:780;letter-spacing:-.045em;color:var(--app-text)}
.sub{margin-top:3px;color:var(--app-muted);font-size:11px;letter-spacing:.09em}
.top-separator{color:var(--app-accent);padding:0 4px}
.top-actions{display:flex;gap:10px;align-items:center}
.workspace-chip{
  display:inline-flex;align-items:center;gap:8px;padding:8px 11px;border:1px solid var(--app-border);
  border-radius:999px;background:rgba(24,34,58,.72);font-size:10px;letter-spacing:.12em;
  font-weight:800;color:var(--app-muted)
}
.workspace-chip-dot,.sidebar-footer-mark{width:7px;height:7px;border-radius:50%;background:var(--app-cyan);box-shadow:0 0 12px rgba(99,230,223,.65)}
.refresh-button{display:inline-flex;align-items:center;gap:8px;background:var(--app-surface-raised);border:1px solid var(--app-border-strong);border-radius:12px;padding:10px 14px}
.refresh-button span{font-size:18px;color:var(--app-cyan);line-height:1}
.app-nav{
  position:fixed;z-index:40;left:16px;top:16px;bottom:16px;width:244px;
  display:flex;flex-direction:column;align-items:stretch;justify-content:flex-start;gap:6px;
  margin:0;padding:18px 12px;border:1px solid var(--app-border-strong);border-radius:24px;
  background:linear-gradient(180deg,rgba(20,28,48,.97),rgba(14,21,38,.97));
  box-shadow:0 24px 70px rgba(0,0,0,.34);backdrop-filter:blur(22px)
}
.sidebar-brand{display:flex;align-items:center;gap:11px;padding:4px 9px 20px;margin-bottom:8px;border-bottom:1px solid var(--app-border)}
.sidebar-mark{
  width:38px;height:38px;display:grid;place-items:center;border-radius:13px;
  background:linear-gradient(145deg,#a99cff,#7466f3 55%,#42c4d4);
  box-shadow:0 8px 24px rgba(117,100,245,.25);font-size:16px;font-weight:900;color:white
}
.sidebar-brand b{display:block;font-size:14px;letter-spacing:.13em}
.sidebar-brand span{display:block;margin-top:3px;font-size:9px;letter-spacing:.12em;color:var(--app-subtle);font-weight:800}
.sidebar-section-label{padding:7px 12px 5px;color:var(--app-subtle);font-size:9px;letter-spacing:.17em;font-weight:800}
.app-nav button{
  display:flex;flex:0 0 auto;align-items:center;justify-content:flex-start;gap:12px;width:100%;
  padding:10px 12px;border:1px solid transparent;border-radius:14px;background:transparent;
  color:var(--app-muted);font-size:13px;font-weight:680;text-align:left;transition:background .18s ease,border-color .18s ease,color .18s ease,transform .18s ease
}
.app-nav button:hover{background:rgba(129,118,255,.09);color:var(--app-text);border-color:rgba(139,124,255,.14);transform:translateX(2px)}
.app-nav button.active{
  color:#fff;border-color:rgba(150,137,255,.22);
  background:linear-gradient(100deg,rgba(129,112,255,.22),rgba(72,177,207,.08));
  box-shadow:inset 3px 0 0 var(--app-accent),0 8px 24px rgba(0,0,0,.12)
}
.nav-icon{
  display:grid;place-items:center;flex:0 0 31px;width:31px;height:31px;border-radius:10px;
  background:rgba(148,160,205,.08);color:#b9b0ff;font-size:17px;line-height:1
}
.app-nav button.active .nav-icon{background:linear-gradient(145deg,var(--app-accent-strong),#5d9fe9);color:#fff;box-shadow:0 5px 16px rgba(113,98,245,.25)}
.nav-label{min-width:0}
.sidebar-footer{
  display:flex;align-items:center;gap:10px;margin-top:auto;padding:14px 10px 5px;
  border-top:1px solid var(--app-border)
}
.sidebar-footer-mark{display:block;flex:0 0 7px;color:transparent;font-size:0}
.sidebar-footer b{display:block;font-size:9px;letter-spacing:.12em;color:#cbd3eb}
.sidebar-footer small{display:block;margin-top:4px;color:var(--app-subtle);font-size:8px;letter-spacing:.08em}
.autopilot-panel{
  margin-top:6px;padding:24px 26px;border:1px solid rgba(139,124,255,.28);border-radius:22px;
  background:
    radial-gradient(circle at 90% 10%,rgba(99,230,223,.13),transparent 30%),
    linear-gradient(120deg,rgba(70,58,150,.36),rgba(27,48,86,.88) 55%,rgba(18,42,65,.92));
  box-shadow:0 20px 48px rgba(0,0,0,.22)
}
.autopilot-copy b{font-size:22px;letter-spacing:-.025em}
.autopilot-main{min-width:250px;border:0;border-radius:14px;background:linear-gradient(110deg,#8b7cff,#5da9ff 65%,#55d5d1);color:#10162b;box-shadow:0 10px 28px rgba(117,100,245,.24)}
.app-overview{gap:12px;margin-top:14px}
.app-stat{
  position:relative;overflow:hidden;min-height:96px;padding:16px 17px;
  border:1px solid var(--app-border);border-radius:17px;
  background:linear-gradient(145deg,rgba(26,36,61,.92),rgba(18,26,45,.94));
  box-shadow:0 12px 30px rgba(0,0,0,.13)
}
.app-stat:nth-child(1){border-top:2px solid var(--app-accent)}
.app-stat:nth-child(2){border-top:2px solid var(--app-cyan)}
.app-stat:nth-child(3){border-top:2px solid var(--app-blue)}
.app-stat:nth-child(4){border-top:2px solid var(--app-success)}
.app-stat b{font-size:21px;letter-spacing:-.03em}
.page-title{
  display:flex;align-items:flex-end;justify-content:space-between;gap:18px;
  margin:26px 0 0;padding-bottom:13px;border-bottom:1px solid var(--app-border)
}
.page-title-copy h2{margin:3px 0 4px;font-size:24px;letter-spacing:-.04em;color:var(--app-text)}
.page-title-copy p{margin:0;color:var(--app-muted);font-size:12px;line-height:1.6}
.eyebrow{display:block;color:#9d93ff;font-size:9px;font-weight:850;letter-spacing:.17em}
.page-context{padding:6px 9px;border:1px solid var(--app-border);border-radius:8px;color:var(--app-subtle);font-size:9px;letter-spacing:.12em;font-weight:800}
.home-shortcuts{
  display:grid;grid-template-columns:190px minmax(0,1fr);gap:14px;align-items:center;
  margin-top:16px;padding:15px 17px;border:1px solid var(--app-border);border-radius:18px;
  background:rgba(18,26,45,.72)
}
.home-shortcuts-heading b{display:block;margin-top:5px;font-size:14px}
.home-shortcuts-heading .small{display:block;margin-top:4px}
.home-shortcuts-actions{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}
.home-shortcuts-actions button{
  display:flex;align-items:center;gap:9px;min-width:0;padding:10px;border:1px solid var(--app-border);
  border-radius:13px;background:rgba(27,37,64,.82);text-align:left
}
.home-shortcuts-actions button:hover{border-color:rgba(139,124,255,.42);background:rgba(41,48,83,.9)}
.shortcut-icon{display:grid;place-items:center;flex:0 0 30px;width:30px;height:30px;border-radius:10px;background:rgba(139,124,255,.15);color:#bcb3ff}
.shortcut-copy{display:block;min-width:0;flex:1}
.shortcut-copy b{display:block;font-size:11px;color:var(--app-text)}
.shortcut-copy small{display:block;margin-top:3px;color:var(--app-subtle);font-size:9px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.shortcut-arrow{color:var(--app-cyan);font-size:16px}
.grid{gap:15px;margin-top:16px}
.card{
  padding:20px;border:1px solid var(--app-border);border-radius:19px;
  background:linear-gradient(150deg,rgba(25,35,59,.96),rgba(17,25,43,.97));
  box-shadow:0 14px 36px rgba(0,0,0,.16)
}
.card h2{margin-bottom:15px;font-size:15px;font-weight:760;letter-spacing:-.015em;color:#edf0ff}
.row{padding:10px 0;border-bottom:1px solid rgba(164,178,220,.1)}
.small{color:var(--app-muted);line-height:1.55}
button,select,input,textarea{font:inherit;color:var(--app-text);border:1px solid var(--app-border-strong);border-radius:11px;background:#1b2741}
button{font-size:12px;font-weight:720;transition:background .16s ease,border-color .16s ease,box-shadow .16s ease,transform .16s ease}
button:hover{border-color:rgba(139,124,255,.44);box-shadow:0 6px 18px rgba(0,0,0,.14)}
button:active{transform:translateY(1px)}
button.primary{border-color:transparent;background:linear-gradient(110deg,#8b7cff,#649fff 62%,#59d4d0);color:#11172a}
button.danger{border-color:rgba(255,113,142,.26);background:rgba(145,43,72,.35);color:#ffc0cd}
select,input,textarea{background:#111a2e;border-color:var(--app-border);outline:none}
select:focus,input:focus,textarea:focus{border-color:var(--app-accent);box-shadow:0 0 0 3px rgba(139,124,255,.13)}
.badge{padding:5px 9px;border:1px solid var(--app-border);border-radius:999px;background:#273452;color:#dce5ff;font-size:10px;font-weight:800}
.badge.ok{border-color:rgba(64,214,162,.2);background:rgba(25,119,91,.24);color:#75e8bf}
.badge.ng{border-color:rgba(255,113,142,.2);background:rgba(145,43,72,.25);color:#ff9bad}
.queue{gap:10px}
.q,.strategy,.resilience-box,.studio-status{
  border:1px solid var(--app-border);border-radius:13px;background:rgba(12,20,36,.62)
}
.q{padding:13px}
.studio-status{padding:12px;color:#d2dcf3}
.asset,.library-item{border:1px solid var(--app-border);border-radius:15px;background:rgba(16,24,42,.92)}
.asset .meta{color:var(--app-muted)}
.library-item{padding:15px}
.library-item video{box-shadow:0 8px 24px rgba(0,0,0,.22)}
.linkbtn{border-color:var(--app-border-strong);background:#202c49;color:#dfe7ff}
pre{border:1px solid var(--app-border);background:#0a1120;color:#c7d6f3}
.resilience-grid{gap:9px}
:focus-visible{outline:2px solid var(--app-cyan);outline-offset:3px}
.app-nav button:focus-visible,.home-shortcuts-actions button:focus-visible{outline-offset:2px}
#homeShortcuts[hidden]{display:none!important}
@media(max-width:1180px) and (min-width:901px){
  .wrap{padding-left:278px;padding-right:24px}
  .top{margin-left:-278px;padding-left:278px;padding-right:24px}
  .app-nav{width:230px}
  .home-shortcuts{grid-template-columns:1fr}
}
@media(max-width:900px){
  .wrap{padding:12px 12px 112px}
  .top{position:relative;top:auto;margin:-12px -12px 14px;padding:14px 14px 12px}
  .hero .orb{width:40px;height:40px;border-radius:13px}
  h1{font-size:21px}
  .sub{font-size:9px;letter-spacing:.04em}
  .workspace-chip{display:none}
  .app-nav{
    position:fixed;left:8px;right:8px;top:auto;bottom:calc(env(safe-area-inset-bottom,0px) + 8px);
    width:auto;display:flex;flex-direction:row;align-items:stretch;justify-content:space-around;
    gap:3px;margin:0;padding:7px;border-radius:18px;background:rgba(17,24,43,.96);
    border:1px solid var(--app-border-strong);box-shadow:0 14px 38px rgba(0,0,0,.4)
  }
  .sidebar-brand,.sidebar-section-label,.sidebar-footer{display:none}
  .app-nav button{
    flex:1 1 0;flex-direction:column;justify-content:center;gap:4px;min-width:0;
    padding:7px 3px;border-radius:12px;font-size:10px;text-align:center
  }
  .app-nav button:hover{transform:none}
  .nav-icon{flex:0 0 25px;width:25px;height:25px;border-radius:8px;font-size:15px}
  .nav-label{font-size:10px;line-height:1.15}
  .app-nav button.active{box-shadow:inset 0 0 0 1px rgba(139,124,255,.18)}
  .autopilot-panel{gap:14px;padding:18px;border-radius:18px}
  .autopilot-copy b{font-size:19px}
  .autopilot-main{width:100%;min-width:0}
  .app-overview{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}
  .app-stat{min-height:84px;padding:12px}
  .app-stat b{font-size:18px}
  .home-shortcuts{grid-template-columns:1fr;padding:13px}
  .home-shortcuts-actions{grid-template-columns:1fr}
  .home-shortcuts-actions button{padding:11px}
  .page-title{margin-top:21px}
  .page-title-copy h2{font-size:21px}
  .page-context{display:none}
  .grid{gap:12px;margin-top:13px}
  .card,.card.wide,.card.half{grid-column:span 12;padding:16px;border-radius:16px}
  button,select,input,textarea{max-width:100%}
  .actions input,.actions select{min-width:0!important;flex:1 1 150px}
}
@media(max-width:430px){
  .top{gap:8px}
  .top-actions{gap:6px}
  .refresh-button{padding:9px 11px}
  .app-overview{gap:7px}
  .app-stat .small{font-size:10px}
  .app-stat b{font-size:16px}
  .home-shortcuts-actions{gap:7px}
  .page-title-copy p{font-size:11px}
}
@media(prefers-reduced-motion:reduce){
  html{scroll-behavior:auto}
  *,*::before,*::after{transition-duration:.01ms!important;animation-duration:.01ms!important;animation-iteration-count:1!important}
}

/* Current web job and connection freshness — no simulated percentages. */
.activity-panel{display:flex;align-items:center;gap:12px;min-width:0;margin:0 0 14px;padding:13px 16px;background:var(--app-surface);border:1px solid var(--app-border);border-radius:15px}
.activity-indicator{flex:0 0 10px;width:10px;height:10px;border-radius:50%;background:var(--app-subtle)}
.activity-copy{min-width:0;flex:1}
.activity-copy b,.activity-copy span{display:block;overflow-wrap:anywhere}
.activity-copy b{font-size:13px}
.activity-copy span{color:var(--app-muted);font-size:12px;line-height:1.5;margin-top:3px}
.activity-log{flex-shrink:0}
.activity-panel[data-status="busy"] .activity-indicator{background:var(--app-cyan);box-shadow:0 0 0 4px rgba(99,230,223,.15)}
.activity-panel[data-status="stale"] .activity-indicator,.workspace-chip[data-status="stale"] .workspace-chip-dot{background:var(--app-warning);box-shadow:none}
.workspace-chip[data-status="checking"] .workspace-chip-dot{background:var(--app-subtle);box-shadow:none}
.workspace-chip[data-status="connected"] .workspace-chip-dot{background:var(--app-success)}
@media(max-width:900px){.activity-panel{padding:11px 12px;gap:9px}.activity-log{min-height:44px;padding:8px 10px}.activity-copy span{font-size:11px}}
/* Video library: local covers, responsive cards and an independent player. */
.gallery-toolbar{display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap;margin:18px 0 14px}
.gallery-toolbar>div{flex:1 1 150px}
.gallery-toolbar h3{font-size:15px;margin:0 0 5px}
.gallery-toolbar label{display:grid;gap:5px;color:var(--app-muted);font-size:11px}
.gallery-search{flex:1 1 200px;min-width:0}
.gallery-toolbar input,.gallery-toolbar select{width:100%;min-height:42px}
.video-gallery{grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));align-items:start}
.video-gallery .library-item{min-width:0;padding:0;overflow:hidden}
.gallery-cover{position:relative;display:grid;place-items:center;width:100%;aspect-ratio:16/9;border:0;border-radius:0;overflow:hidden;background:linear-gradient(145deg,#242c50,#10182b);color:var(--app-muted)}
.gallery-cover img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.gallery-cover-label{position:relative;z-index:1;border-radius:999px;padding:9px 13px;color:white;background:rgba(11,16,32,.85);font-size:12px}
.gallery-card-body{padding:14px;overflow-wrap:anywhere}
.video-gallery .library-head{display:block}
.video-gallery .actions{margin-top:14px}
.video-gallery .actions button,.video-gallery .linkbtn{min-height:40px;display:inline-flex;align-items:center}
.gallery-player{width:min(92vw,540px);max-height:90vh;border:1px solid var(--app-border-strong);border-radius:18px;background:var(--app-surface);color:var(--app-text);padding:16px}
.gallery-player::backdrop{background:rgba(3,7,15,.82)}
.gallery-player-head{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:12px}
.gallery-player-head b{overflow-wrap:anywhere}
.gallery-player video{display:block;width:100%;max-height:65vh;background:#000;border-radius:12px}
#galleryPlayerStatus{margin-top:10px}
@media(max-width:600px){.gallery-toolbar{gap:9px}.gallery-toolbar>div{flex-basis:100%}.gallery-toolbar label{flex:1 1 130px;min-width:0}.gallery-player-head button{min-height:44px}}
/* Creation workspace — ordinary actions first, configuration on demand. */
.grid>.card[data-app-page="create"]{order:2}
.grid>.card[data-app-page="create"]:has(.creator-intro){order:0}
.creator-intro{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:16px;padding:20px;border:1px solid var(--app-border-strong);border-radius:16px;background:linear-gradient(135deg,rgba(104,88,210,.2),var(--app-surface))}
.creator-intro h3{margin:8px 0;font-size:21px}
.creator-intro p{margin:0}
.creator-commands{display:flex;flex-direction:column;gap:8px;min-width:185px}
.creator-commands button,.creator-tool button{min-height:44px}
.creator-feedback{padding:10px 12px;border:1px solid var(--app-border);border-radius:10px;overflow-wrap:anywhere}
.creator-feedback[data-status="error"]{color:#ffb6b6}
.creator-advanced{padding:14px;border:1px solid var(--app-border);border-radius:12px;margin:12px 0}
.creator-advanced summary{cursor:pointer;font-weight:700}
.creator-advanced[open] summary{margin-bottom:12px}
.creator-section-title{font-size:15px;margin:22px 0 12px}
.creator-tools{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr));gap:12px}
.creator-tool{display:grid;gap:10px;min-width:0;border:1px solid var(--app-border);background:var(--app-surface);border-radius:14px;padding:14px}
.creator-tool h4{margin:0;font-size:15px}
.creator-tool label{font-size:12px;color:var(--app-muted)}
.creator-tool select,.creator-tool input{width:100%;min-width:0;min-height:42px}
@media(max-width:650px){.creator-intro{grid-template-columns:1fr;padding:15px}.creator-commands{min-width:0}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="hero">
      <div class="orb" aria-hidden="true"><span>M</span></div>
      <div><h1>ミライ</h1><div class="sub">CREATOR STUDIO <span class="top-separator">·</span> AI YouTuber 自動運営</div></div>
    </div>
    <div class="top-actions">
      <span class="workspace-chip" id="connectionChip" data-status="checking"><span class="workspace-chip-dot"></span><span id="connectionLabel">接続確認中</span></span>
      <button class="refresh-button" type="button" onclick="refresh()"><span aria-hidden="true">↻</span> 更新</button>
    </div>
  </header>

  <nav class="app-nav" aria-label="メインメニュー">
    <div class="sidebar-brand">
      <div class="sidebar-mark" aria-hidden="true">M</div>
      <div><b>MIRAI</b><span>CREATOR STUDIO</span></div>
    </div>
    <div class="sidebar-section-label">WORKSPACE</div>
    <button type="button" data-app-tab="home" onclick="showAppPage('home')"><span class="nav-icon" aria-hidden="true">⌂</span><span class="nav-label">ホーム</span></button>
    <button type="button" data-app-tab="posts" onclick="showAppPage('posts')"><span class="nav-icon" aria-hidden="true">▤</span><span class="nav-label">投稿</span></button>
    <button type="button" data-app-tab="create" onclick="showAppPage('create')"><span class="nav-icon" aria-hidden="true">✦</span><span class="nav-label">制作</span></button>
    <button type="button" data-app-tab="growth" onclick="showAppPage('growth')"><span class="nav-icon" aria-hidden="true">↗</span><span class="nav-label">成長</span></button>
    <button type="button" data-app-tab="settings" onclick="showAppPage('settings')"><span class="nav-icon" aria-hidden="true">⚙</span><span class="nav-label">設定</span></button>
    <div class="sidebar-footer">
      <span class="sidebar-footer-mark" aria-hidden="true">●</span>
      <div><b>CONTROL CENTER</b><small>LOCAL / CLOUD WORKSPACE</small></div>
    </div>
  </nav>

  <section id="activityPanel" class="activity-panel" data-status="checking" aria-label="Web操作の実行状況">
    <span class="activity-indicator" aria-hidden="true"></span>
    <div class="activity-copy">
      <b id="activityTitle" role="status" aria-live="polite">状態を確認中</b>
      <span id="activityDetail">PCから最新の状態を取得しています。</span>
    </div>
    <button type="button" class="activity-log" onclick="showAppPage('settings'); document.getElementById('logs').scrollIntoView({block:'start'})">ログを見る</button>
  </section>

  <section id="autopilotPanel" class="autopilot-panel">
    <div class="autopilot-copy">
      <span class="small">普段はここだけでOK</span>
      <b id="autopilotTitle">完全自動運用を確認中...</b>
      <div id="autopilotDetail" class="small">企画・制作・品質確認・投稿・分析・改善を自動で続けます。</div>
      <div id="autopilotAttention" class="small" style="margin-top:6px"></div>
    </div>
    <button id="autopilotMainBtn" class="primary autopilot-main" onclick="toggleFullAutopilot()">▶ 完全自動運用開始</button>
  </section>

  <section id="homeOverview" class="app-overview">
    <div class="app-stat"><span class="small">自動運転</span><b id="homeAutoState">-</b><div id="homeAutoDetail" class="small"></div></div>
    <div class="app-stat"><span class="small">次の投稿</span><b id="homeNextPost">-</b><div id="homeNextPostDetail" class="small"></div></div>
    <div class="app-stat"><span class="small">直近の投稿</span><b id="homeLastPost">-</b><div id="homeLastPostDetail" class="small"></div></div>
    <div class="app-stat"><span class="small">失敗からの学習</span><b id="homeLearning">-</b><div id="homeLearningDetail" class="small"></div></div>
  </section>

  <section id="homeShortcuts" class="home-shortcuts" aria-label="ホームのクイック操作">
    <div class="home-shortcuts-heading">
      <div><span class="eyebrow">QUICK ACTIONS</span><b>すぐに使う</b></div>
      <span class="small">よく使う画面へすばやく移動</span>
    </div>
    <div class="home-shortcuts-actions">
      <button type="button" onclick="showAppPage('create')">
        <span class="shortcut-icon" aria-hidden="true">✦</span>
        <span class="shortcut-copy"><b>制作ツールを開く</b><small>AIスタジオ・素材・動画制作</small></span>
        <span class="shortcut-arrow" aria-hidden="true">→</span>
      </button>
      <button type="button" onclick="showAppPage('posts')">
        <span class="shortcut-icon" aria-hidden="true">▤</span>
        <span class="shortcut-copy"><b>投稿を確認する</b><small>キュー・完成動画・履歴</small></span>
        <span class="shortcut-arrow" aria-hidden="true">→</span>
      </button>
      <button type="button" onclick="showAppPage('settings')">
        <span class="shortcut-icon" aria-hidden="true">⚙</span>
        <span class="shortcut-copy"><b>運用設定を開く</b><small>自動運転・接続・安全設定</small></span>
        <span class="shortcut-arrow" aria-hidden="true">→</span>
      </button>
    </div>
  </section>

  <div class="page-title">
    <div class="page-title-copy">
      <span class="eyebrow">MIRAI WORKSPACE</span>
      <h2 id="currentPageTitle">ホーム</h2>
      <p id="currentPageDescription">ミライの稼働状況と、よく使う操作をまとめて確認できます。</p>
    </div>
    <span class="page-context">CREATOR CONTROL</span>
  </div>

  <div class="grid">
    <section class="card">
      <h2>自動運転</h2>
      <div class="row"><span>Web自動運転</span><button id="automationBtn" onclick="toggleAutomation()"></button></div>
      <div class="row"><span>YouTube自動投稿</span><button id="uploadBtn" onclick="toggleUpload()"></button></div>
      <div class="row"><span>公開設定</span>
        <select id="privacy" onchange="savePrivacy()">
          <option value="private">非公開</option>
          <option value="unlisted">限定公開</option>
          <option value="public">公開</option>
        </select>
      </div>
      <div class="row"><span>チェック間隔</span>
        <select id="interval" onchange="saveInterval()">
          <option value="300">5分</option><option value="600">10分</option><option value="900">15分</option><option value="1800">30分</option>
        </select>
      </div>
      <div class="small" id="lastCycle"></div>
    </section>

    <section class="card">
      <h2>毎日自動投稿</h2>
      <div id="dailyAutoStatus" class="studio-status small"></div>
      <div class="actions">
        <button id="dailyAuto1" onclick="setDailyAuto(1)">毎日1本</button>
        <button id="dailyAuto2" onclick="setDailyAuto(2)">毎日2本</button>
        <button id="dailyAuto3" onclick="setDailyAuto(3)">毎日3本</button>
        <button class="danger" onclick="setDailyAuto(0)">停止</button>
      </div>
      <div class="small" style="margin-top:8px">
        1本=12:00 / 2本=12:00・20:00 / 3本=09:00・15:00・21:00。
        公開/非公開は左の「公開設定」をそのまま使います。
      </div>
    </section>

    <section class="card">
      <h2>システム状態</h2>
      <div id="services"></div>
      <div class="actions" style="margin-top:12px">
        <button onclick="runAction('services')">AIサービスを起動/再確認</button>
      </div>
    </section>

    <section class="card half">
      <h2>Mirai 自作エンジン</h2>
      <p class="small">判断・構成・品質・原因究明・改善はミライ側。外部ツールはprovider/実行器として使用します。</p>
      <div id="engineStatus"></div>
      <div id="voiceTrainingStatus" class="studio-status small" style="margin-top:12px"></div>
      <div class="actions">
        <button onclick="runAction('voice_training_check')">自作音声の学習素材チェック</button>
      </div>
    </section>

    <section class="card half">
      <h2>権利・公開安全</h2>
      <p class="small">自動投稿前に、音声クレジット・第三者素材・AI開示・高リスク内容を安全側で確認します。</p>
      <div id="rightsStatus"></div>
    </section>

    <section class="card">
      <h2>運用設定</h2>
      <div class="row"><span>制作場所</span>
        <select id="executionMode" style="min-width:180px">
          <option value="local">このPC</option>
          <option value="cloud">クラウド（メディア制作）</option>
        </select>
      </div>
      <div class="row"><span>Cloud失敗時</span>
        <select id="cloudFallback" style="min-width:180px">
          <option value="true">PCへ自動切替</option>
          <option value="false">停止して確認</option>
        </select>
      </div>
      <div id="executionStatus" class="small" style="margin:6px 0 12px"></div>
      <div class="row"><span>1日投稿数</span><input id="postsPerDay" type="number" min="1" max="10" style="width:92px"></div>
      <div class="row"><span>投稿時刻</span><input id="postTimes" placeholder="09:00,15:00,21:00" style="width:190px"></div>
      <div class="row"><span>ゲスト出演</span><input id="guestEvery" type="number" min="0" max="100" style="width:92px"></div>
      <div class="row"><span>新ゲスト</span><input id="guestNewEvery" type="number" min="0" max="500" style="width:92px"></div>
      <div class="row"><span>音声provider</span>
        <select id="voiceProvider" style="min-width:180px">
          <option value="voicevox">VOICEVOX（移行用）</option>
          <option value="mirai_local">Mirai Local TTS（自作）</option>
        </select>
      </div>
      <div class="small">Mirai Local TTSはローカルAPI接続。切替は再起動なしで次の音声生成から反映されます。</div>
      <div class="actions" style="margin-top:12px"><button class="primary" onclick="saveOperationSettings()">運用設定を保存</button></div>
    </section>

    <section class="card full">
      <h2>今日18時まで3本・完全自動テスト</h2>
      <div id="fullTestStatus" class="studio-status small"></div>
      <div class="actions">
        <button class="primary" onclick="runAction('full_test_today')">3本完全テストを開始/確認</button>
      </div>
      <div class="small" style="margin-top:8px">通常制作フローで3本作成し、YouTubeへprivateで時刻分散して自動投稿します。18時で打ち切り、通常設定へ戻ります。</div>
    </section>

    <section class="card wide">
      <h2>投稿キュー</h2>
      <div id="queue" class="queue"></div>
      <div class="actions" style="margin-top:12px">
        <button class="primary" onclick="runAction('generate_one')">通常運転テスト：1本制作</button>
        <button onclick="runThreeVideoOffline()">ローカル3本連続制作テスト（投稿なし）</button>
        <button class="primary" onclick="runPrivateTest()">通常運転フルテスト：YouTube非公開</button>
        <button onclick="runAction('prepare')">次の投稿枠を準備</button>
        <button onclick="runAction('due')">投稿時刻を確認</button>
      </div>
      <div class="small" style="margin-top:8px">
        1本／3本のローカル制作テストはYouTubeへ投稿せず、完成動画をPCへ保存します。3本テストは動画履歴へ3件追加し、GPUを連続使用します。フルテストだけがYouTube非公開投稿を行います。
      </div>
    </section>

    <section class="card">
      <h2>ゲストAI</h2>
      <div id="guests"></div>
      <div class="actions" style="margin-top:12px">
        <button onclick="runAction('guest')">新ゲストを今すぐ生成</button>
      </div>
    </section>

    <section class="card full">
      <h2>Mirai Native Model Lab</h2>
      <p class="small">
        外部の学習済みAI重みを段階的に置き換える場所です。
        「コード完成」と「学習済み完成」を分けて表示します。
      </p>
      <div id="nativeModels" class="studio-status small"></div>
      <div id="learningCoverage" class="small" style="margin-top:10px"></div>
      <div class="small" style="margin-top:8px">
        Brain: 自作byte tokenizer + Transformer /
        Image: 自作pixel diffusion v0 /
        Video: 自作frame predictor v0 /
        Voice: 自作spectrogram TTS v0
      </div>
      <div class="actions" style="margin-top:12px">
        <button onclick="runAction('native_status')">自作モデル状態を再確認</button>
      </div>
    </section>

    <section class="card full">
      <h2>AIスタジオ</h2>
      <div class="creator-intro">
        <div><span class="eyebrow">CREATE / LOCAL</span><h3>動画を制作する</h3><p class="small">台本・音声・映像・品質検査をまとめて実行。ここからのテストはYouTubeへ投稿しません。</p></div>
        <div class="creator-commands"><button type="button" class="primary" data-creator-action onclick="runCreatorTest(1)">▶ まず1本制作</button><button type="button" data-creator-action onclick="runCreatorTest(3)">3本連続テスト</button><button type="button" onclick="showAppPage('posts'); document.getElementById('videos').scrollIntoView({block:'start'})">制作履歴を見る</button></div>
      </div>
      <p id="creatorFeedback" class="creator-feedback small" role="status" aria-live="polite">制作結果は実行状況・ログ・生成ライブラリで確認できます。</p>
      <details class="creator-advanced"><summary>エンジン接続・詳細設定</summary>
      <div id="studioStatus" class="studio-status small"></div>
      <div id="studioComfyuiStatus" class="studio-status small" style="margin:6px 0 10px"></div>
      <div class="actions" style="margin-bottom:12px">
        <button class="primary" onclick="runAction('studio_comfyui_start')">ComfyUI・SDXLを起動／接続確認</button>
        <button id="studioInstallBtn" onclick="runAction('studio_install')">AIスタジオをPCへ導入</button>
      </div>
      <div class="small" style="margin:-4px 0 12px">
        ComfyUIは既存のローカルPortable版とSDXLモデルを使用します。追加モデル・有料API・パッケージ導入は行いません。
      </div>
      <div class="row"><span>ゲスト画像を自動生成</span><button id="guestImageAutoBtn" onclick="toggleGuestImageAuto()"></button></div>
      <div class="row"><span>AI動画provider</span>
        <select id="aiVideoBackend" onchange="saveAiVideoBackend()">
          <option value="google">Google Veo 3.1</option>
          <option value="animatediff">AnimateDiff（ローカル）</option>
          <option value="native">Mirai Native Video（自作）</option>
        </select>
      </div>
      <div class="row"><span>AI動画素材を自動生成</span><button id="aiVideoBtn" onclick="toggleAiVideo()"></button></div>
      <div class="row" id="aiVideoLicenseRow">
        <span>AI動画モデルの利用条件</span>
        <label class="small">
          <input id="aiVideoLicenseConfirmed" type="checkbox" onchange="toggleAiVideoLicense()">
          確認済み
        </label>
      </div>
      <div id="aiVideoHint" class="small" style="margin:6px 0">
        AI動画をONにするには、使用モデルの利用条件を確認して「確認済み」にチェックしてください。
      </div>
      <div class="small" style="margin:6px 0">
        Google Veoは有料APIです。費用安全ロックが有効な間は選択・実行できません。
        <br>無料運用ではローカル生成とFFmpegモーションを使用し、有料APIのロック解除は行いません。
      </div>
      <div id="aiVideoStatus" class="small" style="margin:8px 0 12px"></div>
      </details>
      <h3 class="creator-section-title">素材を個別に作る</h3>
      <div class="creator-tools">
      <div class="creator-tool">
        <h4>ミライ画像</h4><label for="miraiExpression">表情</label>
        <select id="miraiExpression">
          <option value="normal">ミライ通常</option>
          <option value="smile">ミライ笑顔</option>
          <option value="wink">ミライウインク</option>
          <option value="surprised">ミライ驚き</option>
          <option value="thinking">ミライ考え中</option>
          <option value="serious">ミライ真剣</option>
        </select>
        <button data-creator-action onclick="runStudioMirai()">ミライ画像生成</button>
      </div>
      <div class="creator-tool">
        <h4>背景画像</h4><label for="backgroundTheme">背景テーマ</label>
        <input id="backgroundTheme" placeholder="例: 未来の青いスタジオ">
        <button data-creator-action onclick="runStudioBackground()">背景生成</button>
      </div>
      <div class="creator-tool">
        <h4>AI動画素材</h4><label for="aiVideoPrompt">映像の内容</label>
        <input id="aiVideoPrompt" placeholder="例: futuristic blue AI studio">
        <button data-creator-action onclick="runStudioAiVideo()">AI動画を1本テスト</button>
      </div>
      <div class="creator-tool">
        <h4>ゲスト画像</h4><label for="studioGuestSelect">ゲスト選択</label>
        <select id="studioGuestSelect"></select>
        <button data-creator-action onclick="runStudioGuest()">選択ゲスト画像生成</button>
      </div>
      </div>
      <h3 class="creator-section-title">最近の生成素材</h3>
      <div id="studioAssets" class="studio-grid"></div>
    </section>

    <section class="card full">
      <h2>生成ライブラリ</h2>
      <p class="small">完成動画・投稿状況・生成画像をここで確認できます。動画はプレビューを開いた時だけ読み込みます。</p>
      <div class="gallery-toolbar">
        <div><h3>完成動画</h3><span id="galleryCount" class="small" aria-live="polite">履歴を取得中</span></div>
        <label class="gallery-search">動画を検索<input type="search" id="gallerySearch" placeholder="タイトル・動画番号" oninput="renderGallery()"></label>
        <label>状態で絞り込む<select id="galleryFilter" onchange="renderGallery()">
          <option value="all">すべて</option><option value="local">PC動画あり</option>
          <option value="unposted">未投稿</option><option value="posted">投稿済み</option>
          <option value="attention">要確認</option>
        </select></label>
      </div>
      <div id="videos" class="library-list video-gallery"></div>
      <h3 style="font-size:14px;margin:20px 0 10px">生成画像</h3>
      <div id="libraryImages" class="library-images"></div>
    </section>

    <section class="card full">
      <h2>軽量・再起動なし運用</h2>
      <p class="small">本番画質は落とさず、テストと保存容量だけを軽くします。下の画質設定は保存直後から次の生成へ反映されます。</p>
      <div class="row"><span>キャラ候補数</span><input id="visualCandidates" type="number" min="1" max="4" style="width:92px"></div>
      <div class="row"><span>背景候補数</span><input id="visualBackgroundCandidates" type="number" min="1" max="3" style="width:92px"></div>
      <div class="row"><span>低品質時の再生成</span><input id="visualRetries" type="number" min="0" max="2" style="width:92px"></div>
      <div class="row"><span>画像の最低品質点</span><input id="visualMinScore" type="number" min="40" max="95" style="width:92px"></div>
      <div class="row"><span>AI動画の最低品質点</span><input id="visualVideoMinScore" type="number" min="40" max="95" style="width:92px"></div>
      <div class="row"><span>High-Res Refine</span><input id="visualHighres" type="checkbox"></div>
      <div class="small">人物系の採用1枚だけを1.5倍へ再描画。失敗時は自動で元画像へ戻ります。</div>
      <div class="actions" style="margin-top:12px">
        <button class="primary" onclick="saveVisualSettings()">画質設定を即時反映</button>
        <button onclick="runAction('quick_test')">軽量クイックテスト</button>
        <button onclick="runAction('compact_storage')">容量を安全に最適化</button>
      </div>
      <div id="quickOpsStatus" class="studio-status small" style="margin-top:12px"></div>
      <div class="small">クイックテストは一時ファイルだけを使い、AIモデルの重い本番生成やYouTube投稿は行いません。</div>
    </section>

    <section class="card full">
      <h2>AI改善センター</h2>
      <p class="small">失敗を記録し、同じ失敗を繰り返さないよう負荷設定を学習します。コード変更案は勝手に適用しません。</p>
      <div class="actions" style="margin-bottom:12px">
        <button class="primary" onclick="runImprovementReview()">失敗と成績をAI分析</button>
      </div>
      <div id="resourceStatus" class="studio-status small"></div>
      <div id="resilienceSummary" class="resilience-grid"></div>
      <div id="resiliencePlaybooks"></div>
      <div id="improvementReport" class="strategy"></div>
      <h3 style="font-size:14px;margin:18px 0 8px">確認が必要な変更だけ</h3>
      <div id="approvalList"></div>
      <h3 style="font-size:14px;margin:18px 0 8px">最近の失敗学習</h3>
      <div id="failureHistory"></div>
    </section>

    <section class="card wide">
      <h2>ミライの成長戦略</h2>
      <div id="strategy" class="strategy"></div>
      <div id="analytics" style="margin-top:12px"></div>
    </section>

    <section class="card full">
      <h2>スマホ・外出先リモート管理</h2>
      <p class="small">Tailscaleのプライベートネットワークだけで管理画面を共有します。一般公開はしません。</p>
      <div class="row"><span>状態</span><span id="remoteAccessStatus" class="badge"></span></div>
      <div id="remoteAccessUrl" class="small" style="word-break:break-all;margin:8px 0"></div>
      <div class="actions">
        <button class="primary" onclick="runAction('remote_on')">リモート管理を有効化</button>
        <button onclick="runAction('remote_status')">状態を確認</button>
        <button class="danger" onclick="safeStop()">安全停止</button>
        <button onclick="runAction('remote_off')">解除</button>
      </div>
      <div class="small" style="margin-top:8px">初回だけPCとスマホへTailscaleを導入し、同じtailnetへログインする必要があります。</div>
    </section>

    <section class="card">
      <h2>PC自動起動</h2>
      <p class="small">PCを起動した時に、このWebアプリを自動で起動できます。</p>
      <div class="row"><span>現在</span><span id="autostartStatus" class="badge"></span></div>
      <div class="actions">
        <button onclick="runAction('autostart_on')">自動起動を登録</button>
        <button onclick="runAction('autostart_off')">解除</button>
      </div>
      <div class="row"><span>スリープ復帰自動運転</span><span id="wakeTaskStatus" class="badge"></span></div>
      <div class="actions" style="margin-top:10px">
        <button class="primary" onclick="runNightTest()">夜間テスト運用を開始</button>
        <button onclick="runAction('wake_task_on')">スリープ復帰を登録</button>
        <button onclick="runAction('wake_task_off')">解除</button>
      </div>
      <div class="small" style="margin-top:8px">夜間テストではローカル動画だけ制作し、YouTube自動投稿はOFFにします。</div>
      <div class="actions" style="margin-top:12px">
        <button onclick="smartUpdate()">最新版を自動反映（手動再起動不要）</button>
      </div>
    </section>

    <section class="card full">
      <h2>自動投稿・スリープ診断</h2>
      <div id="autoPostOverall" class="studio-status small"></div>
      <div id="autoPostProblems"></div>
      <div id="autoPostDetails" class="studio-status small" style="margin-top:12px"></div>
      <div class="actions">
        <button class="primary" onclick="runAction('wake_task_check')">診断を更新</button>
        <button onclick="runAction('wake_task_on')">WakeToRunを再登録</button>
        <button onclick="runAction('due')">今すぐ投稿判定</button>
      </div>
      <details style="margin-top:12px">
        <summary>スリープ復帰・自動投稿ログを見る</summary>
        <pre id="automationLogs"></pre>
      </details>
      <div class="small" style="margin-top:8px">
        WakeToRunはWindows/PCの対応範囲でスリープ解除を試みます。BIOS/UEFIやModern Standbyの仕様でOSから起床できないPCは、この画面に警告を出します。
      </div>
    </section>

    <section class="card full">
      <h2>スマホアプリ接続</h2>
      <div id="mobilePairingStatus" class="studio-status small"></div>
      <div class="actions" style="margin-top:12px">
        <button class="primary" onclick="createMobilePairing()">スマホ接続コードを発行</button>
        <button onclick="revokeMobilePairing()">接続を解除</button>
      </div>
      <div class="small" style="margin-top:8px">
        接続コードは発行時に1回だけ表示します。PC側にはコード平文を保存しません。
        スマホ版は重い生成をせず、このPC/Cloud上のミライを安全に操作します。
      </div>
    </section>

    <section class="card full">
      <h2>製品化・販売準備</h2>
      <div id="productStatus" class="studio-status small"></div>
      <div id="productReadiness"></div>
      <div class="actions" style="margin-top:12px">
        <button onclick="copySupportSnapshot()">安全な診断情報をコピー</button>
      </div>
      <div class="small" style="margin-top:8px">
        診断情報にはAPIキー、OAuth token、client_secret、.env本文を含めません。
        正式販売前は利用規約・プライバシー・署名・決済・ストア審査を別途完了します。
      </div>
    </section>

    <section class="card full">
      <h2>ログ</h2>
      <div class="actions" style="margin-bottom:10px">
        <button onclick="runAction('cleanup')">投稿済み動画をPCから掃除</button>
      </div>
      <pre id="logs"></pre>
    </section>
  </div>
</div>
<dialog id="galleryPlayer" class="gallery-player" aria-labelledby="galleryPlayerTitle">
  <div class="gallery-player-head"><b id="galleryPlayerTitle">動画プレビュー</b><button type="button" onclick="document.getElementById('galleryPlayer').close()">閉じる ×</button></div>
  <video id="galleryPlayback" controls playsinline preload="none"></video>
  <div class="small" id="galleryPlayerStatus" role="status">ローカル動画</div>
</dialog>

<script>
let state=null;
let currentAppPage='home';
const appPageMap={
  '自動運転':'settings',
  '毎日自動投稿':'settings',
  'システム状態':'home',
  '自動投稿・スリープ診断':'settings',
  '今日18時まで3本・完全自動テスト':'posts',
  '投稿キュー':'posts',
  '生成ライブラリ':'posts',
  'ゲストAI':'create',
  'AIスタジオ':'create',
  'Mirai Native Model Lab':'create',
  'Mirai 自作エンジン':'growth',
  'AI改善センター':'growth',
  'ミライの成長戦略':'growth',
  '権利・公開安全':'settings',
  '運用設定':'settings',
  '軽量・再起動なし運用':'settings',
  'スマホ・外出先リモート管理':'settings',
  'PC自動起動':'settings',
  'スマホアプリ接続':'settings',
  '製品化・販売準備':'settings',
  'ログ':'settings'
};
const appPageLabels={home:'ホーム',posts:'投稿',create:'制作',growth:'成長',settings:'設定'};
function assignAppPages(){
  document.querySelectorAll('.grid > section.card').forEach(card=>{
    const title=(card.querySelector('h2')?.textContent||'').trim();
    card.dataset.appPage=appPageMap[title]||'settings';
  });
}
function showAppPage(page){
  currentAppPage=appPageLabels[page]?page:'home';
  localStorage.setItem('mirai-app-page',currentAppPage);
  document.querySelectorAll('.grid > section.card').forEach(card=>{
    card.classList.toggle('app-active',card.dataset.appPage===currentAppPage);
  });
  document.querySelectorAll('[data-app-tab]').forEach(btn=>{
    const active=btn.dataset.appTab===currentAppPage;
    btn.classList.toggle('active',active);
    if(active) btn.setAttribute('aria-current','page');
    else btn.removeAttribute('aria-current');
  });
  const isHome=currentAppPage==='home';
  homeOverview.style.display=isHome?'grid':'none';
  autopilotPanel.style.display=isHome?'flex':'none';
  const shortcuts=document.getElementById('homeShortcuts');
  if(shortcuts) shortcuts.hidden=!isHome;
  currentPageTitle.textContent=appPageLabels[currentAppPage]||'ホーム';
  const descriptions={
    home:'ミライの稼働状況と、よく使う操作をまとめて確認できます。',
    posts:'完成動画・投稿キュー・公開状況をまとめて管理します。',
    create:'AIスタジオ・素材・音声・動画制作をまとめて操作します。',
    growth:'品質・分析・改善の状態を確認し、ミライの成長を管理します。',
    settings:'自動運転・接続・公開安全・各種設定を管理します。'
  };
  const pageDescription=document.getElementById('currentPageDescription');
  if(pageDescription) pageDescription.textContent=descriptions[currentAppPage]||descriptions.home;
  document.title='ミライ | '+(appPageLabels[currentAppPage]||'ホーム');
  window.scrollTo({top:0,behavior:'smooth'});
}
function initAppShell(){
  assignAppPages();
  document.body.classList.add('app-ready');
  const saved=localStorage.getItem('mirai-app-page')||'home';
  showAppPage(saved);
}
async function api(path, body=null){
  const opt=body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{};
  const r=await fetch(path,opt);
  const data=await r.json();
  if(!r.ok) throw new Error(data.message||'error');
  return data;
}
function badge(ok){return '<span class="badge '+(ok?'ok':'ng')+'">'+(ok?'OK':'NG')+'</span>'}
let refreshInFlight=false;
let lastActivityUpdate='';
function activityView(snapshot, stale, updated){
  if(stale){
    return {status:'stale',connection:'状態未更新',title:'状態を取得できません',
      detail:updated?'最終取得 '+updated+' / 最新の稼働状態は未確認です。':'PCとの接続を確認してください。'};
  }
  if(snapshot&&snapshot.current_job){
    const started=String(snapshot.current_job_started_at||'').replace('T',' ');
    return {status:'busy',connection:'接続済み',title:String(snapshot.current_job),
      detail:'Web操作を実行中'+(started?' / 開始 '+started:'')+' / 完了率は未計測'};
  }
  return {status:'idle',connection:'接続済み',title:'Web操作：待機中',
    detail:'自動運転・外部タスクの状態は各画面で確認 / 最終取得 '+updated};
}
function renderActivity(snapshot, stale){
  const view=activityView(snapshot,stale,lastActivityUpdate);
  document.getElementById('activityPanel').dataset.status=view.status;
  document.getElementById('connectionChip').dataset.status=stale?'stale':'connected';
  for(const [id,value] of [['activityTitle',view.title],['activityDetail',view.detail],['connectionLabel',view.connection]]){
    const el=document.getElementById(id);
    if(el.textContent!==value) el.textContent=value;
  }
}
async function refresh(){
  if(refreshInFlight) return;
  refreshInFlight=true;
  try{
    state=await api('/api/status');
    automationBtn.textContent=state.automation_enabled?'ON':'OFF';
    automationBtn.className=state.automation_enabled?'primary':'';
    uploadBtn.textContent=state.auto_upload_enabled?'ON':'OFF';
    uploadBtn.className=state.auto_upload_enabled?'danger':'';
    privacy.value=state.privacy;
    interval.value=String(state.interval_seconds);
    lastCycle.textContent='最終サイクル: '+(state.last_cycle_at||'未実行')+' / '+state.last_cycle_result;
    const aphHome=state.auto_post_health||{};
    const nextHome=aphHome.next_queue||{};
    const lastHome=aphHome.last_post_event||{};
    const resilience=((state.improvement||{}).resilience)||{};
    const ap=state.autopilot||{};
    // フラグONと「実際の稼働」を混同しない。スケジューラ完了実績を優先。
    const apRunning=Boolean(ap.running);
    const apState=String(ap.operational_state||'unverified');
    const apNeedsCheck=Boolean(ap.armed&&!apRunning);
    const apLabels={
      running:'🟢 完全自動運用中',
      processing:'🟢 動画処理中',
      unverified:'🟠 起動未確認',
      starting:'🟠 サイクル完了待ち',
      stale:'🔴 実行停止の可能性',
      failed:'🔴 直近サイクル失敗',
      stalled:'🔴 長時間処理未完了',
      degraded:'🟠 サイクル遅延',
      safety_stop:'🔴 安全停止中',
      not_configured:'設定未完了'
    };
    const apDisplay=ap.armed?(apLabels[apState]||'🟠 状態未確認'):'完全自動運用は停止中';
    const privacyLabelsHome={private:'非公開',unlisted:'限定公開',public:'公開'};
    const privacyHome=privacyLabelsHome[state.privacy]||state.privacy||'不明';
    autopilotTitle.textContent=ap.human_action_required
      ? '🟠 1つだけ確認が必要'
      : apDisplay;
    autopilotDetail.textContent=ap.armed
      ? ('毎日'+Number(ap.posts_per_day||state.posts_per_day||0)+'本 / '+String(ap.post_times||state.post_times||'')+' / '+privacyHome+' / 再起動後も自動復帰')
      : '開始後は企画・制作・品質確認・投稿・分析・改善までミライが自動で続けます。';
    const firstProblem=((aphHome.problems||[])[0]||{}).detail||'';
    autopilotAttention.textContent=ap.human_action_required
      ? String(ap.human_action||'確認が必要です。')
      : (ap.armed ? (firstProblem || String(ap.operational_detail||'')) : '');
    autopilotMainBtn.textContent=ap.armed?'■ 完全自動運用を停止':'▶ 完全自動運用開始';
    autopilotMainBtn.className=(ap.armed?'danger':'primary')+' autopilot-main';

    homeAutoState.textContent=ap.armed?(apLabels[apState]||'状態未確認'):'停止中';
    const exHome=state.execution||{};
    homeAutoDetail.textContent='自動運転 '+(state.automation_enabled?'ON':'OFF')+' / 投稿 '+(state.auto_upload_enabled?'ON':'OFF')+' / 制作 '+(exHome.mode==='cloud'?'Cloud':'PC');
    homeNextPost.textContent=nextHome.scheduled_for?String(nextHome.scheduled_for).replace('T',' ').slice(5,16):'予定なし';
    homeNextPostDetail.textContent=nextHome.video_id?('#'+Number(nextHome.video_id)+' '+String(nextHome.title||'')):'投稿キューは空です';
    const lastLabels={verified:'成功',recovery_wait:'再試行待ち',attention:'要確認',blocked:'停止中',attempting:'投稿中',idle:'待機'};
    homeLastPost.textContent=lastLabels[lastHome.status]||lastHome.status||'未実行';
    homeLastPostDetail.textContent=lastHome.video_id?('#'+Number(lastHome.video_id)+' '+String(lastHome.detail||'')):String(lastHome.detail||'');
    homeLearning.textContent=Number(resilience.learned_patterns||0)+'件 学習済み';
    homeLearningDetail.textContent='未解決 '+Number(resilience.unresolved_patterns||0)+' / 復旧成功 '+Number(resilience.learned_successes||0);

    const mobilePairing=state.mobile_pairing||{};
    mobilePairingStatus.textContent=mobilePairing.paired
      ? ('接続コード発行済み / '+String(mobilePairing.created_at||''))
      : '未接続';
    const product=state.product||{};
    const readiness=product.readiness||{};
    productStatus.textContent=(product.name||'Mirai Production OS')+' '+(product.version||'')+' / 販売基盤 '+Number(readiness.score||0)+'%';
    const productChecks=(readiness.checks||[]);
    productReadiness.innerHTML=productChecks.map(item=>
      '<div class="row"><span>'+escapeHtml(item.label||item.key||'')+'</span>'+
      '<span>'+badge(Boolean(item.ok))+'</span></div>'
    ).join('');
    document.title=(state.system_ready?'✓ ':'⚠ ')+'ミライ';
    services.innerHTML=[
      ['文章AI',state.services.ollama],
      ['Voice '+escapeHtml((state.voice_provider||{}).name||''),state.services.voicevox],
      ['FFmpeg',state.services.ffmpeg],
      ['YouTube認証',state.services.youtube_token]
    ].map(x=>'<div class="row"><span>'+x[0]+'</span>'+badge(x[1])+'</div>').join('');
    const engines=state.engines||{};
    engineStatus.innerHTML=Object.values(engines).map(x=>
      '<div class="row"><span><b>'+escapeHtml(x.name)+'</b><div class="small">'+escapeHtml(x.detail||'')+'</div></span>'+badge(Boolean(x.available))+'</div>'
    ).join('');
    const native=state.native_models||{};
    const nativeStatus=native.status||{};
    nativeModels.innerHTML=['brain','image','video','voice'].map(name=>{
      const row=nativeStatus[name]||{};
      const ds=row.dataset||{};
      const model=row.model||{};
      const code=Boolean(row.code_ready);
      const trained=Boolean(row.ready);
      const prod=Boolean(model.production_approved);
      let detail='';
      if(name==='brain') detail=(ds.bytes||0)+' bytes corpus';
      if(name==='image') detail=(ds.valid_count||0)+' images';
      if(name==='video') detail=(ds.valid_count||0)+' clips';
      if(name==='voice') detail=(ds.valid_count||0)+' wav / '+Number(ds.total_minutes||0).toFixed(2)+' min';
      return '<div class="row"><span><b>'+name.toUpperCase()+'</b><div class="small">'+
        'code='+(code?'OK':'NG')+' / weights='+(trained?'READY':'未学習')+
        ' / production='+(prod?'APPROVED':'WAIT')+' / '+escapeHtml(detail)+
        '</div></span>'+badge(trained)+'</div>';
    }).join('');

    const evolution=state.evolution||{};
    const coverage=evolution.learning_coverage||{};
    const coverageEntries=Object.entries(coverage);
    const covered=coverageEntries.filter(([_,value])=>Boolean(value)).length;
    learningCoverage.innerHTML=
      '<b>学習カバレッジ '+covered+'/'+coverageEntries.length+'</b><br>'+
      coverageEntries.map(([name,value])=>
        escapeHtml(name)+': '+escapeHtml(String(value))
      ).join(' / ');

    const rights=state.rights||{};
    const creditDetail=rights.voice_credit_resolved
      ? (rights.voice_credit||'不要')
      : '必須クレジット未解決';
    rightsStatus.innerHTML=[
      ['公開前リスクガード',Boolean(rights.publish_guard),'危険内容は自動投稿しない'],
      ['AI生成開示',Boolean(rights.ai_disclosure),'YouTubeへAI生成として送信'],
      ['音声クレジット',Boolean(rights.voice_credit_resolved),creditDetail],
      ['BGM権利',Boolean(rights.bgm_license_ok),rights.bgm_configured?'権利確認フラグ':'BGM未設定'],
      ['AI動画モデル',Boolean(rights.ai_video_license_ok),rights.ai_video_enabled?'ライセンス確認':'AI動画OFF']
    ].map(x=>
      '<div class="row"><span><b>'+escapeHtml(x[0])+'</b><div class="small">'+escapeHtml(x[2])+'</div></span>'+badge(x[1])+'</div>'
    ).join('');
    const da=state.daily_auto||{};
    const privacyLabels={private:'非公開',unlisted:'限定公開',public:'公開'};
    const privacyLabel=privacyLabels[state.privacy]||state.privacy||'不明';
    dailyAutoStatus.textContent=da.enabled
      ? ('ON / 毎日'+da.posts_per_day+'本 / '+escapeHtml(da.post_times||'')+' / 公開設定: '+privacyLabel)
      : ('OFF / 公開設定: '+privacyLabel);
    [1,2,3].forEach(n=>{
      const el=document.getElementById('dailyAuto'+n);
      if(el) el.className=(da.enabled&&Number(da.preset)===n)?'primary':'';
    });
    const nv=state.native_voice||{};
    const nd=nv.dataset||{};
    const nm=nv.model||{};
    voiceTrainingStatus.textContent=
      '学習素材 '+Number(nd.valid_count||0)+'件 / '+
      Number(nd.total_minutes||0).toFixed(2)+'分 / '+
      (nm.ready?'モデル準備OK':(nm.detail||'モデル準備中'));

    if(document.activeElement!==postsPerDay) postsPerDay.value=state.posts_per_day;
    if(document.activeElement!==postTimes) postTimes.value=state.post_times;
    if(document.activeElement!==guestEvery) guestEvery.value=state.guest_every;
    if(document.activeElement!==guestNewEvery) guestNewEvery.value=state.guest_new_every;
    const voiceState=state.voice_provider||{};
    if(document.activeElement!==voiceProvider) voiceProvider.value=voiceState.selected||'voicevox';
    const execution=state.execution||{};
    if(document.activeElement!==executionMode) executionMode.value=execution.mode||'local';
    if(document.activeElement!==cloudFallback) cloudFallback.value=execution.fallback_local?'true':'false';
    const exLast=execution.last_event||{};
    executionStatus.textContent=
      '現在: '+(execution.mode==='cloud'?'クラウド':'このPC')+
      (execution.mode==='cloud'
        ? (' / Worker '+(execution.cloud_configured?'設定済み':'未接続'))
        : '')+
      (exLast.location
        ? (' / 最終実行 '+(exLast.location==='cloud'?'Cloud':'Local')+
           (exLast.fallback?'（フォールバック）':'')+
           ' / '+(exLast.status||''))
        : '')+
      (exLast.detail?' / '+exLast.detail:'');
    autostartStatus.textContent=state.autostart_enabled?'登録済み':'未登録';
    autostartStatus.className='badge '+(state.autostart_enabled?'ok':'');
    wakeTaskStatus.textContent=state.wake_task_enabled?'登録済み':'未登録';
    wakeTaskStatus.className='badge '+(state.wake_task_enabled?'ok':'');
    const aph=state.auto_post_health||{};
    const overallLabels={ready:'準備OK',warning:'警告あり',running:'実行中',attention:'要確認',unverified:'運転未確認'};
    const overall=overallLabels[aph.overall]||aph.overall||'未確認';
    autoPostOverall.innerHTML='<b>総合: '+escapeHtml(overall)+'</b>'
      +' / 自動運転 '+(aph.automation_enabled?'ON':'OFF')
      +' / 自動投稿 '+(aph.auto_upload_enabled?'ON':'OFF')
      +' / 本番arm '+(aph.production_armed?'ON':'OFF')
      +' / 投稿時刻 '+escapeHtml(aph.post_times||'');
    const healthRows=[
      ...(aph.problems||[]).map(x=>({level:'NG',...x})),
      ...(aph.warnings||[]).map(x=>({level:'WARN',...x}))
    ];
    autoPostProblems.innerHTML=healthRows.length
      ? healthRows.map(x=>
          '<div class="row"><span><b>'+escapeHtml(x.level)+'</b> '+escapeHtml(x.detail||'')+'</span><span class="small">'+escapeHtml(x.code||'')+'</span></div>'
        ).join('')
      : '<div class="row"><span>自動投稿を止める既知の問題はありません。</span>'+badge(true)+'</div>';
    const task=aph.windows_task||{};
    const cycle=aph.cycle||{};
    const postEvent=aph.last_post_event||{};
    const next=aph.next_queue||{};
    autoPostDetails.innerHTML=
      '<b>Windowsタスク</b>: '+escapeHtml(task.registered?'登録済み':'未登録')
      +' / WakeToRun '+escapeHtml(task.wake_to_run?'ON':'OFF')
      +' / StartWhenAvailable '+escapeHtml(task.start_when_available?'ON':'OFF')
      +' / 最終実行 '+escapeHtml(task.last_run_time||'未実行')
      +' / 次回 '+escapeHtml(task.next_run_time||'不明')
      +' / result '+escapeHtml(task.last_task_result===null||task.last_task_result===undefined?'-':task.last_task_result)
      +'<br><b>直近Wakeサイクル</b>: '+escapeHtml(cycle.status||'未実行')
      +' / '+escapeHtml(cycle.stage||'-')
      +' / '+escapeHtml(cycle.updated_at||'-')
      +(cycle.detail?' / '+escapeHtml(cycle.detail):'')
      +'<br><b>直近YouTube判定</b>: '+escapeHtml(postEvent.status||'未実行')
      +(postEvent.video_id?' / #'+Number(postEvent.video_id):'')
      +(postEvent.code?' / '+escapeHtml(postEvent.code):'')
      +(postEvent.detail?' / '+escapeHtml(postEvent.detail):'')
      +'<br><b>最終投稿チェック</b>: '+escapeHtml(aph.scheduler_last_run_due_at||'未実行')
      +' / <b>最終フルサイクル完了</b>: '+escapeHtml(aph.scheduler_cycle_completed_at||'未完了')
      +((aph.catchup_last||{}).scheduled_for
        ? ('<br><b>直近catch-up</b>: '+escapeHtml((aph.catchup_last||{}).scheduled_for)+' / '+escapeHtml((aph.catchup_last||{}).reason||''))
        : '')
      +'<br><b>次のキュー</b>: '+(next.video_id?('#'+Number(next.video_id)+' / '+escapeHtml(next.scheduled_for||'')+' / '+escapeHtml(next.title||'')):'なし');
    automationLogs.textContent=aph.automation_log_tail||'まだスリープ復帰ログはありません。';
    const remoteOn=state.remote_access_status==='enabled';
    remoteAccessStatus.textContent=remoteOn?'有効':(state.remote_access_status||'未確認');
    remoteAccessStatus.className='badge '+(remoteOn?'ok':'');
    remoteAccessUrl.textContent=state.remote_access_url?('外出先URL: '+state.remote_access_url):'外出先URLはまだありません。';
    if(state.current_job){
      lastCycle.textContent='実行中: '+state.current_job+' / 開始 '+(state.current_job_started_at||'');
    }
    const ft=state.full_test||{};
    const ftSlots=(ft.slots||[]).map(x=>String(x).slice(11,16)).join(' / ');
    fullTestStatus.textContent='状態: '+(ft.status||'未実行')+' / 投稿 '+(ft.uploaded||0)+'/'+(ft.target||3)+(ftSlots?' / 予定 '+ftSlots:'')+(ft.end_at?' / 終了 '+String(ft.end_at).slice(11,16):'');
    queue.innerHTML=state.queue.length?state.queue.map(x=>'<div class="q"><b>'+escapeHtml(x.title)+'</b><div class="small">'+x.scheduled_for+' / #'+x.video_id+' / retry '+x.attempts+' / '+escapeHtml(x.status||'queued')+'</div>'+(x.error?'<div class="small" style="color:#ff9aa8;margin-top:6px">エラー: '+escapeHtml(x.error)+'</div>':'')+'</div>').join(''):'<div class="small">キューなし</div>';
    guests.innerHTML=state.guests.length?state.guests.map(x=>'<div class="row"><span>'+escapeHtml(x.name)+'</span><span class="small">'+x.appearances+'回 '+(x.has_image?'画像あり':'画像未生成')+'</span></div>').join(''):'<div class="small">まだゲストなし</div>';
    guestImageAutoBtn.textContent=state.guest_image_auto_enabled?'ON':'OFF';
    guestImageAutoBtn.className=state.guest_image_auto_enabled?'primary':'';
    aiVideoBtn.textContent=state.ai_video_enabled?'ON':'OFF';
    aiVideoBtn.className=state.ai_video_enabled?'primary':'';
    const av=state.ai_video||{};
    const paidVeoLocked=Boolean(av.cost_safety_locked);
    const googleVideoOption=aiVideoBackend.querySelector('option[value="google"]');
    if(googleVideoOption){
      googleVideoOption.disabled=paidVeoLocked;
      googleVideoOption.textContent=paidVeoLocked
        ? 'Google Veo 3.1（有料・費用ロック中）'
        : 'Google Veo 3.1';
    }
    if(document.activeElement!==aiVideoBackend){
      const selectedBackend=av.backend||'native';
      aiVideoBackend.value=(paidVeoLocked&&selectedBackend==='google')
        ? 'native'
        : selectedBackend;
    }
    const nativeVideoBackend=av.backend==='native';
    aiVideoLicenseRow.style.display=nativeVideoBackend?'none':'flex';
    aiVideoHint.style.display=nativeVideoBackend?'none':'block';
    if(document.activeElement!==aiVideoLicenseConfirmed){
      aiVideoLicenseConfirmed.checked=Boolean(state.ai_video_license_confirmed);
    }
    aiVideoLicenseRow.style.outline=(!nativeVideoBackend&&!state.ai_video_enabled&&!state.ai_video_license_confirmed)?'1px solid #8b6b30':'none';
    aiVideoHint.textContent=state.ai_video_enabled
      ? ((state.ai_video||{}).backend==='google'
        ? 'Google Veoの自動生成はONです。生成失敗時は自作モーションへ自動フォールバックします。'
        : 'AI動画の自動生成はONです。')
      : (state.ai_video_license_confirmed
        ? (((state.ai_video||{}).backend==='google' && !(state.ai_video||{}).available)
          ? '利用条件は確認済みですが、GEMINI_API_KEY / GOOGLE_API_KEY が未設定です。'
          : '利用条件確認済みです。AI動画ボタンでON/OFFできます。')
        : 'AI動画をONにするには、使用モデルの利用条件を確認して「確認済み」にチェックしてください。');
    if(av.backend==='google' && av.cost_safety_locked){
      aiVideoStatus.textContent='AI動画: Google Veoは有料APIの費用ロック中 / 無料運用では実行しません';
    }else if(av.backend==='google'){
      aiVideoStatus.textContent='AI動画: '+(av.available?'Google APIキー設定済み':'Google API未準備')+
        ' / '+escapeHtml(av.model||'Veo')+
        ' / '+escapeHtml(av.aspect_ratio||'9:16')+
        ' / '+Number(av.duration_seconds||4)+'秒'+
        ' / '+escapeHtml(av.resolution||'720p')+
        ' / 有料API'+
        (state.ai_video_enabled?' / 自動生成ON':' / 自動生成OFF')+
        (state.ai_video_license_confirmed?' / 利用条件確認済み':' / 利用条件未確認')+
        (av.reason?' / '+escapeHtml(av.reason):'');
    }else{
      aiVideoStatus.textContent='AI動画: '+(av.available?'利用可能':'未準備')+' / '+escapeHtml(av.backend||'')+' / '+Number(av.frames||0)+' frames / '+Number(av.steps||0)+' steps / '+((av.size||[]).join('x'))+(state.ai_video_enabled?' / 自動生成ON':' / 自動生成OFF')+(state.ai_video_license_confirmed?' / 利用条件確認済み':' / 利用条件未確認');
    }
    const backend=state.studio.selected||'未接続';
    const gpu=state.studio.gpu_name||state.gpu.name||'CPU';
    const cuda=state.studio.cuda_available?('CUDA '+(state.studio.cuda_version||'')):'CUDA未検出';
    const vram=state.gpu.memory_total_mb?(' / VRAM空き '+state.gpu.memory_free_mb+'MB / '+state.gpu.memory_total_mb+'MB'):'';
    const ollamaLoaded=(state.gpu.loaded_ollama_models||[]).length?(' / Ollama: '+state.gpu.loaded_ollama_models.join(', ')):' / Ollama VRAM解放済み';
    studioStatus.textContent='画像エンジン: '+backend+' / Diffusers '+(state.studio.diffusers_installed?'導入済み':'未導入')+' / '+gpu+' / '+cuda+vram+ollamaLoaded+' / Model: '+state.studio.model;
    const comfy=state.studio.comfyui_status||{};
    const comfyConfigured=state.studio.configured==='comfyui';
    const comfyApi=state.studio.comfyui_available?'接続済み':'未接続';
    const comfyModel=state.studio.comfyui_checkpoint_available?'SDXL確認済み':'SDXL未確認';
    studioComfyuiStatus.textContent=comfyConfigured
      ? 'ComfyUI API: '+comfyApi+' / '+comfyModel+' / '+(comfy.reason||'ローカル実行')+
        (comfy.checkpoint?' / '+comfy.checkpoint:'')
      : 'ComfyUI未選択 / 現在の設定: '+(state.studio.configured||'auto');
    const installing=state.current_job==='AIスタジオ導入';
    studioInstallBtn.style.display=(comfyConfigured||state.studio.diffusers_installed)&&!installing?'none':'inline-block';
    studioInstallBtn.disabled=installing;
    studioInstallBtn.textContent=installing?'AIスタジオ導入中…':'AIスタジオをPCへ導入';
    const guestBefore=studioGuestSelect.value;
    const guestOptions=state.guests.length?state.guests.map(x=>'<option value="'+Number(x.id)+'">'+escapeHtml(x.name)+'</option>').join(''):'<option value="">ゲストなし</option>';
    if(studioGuestSelect.dataset.options!==guestOptions){
      studioGuestSelect.innerHTML=guestOptions;
      studioGuestSelect.dataset.options=guestOptions;
      if(Array.from(studioGuestSelect.options).some(o=>o.value===guestBefore)) studioGuestSelect.value=guestBefore;
    }
    studioAssets.innerHTML=state.studio_assets.length?state.studio_assets.map(x=>{
      const isVideo=(x.type==='ai_video'||x.type==='motion_video'||String(x.url||'').toLowerCase().endsWith('.mp4'));
      const media=x.url
        ? (isVideo
          ? '<video controls preload="none" src="'+escapeHtml(x.url)+'"></video>'
          : '<img src="'+escapeHtml(x.url)+'?t='+encodeURIComponent(x.created_at||'')+'" loading="lazy">')
        : '';
      const name=(x.meta&&x.meta.guest_name)?' / '+escapeHtml(x.meta.guest_name):'';
      return '<div class="asset">'+media+'<div class="meta"><b>'+escapeHtml(x.type||'asset')+name+'</b><div class="small">'+escapeHtml(x.backend||'')+' / '+escapeHtml(x.created_at||'')+'</div></div></div>';
    }).join(''):'<div class="small">まだ生成素材がありません。</div>';
    renderGallery();
    libraryImages.innerHTML=state.studio_assets.length?state.studio_assets.slice(0,40).map(x=>{
      if(!x.url) return '';
      const label=(x.meta&&x.meta.guest_name)?x.meta.guest_name:(x.meta&&x.meta.expression)?('ミライ '+x.meta.expression):(x.meta&&x.meta.theme)?x.meta.theme:x.type;
      const isVideo=(x.type==='ai_video'||x.type==='motion_video'||String(x.url).toLowerCase().endsWith('.mp4'));
      const media=isVideo
        ? '<video controls preload="none" style="width:100%;border-radius:10px;background:#000" src="'+escapeHtml(x.url)+'"></video>'
        : '<img src="'+escapeHtml(x.url)+'?t='+encodeURIComponent(x.created_at||'')+'" loading="lazy">';
      return '<div>'+media+'<div class="small">'+escapeHtml(label||x.type||'素材')+'</div></div>';
    }).join(''):'<div class="small">まだ生成素材がありません。</div>';
    const vr=state.visual_runtime||{};
    if(document.activeElement!==visualCandidates) visualCandidates.value=vr.candidate_count??2;
    if(document.activeElement!==visualBackgroundCandidates) visualBackgroundCandidates.value=vr.background_candidates??1;
    if(document.activeElement!==visualRetries) visualRetries.value=vr.retry_rounds??1;
    if(document.activeElement!==visualMinScore) visualMinScore.value=vr.min_score??60;
    if(document.activeElement!==visualVideoMinScore) visualVideoMinScore.value=vr.video_min_score??60;
    if(document.activeElement!==visualHighres) visualHighres.checked=Boolean(vr.highres_enabled);
    const storage=state.storage||{};
    let quickText='容量: '+Number(storage.total_mb||0).toFixed(2)+'MB';
    if(state.quick_diagnostics_last){
      try{
        const quick=JSON.parse(state.quick_diagnostics_last);
        quickText+=' / 軽量テスト: '+(quick.ok?'PASS':'要確認')+' / '+escapeHtml(quick.finished_at||'');
      }catch(e){}
    }
    quickOpsStatus.textContent=quickText;

    const rs=state.resource||{};
    const rmem=(rs.memory||{});
    const rgpu=(rs.gpu||{});
    const idle=(rs.user_idle_seconds===null||rs.user_idle_seconds===undefined)?'不明':Math.round(rs.user_idle_seconds)+'秒';
    resourceStatus.textContent='省負荷モード / PC無操作 '+idle+' / RAM空き '+(rmem.available_mb??'?')+'MB / VRAM空き '+(rgpu.memory_free_mb??'?')+'MB';
    const pending=(state.autonomy&&state.autonomy.pending)||[];
    approvalList.innerHTML=pending.length?pending.map(x=>{
      return '<div class="library-item"><div class="library-head"><div><b>'+escapeHtml(x.title||x.action_type)+'</b><div class="small">'+escapeHtml(x.action_type)+' / '+escapeHtml(x.created_at||'')+'</div></div></div><div class="small" style="margin-top:8px">'+escapeHtml(x.reason||'')+'</div><div class="actions" style="margin-top:10px"><button class="primary" onclick="resolveApproval('+x.id+',true)">承認</button><button onclick="resolveApproval('+x.id+',false)">却下</button></div></div>';
    }).join(''):'<div class="small">承認待ちはありません。安全な学習・生成・話し方改善は自動で進みます。</div>';
    const rz=((state.improvement||{}).resilience)||{};
    resilienceSummary.innerHTML=[
      ['失敗パターン',Number(rz.total_patterns||0)],
      ['復旧成功',Number(rz.learned_successes||0)],
      ['学習済み',Number(rz.learned_patterns||0)],
      ['未解決',Number(rz.unresolved_patterns||0)]
    ].map(x=>'<div class="resilience-box"><div class="small">'+escapeHtml(x[0])+'</div><b>'+x[1]+'</b></div>').join('');
    const playbooks=(rz.playbooks||[]).slice(0,6);
    resiliencePlaybooks.innerHTML=playbooks.length
      ? '<h3 style="font-size:14px;margin:14px 0 8px">復旧プレイブック</h3>'+
        playbooks.map(x=>
          '<div class="row"><span><b>'+escapeHtml(x.stage||x.category||'失敗')+'</b>'+
          '<div class="small">'+escapeHtml(x.status||'learning')+' / '+Number(x.occurrences||0)+'回発生 / 成功 '+Number(x.success_count||0)+'回</div>'+
          '<div class="small">次回優先: '+escapeHtml(x.preferred_next_action||'追加ログを収集')+'</div></span></div>'
        ).join('')
      : '<div class="small">まだ復旧プレイブックはありません。失敗と復旧を経験すると自動で育ちます。</div>';
    const report=(state.improvement&&state.improvement.report)||{};
    const recs=(report.recommendations||[]).map(x=>'・['+escapeHtml(x.priority||'')+'] '+escapeHtml(x.action||'')+' — '+escapeHtml(x.reason||'')).join('\n');
    improvementReport.textContent=(report.summary||'まだAI改善分析を実行していません。')+(recs?'\n\n'+recs:'')+(report.requires_code_change?'\n\n※コード変更候補あり。自動適用はせず、承認後に更新します。':'');
    failureHistory.innerHTML=(state.improvement&&state.improvement.recent_failures||[]).length
      ? state.improvement.recent_failures.map(x=>'<div class="row"><span>'+escapeHtml(x.stage)+'</span><span class="small">'+escapeHtml(x.created_at)+' / '+escapeHtml(String(x.message||'').slice(0,120))+'</span></div>').join('')
      : '<div class="small">記録された失敗はまだありません。</div>';
    strategy.textContent=state.growth.strategy;
    analytics.innerHTML=state.growth.recent.map(x=>'<div class="row"><span>#'+x.video_id+' '+escapeHtml(x.title)+'</span><span class="small">'+x.checkpoint_hours+'h / score '+Number(x.score).toFixed(1)+' / '+x.views+' views</span></div>').join('');
    logs.textContent=state.log_tail;
    lastActivityUpdate=new Date().toLocaleTimeString('ja-JP',{hour12:false});
    renderActivity(state,false);
  }catch(e){
    renderActivity(null,true);
  }finally{
    refreshInFlight=false;
  }
}
let lastGalleryMarkup=null;
function filterGallery(rows, query, filter){
  const term=String(query||'').trim().normalize('NFKC').toLowerCase();
  return (Array.isArray(rows)?rows:[]).filter(row=>{
    const id=Number(row.id);
    if(!Number.isSafeInteger(id)||id<=0) return false;
    const hay=(String(row.title||'')+' #'+id).normalize('NFKC').toLowerCase();
    if(term&&!hay.includes(term)) return false;
    if(filter==='local') return Boolean(row.has_local_file);
    if(filter==='unposted') return !row.youtube_video_id;
    if(filter==='posted') return Boolean(row.youtube_video_id);
    if(filter==='attention') return Boolean(row.error)||row.quality_passed===false;
    return true;
  });
}
function galleryCoverUrl(value){
  const url=String(value||'');
  return url.startsWith('/studio-assets/thumbnails/')&&/\.(jpg|jpeg|png|webp)$/i.test(url)?url:'';
}
function renderGallery(){
  if(!state) return;
  const all=Array.isArray(state.videos)?state.videos:[];
  const rows=filterGallery(all,document.getElementById('gallerySearch').value,document.getElementById('galleryFilter').value);
  const markup=rows.length?rows.map(x=>{
      const local=x.has_local_file
        ? '<span class="badge ok">PC動画あり</span>'
        : '<span class="badge">PC動画なし</span>';
      const yt=x.youtube_video_id
        ? '<span class="badge ok">YouTube投稿済み</span>'
        : '<span class="badge">未投稿</span>';
      const queue=x.scheduled_for
        ? '<span class="badge">予定 '+escapeHtml(x.scheduled_for)+'</span>'
        : '';
      const guest=x.guest_name
        ? '<span class="badge">Guest '+escapeHtml(x.guest_name)+'</span>'
        : '';
      const quality=x.quality_score===null||x.quality_score===undefined
        ? '<span class="badge">Quality未検査</span>'
        : '<span class="badge '+(x.quality_passed?'ok':'ng')+'">Quality '+Number(x.quality_score)+'/100 '+(x.quality_passed?'PASS':'FAIL')+'</span>';
      const err=x.error
        ? '<div class="small" style="color:#ff9aa8;margin-top:8px">エラー: '+escapeHtml(x.error)+'</div>'
        : '';
      const id=Number(x.id);
      const coverImage=galleryCoverUrl(x.thumbnail_url);
      const coverMarkup=coverImage?'<img alt="" loading="lazy" decoding="async" src="'+escapeHtml(coverImage)+'">':'';
      const canPreview=Number.isSafeInteger(id)&&id>0&&x.preview_url==='/media/videos/'+id;
      const cover=canPreview
        ? '<button type="button" class="gallery-cover" onclick="openGalleryVideo('+id+')" aria-label="動画 #'+id+' を再生">'+coverMarkup+'<span class="gallery-cover-label">▶ プレビュー</span></button>'
        : '<div class="gallery-cover">'+coverMarkup+'<span class="gallery-cover-label">PC動画なし</span></div>';
      const preview=canPreview?'':'<div class="small" style="margin-top:10px">ローカル動画はありません。投稿済み動画は自動掃除された可能性があります。</div>';
      const youtube=x.youtube_video_id
        ? '<a class="linkbtn" target="_blank" rel="noopener" href="https://youtu.be/'+encodeURIComponent(x.youtube_video_id)+'">YouTubeで開く</a>'
        : '';
      const postingNow=state.current_job===('YouTube投稿 #'+x.id)||state.current_job===('YouTube再投稿 #'+x.id);
      const manualPost=(!x.youtube_video_id)
        ? '<button class="primary" '+(postingNow?'disabled':'')+' onclick="postLibraryVideo('+id+')">'+(postingNow?'投稿中…':'YouTubeへ投稿')+'</button>'
        : '';
      const repost=x.youtube_video_id
        ? '<button '+(postingNow?'disabled':'')+' onclick="repostLibraryVideo('+id+')">'+(postingNow?'再投稿中…':'再投稿')+'</button>'
        : '';
      const historyCount=(x.upload_history||[]).length;
      const history=historyCount
        ? '<span class="badge">投稿履歴 '+historyCount+'回</span>'
        : '';
      return '<article class="library-item">'+cover+'<div class="gallery-card-body">'
        +'<div class="library-head"><b>#'+id+' '+escapeHtml(x.title)+'</b>'
        +'<div class="small">'+escapeHtml(x.created_at||'')+' / '+escapeHtml(x.status||'')+' / '+Number(x.views||0)+' views</div></div>'
        +'<div class="library-meta">'+local+yt+queue+guest+quality+history+'</div>'
        +err+preview+'<div class="actions">'+manualPost+repost+youtube+'</div></div></article>';
    }).join(''):'<div class="small">'+(all.length?'条件に一致する動画がありません。':'まだ動画履歴がありません。')+'</div>';
  const count=document.getElementById('galleryCount');
  const label=rows.length+' / '+all.length+' 件（取得済み履歴・最大40件）';
  if(count.textContent!==label) count.textContent=label;
  const list=document.getElementById('videos');
  if(markup!==lastGalleryMarkup){
    list.innerHTML=markup;
    lastGalleryMarkup=markup;
  }
}

function openGalleryVideo(id){
  const item=(state?.videos||[]).find(row=>Number(row.id)===id);
  if(!item||item.preview_url!=='/media/videos/'+id) return;
  const dialog=document.getElementById('galleryPlayer');
  if(dialog.open) return;
  const player=document.getElementById('galleryPlayback');
  document.getElementById('galleryPlayerTitle').textContent='#'+id+' '+String(item.title||'');
  document.getElementById('galleryPlayerStatus').textContent='再生ボタンでローカル動画を再生';
  player.src=item.preview_url;
  dialog.showModal();
}
document.getElementById('galleryPlayer').addEventListener('close',()=>{
  const player=document.getElementById('galleryPlayback');
  player.pause();
  player.removeAttribute('src');
  player.load();
});
document.getElementById('galleryPlayback').addEventListener('error',()=>{
  if(document.getElementById('galleryPlayer').open)
    document.getElementById('galleryPlayerStatus').textContent='動画を読み込めませんでした。保存状態を確認してください。';
});
async function postLibraryVideo(id){
  const mode=(state&&state.privacy)||'private';
  const labels={private:'非公開',unlisted:'限定公開',public:'公開'};
  const label=labels[mode]||mode;
  if(!confirm('動画 #'+id+' をYouTubeへ「'+label+'」で投稿しますか？\n\n投稿ボタンは自動投稿OFFでも動きます。')) return;
  try{
    const data=await api('/api/action',{
      action:'upload_library_video',
      video_id:id,
      privacy_status:mode
    });
    alert(data.message);
    await refresh();
    setTimeout(refresh,1500);
  }catch(e){
    alert('投稿開始に失敗しました: '+e.message);
    await refresh();
  }
}
async function repostLibraryVideo(id){
  const mode=(state&&state.privacy)||'private';
  const labels={private:'非公開',unlisted:'限定公開',public:'公開'};
  const label=labels[mode]||mode;
  if(!confirm(
    '動画 #'+id+' をYouTubeへ「'+label+'」で再投稿しますか？\n\n'+
    '新しいYouTube動画としてアップロードします。旧動画は削除せず、旧IDも履歴に残します。'
  )) return;
  try{
    const data=await api('/api/action',{
      action:'repost_library_video',
      video_id:id,
      privacy_status:mode
    });
    alert(data.message);
    await refresh();
    setTimeout(refresh,1500);
  }catch(e){
    alert('再投稿開始に失敗しました: '+e.message);
    await refresh();
  }
}
function escapeHtml(v){return String(v??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]))}
async function toggleFullAutopilot(){
  const ap=(state&&state.autopilot)||{};
  const privacyLabels={private:'非公開',unlisted:'限定公開',public:'公開'};
  const privacyLabel=privacyLabels[(state&&state.privacy)||'private']||((state&&state.privacy)||'private');

  if(ap.armed){
    if(!confirm('完全自動運用を停止しますか？\n\n自動生成と自動投稿を停止します。')) return;
    try{
      const data=await api('/api/autopilot',{action:'stop'});
      await refresh();
      alert(data.message);
    }catch(e){
      alert('停止に失敗しました: '+e.message);
      await refresh();
    }
    return;
  }

  const ok=confirm(
    '完全自動運用を開始します。\n\n'+
    '・企画 → 制作 → 品質確認 → YouTube投稿 → 分析 → 改善を自動実行\n'+
    '・投稿設定: 毎日'+Number((state&&state.posts_per_day)||0)+'本 / '+String((state&&state.post_times)||'')+'\n'+
    '・公開設定: '+privacyLabel+'\n'+
    '・PC再起動後も自動復帰\n\n'+
    'この設定で開始しますか？'
  );
  if(!ok) return;

  try{
    const data=await api('/api/autopilot',{action:'start'});
    await refresh();
    alert(data.message);
  }catch(e){
    alert(e.message);
    await refresh();
  }
}
async function toggleAutomation(){await api('/api/settings',{automation_enabled:!state.automation_enabled});refresh()}
async function toggleGuestImageAuto(){
  await api('/api/settings',{guest_image_auto_enabled:!state.guest_image_auto_enabled});
  refresh();
}
async function saveAiVideoBackend(){
  const backend=String(aiVideoBackend.value||'google');
  try{
    const data=await api('/api/settings',{ai_video_backend:backend});
    await refresh();
    alert(data.message);
  }catch(e){
    alert(e.message);
    await refresh();
  }
}
async function toggleAiVideoLicense(){
  const next=Boolean(aiVideoLicenseConfirmed.checked);
  if(next){
    const ok=confirm(
      'AI動画で使用するモデルの利用条件を確認し、用途に問題ないことを確認済みですか？\n\n'+
      '確認済みの場合だけOKを押してください。\n'+
      'OK後、AI動画の自動生成もONにします。'
    );
    if(!ok){
      aiVideoLicenseConfirmed.checked=false;
      return;
    }
  }
  try{
    await api('/api/settings',{
      ai_video_license_confirmed:next,
      ai_video_enabled:next ? true : false
    });
    await refresh();
    if(next && state.ai_video_enabled){
      alert('利用条件確認済みとして保存し、AI動画の自動生成をONにしました。');
    }
  }catch(e){
    aiVideoLicenseConfirmed.checked=Boolean(state.ai_video_license_confirmed);
    alert(e.message);
    await refresh();
  }
}
async function toggleAiVideo(){
  const videoState=state.ai_video||{};
  const nativeVideo=videoState.backend==='native';
  const googleVideo=videoState.backend==='google';
  if(googleVideo && !state.ai_video_enabled && !videoState.available){
    alert('Google VeoをONにするには、ローカル.envへ GEMINI_API_KEY または GOOGLE_API_KEY を設定してください。APIキーはGitへ保存しません。');
    return;
  }
  if(!nativeVideo && !state.ai_video_enabled && !state.ai_video_license_confirmed){
    aiVideoLicenseRow.scrollIntoView({behavior:'smooth',block:'center'});
    aiVideoLicenseRow.style.outline='2px solid #d6a23d';
    alert(
      'AI動画の安全ゲートが有効です。\n\n'+
      '使用モデルの利用条件を確認したうえで、下の「確認済み」にチェックしてください。\n'+
      'チェック後はAI動画も自動でONになります。'
    );
    return;
  }
  if(!state.ai_video_enabled){
    const msg=googleVideo
      ? 'Google Veoは有料APIです。Fast/720p/4秒を基本に、batch上限付きで自動生成します。失敗時は自作モーションへ戻します。ONにしますか？'
      : 'AI動画はGTX 1070では重い処理です。1本ずつ直列生成でONにしますか？';
    if(!confirm(msg)) return;
  }
  try{
    await api('/api/settings',{ai_video_enabled:!state.ai_video_enabled});
    await refresh();
  }catch(e){
    alert(e.message);
    await refresh();
  }
}
async function runImprovementReview(){
  const data=await api('/api/action',{action:'improvement_review'});
  alert(data.message);
  setTimeout(refresh,1000);
}
async function resolveApproval(id,approve){
  const label=approve?'承認':'却下';
  if(!confirm(label+'しますか？')) return;
  const data=await api('/api/action',{action:'resolve_approval',request_id:id,approve});
  alert(data.message);
  refresh();
}
let creatorRequestPending=false;
function creatorFeedback(message, error=false){
  const el=document.getElementById('creatorFeedback');
  el.textContent=message;
  el.dataset.status=error?'error':'info';
}
function creatorRequestAllowed(snapshot, activityStatus, pending){
  return Boolean(snapshot)&&activityStatus!=='stale'&&activityStatus!=='checking'&&!pending&&!snapshot.current_job;
}
async function submitCreatorAction(body){
  if(!creatorRequestAllowed(state,document.getElementById('activityPanel').dataset.status,creatorRequestPending)){
    creatorFeedback('別のWeb処理中、または状態未確認です。更新してから再度お試しください。',true);
    return;
  }
  creatorRequestPending=true;
  document.querySelectorAll('[data-creator-action]').forEach(btn=>btn.disabled=true);
  try{
    const data=await api('/api/action',body);
    if(!data.ok) throw new Error(data.message||'受付失敗');
    creatorFeedback('操作要求を送信しました。実行・完了は上部の実行状況とログで確認してください。');
  }catch(e){creatorFeedback('要求結果を確認できません: '+e.message,true);}
  finally{
    creatorRequestPending=false;
    document.querySelectorAll('[data-creator-action]').forEach(btn=>btn.disabled=false);
    setTimeout(refresh,500);
  }
}
async function runCreatorTest(count){
  if(![1,3].includes(count)) return;
  if(!confirm('このPCで動画を'+count+'本制作します。YouTube投稿は行いません。制作履歴に追加されます。開始しますか？')) return;
  await submitCreatorAction({action:count===1?'generate_one_offline':'generate_three_offline'});
}
async function runStudioMirai(){
  await submitCreatorAction({action:'studio_mirai',expression:miraiExpression.value});
}
async function runThreeVideoOffline(){
  const message='ローカルで動画を3本連続制作します。YouTube投稿は行いません。完成動画3件が履歴に追加され、GPUを連続使用します。開始しますか？';
  if(!confirm(message)) return;
  const data=await api('/api/action',{action:'generate_three_offline'});
  alert(data.message);
  setTimeout(refresh,1000);
}
async function runStudioBackground(){
  const theme=backgroundTheme.value.trim();
  if(!theme){alert('背景テーマを入力してください');return;}
  await submitCreatorAction({action:'studio_background',theme});
}
async function runStudioAiVideo(){
  const prompt=aiVideoPrompt.value.trim();
  if(!prompt){alert('AI動画の内容を入力してください');return;}
  const av=(state&&state.ai_video)||{};
  if(!state){creatorFeedback('状態を確認してから実行してください。',true);return;}
  const googleVideo=av.backend==='google';
  if(googleVideo && av.cost_safety_locked){
    alert('Google Veoは有料APIのため、現在の無料運用では利用できません。費用ロックを維持します。');
    return;
  }
  if(googleVideo && !av.available){
    alert(av.reason||'Google Veo APIが利用できません。');
    return;
  }
  const msg=googleVideo
    ? 'Google Veoで短い縦動画を1本生成します。有料APIです。実行しますか？'
    : '短いAI動画を1本だけ生成します。GTX 1070では時間がかかる場合があります。実行しますか？';
  if(!confirm(msg)) return;
  await submitCreatorAction({action:'studio_ai_video',prompt});
}
async function runStudioGuest(){
  const guestId=Number(studioGuestSelect.value||0);
  if(!guestId){alert('ゲストを選択してください');return;}
  await submitCreatorAction({action:'studio_guest',guest_id:guestId});
}
async function toggleUpload(){
  if(!state.auto_upload_enabled && state.privacy==='public' && !confirm('公開設定で自動投稿をONにします。よろしいですか？')) return;
  await api('/api/settings',{auto_upload_enabled:!state.auto_upload_enabled});refresh()
}
async function savePrivacy(){
  const v=privacy.value;
  if(v==='public'&&!confirm('公開に切り替えます。自動投稿ON時は一般公開されます。よろしいですか？')){privacy.value=state.privacy;return}
  await api('/api/settings',{privacy:v});refresh()
}
async function saveInterval(){await api('/api/settings',{interval_seconds:Number(interval.value)});refresh()}
async function saveOperationSettings(){
  const body={
    posts_per_day:Number(postsPerDay.value),
    post_times:postTimes.value,
    guest_every:Number(guestEvery.value),
    guest_new_every:Number(guestNewEvery.value),
    voice_provider:String(voiceProvider.value||'voicevox'),
    execution_mode:String(executionMode.value||'local'),
    cloud_execution_fallback_local:String(cloudFallback.value||'true')==='true'
  };
  const data=await api('/api/settings',body);
  alert(data.message);
  refresh();
}

async function setDailyAuto(count){
  const label=count===0?'毎日自動投稿を停止':'毎日'+count+'本の自動投稿をON';
  const privacyLabels={private:'非公開',unlisted:'限定公開',public:'公開'};
  const privacyLabel=privacyLabels[(state&&state.privacy)||'private']||((state&&state.privacy)||'private');
  if(!confirm(label+'にします。\n現在の公開設定: '+privacyLabel+'\n\nこの設定でよろしいですか？')) return;
  try{
    const data=await api('/api/daily-auto',{count:Number(count)});
    alert(data.message);
    await refresh();
  }catch(e){alert(e.message)}
}

async function saveVisualSettings(){
  try{
    await api('/api/settings',{
      visual_candidate_count:Number(visualCandidates.value),
      visual_background_candidates:Number(visualBackgroundCandidates.value),
      visual_retry_rounds:Number(visualRetries.value),
      visual_min_score:Number(visualMinScore.value),
      visual_video_min_score:Number(visualVideoMinScore.value),
      visual_highres_enabled:Boolean(visualHighres.checked)
    });
    await refresh();
    alert('画質設定を再起動なしで反映しました。');
  }catch(e){alert(e.message)}
}
async function runPrivateTest(){
  if(!confirm('通常運転と同じ制作フローで1本生成し、YouTubeへ非公開でテスト投稿します。完成動画はPCにも残します。実行しますか？')) return;
  await runAction('private_test');
}
async function runNightTest(){
  const data=await api('/api/action',{action:'night_test'});
  alert(data.message);
  refresh();
}
async function safeStop(){
  if(!confirm('自動生成・自動投稿を停止し、未投稿の完全テストキューも止めます。実行しますか？')) return;
  const data=await api('/api/action',{action:'safe_stop'});
  alert(data.message);
  refresh();
}
async function smartUpdate(){
  if(!confirm('最新版を取り込みます。設定変更は即時反映、Pythonコード更新時だけ裏で自動引継ぎします。続けますか？')) return;
  try{
    const data=await api('/api/action',{action:'update_smart'});
    alert(data.message+'\n手動でPCやアプリを再起動する必要はありません。');
    let tries=0;
    const timer=setInterval(async()=>{
      tries++;
      try{
        await api('/api/status');
        clearInterval(timer);
        await refresh();
      }catch(e){
        if(tries>30) clearInterval(timer);
      }
    },1000);
  }catch(e){alert(e.message)}
}
async function createMobilePairing(){
  try{
    const data=await api('/api/mobile/pairing',{action:'create'});
    const token=String(data.token||'');
    if(!token) throw new Error('接続コードを取得できませんでした');
    if(navigator.clipboard&&navigator.clipboard.writeText){
      await navigator.clipboard.writeText(token);
    }
    alert(
      'スマホ接続コードを発行しました。\n\n'+token+
      '\n\nこのコードは今だけ表示されます。スマホ版へ貼り付けてください。'
    );
    await refresh();
  }catch(e){alert(e.message)}
}
async function revokeMobilePairing(){
  if(!confirm('現在のスマホ接続を解除しますか？')) return;
  try{
    const data=await api('/api/mobile/pairing',{action:'revoke'});
    alert(data.message||'接続を解除しました。');
    await refresh();
  }catch(e){alert(e.message)}
}

async function copySupportSnapshot(){
  try{
    const data=await api('/api/support-snapshot');
    const raw=JSON.stringify(data,null,2);
    if(navigator.clipboard&&navigator.clipboard.writeText){
      await navigator.clipboard.writeText(raw);
      alert('安全な診断情報をコピーしました。');
    }else{
      alert(raw);
    }
  }catch(e){
    alert('診断情報の取得に失敗しました: '+e.message);
  }
}

async function runAction(action){
  const data=await api('/api/action',{action});
  alert(data.message);
  setTimeout(refresh,500);
}
let dashboardRefreshTimer=null;
async function scheduledDashboardRefresh(){
  try{await refresh()}catch(e){}
  const next=document.hidden?60000:20000;
  dashboardRefreshTimer=setTimeout(scheduledDashboardRefresh,next);
}
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden){
    if(dashboardRefreshTimer) clearTimeout(dashboardRefreshTimer);
    dashboardRefreshTimer=setTimeout(scheduledDashboardRefresh,500);
  }
});
refresh();
dashboardRefreshTimer=setTimeout(scheduledDashboardRefresh,20000);
initAppShell();
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "MiraiWeb/1.0"
    _mobile_origins = {
        "capacitor://localhost",
        "http://localhost",
        "https://localhost",
    }

    def _mobile_cors(self) -> None:
        origin = str(self.headers.get("Origin") or "").strip()
        if origin in self._mobile_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type",
            )
            self.send_header(
                "Access-Control-Allow-Methods",
                "GET, POST, OPTIONS",
            )

    def _mobile_authorized(self) -> bool:
        token = bearer_token(
            self.headers.get("Authorization", "")
        )
        return bool(token and verify_pairing_token(token))

    def _json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if urlparse(self.path).path.startswith("/api/mobile/"):
            self._mobile_cors()
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            raw = HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/api/status":
            self._json(_status_payload())
            return

        if path == "/api/product":
            self._json(product_status(ROOT))
            return

        if path == "/api/support-snapshot":
            self._json(safe_support_snapshot(ROOT))
            return

        if path == "/api/mobile/pairing-status":
            self._json(pairing_status())
            return

        if path == "/api/mobile/status":
            if not self._mobile_authorized():
                self._json({"message": "unauthorized"}, 401)
                return
            self._json(_mobile_status_payload())
            return

        if path.startswith("/media/videos/"):
            raw_id = path[len("/media/videos/"):].strip("/")
            try:
                video_id = int(raw_id)
            except ValueError:
                self._json({"message": "invalid video id"}, 400)
                return

            row = video_by_id(video_id)
            raw_path = (row or {}).get("output_path")
            if not raw_path:
                self._json({"message": "video file not found"}, 404)
                return

            candidate = Path(raw_path).resolve()
            video_root = VIDEO_DIR.resolve()
            try:
                candidate.relative_to(video_root)
            except ValueError:
                self._json({"message": "invalid video path"}, 400)
                return
            if not candidate.is_file():
                self._json({"message": "video file not found"}, 404)
                return

            file_size = candidate.stat().st_size
            range_header = self.headers.get("Range", "")
            content_type = (
                mimetypes.guess_type(candidate.name)[0]
                or "video/mp4"
            )

            if range_header.startswith("bytes="):
                raw_range = range_header[6:].split(",", 1)[0]
                start_raw, end_raw = (
                    raw_range.split("-", 1)
                    if "-" in raw_range
                    else (raw_range, "")
                )
                try:
                    start = int(start_raw) if start_raw else 0
                    end = (
                        int(end_raw)
                        if end_raw else file_size - 1
                    )
                except ValueError:
                    self.send_response(416)
                    self.end_headers()
                    return
                start = max(0, start)
                end = min(end, file_size - 1)
                if start > end or start >= file_size:
                    self.send_response(416)
                    self.send_header(
                        "Content-Range",
                        f"bytes */{file_size}",
                    )
                    self.end_headers()
                    return

                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header(
                    "Content-Range",
                    f"bytes {start}-{end}/{file_size}",
                )
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with candidate.open("rb") as media:
                    media.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = media.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(file_size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with candidate.open("rb") as media:
                shutil.copyfileobj(media, self.wfile)
            return

        if path.startswith("/studio-assets/"):
            relative = unquote(path[len("/studio-assets/"):])
            root = GENERATED_ROOT.resolve()
            candidate = (root / relative).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                self._json({"message": "invalid asset path"}, 400)
                return
            if not candidate.is_file():
                self._json({"message": "asset not found"}, 404)
                return
            raw = candidate.read_bytes()
            content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()
            self.wfile.write(raw)
            return

        self._json({"message": "not found"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json()

            if path == "/api/mobile/pairing":
                action = str(
                    body.get("action") or ""
                ).strip().lower()
                if action == "create":
                    result = create_pairing_token()
                    self._json({
                        "ok": True,
                        "token": result["token"],
                        "created_at": result["created_at"],
                        "message": "スマホ接続コードを発行しました。",
                    })
                    return
                if action == "revoke":
                    revoke_pairing_token()
                    self._json({
                        "ok": True,
                        "message": "スマホ接続を解除しました。",
                    })
                    return
                self._json({"message": "invalid pairing action"}, 400)
                return

            if path == "/api/mobile/control":
                if not self._mobile_authorized():
                    self._json({"message": "unauthorized"}, 401)
                    return
                action = str(body.get("action") or "")
                try:
                    result = _mobile_control(action)
                except (ValueError, RuntimeError) as exc:
                    self._json({"message": str(exc)}, 400)
                    return
                self._json(result)
                return

            if path == "/api/autopilot":
                action = str(
                    body.get("action") or ""
                ).strip().lower()
                if action == "start":
                    try:
                        result = _start_full_autopilot()
                    except RuntimeError as exc:
                        self._json(
                            {
                                "ok": False,
                                "message": str(exc),
                                "autopilot": autopilot_status(),
                            },
                            400,
                        )
                        return
                    status = result["status"]
                    notes = [
                        value
                        for value in (result.get("notes") or [])
                        if value
                    ]
                    self._json({
                        "ok": True,
                        "message": (
                            "完全自動運用を開始しました。"
                            f" 毎日{status['posts_per_day']}本 / "
                            f"{status['post_times']} / "
                            f"公開設定={status['privacy']}。"
                            + (
                                "\n" + "\n".join(notes)
                                if notes else ""
                            )
                        ),
                        "autopilot": status,
                    })
                    return
                if action == "stop":
                    result = _stop_full_autopilot()
                    self._json({
                        "ok": True,
                        "message": "完全自動運用を停止しました。",
                        "autopilot": result["status"],
                    })
                    return
                self._json(
                    {
                        "message": (
                            "action must be start or stop"
                        )
                    },
                    400,
                )
                return

            if path == "/api/daily-auto":
                count = int(body.get("count") or 0)
                if count == 0:
                    status = disable_daily_auto()
                    disarm_production_autonomy()
                    _wake_event.set()
                    self._json({
                        "ok": True,
                        "message": "毎日自動投稿を停止しました。",
                        "daily_auto": status,
                    })
                    return
                if count not in {1, 2, 3}:
                    self._json(
                        {"message": "1日1〜3本から選んでください。"},
                        400,
                    )
                    return
                try:
                    get_credentials(interactive=False)
                except Exception as exc:
                    self._json(
                        {
                            "message": (
                                "YouTube認証を確認できません。 "
                                + str(exc)
                            )
                        },
                        400,
                    )
                    return
                status = apply_daily_auto_preset(count)
                arm_production_autonomy()
                wake_note = ""
                if os.name == "nt":
                    try:
                        _install_wake_task(15)
                        wake_note = " / Windows起床タスクも同期済み"
                    except Exception as exc:
                        wake_note = " / 起床タスク同期は要確認"
                        _append_log(
                            "[AUTO-POST] wake task sync failed: "
                            + str(exc)
                        )
                _wake_event.set()
                self._json({
                    "ok": True,
                    "message": (
                        f"毎日{count}本の自動投稿をONにしました。"
                        f" 時刻: {status['post_times']}"
                        + wake_note
                    ),
                    "daily_auto": status,
                })
                return

            if path == "/api/settings":
                sync_wake_task = False
                if "automation_enabled" in body:
                    automation_value = bool(body["automation_enabled"])
                    set_automation_enabled(automation_value)
                    if automation_value and auto_upload_enabled():
                        arm_production_autonomy()
                    elif not automation_value:
                        disarm_production_autonomy()
                if "auto_upload_enabled" in body:
                    enabled = bool(body["auto_upload_enabled"])
                    if enabled:
                        try:
                            get_credentials(interactive=False)
                        except Exception as exc:
                            raise ValueError(
                                "YouTube認証を確認できないため"
                                "自動投稿をONにできません。 "
                                + str(exc)
                            ) from exc
                    set_auto_upload_enabled(enabled)
                    if enabled:
                        if automation_enabled():
                            arm_production_autonomy()
                        sync_wake_task = True
                    else:
                        disarm_production_autonomy()
                if "privacy" in body:
                    set_upload_privacy(str(body["privacy"]))
                if "interval_seconds" in body:
                    set_web_interval_seconds(int(body["interval_seconds"]))
                if "posts_per_day" in body:
                    set_posts_per_day(int(body["posts_per_day"]))
                if "post_times" in body:
                    set_post_times(str(body["post_times"]))
                    sync_wake_task = True
                if "guest_every" in body:
                    set_guest_appearance_every(int(body["guest_every"]))
                if "guest_new_every" in body:
                    set_guest_new_every(int(body["guest_new_every"]))
                if "voice_provider" in body:
                    set_voice_provider_name(str(body["voice_provider"]))
                if "execution_mode" in body:
                    set_execution_mode(str(body["execution_mode"]))
                if "cloud_execution_fallback_local" in body:
                    set_cloud_execution_fallback_local(
                        bool(body["cloud_execution_fallback_local"])
                    )
                if "guest_image_auto_enabled" in body:
                    set_guest_image_auto_enabled(
                        bool(body["guest_image_auto_enabled"])
                    )
                if "ai_video_backend" in body:
                    selected_backend = str(body["ai_video_backend"])
                    set_ai_video_backend_name(selected_backend)
                    if (
                        selected_backend.strip().lower() == "google"
                        and ai_video_enabled()
                        and not bool(ai_video_status().get("available"))
                    ):
                        set_ai_video_enabled(False)
                if "ai_video_license_confirmed" in body:
                    set_ai_video_license_confirmed(
                        bool(body["ai_video_license_confirmed"])
                    )
                if "ai_video_enabled" in body:
                    enabled = bool(body["ai_video_enabled"])
                    native_backend = ai_video_backend_name() == "native"
                    if (
                        enabled
                        and not native_backend
                        and not ai_video_license_confirmed()
                    ):
                        raise ValueError(
                            "AI動画モデルの利用条件が未確認です。"
                            " 管理画面で利用条件を確認後、「確認済み」をチェックしてください。"
                        )
                    google_backend = ai_video_backend_name() == "google"
                    if (
                        enabled
                        and google_backend
                        and not bool(ai_video_status().get("available"))
                    ):
                        raise ValueError(
                            "Google Veo APIキーが未設定です。"
                            " ローカル.envへ GEMINI_API_KEY または "
                            "GOOGLE_API_KEY を設定してください。"
                        )
                    set_ai_video_enabled(enabled)
                if "visual_candidate_count" in body:
                    set_visual_candidate_count(int(body["visual_candidate_count"]))
                if "visual_background_candidates" in body:
                    set_visual_background_candidates(
                        int(body["visual_background_candidates"])
                    )
                if "visual_retry_rounds" in body:
                    set_visual_retry_rounds(int(body["visual_retry_rounds"]))
                if "visual_min_score" in body:
                    set_visual_min_score(int(body["visual_min_score"]))
                if "visual_video_min_score" in body:
                    set_visual_video_min_score(
                        int(body["visual_video_min_score"])
                    )
                if "visual_highres_enabled" in body:
                    set_visual_highres_enabled(
                        bool(body["visual_highres_enabled"])
                    )

                wake_note = ""
                if (
                    sync_wake_task
                    and os.name == "nt"
                    and automation_enabled()
                    and auto_upload_enabled()
                ):
                    try:
                        _install_wake_task(15)
                        wake_note = " Windows起床タスクも最新時刻へ同期しました。"
                    except Exception as exc:
                        wake_note = (
                            " 起床タスクの同期に失敗しました。"
                            " ログを確認してください。"
                        )
                        _append_log(
                            "[AUTO-POST] wake task sync failed: "
                            + str(exc)
                        )
                _wake_event.set()
                self._json({
                    "ok": True,
                    "message": (
                        "設定を保存しました。自動運転へ反映します。"
                        + wake_note
                    ),
                })
                return

            if path == "/api/action":
                action = str(body.get("action") or "")

                if action == "safe_stop":
                    request_runtime_cancel()
                    set_automation_enabled(False)
                    set_auto_upload_enabled(False)
                    disarm_production_autonomy()
                    set_ai_video_enabled(False)
                    cancelled = abort_full_test("安全停止")
                    _wake_event.set()
                    self._json({
                        "ok": True,
                        "message": (
                            "安全停止しました。"
                            f" 未投稿テストキュー {cancelled}件を停止。"
                            " 現在の小工程は終了後、次工程へ進みません。"
                        ),
                    })
                    return

                if action == "resolve_approval":
                    request_id = int(body.get("request_id") or 0)
                    approve = bool(body.get("approve"))
                    message = resolve_approval(request_id, approve)
                    self._json({"ok": True, "message": message})
                    return

                if action in {
                    "upload_library_video",
                    "repost_library_video",
                }:
                    force_reupload = action == "repost_library_video"
                    video_id = int(body.get("video_id") or 0)
                    if video_id <= 0:
                        self._json(
                            {"message": "動画IDが不正です"},
                            400,
                        )
                        return
                    try:
                        get_credentials(interactive=False)
                    except Exception as exc:
                        self._json(
                            {
                                "message": (
                                    "YouTube認証を確認できません。 "
                                    + str(exc)
                                )
                            },
                            400,
                        )
                        return
                    privacy_status = str(
                        body.get("privacy_status") or upload_privacy()
                    ).strip().lower()
                    if privacy_status not in {
                        "private",
                        "unlisted",
                        "public",
                    }:
                        self._json(
                            {"message": "公開設定が不正です"},
                            400,
                        )
                        return
                    label = (
                        f"YouTube再投稿 #{video_id}"
                        if force_reupload
                        else f"YouTube投稿 #{video_id}"
                    )
                    func = lambda: print(json.dumps(
                        upload_saved_video_now(
                            video_id,
                            privacy_status,
                            force_reupload=force_reupload,
                        ),
                        ensure_ascii=False,
                        indent=2,
                    ))
                elif action == "studio_comfyui_start":
                    label = "ComfyUI・SDXL起動／接続確認"
                    func = lambda: print(json.dumps(
                        ensure_comfyui_ready(),
                        ensure_ascii=False,
                        indent=2,
                    ))
                elif action == "studio_mirai":
                    expression = str(body.get("expression") or "normal")
                    label = f"ミライ画像生成({expression})"
                    func = lambda: print(generate_mirai_image(expression))
                elif action == "studio_background":
                    theme = str(body.get("theme") or "").strip()
                    if not theme:
                        self._json({"message": "背景テーマが必要です"}, 400)
                        return
                    label = "背景画像生成"
                    func = lambda: print(generate_background_image(theme))
                elif action == "studio_ai_video":
                    prompt = str(body.get("prompt") or "").strip()
                    if not prompt:
                        self._json({"message": "AI動画プロンプトが必要です"}, 400)
                        return
                    label = "AI動画テスト生成"
                    reference = Path(settings.mirai_reference_image)
                    func = lambda: print(
                        generate_animatediff_clip(
                            prompt,
                            image_path=(
                                str(reference)
                                if reference.is_file()
                                and ai_video_backend_name() == "google"
                                else None
                            ),
                        )
                    )
                elif action == "studio_guest":
                    guest_id = int(body.get("guest_id") or 0)
                    row = next(
                        (
                            guest for guest in active_guests(100)
                            if int(guest["id"]) == guest_id
                        ),
                        None,
                    )
                    if not row:
                        self._json({"message": "ゲストが見つかりません"}, 404)
                        return
                    label = f"ゲスト画像生成({row['name']})"
                    func = lambda: print(generate_guest_image(row))
                else:
                    label = ""
                    func = None

                if func is not None:
                    def studio_runner():
                        result = _run_captured(label, func)
                        _append_log(result.get("message", ""))
                        with _dashboard_cache_lock:
                            _dashboard_cache.pop("studio", None)
                            _dashboard_cache.pop("studio_assets", None)

                    threading.Thread(
                        target=studio_runner,
                        daemon=True,
                    ).start()
                    self._json(
                        {"ok": True, "message": f"{label}を開始しました。"}
                    )
                    return

                actions = {
                    "full_test_today": (
                        "今日18時まで3本完全テスト",
                        _run_today_full_test,
                    ),
                    "cycle": ("1サイクル", tick),
                    "prepare": ("動画準備", prepare_upcoming),
                    "due": ("投稿時刻確認", run_due),
                    "private_test": ("通常運転フルテスト（非公開）", run_private_upload_test),
                    "generate_one": (
                        "通常運転テスト（1本制作）",
                        lambda: run_generation(
                            render=True,
                            upload=False,
                            target_override=1,
                        ),
                    ),
                    "generate_one_offline": (
                        "ローカル1本制作テスト（投稿なし）",
                        lambda: _run_local_acceptance(1),
                    ),
                    "generate_three_offline": (
                        "ローカル3本連続制作テスト（投稿なし）",
                        _run_three_video_offline_acceptance,
                    ),
                    "guest": ("新ゲスト生成", create_guest_now),
                    "cleanup": ("投稿済みファイル掃除", run_cleanup_uploaded),
                    "quick_test": (
                        "軽量クイックテスト",
                        lambda: print(json.dumps(
                            run_quick_diagnostics(),
                            ensure_ascii=False,
                            indent=2,
                        )),
                    ),
                    "compact_storage": (
                        "安全な容量最適化",
                        lambda: print(json.dumps(
                            compact_runtime_storage(),
                            ensure_ascii=False,
                            indent=2,
                        )),
                    ),
                    "services": ("AIサービス起動確認", _ensure_local_services),
                    "voice_training_check": (
                        "自作音声の学習素材チェック",
                        lambda: print(json.dumps(
                            prepare_training_manifest(),
                            ensure_ascii=False,
                            indent=2,
                        )),
                    ),
                    "native_status": (
                        "自作モデル状態確認",
                        lambda: print(json.dumps(
                            migration_summary(),
                            ensure_ascii=False,
                            indent=2,
                        )),
                    ),
                    "improvement_review": (
                        "AI改善分析",
                        lambda: print(json.dumps(
                            run_improvement_review(),
                            ensure_ascii=False,
                            indent=2,
                        )),
                    ),
                    "studio_install": (
                        "AIスタジオ導入",
                        _install_studio_dependencies,
                    ),
                    "autostart_on": (
                        "PC自動起動登録",
                        lambda: print(_install_windows_autostart()),
                    ),
                    "autostart_off": (
                        "PC自動起動解除",
                        lambda: print(_remove_windows_autostart()),
                    ),
                    "wake_task_on": (
                        "スリープ復帰自動運転登録",
                        lambda: print(_install_wake_task(15)),
                    ),
                    "wake_task_check": (
                        "自動投稿・スリープ診断",
                        lambda: print(json.dumps(
                            _cached_auto_post_health(force=True),
                            ensure_ascii=False,
                            indent=2,
                        )),
                    ),
                    "wake_task_off": (
                        "スリープ復帰自動運転解除",
                        lambda: print(_remove_wake_task()),
                    ),
                    "remote_on": (
                        "プライベートリモート管理有効化",
                        lambda: print(_remote_access_enable()),
                    ),
                    "remote_status": (
                        "プライベートリモート管理状態確認",
                        lambda: print(_remote_access_refresh()),
                    ),
                    "remote_off": (
                        "プライベートリモート管理解除",
                        lambda: print(_remote_access_disable()),
                    ),
                    "night_test": (
                        "夜間テスト運用",
                        lambda: print(_night_test_mode()),
                    ),
                    "update_smart": (
                        "最新版を自動反映",
                        _update_and_restart,
                    ),
                }

                if action not in actions:
                    self._json({"message": "unknown action"}, 400)
                    return

                label, func = actions[action]

                if action == "update_smart":
                    result = _run_captured(label, func)
                    _append_log(result.get("message", ""))
                    self._json(
                        {
                            "ok": result["ok"],
                            "message": result["message"],
                        },
                        200 if result["ok"] else 500,
                    )
                    return

                def runner():
                    result = _run_captured(label, func)
                    _append_log(result.get("message", ""))

                threading.Thread(target=runner, daemon=True).start()
                self._json({"ok": True, "message": f"{label}を開始しました。"})
                return

            self._json({"message": "not found"}, 404)
        except Exception as exc:
            self._json({"message": str(exc)}, 500)

    def do_OPTIONS(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/mobile/"):
            self.send_response(204)
            self._mobile_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        return


def run(open_browser: bool = True) -> None:
    global _http_server, _process_git_sha

    init_db()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _process_git_sha = _current_git_sha()

    # 起動直後にproduction armを先に復旧する。
    # これにより「前回は完全自動運用中だったが、DBの個別スイッチだけ
    # OFFへ崩れた」ケースでもユーザー操作なしで再開できる。
    try:
        migrated = self_heal_delivery_controls()
        if migrated.get("repairs"):
            _append_log(
                "[AUTOPILOT] startup delivery repair: "
                + " / ".join(migrated["repairs"])
            )
        if production_autonomy_armed():
            healed = heal_autopilot()
            _append_log(
                "[AUTOPILOT] startup resume: "
                + str(
                    (healed.get("last_event") or {}).get(
                        "detail"
                    )
                    or "完全自動運用を再開"
                )
            )
            repairs = _platform_autonomy_repair(force=True)
            if repairs:
                _append_log(
                    "[AUTOPILOT] startup platform repair:\n"
                    + "\n".join(repairs)
                )
    except Exception as exc:
        _append_log(
            "[AUTOPILOT] startup self-heal failed: "
            + str(exc)
        )

    url = f"http://{HOST}:{PORT}"

    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
        _http_server = server
    except OSError:
        if open_browser:
            webbrowser.open(url)
        return

    worker = threading.Thread(
        target=_cycle_worker,
        name="mirai-cycle",
        daemon=True,
    )
    worker.start()

    # 自動運転中はworkerが「投稿判定→サービス起動」の順で行う。
    # 自動運転OFF時だけ、手動スタジオ利用のためここでサービスを準備する。
    if not automation_enabled():
        _ensure_local_services()

    _consume_full_test_request()

    print(f"[WEB] ミライ管理画面: {url}")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _stop_event.set()
        server.server_close()


if __name__ == "__main__":
    run(open_browser=True)
