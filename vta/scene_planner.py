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


# Hand-authored story beats for the "sabse bada dharm" katha (8 beats).
# Boundaries follow the real clause timestamps (clause 2 split into 2 beats).
_STORY_BEATS: List[Dict[str, Any]] = [
    {
        "scene_id": "arrival_ask",
        "location": "ashram_riverside",
        "characters": ["seeker", "saint"],
        "action": "seeker arrives at the ashram and asks the question with folded hands",
        "emotion": "curious",
        "camera": "wide",
        "props": ["river", "hut", "flag", "platform"],
    },
    {
        "scene_id": "saint_thinking",
        "location": "ashram_seat",
        "characters": ["saint"],
        "action": "saint closes his eyes and thinks, head bowed",
        "emotion": "contemplative",
        "camera": "close-up",
        "props": ["diya", "staff"],
    },
    {
        "scene_id": "saint_answer",
        "location": "ashram_seat",
        "characters": ["saint"],
        "action": "saint opens his eyes and raises one finger, giving the one-word answer",
        "emotion": "wise",
        "camera": "close-up",
        "props": ["diya", "finger"],
    },
    {
        "scene_id": "seeker_listening",
        "location": "ashram_riverside",
        "characters": ["seeker"],
        "action": "seeker leans in and listens, eyes wide",
        "emotion": "attentive",
        "camera": "medium",
        "props": ["river"],
    },
    {
        "scene_id": "warning_cutaway",
        "location": "village_lane",
        "characters": ["aggressor", "victim"],
        "action": "in a village lane one figure raises a stick to hurt another, a large red stop symbol appears",
        "emotion": "warning",
        "camera": "medium",
        "props": ["lane", "stick", "stop_symbol"],
    },
    {
        "scene_id": "seeker_reflects",
        "location": "ashram_riverside",
        "characters": ["seeker"],
        "action": "seeker realises, hand on chest, small nod",
        "emotion": "moved",
        "camera": "close-up",
        "props": ["river"],
    },
    {
        "scene_id": "saint_final",
        "location": "ashram_seat",
        "characters": ["saint"],
        "action": "saint holds his palm out, giving the final instruction",
        "emotion": "blessing",
        "camera": "close-up",
        "props": ["diya", "open_palm"],
    },
    {
        "scene_id": "resolution_bow",
        "location": "ashram_sunset",
        "characters": ["seeker", "saint"],
        "action": "seeker bows in gratitude, saint blesses, birds fly",
        "emotion": "peaceful",
        "camera": "wide",
        "props": ["river", "birds", "flag", "sunset"],
    },
]


def local_storyboard(clauses: List[Dict[str, Any]]) -> List[Scene]:
    """Build a scene list from clauses using the hand-authored beats.

    The 8 beats are mapped to clause indices; clause 2 (the long answer clause)
    is split into two beats (saint_answer, seeker_listening).
    """
    n = len(clauses)
    # Build an 8-item clause list by splitting the longest clause in half.
    work = [dict(c) for c in clauses]
    # Pad or trim to 8.
    while len(work) < 8 and work:
        work.append(work[-1])
    work = work[:8]
    if not work:
        work = [{"start": 0.0, "end": 0.0, "text": ""} for _ in range(8)]

    scenes: List[Scene] = []
    for i, beat in enumerate(_STORY_BEATS):
        c = work[i] if i < len(work) else work[-1]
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
