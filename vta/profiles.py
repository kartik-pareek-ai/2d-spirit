"""Compatibility alias for ``vta.instagram``."""

from .instagram import *  # noqa: F401,F403
from .instagram import (
    MAX_REEL_SECONDS,
    fetch_profile_reels,
    instagram_candidates,
    instagram_seen_key,
    list_instagram_reels,
    list_profile_reels,
    load_backup_links,
    load_profile_links,
    profile_candidates,
    profile_seen_key,
    stable_source_id,
    is_personal_video,
    is_creator_made_video,
)
