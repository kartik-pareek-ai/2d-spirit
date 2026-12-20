import pytest

from vta.katha_timeline import (
    DEFAULT_CLAUSES_10S,
    build_plan,
    build_shot_list,
    scale_default_clauses,
    validate_shot_list,
    shot_at,
    camera_at,
    clauses_from_transcript,
    split_clauses_from_audio,
)


def test_default_plan_valid():
    plan = build_plan(duration=10.0)
    assert plan["errors"] == []
    assert len(plan["shots"]) == 4
    assert plan["clauses"][0]["start"] == 0.0
    assert plan["shots"][-1].end == 10.0


def test_shot_coverage_and_validation():
    clauses = list(DEFAULT_CLAUSES_10S)
    shots = build_shot_list(clauses, 10.0)
    errs = validate_shot_list(shots, 10.0)
    assert errs == [], errs
    # coverage
    assert shots[0].start == 0.0
    assert shots[-1].end == 10.0
    for i in range(len(shots) - 1):
        assert abs(shots[i].end - shots[i + 1].start) < 1e-9


def test_shot_at_and_camera():
    plan = build_plan(duration=10.0)
    shots = plan["shots"]
    s, lt = shot_at(shots, 0.5)
    assert s.id == "shot_01"
    focus, z = camera_at(s, lt)
    assert isinstance(focus, tuple) and len(focus) == 2
    assert z >= 1.0
    s2, lt2 = shot_at(shots, 9.5)
    assert s2.id == "shot_04"


def test_scale_default_clauses():
    cs = scale_default_clauses(5.0)
    assert len(cs) == 4
    assert abs(cs[-1].end - 5.0) < 1e-9
    assert cs[0].start == 0.0


def test_clauses_from_transcript():
    tr = [(0.0, 2.0, "hello"), (2.0, 5.0, "world")]
    cs = clauses_from_transcript(tr)
    assert len(cs) == 2
    assert cs[0].text == "hello"
    assert cs[1].end == 5.0


def test_build_plan_with_transcript():
    tr = [(0.0, 3.0, "a"), (3.0, 6.0, "b"), (6.0, 10.0, "c")]
    plan = build_plan(duration=10.0, transcript=tr)
    assert plan["errors"] == []
    assert len(plan["shots"]) == 3
    assert plan["clauses"][1]["text"] == "b"


def test_validate_catches_bad():
    plan = build_plan(duration=10.0)
    shots = plan["shots"]
    # break coverage
    bad = list(shots)
    bad[0].start = 1.0  # mutate (dataclass not frozen) - Shot is regular
    errs = validate_shot_list(bad, 10.0)
    assert len(errs) > 0


def test_split_clauses_no_audio_fallback():
    # non-existent audio -> fallback
    cs = split_clauses_from_audio("/no/such/file.wav", duration_hint=8.0)
    assert len(cs) >= 2
    assert abs(cs[-1].end - 8.0) < 1e-9


def test_parallax_and_poses_present():
    plan = build_plan(duration=10.0)
    for sh in plan["shots"]:
        assert "parallax" in sh.__dict__ if hasattr(sh, "__dict__") else True
        assert sh.parallax
        assert "seeker" in sh.poses
        assert "saint" in sh.poses
        assert sh.effects
        assert sh.transition_in in ("cut", "fade", "wipe")
