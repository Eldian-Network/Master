"""Music Help Module (streaming handled by external music worker)."""
from __future__ import annotations

COMMANDS = [
    ("play", "Play a song in the voice chat"),
    ("skip", "Skip the current track"),
    ("end", "Stop and end the music stream"),
    ("autoplay", "Continuously play recommended songs"),
]

HELP_TXT = (
    "<b>🎵 Music Player</b>\n\n"
    "Stream high-quality music directly in your group's voice chat.\n\n"
    "<b>Commands:</b>\n"
    "• <code>/play</code> — play music in the voice chat.\n"
    "• <code>/skip</code> — skip the current track.\n"
    "• <code>/end</code> — end the stream.\n"
    "• <code>/autoplay</code> — continuously play songs."
)


def register(app):
    """Help-only module: actual music streaming runs in a separate repository."""
    pass
