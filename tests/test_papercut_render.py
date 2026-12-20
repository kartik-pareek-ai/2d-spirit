import os
import tempfile

import numpy as np
from PIL import Image

from vta.katha_timeline import build_plan, shot_at
from vta.papercut_render import render_frame, W, H, render_video


def test_render_frame_nonblank():
    plan = build_plan(duration=10.0)
    shots = plan["shots"]
    for t in (0.5, 2.9, 5.5, 8.5, 9.9):
        shot, lt = shot_at(shots, t)
        img = render_frame(t, shot, lt)
        assert isinstance(img, Image.Image)
        assert img.size == (W, H)
        arr = np.asarray(img)
        # not blank: has variation
        assert arr.std() > 5.0


def test_render_frame_has_multiple_shots_distinct():
    plan = build_plan(duration=10.0)
    shots = plan["shots"]
    imgs = []
    for t in (1.0, 4.0, 7.0, 9.5):
        shot, lt = shot_at(shots, t)
        imgs.append(np.asarray(render_frame(t, shot, lt)))
    # different shots produce different frames
    assert not np.array_equal(imgs[0], imgs[1])


def test_render_video_smoke(tmp_path):
    plan = build_plan(duration=2.0)
    # override duration shots? build_plan 2.0 scales
    out = tmp_path / "out.mp4"
    render_video(plan, None, str(out), fps=6, ffmpeg_bin=os.environ.get("FFMPEG", "ffmpeg"))
    assert out.exists()
    assert out.stat().st_size > 1000
