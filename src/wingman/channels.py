"""The channels Wingman looks after, each with its own data and credentials.

The main channel is configured by .env in the project root. Every other channel
has a folder, channels/<slug>/, holding its database, YouTube token, creator
profile and a channel.env with its name and Instagram access. Only keys that
belong to the whole installation, such as the OpenAI key, are shared.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

CHANNELS_DIR = "channels"
MAIN_SLUG = "main"
SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@dataclass(frozen=True)
class Channel:
    slug: str
    name: str
    database_path: str
    creator_profile: str
    youtube_token_file: str
    instagram_access_token: str = field(default="", repr=False)
    instagram_account_id: str = ""

    @property
    def is_main(self) -> bool:
        return self.slug == MAIN_SLUG

    @property
    def url_prefix(self) -> str:
        return "" if self.is_main else f"/channels/{self.slug}"

    @property
    def has_youtube(self) -> bool:
        return Path(self.youtube_token_file).is_file()

    @property
    def has_instagram(self) -> bool:
        return bool(self.instagram_access_token)


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


def main_channel() -> Channel:
    return Channel(
        slug=MAIN_SLUG,
        name=_env("WINGMAN_CHANNEL_NAME"),
        database_path=_env("DATABASE_PATH", "comments.db"),
        creator_profile=_env("CREATOR_CONTEXT_FILE", "creator.md"),
        youtube_token_file=_env("YOUTUBE_TOKEN_FILE", "token.json"),
        instagram_access_token=_env("INSTAGRAM_ACCESS_TOKEN"),
        instagram_account_id=_env("INSTAGRAM_ACCOUNT_ID") or _env("INSTAGRAM_USER_ID"),
    )


def channel_folder(slug: str, directory: str | Path = CHANNELS_DIR) -> Path:
    if not SLUG.fullmatch(slug) or slug == MAIN_SLUG:
        raise ValueError(f"Not a valid channel name for a folder: {slug!r}")
    return Path(directory) / slug


def load_channel(slug: str, directory: str | Path = CHANNELS_DIR) -> Channel:
    """Read a channel's own settings; it never falls back to the main account."""
    if slug == MAIN_SLUG:
        return main_channel()
    folder = channel_folder(slug, directory)
    settings_file = folder / "channel.env"
    if not settings_file.is_file():
        raise ValueError(f"Unknown channel: {slug}")
    values = {
        key: (value or "").strip()
        for key, value in dotenv_values(settings_file, interpolate=False).items()
    }
    return Channel(
        slug=slug,
        name=values.get("WINGMAN_CHANNEL_NAME", ""),
        database_path=str(folder / "comments.db"),
        creator_profile=str(folder / "creator.md"),
        youtube_token_file=str(folder / "token.json"),
        instagram_access_token=values.get("INSTAGRAM_ACCESS_TOKEN", ""),
        instagram_account_id=values.get("INSTAGRAM_ACCOUNT_ID", ""),
    )


def extra_channels(directory: str | Path = CHANNELS_DIR) -> list[Channel]:
    """Every channel besides the main one, in a stable order."""
    return [
        load_channel(settings_file.parent.name, directory)
        for settings_file in sorted(Path(directory).glob("*/channel.env"))
        if SLUG.fullmatch(settings_file.parent.name)
        and settings_file.parent.name != MAIN_SLUG
    ]
