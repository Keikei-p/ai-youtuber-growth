from dataclasses import dataclass
import os
import sys
from pathlib import Path
from dotenv import load_dotenv

def _configure_console_encoding() -> None:
    # Windows/GitHub runner等で日本語ログがcp1252等により落ちるのを防ぐ。
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_configure_console_encoding()


def is_packaged_runtime() -> bool:
    return bool(getattr(sys, "frozen", False))


def default_user_data_root() -> Path:
    """
    開発中は従来どおりrepo相対。
    Windows配布版だけユーザー書込み領域へ分離する。
    """
    explicit = os.getenv("MIRAI_USER_DATA_ROOT", "").strip()
    if explicit:
        return Path(explicit).expanduser()

    if is_packaged_runtime():
        local = os.getenv("LOCALAPPDATA", "").strip()
        if local:
            return Path(local) / "YOROKOBI" / "MiraiProductionOS"
        if os.name == "nt":
            return (
                Path.home()
                / "AppData"
                / "Local"
                / "YOROKOBI"
                / "MiraiProductionOS"
            )

    return Path(".")


def _runtime_default(relative: str) -> str:
    root = default_user_data_root()
    if root == Path("."):
        return relative
    return str(root / relative)


def _load_runtime_env() -> None:
    # 開発repoは従来の.env。配布版はAppData側.envを優先する。
    if is_packaged_runtime():
        env_file = default_user_data_root() / ".env"
        load_dotenv(env_file)
    else:
        load_dotenv()


_load_runtime_env()

@dataclass(frozen=True)
class Settings:
    posts_per_day: int = int(os.getenv("POSTS_PER_DAY", "3"))
    max_script_retries: int = int(os.getenv("MAX_SCRIPT_RETRIES", "3"))
    max_generation_rounds: int = int(os.getenv("MAX_GENERATION_ROUNDS", "3"))

    ollama_url: str = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
    ollama_model: str = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
    # auto: Mirai Native Brainが学習済みなら自作モデルを優先。
    # ollama: 移行用Qwen/Ollama固定。
    # mirai_native: 自作モデルのみ。未学習時は明示エラー。
    mirai_text_provider: str = os.getenv("MIRAI_TEXT_PROVIDER", "auto")

    voicevox_url: str = os.getenv("VOICEVOX_URL", "http://127.0.0.1:50021")
    voicevox_speaker: int = int(os.getenv("VOICEVOX_SPEAKER", "3"))
    voicevox_exe: str = os.getenv("VOICEVOX_EXE", "")
    mirai_voice_provider: str = os.getenv("MIRAI_VOICE_PROVIDER", "voicevox")
    mirai_tts_url: str = os.getenv(
        "MIRAI_TTS_URL",
        "http://127.0.0.1:50150",
    )
    mirai_tts_timeout_seconds: int = int(
        os.getenv("MIRAI_TTS_TIMEOUT_SECONDS", "120")
    )

    app_root: str = os.getenv("APP_ROOT", ".")
    data_dir: str = os.getenv("DATA_DIR", _runtime_default("data"))
    output_dir: str = os.getenv("OUTPUT_DIR", _runtime_default("output"))

    # 制作実行場所。localは従来PC、cloudはHTTP Execution Worker。
    execution_mode: str = os.getenv("EXECUTION_MODE", "local")
    cloud_execution_url: str = os.getenv("CLOUD_EXECUTION_URL", "")
    cloud_execution_token: str = os.getenv("CLOUD_EXECUTION_TOKEN", "")
    cloud_execution_timeout_seconds: int = int(
        os.getenv("CLOUD_EXECUTION_TIMEOUT_SECONDS", "1800")
    )
    cloud_execution_poll_seconds: int = int(
        os.getenv("CLOUD_EXECUTION_POLL_SECONDS", "5")
    )
    cloud_execution_fallback_local: bool = (
        os.getenv("CLOUD_EXECUTION_FALLBACK_LOCAL", "true").lower()
        == "true"
    )
    # Cloud Worker自身でscheduler.tickを常駐実行する。
    # 初期値はOFF。サーバーへ移した時だけ明示的にONにする。
    cloud_autonomy_runner: bool = (
        os.getenv("CLOUD_AUTONOMY_RUNNER", "false").lower() == "true"
    )
    cloud_autonomy_poll_seconds: int = int(
        os.getenv("CLOUD_AUTONOMY_POLL_SECONDS", "60")
    )
    character_file: str = os.getenv("CHARACTER_FILE", "character/character.json")
    youtube_client_secret_file: str = os.getenv(
        "YOUTUBE_CLIENT_SECRET_FILE",
        _runtime_default("client_secret.json"),
    )
    youtube_token_file: str = os.getenv(
        "YOUTUBE_TOKEN_FILE",
        _runtime_default("token.json"),
    )

    character_image: str = os.getenv(
        "CHARACTER_IMAGE",
        "assets/character/mirai_reference.jpg",
    )
    mirai_reference_image: str = os.getenv(
        "MIRAI_REFERENCE_IMAGE",
        "assets/character/mirai_reference.jpg",
    )
    mirai_identity_lock_enabled: bool = (
        os.getenv("MIRAI_IDENTITY_LOCK_ENABLED", "true").lower() == "true"
    )
    mirai_reference_strength: float = float(
        os.getenv("MIRAI_REFERENCE_STRENGTH", "0.35")
    )
    mirai_identity_video_enabled: bool = (
        os.getenv("MIRAI_IDENTITY_VIDEO_ENABLED", "true").lower() == "true"
    )
    background_dir: str = os.getenv("BACKGROUND_DIR", "assets/backgrounds")
    bgm_file: str = os.getenv("BGM_FILE", "")
    bgm_license_confirmed: bool = (
        os.getenv("BGM_LICENSE_CONFIRMED", "false").lower() == "true"
    )

    app_timezone: str = os.getenv("APP_TIMEZONE", "Asia/Tokyo")
    post_times: str = os.getenv("POST_TIMES", "09:00,15:00,21:00")
    post_grace_minutes: int = int(os.getenv("POST_GRACE_MINUTES", "20"))
    post_sleep_catchup_hours: int = int(
        os.getenv("POST_SLEEP_CATCHUP_HOURS", "24")
    )
    auto_upload_enabled: bool = os.getenv("AUTO_UPLOAD_ENABLED", "false").lower() == "true"
    auto_upload_privacy: str = os.getenv("AUTO_UPLOAD_PRIVACY", "private")
    youtube_upload_chunk_mb: int = int(
        os.getenv("YOUTUBE_UPLOAD_CHUNK_MB", "8")
    )
    youtube_reconcile_lookback_minutes: int = int(
        os.getenv("YOUTUBE_RECONCILE_LOOKBACK_MINUTES", "30")
    )
    youtube_reconcile_grace_minutes: int = int(
        os.getenv("YOUTUBE_RECONCILE_GRACE_MINUTES", "3")
    )

    cleanup_after_upload: bool = os.getenv("CLEANUP_AFTER_UPLOAD", "true").lower() == "true"

    guest_appearance_every: int = int(os.getenv("GUEST_APPEARANCE_EVERY", "7"))
    guest_new_every: int = int(os.getenv("GUEST_NEW_EVERY", "18"))
    guest_max_active: int = int(os.getenv("GUEST_MAX_ACTIVE", "6"))
    guest_image_enabled: bool = os.getenv("GUEST_IMAGE_ENABLED", "false").lower() == "true"
    sd_webui_url: str = os.getenv("SD_WEBUI_URL", "http://127.0.0.1:7860")
    comfyui_url: str = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188")
    comfyui_root: str = os.getenv("COMFYUI_ROOT", "")
    comfyui_auto_start: bool = (
        os.getenv("COMFYUI_AUTO_START", "true").lower() == "true"
    )
    comfyui_checkpoint: str = os.getenv(
        "COMFYUI_CHECKPOINT",
        "sd_xl_base_1.0.safetensors",
    )
    comfyui_timeout_seconds: int = int(
        os.getenv("COMFYUI_TIMEOUT_SECONDS", "600")
    )
    comfyui_poll_seconds: float = float(
        os.getenv("COMFYUI_POLL_SECONDS", "1.0")
    )

    # AI Studio. auto は Diffusers/WebUIを維持し、利用可能ならComfyUIも候補にする。
    studio_image_backend: str = os.getenv("STUDIO_IMAGE_BACKEND", "auto")
    studio_diffusers_model: str = os.getenv(
        "STUDIO_DIFFUSERS_MODEL",
        "stable-diffusion-v1-5/stable-diffusion-v1-5",
    )

    studio_gpu_retries: int = int(os.getenv("STUDIO_GPU_RETRIES", "2"))
    studio_cpu_fallback: bool = (
        os.getenv("STUDIO_CPU_FALLBACK", "true").lower() == "true"
    )

    studio_scene_images_per_video: int = int(
        os.getenv("STUDIO_SCENE_IMAGES_PER_VIDEO", "2")
    )
    studio_fast_image_steps: int = int(
        os.getenv("STUDIO_FAST_IMAGE_STEPS", "18")
    )
    studio_fast_background_steps: int = int(
        os.getenv("STUDIO_FAST_BACKGROUND_STEPS", "14")
    )
    # 速度優先モード。品質ゲートは維持しつつ、
    # 背景生成数・候補生成数・GPUのモデル移動を抑える。
    media_fast_mode: bool = (
        os.getenv("MEDIA_FAST_MODE", "true").lower() == "true"
    )
    # auto: NVENCが利用可能ならGPUエンコード、無理ならlibx264へ自動退避。
    ffmpeg_video_encoder: str = os.getenv(
        "FFMPEG_VIDEO_ENCODER",
        "auto",
    ).strip().lower()
    media_render_fps: int = int(
        os.getenv("MEDIA_RENDER_FPS", "24")
    )

    # Visual Evolution v1。GTX 1070で落ちにくい範囲で候補比較する。
    visual_candidate_count: int = int(os.getenv("VISUAL_CANDIDATE_COUNT", "2"))
    visual_background_candidates: int = int(os.getenv("VISUAL_BACKGROUND_CANDIDATES", "1"))
    visual_retry_rounds: int = int(os.getenv("VISUAL_RETRY_ROUNDS", "1"))
    visual_min_score: int = int(os.getenv("VISUAL_MIN_SCORE", "60"))
    visual_video_min_score: int = int(os.getenv("VISUAL_VIDEO_MIN_SCORE", "60"))

    # Visual Evolution v2: 候補選抜後の1枚だけ高解像度リファイン。
    visual_highres_enabled: bool = (
        os.getenv("VISUAL_HIGHRES_ENABLED", "true").lower() == "true"
    )
    visual_highres_scale: float = float(
        os.getenv("VISUAL_HIGHRES_SCALE", "1.5")
    )
    visual_highres_strength: float = float(
        os.getenv("VISUAL_HIGHRES_STRENGTH", "0.28")
    )
    visual_highres_steps: int = int(
        os.getenv("VISUAL_HIGHRES_STEPS", "10")
    )

    # AI動画は1070では重いため初期OFF。ON時も1本ずつ直列生成。
    ai_video_enabled: bool = (
        os.getenv("AI_VIDEO_ENABLED", "false").lower() == "true"
    )
    ai_video_backend: str = os.getenv("AI_VIDEO_BACKEND", "native")
    ai_video_license_confirmed: bool = (
        os.getenv("AI_VIDEO_LICENSE_CONFIRMED", "false").lower() == "true"
    )
    ai_video_frames: int = int(os.getenv("AI_VIDEO_FRAMES", "8"))
    ai_video_steps: int = int(os.getenv("AI_VIDEO_STEPS", "12"))
    ai_video_width: int = int(os.getenv("AI_VIDEO_WIDTH", "384"))
    ai_video_height: int = int(os.getenv("AI_VIDEO_HEIGHT", "576"))

    # Google Veo 3.1。本番品質のAI動画素材provider。
    # APIキーは.envのみ。Gitへ保存しない。
    google_ai_api_key: str = os.getenv(
        "GEMINI_API_KEY",
        os.getenv("GOOGLE_API_KEY", ""),
    )
    google_video_enabled: bool = (
        os.getenv("GOOGLE_VIDEO_ENABLED", "false").lower() == "true"
    )
    google_video_model: str = os.getenv(
        "GOOGLE_VIDEO_MODEL",
        "veo-3.1-fast-generate-preview",
    )
    google_video_duration_seconds: int = int(
        os.getenv("GOOGLE_VIDEO_DURATION_SECONDS", "4")
    )
    google_video_resolution: str = os.getenv(
        "GOOGLE_VIDEO_RESOLUTION",
        "720p",
    )
    google_video_aspect_ratio: str = os.getenv(
        "GOOGLE_VIDEO_ASPECT_RATIO",
        "9:16",
    )
    google_video_timeout_seconds: int = int(
        os.getenv("GOOGLE_VIDEO_TIMEOUT_SECONDS", "480")
    )
    google_video_poll_seconds: int = int(
        os.getenv("GOOGLE_VIDEO_POLL_SECONDS", "10")
    )
    google_video_max_per_batch: int = int(
        os.getenv("GOOGLE_VIDEO_MAX_PER_BATCH", "3")
    )

    # 省負荷自動運転。手動実行時はユーザー操作を優先。
    resource_min_idle_seconds: int = int(
        os.getenv("RESOURCE_MIN_IDLE_SECONDS", "45")
    )
    resource_min_memory_mb: int = int(
        os.getenv("RESOURCE_MIN_MEMORY_MB", "2500")
    )
    resource_min_gpu_free_mb: int = int(
        os.getenv("RESOURCE_MIN_GPU_FREE_MB", "1800")
    )
    resource_urgent_minutes: int = int(
        os.getenv("RESOURCE_URGENT_MINUTES", "60")
    )

    # Nativeモデル自動再学習。投稿やPC操作を優先し、条件が良い時だけ1モデルずつ実行。
    native_auto_train_enabled: bool = (
        os.getenv("NATIVE_AUTO_TRAIN_ENABLED", "true").lower() == "true"
    )
    native_auto_train_cooldown_hours: int = int(
        os.getenv("NATIVE_AUTO_TRAIN_COOLDOWN_HOURS", "168")
    )
    native_auto_train_post_gap_minutes: int = int(
        os.getenv("NATIVE_AUTO_TRAIN_POST_GAP_MINUTES", "240")
    )
    native_auto_train_timeout_seconds: int = int(
        os.getenv("NATIVE_AUTO_TRAIN_TIMEOUT_SECONDS", "1800")
    )

    youtube_category_id: str = os.getenv("YOUTUBE_CATEGORY_ID", "22")
    youtube_default_language: str = os.getenv("YOUTUBE_DEFAULT_LANGUAGE", "ja")
    youtube_contains_synthetic_media: bool = (
        os.getenv("YOUTUBE_CONTAINS_SYNTHETIC_MEDIA", "true").lower() == "true"
    )

    font_path: str = os.getenv("FONT_PATH", r"C:\Windows\Fonts\meiryo.ttc")

    dry_run: bool = os.getenv("DRY_RUN", "true").lower() == "true"
    youtube_privacy_status: str = os.getenv("YOUTUBE_PRIVACY_STATUS", "private")

settings = Settings()
