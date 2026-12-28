import asyncio
import threading
from gettext import gettext as _

from .stt import STTHandler
from ...handlers import ErrorSeverity, ExtraSettings
from ...utility.download_manager import current_download_task
from ...utility.live_transcription import resample_pcm
from ...utility.pip import install_module


TINYASR_REQUIREMENT = "tinyasr==0.2.0 --only-binary=:all:"
DEFAULT_MODEL = "en-es-it-pt"


class TinyASRHandler(STTHandler):
    """Local speech recognition backed by the prebuilt TinyASR package."""

    key = "tinyasr"
    live_transcription_default = True

    def __init__(self, settings, path):
        super().__init__(settings, path)
        self._model = None
        self._model_signature = None
        self._model_lock = threading.Lock()

    @staticmethod
    def get_extra_requirements() -> list:
        return [TINYASR_REQUIREMENT]

    def supports_live_transcription(self) -> bool:
        return True

    def get_extra_settings(self) -> list:
        settings = super().get_extra_settings()
        try:
            from tinyasr._models import ASSETS, MODEL_IDS, VAD
        except (ImportError, OSError):
            return settings

        model_id = self._selected_model()
        assets = (model_id, VAD)
        missing_size = sum(ASSETS[name]["size"] for name in assets if not self._cached(name))
        installed = missing_size == 0
        settings.extend([
            ExtraSettings.ComboSetting(
                "model",
                _("Model"),
                _("TinyASR model ID. The selected model is downloaded automatically on first use."),
                tuple((name, name) for name in MODEL_IDS),
                DEFAULT_MODEL,
                update_settings=True,
                website="https://github.com/yshalsager/tinyasr-python",
            ),
            ExtraSettings.DownloadSetting(
                model_id, _("TinyASR model: {model}").format(model=model_id),
                _("Ready for offline use. Removing this model also removes it from the TinyASR CLI cache.")
                if installed else _("Download size: {size:.1f} MB, including any missing voice detection data.").format(
                    size=missing_size / 1_000_000
                ),
                installed,
                lambda name: self._manage_model(name, installed),
                lambda name: sum(ASSETS[asset]["size"] for asset in assets if self._cached(asset))
                / sum(ASSETS[asset]["size"] for asset in assets),
            ),
            ExtraSettings.EntrySetting(
                "language",
                _("Language"),
                _(
                    "Optional language code or comma-separated codes from the selected model. "
                    "Leave empty to let the model detect the language."
                ),
                "",
            ),
            ExtraSettings.SpinSetting(
                "threads",
                _("CPU threads"),
                _("Number of CPU threads used by TinyASR"),
                2,
                1,
                64,
            ),
        ])
        return settings

    @staticmethod
    def _cache_path(name):
        # Use the pinned wheel's own cache, including models installed by its CLI.
        from tinyasr._models import ASSETS, user_cache_path

        return user_cache_path("tinyasr") / (ASSETS[name]["sha256"] + ".gz")

    @classmethod
    def _cached(cls, name):
        from tinyasr._models import ASSETS

        try:
            return cls._cache_path(name).stat().st_size == ASSETS[name]["size"]
        except FileNotFoundError:
            return False

    def _manage_model(self, name, remove):
        from tinyasr import _models

        if remove:
            self._cache_path(name).unlink(missing_ok=True)
            if self._model_signature and self._model_signature[0] == name:
                self._model = None
            self.settings_update()
            return

        # The wheel verifies sizes and checksums before publishing each asset.
        task = current_download_task()
        for asset in (_models.VAD, name):
            if task:
                task.update(phase=_("Downloading {name}").format(name=asset))
            _models._cached(asset, offline=False)
        self.settings_update()

    def install(self):
        # TinyASR contains a Rust extension. Requiring a wheel here is
        # intentional: this handler must never invoke a local Rust build.
        result = install_module(TINYASR_REQUIREMENT, self.pip_path)
        if result is None or result.returncode != 0 or not self.is_installed():
            raise RuntimeError(_(
                "TinyASR requires a compatible prebuilt wheel (CPython 3.12 or later, "
                "Linux x86-64 with glibc 2.28+ or macOS 14+ on Apple Silicon)."
            ))
        self.settings_update()

    def is_installed(self) -> bool:
        try:
            from tinyasr import Commit, Model, Partial, StreamLimitError  # noqa: F401
            return True
        except (ImportError, OSError):
            return False

    def _selected_model(self):
        from tinyasr._models import MODEL_IDS

        name = self.get_setting("model", False, DEFAULT_MODEL)
        return name if name in MODEL_IDS else DEFAULT_MODEL

    def _get_language(self):
        language = str(self.get_setting("language", False, "") or "").strip()
        if not language:
            return None
        languages = [part.strip() for part in language.split(",") if part.strip()]
        return languages[0] if len(languages) == 1 else languages

    def _get_threads(self) -> int:
        try:
            threads = int(self.get_setting("threads", False, 2))
        except (TypeError, ValueError):
            threads = 2
        return max(1, min(64, threads))

    def _get_model(self):
        from tinyasr import Model

        model_id = self._selected_model()
        signature = (model_id, self._get_threads())
        with self._model_lock:
            if self._model is None or self._model_signature != signature:
                self._model = Model(model_id, threads=signature[1])
                self._model_signature = signature
                self.settings_update()
            return self._model

    @staticmethod
    def _words_text(words) -> str:
        return "".join(
            (" " if index and not word.join else "") + word.text
            for index, word in enumerate(words)
        )

    @classmethod
    def _consume_events(cls, events, committed, on_partial):
        from tinyasr import Commit, Partial

        for event in events:
            if isinstance(event, Commit):
                committed.extend(event.words)
                draft = ()
            elif isinstance(event, Partial):
                draft = event.open + event.tail
            else:
                # Language events are useful to callers of TinyASR, but do
                # not change the text shown by Newelle.
                continue
            on_partial(cls._words_text([*committed, *draft]))

    async def transcribe_stream(self, chunks, sample_rate, on_partial):
        from tinyasr import StreamLimitError

        model = await asyncio.to_thread(self._get_model)
        language = self._get_language()
        committed = []
        stream = model.stream(language=language)
        try:
            async for data in resample_pcm(chunks, sample_rate, 16000):
                # Each push accepts at most one second of mono PCM16.
                for offset in range(0, len(data), 32000):
                    pcm = data[offset:offset + 32000]
                    try:
                        events = stream.push(pcm)
                    except StreamLimitError:
                        # The five-minute limit rejects the entire last chunk.
                        # Flush the accepted audio, then retry that chunk once.
                        self._consume_events(stream.finish(), committed, on_partial)
                        stream = model.stream(language=language)
                        events = stream.push(pcm)
                    self._consume_events(events, committed, on_partial)

            self._consume_events(stream.finish(), committed, on_partial)
            return self._words_text(committed) or None
        finally:
            stream.close()

    def recognize_file(self, path) -> str | None:
        try:
            result = self._get_model().transcribe(path, language=self._get_language())
            return result.text or None
        except Exception as error:
            self.throw(_("TinyASR recognition error: {error}").format(error=error), ErrorSeverity.ERROR)
            return None
