"""Audio-driven scene planner for the katha pipeline.

Input: a list of spoken clauses (each with start, end, text) plus the story text.
Output: a JSON-serializable list of shots, each with start, end, location,
characters, action, emotion, camera and subtitle.

By default a free, local, hand-authored storyboard is used. The interface is
kept ready so an API key can be plugged in later for automatic scene
identification (see ``plan_scenes`` with ``api_key``).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict, field
from typing import List, Dict, Any, Optional


@dataclass
class Scene:
    start: float
    end: float
    location: str
    characters: List[str]
    action: str
    emotion: str
    camera: str
    subtitle: str
    scene_id: str
    props: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


_STORY_BEATS: List[Dict[str, Any]] = [
    {"scene_id": "arrival_ask", "location": "ashram_riverside", "characters": ["seeker", "saint"], "action": "seeker arrives at the ashram and asks the question with folded hands", "emotion": "curious", "camera": "wide", "props": ["river", "hut", "flag", "platform"]},
    {"scene_id": "saint_thinking", "location": "ashram_seat", "characters": ["saint"], "action": "saint closes his eyes and thinks, hand on chin", "emotion": "contemplative", "camera": "close-up", "props": ["diya", "staff"]},
    {"scene_id": "saint_explains", "location": "ashram_seat", "characters": ["saint", "seeker"], "action": "saint explains the answer, hand on chest, seeker listens", "emotion": "wise", "camera": "medium", "props": ["diya"]},
    {"scene_id": "warning_cutaway", "location": "village_path", "characters": ["aggressor", "victim"], "action": "a small vignette shows one figure hurting another, then a red cross", "emotion": "warning", "camera": "medium", "props": ["vignette", "hurt_mark"]},
    {"scene_id": "seeker_reflects", "location": "ashram_riverside", "characters": ["seeker"], "action": "seeker reflects, hand on heart, head bowed", "emotion": "moved", "camera": "medium", "props": ["river"]},
    {"scene_id": "saint_final", "location": "ashram_seat", "characters": ["saint"], "action": "saint gives the final line with an open, blessing hand", "emotion": "blessing", "camera": "close-up", "props": ["diya", "open_hand"]},
    {"scene_id": "resolution_bow", "location": "ashram_riverside", "characters": ["seeker", "saint"], "action": "seeker bows in gratitude, saint blesses, birds fly", "emotion": "peaceful", "camera": "wide", "props": ["river", "birds", "flag"]},
]


def local_storyboard(clauses: List[Dict[str, Any]]) -> List[Scene]:
    n = len(clauses)
    scenes: List[Scene] = []
    for i, beat in enumerate(_STORY_BEATS):
        if i < n:
            c = clauses[i]
        elif n > 0:
            c = clauses[-1]
        else:
            c = {"start": 0.0, "end": 0.0, "text": ""}
        scenes.append(Scene(
            start=float(c.get("start", 0.0)),
            end=float(c.get("end", 0.0)),
            location=beat["location"],
            characters=list(beat["characters"]),
            action=beat["action"],
            emotion=beat["emotion"],
            camera=beat["camera"],
            subtitle=str(c.get("text", "")),
            scene_id=beat["scene_id"],
            props=list(beat["props"]),
        ))
    if n > len(_STORY_BEATS):
        last = _STORY_BEATS[-1]
        for i in range(len(_STORY_BEATS), n):
            c = clauses[i]
            scenes.append(Scene(
                start=float(c.get("start", 0.0)),
                end=float(c.get("end", 0.0)),
                location=last["location"],
                characters=list(last["characters"]),
                action=last["action"],
                emotion=last["emotion"],
                camera=last["camera"],
                subtitle=str(c.get("text", "")),
                scene_id=last["scene_id"],
                props=list(last["props"]),
            ))
    return scenes


def plan_scenes(clauses: List[Dict[str, Any]], story_text: str = "",
                api_key: Optional[str] = None) -> List[Scene]:
    if api_key:
        raise NotImplementedError(
            "API-based scene planning is not enabled yet; use the local planner.")
    return local_storyboard(clauses)


def shot_list_to_json(shots: List[Scene]) -> str:
    return json.dumps([s.to_dict() for s in shots], ensure_ascii=False, indent=2)


def save_shot_list(shots: List[Scene], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(shot_list_to_json(shots))


def load_shot_list(path: str) -> List[Scene]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [Scene(**d) for d in data]
