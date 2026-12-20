import hashlib
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from vta import animate
from vta.animate import (
    DEFAULT_STYLE,
    STYLES,
    AnimationAttempt,
    ModelDownloadError,
    STYLE_ORDER,
    ensure_model,
    normalize_animation_size,
    pick_style_order,
    plan_animation_attempts,
)
from vta.config import Settings


def test_pick_style_order_prefers_requested_style():
    assert pick_style_order("hayao")[0] == "hayao"
    assert pick_style_order("Shinkai")[0] == "shinkai"
    assert pick_style_order("jp_face")[0] == "jp_face"
    order = pick_style_order("hayao")
    assert order == ["hayao", "shinkai", "jp_face"]


def test_cartoon_style_retries_only_cartoon_model():
    assert pick_style_order("cartoon") == ["cartoon"]
    plan = plan_animation_attempts("cartoon", Settings(style="cartoon"))
    assert [item.style for item in plan] == ["cartoon", "cartoon", "cartoon"]
    assert [(item.width, item.height) for item in plan] == [(256, 448), (256, 448), (256, 448)]


def test_pick_style_order_unknown_or_empty_falls_back_to_default():
    assert pick_style_order("") == pick_style_order("cartoon")
    assert pick_style_order("does-not-exist")[0] == DEFAULT_STYLE


def test_pick_style_order_auto_rotates_daily():
    firsts = {pick_style_order("auto", date(2026, 1, 1) + __import__("datetime").timedelta(days=i))[0] for i in range(3)}
    assert firsts == set(STYLE_ORDER)
    assert pick_style_order("auto")[0] in STYLE_ORDER


def test_plan_animation_attempts_uses_lower_res_then_other_style():
    settings = Settings(style="hayao", animation_attempts=3)
    plan = plan_animation_attempts("hayao", settings)
    assert plan == [
        AnimationAttempt("hayao", 720, 1280),
        AnimationAttempt("hayao", 576, 1024),
        AnimationAttempt("shinkai", 448, 768),
    ]
    for attempt in plan:
        assert attempt.width % 16 == 0 and attempt.height % 16 == 0


def test_plan_animation_attempts_third_style_for_jp_face():
    plan = plan_animation_attempts("jp_face", Settings(style="jp_face"))
    assert [a.style for a in plan] == ["jp_face", "jp_face", "hayao"]


def test_plan_animation_attempts_respects_retry_count():
    settings = Settings(animation_attempts=1)
    assert len(plan_animation_attempts("hayao", settings)) == 1
    settings = Settings(animation_attempts=2)
    assert [a.width for a in plan_animation_attempts("hayao", settings)] == [720, 576]


def test_plan_animation_attempts_auto_style_is_stable_for_given_day():
    plan_a = plan_animation_attempts("auto", Settings(style="auto"), date(2026, 12, 19))
    plan_b = plan_animation_attempts("auto", Settings(style="auto"), date(2026, 12, 19))
    assert plan_a == plan_b
    assert plan_a[0].style == pick_style_order("auto", date(2026, 12, 19))[0]


def test_normalize_animation_size_rounds_down_to_multiple_of_16():
    assert normalize_animation_size(540, 960) == (528, 960)
    assert normalize_animation_size(720, 1280) == (720, 1280)
    assert normalize_animation_size(10, 10) == (16, 16)


class FakeHttpResponse:
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=65536):
        yield from self._chunks

    def close(self):
        self.closed = True


class FakeHttp:
    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1
        return FakeHttpResponse(self.chunks)


def test_ensure_model_uses_cached_file_with_matching_checksum(tmp_path: Path, monkeypatch):
    payload = b"fake onnx payload"
    monkeypatch.setitem(
        STYLES,
        "hayao",
        replace(STYLES["hayao"], filename="fake.onnx", sha256=hashlib.sha256(payload).hexdigest()),
    )
    models = tmp_path / "models"
    models.mkdir()
    (models / "fake.onnx").write_bytes(payload)
    settings = Settings(models_dir=models)
    http = FakeHttp([b"should not be used"])

    path = ensure_model("hayao", settings, http=http)
    assert path == models / "fake.onnx"
    assert http.calls == 0


def test_ensure_model_redownloads_on_checksum_mismatch(tmp_path: Path, monkeypatch):
    payload = b"good onnx payload"
    monkeypatch.setitem(
        STYLES,
        "hayao",
        replace(STYLES["hayao"], filename="fake.onnx", sha256=hashlib.sha256(payload).hexdigest()),
    )
    models = tmp_path / "models"
    models.mkdir()
    (models / "fake.onnx").write_bytes(b"corrupt old cache")
    settings = Settings(models_dir=models)
    http = FakeHttp([payload[:5], payload[5:]])

    path = ensure_model("hayao", settings, http=http)
    assert path.read_bytes() == payload
    assert http.calls == 1
    assert not (models / "fake.onnx.part").exists()


def test_ensure_model_rejects_bad_checksum(tmp_path: Path, monkeypatch):
    monkeypatch.setitem(
        STYLES,
        "hayao",
        replace(STYLES["hayao"], filename="fake.onnx", sha256="0" * 64),
    )
    models = tmp_path / "models"
    settings = Settings(models_dir=models)
    http = FakeHttp([b"wrong bytes"])
    with pytest.raises(ModelDownloadError, match="checksum mismatch"):
        ensure_model("hayao", settings, http=http, retries=1)
    assert not (models / "fake.onnx").exists()
    assert not (models / "fake.onnx.part").exists()


def test_ensure_model_unknown_style_raises(tmp_path: Path):
    with pytest.raises(ModelDownloadError, match="unknown"):
        ensure_model("nope", Settings(models_dir=tmp_path))


def test_real_models_are_listed_with_https_urls_and_sha256():
    assert STYLES["cartoon"].sha256 == "68fb08fa85f073627efc3148c0653aaf60ca86ba172a7c5586bd271dad47f422"
    for key, spec in STYLES.items():
        assert spec.key == key
        assert spec.url.startswith("https://")
        assert spec.filename.endswith(".onnx")
        assert len(spec.sha256) == 64
        int(spec.sha256, 16)
