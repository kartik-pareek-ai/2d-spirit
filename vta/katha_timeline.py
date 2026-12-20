"""Timeline / shot planner for the Moksh paper-cutout katha pipeline.

This module is pure (no I/O, no rendering). It turns a katha audio duration into
a list of :class:`Shot` objects, each with camera path, parallax layers,
joint-based character pose keyframes, transitions and effects. It also splits
an audio file into clauses/beats using silence/energy when ffmpeg is available.
"""

from __future__ import annotations

import subprocess
import wave
import struct
import math
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

try:
    from vta.scene_planner import plan_scenes as _plan_scenes
except Exception:
    try:
        from scene_planner import plan_scenes as _plan_scenes
    except Exception:
        _plan_scenes = None


@dataclass(frozen=True)
class Clause:
    index: int
    start: float
    end: float
    text: str = ""

    @property
    def duration(self) -> float:
        return self.end - self.start


# Default clause plan for the 10 s katha audio (Rajjan Pandey, "sabse bada dharm").
DEFAULT_CLAUSES_10S: List[Clause] = [
    Clause(0, 0.0, 2.8, "कोई पूछे सबसे बड़ा धर्म क्या है?"),
    Clause(1, 2.8, 5.2, "उसका एक शब्दों में उत्तर है:"),
    Clause(2, 5.2, 8.0, "जो बात खुद को बुरी लगे,"),
    Clause(3, 8.0, 10.0, "वो दूसरों के साथ मत करो."),
]


@dataclass
class Shot:
    id: str
    index: int
    start: float
    end: float
    clause_index: int
    transition_in: str
    transition_out: str
    camera: Dict[str, Any]
    layers: List[str]
    parallax: Dict[str, float]
    poses: Dict[str, Any]
    effects: List[str]
    audio_clause: str = ""
    scene: str = ""

    @property
    def duration(self) -> float:
        return self.end - self.start


# Camera presets per shot (focus x/y, zoom start/end). Ported from render_katha2.mjs
# shotState, extended with parallax + transitions.
CAMERA_PRESETS: List[Dict[str, Any]] = [
    {"focus": (540, 1180), "z0": 1.00, "z1": 1.05},
    {"focus": (620, 1380), "z0": 2.20, "z1": 2.40},
    {"focus": (620, 1400), "z0": 2.00, "z1": 2.20},
    {"focus": (300, 1500), "z0": 1.60, "z1": 1.70},
    {"focus": (540, 1200), "z0": 1.00, "z1": 1.00},
    {"focus": (300, 1480), "z0": 2.00, "z1": 2.20},
    {"focus": (620, 1400), "z0": 2.00, "z1": 2.20},
    {"focus": (540, 1180), "z0": 1.00, "z1": 1.05},
]

POSE_PRESETS: List[Dict[str, Any]] = [
    {
        "seeker": {"headTilt": -0.05, "bobAmp": 2.0, "blink": True, "nod": 0.0},
        "saint": {"armR": 0.55, "armL": 0.72, "headTilt": 0.03, "nodAmp": 2.0,
                  "blink": True, "finger": False, "heart": False, "open": False},
        "empathy": False,
    },
    {
        "seeker": {"headTilt": -0.08, "bobAmp": 2.0, "blink": True, "nod": 0.0},
        "saint": {"armR": 0.55, "armL": 0.72, "headTilt": 0.05, "nodAmp": 1.0,
                  "blink": True, "finger": False, "heart": False, "open": False,
                  "nodEase": 6.0},
        "empathy": False,
    },
    {
        "seeker": {"headTilt": 0.03, "bobAmp": 1.5, "blink": True, "nod": 0.0,
                   "nodEase": 3.0},
        "saint": {"armR": 0.55, "armL": 0.72, "headTilt": -0.02, "nodAmp": 2.0,
                  "blink": False, "finger": True, "heart": True, "open": True,
                  "armRaise": True},
        "empathy": True,
    },
    {
        "seeker": {"headTilt": 0.04, "bobAmp": 1.5, "blink": True, "nod": 5.0,
                   "nodEase": 4.0},
        "saint": {"armR": -1.15, "armL": 0.72, "headTilt": 0.03, "nodAmp": 2.0,
                  "blink": True, "finger": False, "heart": False, "open": True},
        "empathy": False,
    },
]

TRANSITIONS: List[str] = ["cut", "fade", "wipe", "fade"]

EFFECTS_BASE: List[str] = ["diya_flicker", "birds", "river_shimmer", "grain", "vignette"]
EFFECTS_SHOT2: List[str] = EFFECTS_BASE + ["empathy_bubble", "heart_pop"]
EFFECTS_SHOT3: List[str] = EFFECTS_BASE + ["open_hand", "nod"]


def _ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def split_clauses_from_audio(
    audio_path: str,
    duration_hint: float = 10.0,
    ffmpeg_bin: str = "ffmpeg",
    silence_threshold_db: float = -38.0,
    min_silence: float = 0.25,
    frame_ms: int = 100,
    transcript: Optional[List[Tuple[float, float, str]]] = None,
) -> List[Clause]:
    if transcript:
        return clauses_from_transcript(transcript)
    """Split an audio file into clauses using silence/energy.

    Returns a list of Clause objects. Falls back to a scaled default plan if
    detection fails or yields fewer than 2 segments.
    """
    try:
        import tempfile, os
        fd, wav = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        # Convert to mono 16k WAV, trimmed to duration_hint.
        cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
               "-i", audio_path, "-t", str(duration_hint),
               "-ac", "1", "-ar", "16000", "-f", "wav", wav]
        subprocess.run(cmd, check=True, timeout=120)
        with wave.open(wav, "rb") as w:
            n = w.getnframes()
            sr = w.getframerate()
            raw = w.readframes(n)
        try:
            os.remove(wav)
        except OSError:
            pass
        samples = struct.unpack("<%dh" % (len(raw) // 2), raw)
        frame_size = int(sr * frame_ms / 1000)
        energies = []
        for i in range(0, len(samples), frame_size):
            chunk = samples[i:i + frame_size]
            if not chunk:
                break
            rms = math.sqrt(sum(s * s for s in chunk) / len(chunk))
            db = 20 * math.log10(rms / 32768.0 + 1e-9)
            energies.append(db)
        # Find silence frames.
        silent = [e < silence_threshold_db for e in energies]
        # Segment into non-silent runs.
        segments: List[Tuple[int, int]] = []
        i = 0
        nframes = len(energies)
        while i < nframes:
            if not silent[i]:
                j = i
                while j < nframes and not silent[j]:
                    j += 1
                if (j - i) * frame_ms / 1000.0 >= 0.4:
                    segments.append((i, j))
                i = j
            else:
                i += 1
        if len(segments) < 2:
            raise ValueError("too few segments")
        # Convert to clauses, merging very short gaps.
        clauses: List[Clause] = []
        for idx, (a, b) in enumerate(segments):
            start = a * frame_ms / 1000.0
            end = b * frame_ms / 1000.0
            # extend end to next segment start or duration
            if idx + 1 < len(segments):
                nxt = segments[idx + 1][0] * frame_ms / 1000.0
                end = min(duration_hint, (start + end) / 2 + 0) if False else end
                # give clause the gap up to next speech start
                end = min(duration_hint, nxt)
            else:
                end = duration_hint
            if end - start < 0.3:
                continue
            clauses.append(Clause(idx, round(start, 3), round(end, 3), ""))
        if len(clauses) < 2:
            raise ValueError("too few clauses")
        # Renumber and trim to duration.
        out = []
        for idx, c in enumerate(clauses):
            s = max(0.0, c.start)
            e = min(duration_hint, c.end)
            if e - s >= 0.3:
                out.append(Clause(idx, s, e, c.text))
        if len(out) < 2:
            raise ValueError("too few clauses")
        return out
    except Exception:
        # Fallback: scale default plan to duration_hint.
        return scale_default_clauses(duration_hint)


def clauses_from_transcript(transcript: List[Tuple[float, float, str]]) -> List[Clause]:
    """Build clauses from an ASR transcript: list of (start, end, text)."""
    out = []
    for idx, (s, e, text) in enumerate(transcript):
        if e <= s:
            continue
        out.append(Clause(idx, round(float(s), 3), round(float(e), 3), str(text)))
    return out


def scale_default_clauses(duration: float) -> List[Clause]:
    """Scale the default 10 s clause plan to a new duration."""
    if duration <= 0:
        return []
    scale = duration / 10.0
    out = []
    for c in DEFAULT_CLAUSES_10S:
        s = c.start * scale
        e = c.end * scale
        if e > duration:
            e = duration
        out.append(Clause(c.index, round(s, 3), round(e, 3), c.text))
    # Fix last end.
    if out:
        out[-1] = Clause(out[-1].index, out[-1].start, duration, out[-1].text)
    return out


def build_shot_list(clauses: List[Clause], duration: float,
                    scenes: Optional[List[Any]] = None) -> List[Shot]:
    """Build a multi-shot plan from clauses."""
    if not clauses:
        clauses = scale_default_clauses(duration if duration > 0 else 10.0)
    shots: List[Shot] = []
    n = len(clauses)
    # Empathy/thought-bubble shot: the clause that talks about hurting others,
    # else the middle shot. Open-hand shot: the final clause.
    empathy_idx = -1
    for i, cl in enumerate(clauses):
        if "बुरी" in cl.text or "खुद" in cl.text:
            empathy_idx = i
            break
    if empathy_idx < 0 and n > 2:
        empathy_idx = min(2, n - 2)
    open_idx = n - 1
    for idx, cl in enumerate(clauses):
        preset_i = idx if idx < len(CAMERA_PRESETS) else (idx % len(CAMERA_PRESETS))
        cam = CAMERA_PRESETS[preset_i]
        pose_i = idx % len(POSE_PRESETS)
        if idx == empathy_idx:
            pose_i = 2
        elif idx == open_idx:
            pose_i = 3
        pose = POSE_PRESETS[pose_i]
        trans_in = TRANSITIONS[idx % len(TRANSITIONS)] if idx > 0 else "cut"
        trans_out = "cut"
        if idx == n - 1:
            trans_out = "fade"
        effects = list(EFFECTS_BASE)
        if idx == empathy_idx:
            effects = list(EFFECTS_SHOT2)
        if idx == open_idx:
            effects = list(EFFECTS_SHOT3)
        shot = Shot(
            id=f"shot_{idx + 1:02d}",
            index=idx,
            start=cl.start,
            end=cl.end,
            clause_index=cl.index,
            transition_in=trans_in,
            transition_out=trans_out,
            camera={
                "focus": list(cam["focus"]),
                "z0": cam["z0"],
                "z1": cam["z1"],
            },
            layers=["background", "midground", "characters", "foreground", "overlay"],
            parallax={
                "background": 0.35,
                "midground": 0.65,
                "characters": 1.00,
                "foreground": 1.15,
                "overlay": 1.00,
            },
            poses={
                "seeker": dict(pose["seeker"]),
                "saint": dict(pose["saint"]),
                "empathy": bool(pose["empathy"]),
            },
            effects=effects,
            audio_clause=cl.text,
            scene=(scenes[idx].scene_id if (scenes and idx < len(scenes)) else ""),
        )
        shots.append(shot)
    # Ensure coverage of full duration: extend last shot if needed.
    if shots and shots[-1].end < duration - 1e-9:
        last = shots[-1]
        shots[-1] = Shot(
            id=last.id, index=last.index, start=last.start, end=duration,
            clause_index=last.clause_index, transition_in=last.transition_in,
            transition_out=last.transition_out, camera=last.camera, layers=last.layers,
            parallax=last.parallax, poses=last.poses, effects=last.effects,
            audio_clause=last.audio_clause, scene=last.scene,
        )
    return shots


def validate_shot_list(shots: List[Shot], duration: float) -> List[str]:
    """Return a list of validation errors (empty == valid)."""
    errors: List[str] = []
    if not shots:
        errors.append("empty shot list")
        return errors
    # coverage
    if abs(shots[0].start - 0.0) > 1e-6:
        errors.append("first shot does not start at 0")
    if abs(shots[-1].end - duration) > 1e-6:
        errors.append(f"last shot end {shots[-1].end} != duration {duration}")
    for i in range(len(shots) - 1):
        if abs(shots[i].end - shots[i + 1].start) > 1e-6:
            errors.append(f"gap/overlap between shot {i} and {i + 1}")
    for s in shots:
        if s.duration <= 0:
            errors.append(f"shot {s.id} has non-positive duration")
        if "focus" not in s.camera or "z0" not in s.camera or "z1" not in s.camera:
            errors.append(f"shot {s.id} missing camera keys")
        if not s.layers:
            errors.append(f"shot {s.id} has no layers")
        if "seeker" not in s.poses or "saint" not in s.poses:
            errors.append(f"shot {s.id} missing character poses")
    # each shot must have a distinct story beat (only when scenes are used)
    scenes = [s.scene for s in shots]
    if any(scenes):
        if any(not sc for sc in scenes):
            errors.append("a shot is missing its scene/story beat")
        if len(set(scenes)) != len(scenes):
            errors.append("shots reuse the same story beat")
    # final shot must include both characters
    if shots and ("seeker" not in shots[-1].poses or "saint" not in shots[-1].poses):
        errors.append("final shot does not include both characters")
    return errors


def shot_at(shots: List[Shot], t: float) -> Tuple[Shot, float]:
    """Return (shot, local_time) for a global time t."""
    for s in shots:
        if s.start <= t < s.end or (t >= s.end and s is shots[-1]):
            lt = (t - s.start) / s.duration if s.duration > 0 else 0.0
            return s, max(0.0, min(1.0, lt))
    return shots[-1], 1.0


def camera_at(shot: Shot, local_t: float) -> Tuple[Tuple[float, float], float]:
    """Return (focus, zoom) interpolated for a shot."""
    e = _ease(local_t)
    cam = shot.camera
    z = cam["z0"] + (cam["z1"] - cam["z0"]) * e
    focus = (float(cam["focus"][0]), float(cam["focus"][1]))
    return focus, z


def build_plan(duration: float = 10.0, audio_path: Optional[str] = None,
               ffmpeg_bin: str = "ffmpeg",
               transcript: Optional[List[Tuple[float, float, str]]] = None) -> Dict[str, Any]:
    """High-level: clauses -> shots -> validated plan dict."""
    shot_clauses: List[Clause]
    subtitle_cues: List[Clause]
    if transcript:
        shot_clauses = clauses_from_transcript(transcript)
        subtitle_cues = list(shot_clauses)
    elif audio_path:
        try:
            shot_clauses = split_clauses_from_audio(
                audio_path, duration_hint=duration, ffmpeg_bin=ffmpeg_bin,
                silence_threshold_db=-28.0, min_silence=0.15)
        except Exception:
            shot_clauses = scale_default_clauses(duration if duration > 0 else 10.0)
        # Subtitle cues: prefer scaled default katha text, assigned by nearest cue.
        base_cues = scale_default_clauses(duration if duration > 0 else 10.0)
        # If durations align with 10s default, keep original text.
        if abs(duration - 10.0) < 1e-9:
            base_cues = list(DEFAULT_CLAUSES_10S)
        # assign text to shot clauses by midpoint
        assigned: List[Clause] = []
        for c in shot_clauses:
            mid = (c.start + c.end) / 2.0
            text = ""
            for bc in base_cues:
                if bc.start <= mid < bc.end or (mid >= base_cues[-1].start and bc is base_cues[-1]):
                    text = bc.text
                    break
            if not text and base_cues:
                # nearest
                nearest = min(base_cues, key=lambda b: abs(((b.start+b.end)/2.0) - mid))
                text = nearest.text
            assigned.append(Clause(c.index, c.start, c.end, text))
        shot_clauses = assigned if assigned else shot_clauses
        subtitle_cues = shot_clauses
    else:
        if abs(duration - 10.0) < 1e-9:
            shot_clauses = list(DEFAULT_CLAUSES_10S)
        else:
            shot_clauses = scale_default_clauses(duration if duration > 0 else 10.0)
        subtitle_cues = list(shot_clauses)
    if not shot_clauses:
        shot_clauses = scale_default_clauses(duration if duration > 0 else 10.0)
        subtitle_cues = list(shot_clauses)
    if duration <= 0:
        shot_clauses = list(DEFAULT_CLAUSES_10S)
        subtitle_cues = list(shot_clauses)
    # Split the long answer clause into two so we have 8 shots/beats.
    if len(shot_clauses) == 7:
        c2 = shot_clauses[2]
        if c2.end - c2.start >= 1.0:
            mid = round((c2.start + c2.end) / 2.0, 3)
            left = Clause(c2.index, c2.start, mid, c2.text)
            right = Clause(c2.index, mid, c2.end, c2.text)
            shot_clauses = list(shot_clauses[:2]) + [left, right] + list(shot_clauses[3:])
            subtitle_cues = shot_clauses
    _clause_dicts = [c.__dict__ for c in shot_clauses]
    _scenes = None
    if _plan_scenes is not None:
        try:
            _scenes = _plan_scenes(_clause_dicts, "")
        except Exception:
            _scenes = None
    shots = build_shot_list(shot_clauses, duration, scenes=_scenes)
    errors = validate_shot_list(shots, duration)
    return {
        "duration": duration,
        "fps": 30,
        "clauses": [c.__dict__ for c in shot_clauses],
        "subtitles": [c.__dict__ for c in subtitle_cues],
        "shots": shots,
        "scenes": [s.to_dict() if hasattr(s, "to_dict") else s for s in (_scenes or [])],
        "errors": errors,
    }
