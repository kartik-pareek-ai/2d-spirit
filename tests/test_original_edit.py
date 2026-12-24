from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from vta.config import REPO_ROOT
from vta.edit import (
    END_SECONDS,
    INTRO_SECONDS,
    apply_original_edit,
    find_devanagari_font,
)
from vta.acquire import SourceItem
from vta.media import probe_media
from vta.upload import build_metadata, instagram_username_from_url, source_hook


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.instagram.com/twistverse.studio/reel/DhGAY7VSBwg/", "twistverse.studio"),
        ("https://instagram.com/twist_verse/reels/DhGAY7VSBwg", "twist_verse"),
        ("https://www.instagram.com/user.name_1/p/ABC123/?igsh=xyz", "user.name_1"),
        ("instagram.com/some_user/reel/CODE/", "some_user"),
        ("https://www.instagram.com/viralprofile/", "viralprofile"),
        ("https://www.instagram.com/reel/DhGAY7VSBwg/", ""),
        ("https://example.com/user/reel/code/", ""),
    ],
)
def test_instagram_username_from_url(url, expected):
    assert instagram_username_from_url(url) == expected


def test_credit_comes_from_reel_link_username_not_shortcode():
    queue = SourceItem(
        key="url:reel",
        kind="queue",
        url="https://www.instagram.com/twistverse.studio/reel/DhGAY7VSBwg/",
        page_url="https://www.instagram.com/twistverse.studio/reel/DhGAY7VSBwg/",
        description="जंगल की रानी 😍\n#anime #story #shorts #reels",
    )
    meta = build_metadata(queue, 20.0)
    assert meta.title == "जंगल की रानी"
    assert "Credit: @twistverse.studio" in meta.caption
    assert "Credit: @DhGAY7VSBwg" not in meta.caption
    assert "Credit: @twistverse.studio" in meta.description
    assert meta.caption.rstrip().endswith("Credit: @twistverse.studio")
    assert meta.caption.splitlines()[0] == "जंगल की रानी"
    assert "#anime #story" in meta.caption
    assert "#shorts" not in meta.caption and "#reels" not in meta.caption
    assert "#shorts #reels" in meta.description
    assert "Anime Style Edit #Shorts" not in meta.title
    assert "Anime Style Edit #Shorts" not in meta.caption


def test_caption_has_hook_then_hashtags_then_blank_line_then_credit():
    backup = SourceItem(
        key="url:backup",
        kind="backup",
        url="https://www.instagram.com/twist_verse/reels/XYZ/",
        page_url="https://www.instagram.com/twist_verse/reels/XYZ/",
        description="🚀 आखिरी मोड़ 😱\n#kahani #anime",
    )
    meta = build_metadata(backup, 15.0)
    assert meta.title == "आखिरी मोड़"
    assert source_hook(backup) == "आखिरी मोड़"
    assert meta.caption == "आखिरी मोड़\n#kahani #anime\n\nCredit: @twist_verse"
    assert "#shorts" not in meta.caption and "#reels" not in meta.caption
    assert meta.caption.endswith("Credit: @twist_verse")


def test_placeholder_title_never_used_for_queue_repost():
    queue = SourceItem(
        key="url:empty",
        kind="queue",
        url="https://example.com/v.mp4",
        page_url="https://example.com/v.mp4",
        title="Video by someone",
        description="Video by someone",
    )
    meta = build_metadata(queue, 10.0)
    assert "Anime Style Edit #Shorts" not in meta.title
    assert "Anime Style Edit #Shorts" not in meta.caption
    assert meta.title == "Anime Short"


def test_original_edit_on_sample_video(settings, tmp_path):
    if not shutil.which(settings.ffmpeg) or not shutil.which(settings.ffprobe):
        pytest.skip("ffmpeg/ffprobe not installed; cannot run original edit test")
    if find_devanagari_font() is None:
        pytest.skip(
            "Devanagari font missing; install fonts-noto-core or set VTA_DEVA_FONT"
        )
    sample = REPO_ROOT / "sample" / "sample.mp4"
    assert sample.exists()
    source_info = probe_media(sample, settings.ffprobe)
    output = tmp_path / "edited.mp4"
    apply_original_edit(
        settings,
        sample,
        output,
        hook="जंगल की रानी",
        timeout=300,
    )
    info = probe_media(output, settings.ffprobe)
    assert info.has_video and info.has_audio
    assert (info.width, info.height) == (720, 1280)
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert info.fps == pytest.approx(30.0, abs=0.5)
    expected = source_info.duration + INTRO_SECONDS + END_SECONDS
    assert info.duration == pytest.approx(expected, abs=0.5)
