from __future__ import annotations

import logging
from pathlib import Path


class AudioPlayer:
    """Best-effort, non-blocking audio playback for scanner notifications."""

    def __init__(
        self,
        audio_paths: dict[str, Path],
        enabled: bool,
        volume: float,
        logger: logging.Logger,
    ) -> None:
        self.logger = logger
        self._sounds = {}
        self._mixer = None

        if not enabled:
            self.logger.info("scanner_audio_disabled")
            return

        try:
            import pygame

            pygame.mixer.init()
            self._mixer = pygame.mixer
        except Exception:
            self.logger.exception("scanner_audio_initialization_failed")
            return

        for name, path in audio_paths.items():
            if not path.is_file():
                self.logger.warning("scanner_audio_file_not_found path=%s", path)
                continue
            try:
                sound = self._mixer.Sound(str(path))
                sound.set_volume(max(0.0, min(1.0, volume)))
                self._sounds[name] = sound
                self.logger.info("scanner_audio_ready path=%s", path)
            except Exception:
                self.logger.exception("scanner_audio_load_failed path=%s", path)

    def play(self, name: str) -> None:
        sound = self._sounds.get(name)
        if sound is None:
            return

        try:
            sound.stop()
            sound.play()
        except Exception:
            self.logger.exception("scanner_audio_playback_failed sound=%s", name)

    def close(self) -> None:
        if self._mixer is None:
            return

        try:
            self._mixer.quit()
        except Exception:
            self.logger.exception("scanner_audio_shutdown_failed")
