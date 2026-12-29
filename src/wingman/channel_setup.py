"""Add channels and connect their accounts, one step at a time."""

from __future__ import annotations

import getpass
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from dotenv import set_key
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from wingman.channels import (
    CHANNELS_DIR,
    Channel,
    channel_folder,
    extra_channels,
    load_channel,
    main_channel,
)
from wingman.db.comment_store import connect_database
from wingman.instagram.client import InstagramClient
from wingman.instagram.sync import client_for
from wingman.youtube.detection import (
    INSTAGRAM_HANDLE_SETTING,
    CreatorChannel,
    fetch_creator_channel,
    get_stored_creator_channel_id,
    record_youtube_sign_in,
    store_creator_channel,
    store_setting,
)
from wingman.youtube.sync import SCOPES, required_env

WEBHOOK_FIELDS = "comments,messages,messaging_postbacks"


def _write_private(path: Path, text: str) -> None:
    """Create a file only its owner can read, even for a moment."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)
    path.chmod(0o600)


def _save_setting(folder: Path, key: str, value: str) -> None:
    settings_file = folder / "channel.env"
    set_key(settings_file, key, value)
    settings_file.chmod(0o600)


def add_channel(
    name: str, slug: str | None = None, directory: str | Path = CHANNELS_DIR
) -> Channel:
    """Create an unconnected channel, starting from the main creator profile."""
    name = " ".join(name.split())
    if not name:
        raise ValueError("Give the channel a name.")
    slug = slug or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    folder = channel_folder(slug, directory)
    if folder.exists():
        raise ValueError(f"A channel already exists in {folder}.")
    Path(directory).mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700)
    profile = Path(main_channel().creator_profile)
    if profile.is_file():
        shutil.copyfile(profile, folder / "creator.md")
    else:
        (folder / "creator.md").write_text(f"# {name}\n", encoding="utf-8")
    # Written last: this file is what makes the folder a channel.
    _write_private(folder / "channel.env", "")
    _save_setting(folder, "WINGMAN_CHANNEL_NAME", name)
    return load_channel(slug, directory)


def _other_channels(channel: Channel, directory: str | Path) -> list[Channel]:
    return [
        other
        for other in (main_channel(), *extra_channels(directory))
        if other.slug != channel.slug
    ]


def youtube_sign_in(port: int, open_browser: bool) -> Any:
    flow = InstalledAppFlow.from_client_secrets_file(
        required_env("YOUTUBE_CLIENT_SECRETS_FILE"), SCOPES
    )
    # Ask every time: Google only hands out a lasting token with fresh consent,
    # and the account chooser is where the right channel is picked.
    return flow.run_local_server(
        port=port,
        open_browser=open_browser,
        prompt="consent select_account",
        authorization_prompt_message="Open this link to sign in:\n{url}",
    )


def connect_youtube(
    channel: Channel,
    credentials: Any,
    directory: str | Path = CHANNELS_DIR,
    youtube: Any | None = None,
) -> CreatorChannel:
    """Save a sign-in, unless it belongs to a channel Wingman already has."""
    if channel.is_main:
        raise ValueError("The main channel is connected through .env.")
    if not credentials.refresh_token:
        raise ValueError("Google did not return a lasting sign-in. Try again.")
    creator = fetch_creator_channel(
        youtube or build("youtube", "v3", credentials=credentials)
    )
    for other in _other_channels(channel, directory):
        if not Path(other.database_path).is_file():
            continue
        with closing(connect_database(other.database_path)) as connection:
            if get_stored_creator_channel_id(connection) == creator.channel_id:
                raise ValueError(
                    f"That sign-in is for {creator.title}, which Wingman already "
                    "has. Sign in again and choose the other channel."
                )
    with closing(connect_database(channel.database_path)) as connection:
        known_id = get_stored_creator_channel_id(connection)
        if known_id and known_id != creator.channel_id:
            raise ValueError(
                f"That sign-in is for {creator.title}, a different channel than "
                f"the one {channel.slug} already holds."
            )
        store_creator_channel(connection, creator)
        record_youtube_sign_in(connection, works=True)
    _write_private(Path(channel.youtube_token_file), credentials.to_json())
    return creator


def connect_instagram(
    channel: Channel,
    token: str,
    directory: str | Path = CHANNELS_DIR,
    client: InstagramClient | None = None,
) -> str:
    """Save an access token and have Instagram push that account's comments."""
    if channel.is_main:
        raise ValueError("The main channel is connected through .env.")
    client = client or InstagramClient(
        token, os.getenv("INSTAGRAM_GRAPH_API_VERSION", "").strip() or "v25.0"
    )
    account = client.authenticated_account()
    # Webhook events name the account by user_id, so that is the one to keep.
    account_id = str(account.get("user_id") or account["id"])
    username = str(account["username"])
    for other in _other_channels(channel, directory):
        if not other.has_instagram:
            continue
        # The main channel's ID is optional in .env, so ask whose token it is.
        other_id = other.instagram_account_id or str(
            client_for(other).authenticated_account().get("user_id")
        )
        if other_id in {account_id, str(account.get("id"))}:
            raise ValueError(f"@{username} is already connected to another channel.")
    if channel.instagram_account_id and channel.instagram_account_id != account_id:
        raise ValueError(
            f"That token is for @{username}, a different account than the one "
            f"{channel.slug} already holds."
        )
    client.post("me/subscribed_apps", subscribed_fields=WEBHOOK_FIELDS)
    with closing(connect_database(channel.database_path)) as connection:
        store_setting(connection, INSTAGRAM_HANDLE_SETTING, f"@{username}".lower())
    folder = channel_folder(channel.slug, directory)
    _save_setting(folder, "INSTAGRAM_ACCOUNT_ID", account_id)
    _save_setting(folder, "INSTAGRAM_ACCESS_TOKEN", token.strip())
    return username


def run_channel_command(args: Any) -> int:
    try:
        if args.channel_action == "list":
            for channel in (main_channel(), *extra_channels()):
                connected = [
                    label
                    for label, ready in (
                        ("YouTube", channel.has_youtube),
                        ("Instagram", channel.has_instagram),
                    )
                    if ready
                ]
                print(f"{channel.slug}: {', '.join(connected) or 'nothing connected'}")
        elif args.channel_action == "add":
            channel = add_channel(args.name, args.slug)
            print(f"Added {channel.name} as {channel.slug}.")
            print(f"Edit its creator profile in {channel.creator_profile}.")
        elif args.channel_action == "connect-youtube":
            channel = load_channel(args.slug)
            if channel.is_main:
                raise ValueError("The main channel is connected through .env.")
            creator = connect_youtube(
                channel, youtube_sign_in(args.port, not args.no_browser)
            )
            print(f"Connected {channel.slug} to {creator.title} on YouTube.")
        else:
            channel = load_channel(args.slug)
            token = (
                getpass.getpass("Instagram access token: ")
                if sys.stdin.isatty()
                else sys.stdin.read()
            ).strip()
            username = connect_instagram(channel, token)
            print(f"Connected {channel.slug} to @{username} on Instagram.")
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"Channel error: {error}", file=sys.stderr)
        return 1
    if args.channel_action != "list":
        print("Restart wingman-web and wingman-webhook to pick up the change.")
    return 0
