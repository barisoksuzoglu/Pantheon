"""Typed contracts between stages ("agents"). Every hand-off is one of these, serialised to JSON."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


# ---------- ORION ----------

class Technique(BaseModel):
    name: str
    confidence: float = Field(description="0-1")
    evidence: str


class ClipFeatures(BaseModel):
    notes_per_s: float
    peak_notes_per_s: float
    pitch_span_st: float
    median_note: Optional[str]
    voiced_ratio: float
    bends: int
    vibrato_notes: int
    pinch_harmonics: int = 0
    rakes: int = 0
    held_notes: int
    loudness_db: float
    dynamic_range_db: float
    climax: float
    motion: float
    sharpness: float
    brightness: float
    silence_ratio: float


class OrionClip(BaseModel):
    clip_id: str
    candidate_id: str
    file: str
    start_s: float
    end_s: float
    duration_s: float
    title: str
    description: str
    techniques: list[Technique]
    score: int
    why_selected: str
    features: ClipFeatures
    keyframes: list[str] = []
    qc: dict = {}


class RejectedCandidate(BaseModel):
    candidate_id: str
    start_s: float
    end_s: float
    reason: str
    duplicate_of: Optional[str] = None


class OrionOutput(BaseModel):
    """Contract consumed by VULCAN."""
    job_id: str
    source: dict
    selector: Literal["claude", "heuristic", "manual"]   # manual = ORION switched off (pass-through)
    selector_model: Optional[str] = None
    overall_assessment: str
    clips: list[OrionClip]
    rejected: list[RejectedCandidate]
    warnings: list[str] = []


# ---------- Schema Claude must answer in (kept simple: no numeric constraints; validated after) ----------

class LLMTechnique(BaseModel):
    name: str
    confidence: float
    evidence: str


class LLMClipDecision(BaseModel):
    candidate_id: str
    decision: Literal["select", "reject"]
    start_s: float
    end_s: float
    title: str
    description: str
    techniques: list[LLMTechnique]
    score: int
    reasoning: str
    duplicate_of: Optional[str]


class LLMSelection(BaseModel):
    overall_assessment: str
    decisions: list[LLMClipDecision]


# ---------- VULCAN → MERLIN ----------

class VulcanClip(BaseModel):
    clip_id: str
    file: str                       # finished 9:16 master, relative to the job folder
    source_file: str                # ORION mezzanine it was made from
    start_s: float                  # position in the original recording
    end_s: float
    duration_s: float
    title: str
    audio: dict                     # before/after measurements, filter chain, decisions
    video: dict                     # framing, exposure, frame rate, filter graph, decisions
    qc: dict
    warnings: list[str] = []


class VulcanOutput(BaseModel):
    """Contract consumed by MERLIN."""
    job_id: str
    settings: dict
    clips: list[VulcanClip]
    skipped: list[dict] = []        # not processed on purpose (e.g. you rated it "Skip" in review)
    failed: list[dict] = []         # processing or QC failed; never silently dropped
    warnings: list[str] = []
