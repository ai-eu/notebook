import json
from pathlib import Path
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


# All relative paths are anchored to the repository root, not the process cwd.
BASE_DIR = Path(__file__).resolve().parent.parent
_ENV_FILE = BASE_DIR / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    groq_api_key: str | None = None
    database_url: str = "sqlite+aiosqlite:///app.db"
    data_dir: Path = Path("data")
    upload_max_size_mb: int = 500
    # Processing/TTS jobs share this limit so a burst of uploads cannot start
    # several ffmpeg/denoise/Groq pipelines at once.
    max_concurrent_jobs: int = 1
    max_job_attempts: int = 3
    # Groq allows a few audio chunks in parallel; keep 1 when rate limits matter.
    transcription_concurrency: int = 1
    target_mp3_kbps: int = 48
    mp3_passthrough_kbps: int = 196
    target_chunk_mb: int = 22
    chunk_max_minutes: int = 40
    session_cookie_name: str = "session_id"
    session_expire_days: int = 30
    session_cookie_secure: bool = True
    session_cookie_samesite: str = "lax"
    mock_transcription: bool = False
    smart_format: bool = False
    groq_chat_model: str = "openai/gpt-oss-20b"
    whisper_model: str = "whisper-large-v3"
    whisper_prompt: str = "Please transcribe with proper punctuation, sentence breaks, and paragraph breaks."
    # --- Transcription provider (app/services/transcriber.py) ---
    # groq | openrouter. Groq runs on the user's own key; openrouter runs on the
    # shared OPENROUTER_API_KEY below, so login and smart formatting stay on Groq.
    transcription_provider: str = "groq"
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # Nemotron 3.5 Transcribe: 40 languages, up to one hour of audio per request.
    openrouter_transcription_model: str = "nvidia/nemotron-3.5-transcribe"
    # Domain terms (names, jargon) to bias recognition toward. Empty by default:
    # a provider that cannot use keyterms rejects the whole request with HTTP 400.
    openrouter_keyterms: Annotated[list[str], NoDecode] = []
    # --- Noise suppression before transcription (app/services/denoiser.py) ---
    # off | light (stationary noise: hum, hiss) | deep (adaptive, changing noise)
    denoise_level: str = "off"
    # 0.0-1.0: how much of the estimated noise is removed
    denoise_strength: float = 0.8
    # Noise threshold sensitivity: higher = more conservative (protects quiet speech)
    denoise_sensitivity: float = 2.0
    allow_self_registration: bool = True
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_redirect_uri: str = "http://localhost:8000/api/auth/google/callback"
    allowed_emails: str = ""
    groq_validation_timeout: float = 10.0
    login_rate_limit_attempts: int = 10
    login_rate_limit_window_seconds: int = 60
    # Only enable behind a reverse proxy that overwrites X-Forwarded-For / X-Real-IP,
    # otherwise clients can spoof their address and dodge the login rate limit.
    trust_proxy_headers: bool = False
    # --- Text-to-speech (docs/TTS_SPEC.md) ---
    tts_enabled: bool = True
    # Active provider: edge (free, default) | openai | grok (paid ones in phase 4)
    tts_provider: str = "edge"
    # Default voice in "<provider>:<voice>" form
    tts_voice: str = "edge:en-US-GuyNeural"
    tts_chunk_chars: int = 1000
    tts_concurrency: int = 3
    tts_max_chars: int = 200000
    tts_max_file_mb: int = 2
    tts_max_retries: int = 3
    tts_request_interval: float = 0.0
    # Local testing without network: generates sine tones instead of real TTS
    mock_tts: bool = False
    # Server-side keys for the paid providers (used in phase 4)
    openai_api_key: str | None = None
    xai_api_key: str | None = None
    # Reserve providers (used only when TTS_PROVIDER points at them)
    azure_speech_key: str | None = None
    azure_speech_region: str = "westeurope"
    google_tts_api_key: str | None = None
    # OpenAI speech model: gpt-4o-mini-tts is cheaper than the base tts-1
    tts_openai_model: str = "gpt-4o-mini-tts"

    # Telegram archive: finished recordings are copied into a private channel, so the
    # server only keeps a local copy (see AUDIO_RETENTION_DAYS in a later phase).
    telegram_enabled: bool = False
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_api_base: str = "https://api.telegram.org"
    # Telegram hands back at most 20 MiB per getFile, so parts have to stay below that.
    telegram_chunk_mb: int = 19
    # Channels accept roughly 20 messages per minute.
    telegram_send_interval_seconds: float = 3.0
    telegram_timeout: float = 60.0
    telegram_download_timeout: float = 300.0
    telegram_max_retries: int = 3
    # Days local files are kept after the archive is verified. 0 = evict immediately,
    # -1 = never evict (local mode). ``audio_retention_days`` is the deprecated name.
    local_retention_days: int | None = None
    audio_retention_days: int = 14
    # Folder for audio pulled back from the channel, relative to DATA_DIR
    cache_dir: str = ".cache"
    cache_max_mb: int = 2048

    # --- Translation settings (phrase-by-phrase translation of transcripts) ---
    translation_enabled: bool = True
    translation_target_languages: Annotated[list[str], NoDecode] = ["en", "uk", "pt-PT", "es"]
    translation_default_language: str = "uk"
    translation_batch_size: int = 10
    # ~2.7 characters of translation per output token: 2000 characters stay below
    # the per-minute output budget of the free Groq tier.
    translation_batch_chars: int = 2000
    translation_concurrency: int = 2
    # Chat model used for translation; empty means ``groq_chat_model``. A model without
    # the 1000 output-tokens-per-minute cap (for example ``openai/gpt-oss-120b``)
    # translates long transcripts far faster at the cost of the occasional retry.
    translation_model: str = ""
    # Groq reserves ``max_tokens`` against the output budget, so a single request
    # must never ask for more completion tokens than a minute allows.
    translation_max_output_tokens: int = 1000
    # Groq free tier: 8000 tokens in total and 1000 output tokens per minute.
    # 0 disables pacing and leaves only the retries.
    translation_tokens_per_minute: int = 8000
    translation_output_tokens_per_minute: int = 1000
    # One Google AI Studio key shared by every account. When it is set the translation
    # goes to Gemini through the OpenAI-compatible endpoint; without it the app falls
    # back to Groq with the user's own (or the server) Groq key.
    gemini_api_key: str | None = None
    # Flash-lite answers in ~2.5 s per batch, the full flash models think for 10-20 s.
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    # Flash models spend output tokens on thinking, so the answer needs room.
    gemini_max_output_tokens: int = 2400

    @field_validator("openrouter_keyterms", "translation_target_languages", mode="before")
    @classmethod
    def _parse_string_list(cls, value):
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            if text.startswith("["):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            return [part.strip() for part in text.split(",") if part.strip()]
        if isinstance(value, (list, tuple)):
            return [str(item).strip() for item in value if str(item).strip()]
        return value

    @property
    def effective_local_retention_days(self) -> int:
        if self.local_retention_days is not None:
            return self.local_retention_days
        return self.audio_retention_days

    @property
    def data_dir_absolute(self) -> Path:
        path = Path(self.data_dir)
        if not path.is_absolute():
            path = BASE_DIR / path
        return path.resolve()

    @property
    def upload_max_size_bytes(self) -> int:
        return self.upload_max_size_mb * 1024 * 1024


settings = Settings()
