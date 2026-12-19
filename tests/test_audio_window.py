import numpy as np
import pytest

from vta.audio_window import choose_window

SR = 500  # small sample rate keeps the tests fast


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SR), dtype=np.float32)


def _add_tone(pcm: np.ndarray, start: float, end: float, amplitude: float = 0.6) -> None:
    i0, i1 = int(start * SR), int(end * SR)
    t = np.arange(i1 - i0, dtype=np.float32) / SR
    pcm[i0:i1] += amplitude * np.sin(2 * np.pi * 220.0 * t)


def test_short_input_is_used_whole():
    window = choose_window(_silence(30.0), SR, 30.0)
    assert window.start == 0.0
    assert window.duration == 30.0


def test_input_at_max_is_used_whole():
    window = choose_window(_silence(55.0), SR, 55.0)
    assert window.start == 0.0
    assert window.duration == 55.0


def test_long_silent_input_falls_back_to_start_and_bounded_length():
    window = choose_window(_silence(120.0), SR, 120.0)
    assert window.start == 0.0
    assert 50.0 <= window.duration <= 55.0
    assert window.end <= 120.0


def test_long_input_picks_window_covering_active_middle():
    pcm = _silence(120.0)
    _add_tone(pcm, 62.0, 72.0)
    window = choose_window(pcm, SR, 120.0)
    assert 50.0 <= window.duration <= 55.0
    assert window.start <= 62.0
    assert window.end >= 72.0
    assert window.end <= 120.0 + 1e-6
    assert window.start > 0.0


def test_active_passage_near_end_is_covered_without_overflow():
    pcm = _silence(120.0)
    _add_tone(pcm, 105.0, 118.0)
    window = choose_window(pcm, SR, 120.0)
    assert window.start <= 105.0
    assert window.end >= 118.0
    assert window.start + window.duration <= 120.0 + 1e-6


def test_active_passage_near_start_is_covered():
    pcm = _silence(120.0)
    _add_tone(pcm, 5.0, 25.0)
    window = choose_window(pcm, SR, 120.0)
    assert window.start == 0.0
    assert window.end >= 25.0


def test_custom_target_is_honoured():
    pcm = _silence(120.0)
    _add_tone(pcm, 80.0, 90.0)
    window = choose_window(pcm, SR, 120.0, target=53.0, minimum=50.0, maximum=55.0)
    assert window.duration == 53.0
    assert window.start <= 80.0
    assert window.end >= 90.0


def test_pcm_shorter_than_probe_duration_is_handled():
    pcm = _silence(52.5)
    window = choose_window(pcm, SR, 120.0)
    assert window.duration <= 52.5
    assert window.end <= 52.5 + 1e-6


def test_window_never_reaches_60_seconds():
    pcm = _silence(120.0)
    _add_tone(pcm, 50.0, 70.0)
    window = choose_window(pcm, SR, 120.0)
    assert window.duration < 60.0


def test_invalid_arguments_raise():
    with pytest.raises(ValueError):
        choose_window(_silence(10.0), SR, 0.0)
    with pytest.raises(ValueError):
        choose_window(_silence(10.0), 0, 10.0)
    with pytest.raises(ValueError):
        choose_window(_silence(120.0), SR, 120.0, target=49.0)
    with pytest.raises(ValueError):
        choose_window(_silence(120.0), SR, 120.0, target=52.0, minimum=50.0, maximum=60.0)
