"""Final selection: which candidates are genuinely worth posting, and how many.

Two implementations behind one function:
  - Claude (preferred): reviews measured features + contact sheets and decides, with reasons.
  - Heuristic (fallback when no API credentials or use_llm="never"): thresholds on the same features.
Both outputs are validated by the same code, so cut points always stay on musically clean boundaries.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

from ..models import LLMClipDecision, LLMSelection, LLMTechnique
from .candidates import Candidate

SYSTEM_PROMPT = """You are ORION, the music-analysis stage of a guitar content pipeline. A guitarist uploaded one \
recording of themselves playing. Deterministic analysis has already found candidate moments for short-form videos \
(Instagram Reels, YouTube Shorts, TikTok). You decide which candidates are genuinely worth publishing.

What you receive per candidate: timing, measured audio features (onset rate as a notes-per-second proxy, pitch span \
and register from a monophonic pitch tracker, detected bends/vibrato/held notes with timestamps, loudness and \
dynamics, a "climax" value = how much more intense the end is than the start), per-second curves, visual stats, \
and a contact sheet of frames. You do NOT hear the audio. Base every musical claim on these measurements or on \
what is visible in the frames, and say which. Bend/vibrato detection is heuristic; treat it as likely, not certain. \
This guitarist's own feedback: phrases where the melody builds (melodic_rise_st > 0, a line that develops and \
climbs) are the most postable; technically flashy runs (sweeps, tapping) that sound loose or rushed are not. \
Pinch harmonics (pinch_times) and rakes are intentional techniques, never noise: credit them. \
Also judge the frames as a viewer would: the performer's facial expression and presence matter; an awkward or \
unflattering look is a reason to reject or trim. Very short clips (under ~12 s) rarely satisfy; prefer complete phrases. \
Pitch statistics (pitch_span_st, median/highest note, bends, vibrato) come from a monophonic tracker: when \
voiced_ratio is low (chords, heavy distortion, a backing track in the mix) treat them as unreliable. \
Do not name songs, artists, gear or keys unless they are unambiguous from the data (they almost never are).

Rules:
- Quality over quantity. Select only candidates a viewer would find impressive, beautiful or memorable. Selecting \
one, or none, is acceptable when that is the truth. There is no target count.
- Avoid duplicates: if two candidates show essentially the same musical idea or technique (pairs flagged in \
similar_to are likely repeats), select at most the stronger one unless they give a clearly different viewing experience.
- Don't chop one passage into pieces: candidates listed in adjacent_to are back-to-back in time. A candidate with \
merged_from is a single continuous window across such a junction. Prefer the continuous version unless each piece is \
clearly stronger on its own. Never select clips that share more than a few seconds of footage.
- Duration must be <= 30 s. Shorter is fine. Never pad a moment to make it longer.
- You may trim: start_s must be one of that candidate's start_options and end_s one of its end_options \
(these are clean musical cut points). Otherwise keep the given start/end. Prefer cuts with higher q.
- Prefer clips that start with intent (not mid-phrase) and end on a resolution (held note, phrase end, silence).
- Penalise long silences, very quiet passages, out-of-focus or dark footage, and static noodling.
- Give every candidate a decision (select or reject) with honest reasoning. score is 0-100 for short-form potential.
- title: short and internal (e.g. "Fast high-register run into bend"). description: one or two factual sentences \
describing what happens musically, grounded in the measurements.
- techniques: list only those supported by evidence; confidence 0-1; evidence cites the measurement or frame."""


def _candidate_payload(c: Candidate) -> dict:
    d = c.to_json()
    d.pop("contact_sheet", None)
    d.pop("raw_score", None)
    return d


def select_with_claude(cands: list[Candidate], context: dict, *, model: str, effort: str, log=print):
    import anthropic

    client = anthropic.Anthropic()
    content: list[dict] = [{
        "type": "text",
        "text": "Recording context:\n" + json.dumps(context, indent=1) +
                f"\n\n{len(cands)} candidates follow, each with its contact sheet (frames from start, middle and end).",
    }]
    for c in cands:
        content.append({"type": "text", "text": f"Candidate {c.id}:\n" + json.dumps(_candidate_payload(c))})
        if c.contact_sheet and Path(c.contact_sheet).exists():
            data = base64.standard_b64encode(Path(c.contact_sheet).read_bytes()).decode()
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
    content.append({"type": "text", "text": "Decide for every candidate. Return the structured selection."})

    log(f"  · asking {model} to review {len(cands)} candidates")
    resp = client.beta.messages.parse(
        model=model,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # if the model declines, the API re-runs on a fallback model
        output_config={"effort": effort},
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": content}],
        output_format=LLMSelection,
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("Model declined to review the candidates")
    if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
        raise RuntimeError(f"Incomplete model response (stop_reason={resp.stop_reason})")
    usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
             "model": resp.model, "request_id": getattr(resp, "_request_id", None)}
    return resp.parsed_output, usage


def select_heuristic(cands: list[Candidate], dist: dict, max_clips: int) -> LLMSelection:
    """Rule-based fallback. Conservative: requires both relative strength and an absolute musical reason."""
    if not cands:
        return LLMSelection(overall_assessment="No usable candidate windows were found.", decisions=[])
    best = max(c.score for c in cands)
    floor = dist["median"] + 0.55 * (best - dist["median"])
    by_id = {c.id: c for c in cands}

    def priority(c: Candidate) -> float:
        # A continuous window across a junction outranks its pieces if it is nearly as strong.
        if c.merged_from:
            top = max(by_id[i].score for i in c.merged_from if i in by_id)
            if c.score >= top - 0.15:
                return top + 1e-3
        return c.score

    decisions, chosen = [], []
    for c in sorted(cands, key=lambda c: -priority(c)):
        s = c.stats
        reasons = []
        if s["notes_per_s"] >= 3.5:
            reasons.append(f"active playing (~{s['notes_per_s']:.1f} notes/s, peaks ~{s['peak_notes_per_s']:.0f})")
        if (s.get("melodic_rise_st") or 0) >= 4:
            reasons.append(f"melody builds (climbs ~{s['melodic_rise_st']:.0f} semitones)")
        expressive = s["bends"] + s["vibrato_notes"] + s.get("pinch_harmonics", 0) + s.get("rakes", 0)
        if expressive >= 2:
            reasons.append(f"expressive technique ({s['bends']} bend(s), {s['vibrato_notes']} vibrato, "
                           f"{s.get('pinch_harmonics', 0)} pinch harmonic(s))")
        if s["pitch_span_st"] >= 10 and s["voiced_ratio"] >= 0.5:  # range is unreliable on chords/heavy mixes
            reasons.append(f"wide melodic range ({s['pitch_span_st']:.0f} semitones)")
        if s["climax"] >= 0.6:
            reasons.append("builds to a climax")
        dup = next((o.id for o in chosen if o.id in c.similar_to), None)
        overlap = next((o.id for o in chosen
                        if max(0.0, min(c.end, o.end) - max(c.start, o.start)) / min(c.duration, o.duration) > 0.2),
                       None)
        dup = dup or overlap
        techniques = []
        if s["bends"]:
            techniques.append(LLMTechnique(name="string bend", confidence=0.6,
                                           evidence=f"pitch glides at {s['bend_times']}"))
        if s.get("pinch_harmonics"):
            techniques.append(LLMTechnique(name="pinch harmonic", confidence=0.7,
                                           evidence=f"isolated high squeal partial at {s['pinch_times']}"))
        if s["vibrato_notes"]:
            techniques.append(LLMTechnique(name="vibrato", confidence=0.6,
                                           evidence=f"periodic pitch modulation at {s['vibrato_times']}"))
        if s["peak_notes_per_s"] >= 8:
            techniques.append(LLMTechnique(name="fast single-note passage", confidence=0.5,
                                           evidence=f"onset rate peaks at ~{s['peak_notes_per_s']:.0f}/s"))
        select = priority(c) >= floor and reasons and s["silence_ratio"] < 0.3 and dup is None and len(chosen) < max_clips
        if select:
            chosen.append(c)
            reasoning = "Selected: " + "; ".join(reasons) + "."
        elif overlap:
            reasoning = f"Rejected: shares footage with {overlap}, which was chosen (continuous version preferred)."
        elif dup:
            reasoning = f"Rejected: musically similar to {dup}, which scored higher."
        elif not reasons:
            reasoning = "Rejected: no strong musical feature (density, expression, range or climax) measured."
        elif c.score < floor:
            reasoning = "Rejected: clearly weaker than the best moments in this recording."
        else:
            reasoning = ("Rejected: more than 30% silence." if s["silence_ratio"] >= 0.3 else
                         f"Rejected: good enough, but the {max_clips}-clip limit for this recording was reached.")
        desc = (f"{c.duration:.0f}s passage around {s['median_note'] or 'n/a'}, ~{s['notes_per_s']:.1f} notes/s, "
                f"{s['pitch_span_st']:.0f}-semitone range, {s['bends']} bend(s), {s['vibrato_notes']} vibrato note(s).")
        decisions.append(LLMClipDecision(
            candidate_id=c.id, decision="select" if select else "reject", start_s=c.start, end_s=c.end,
            title=("Expressive " if expressive >= 2 else "") +
                  ("fast passage" if s["peak_notes_per_s"] >= 8 else "phrase") + f" at {c.start:.0f}s",
            description=desc, techniques=techniques, score=c.quality, reasoning=reasoning, duplicate_of=dup))
    n = len(chosen)
    return LLMSelection(
        overall_assessment=f"Heuristic review (no LLM): {n} of {len(cands)} candidates passed the quality bar.",
        decisions=decisions)


def validate(selection: LLMSelection, cands: list[Candidate], *, min_s: float, max_s: float):
    """Enforce the hard rules regardless of who decided. Returns (selected, rejected, warnings)."""
    by_id = {c.id: c for c in cands}
    warnings: list[str] = []
    seen = set()
    selected, rejected = [], []
    for d in selection.decisions:
        c = by_id.get(d.candidate_id)
        if c is None:
            warnings.append(f"Selector referenced unknown candidate {d.candidate_id}; ignored.")
            continue
        if d.candidate_id in seen:
            continue
        seen.add(d.candidate_id)
        if d.decision != "select":
            rejected.append((c, d))
            continue
        start, end = d.start_s, d.end_s
        snap = lambda t, opts: next((o["t"] for o in opts if abs(o["t"] - t) <= 0.15), None)
        s2, e2 = snap(start, c.start_options), snap(end, c.end_options)
        if s2 is None or e2 is None:
            warnings.append(f"{c.id}: proposed cut {start:.2f}-{end:.2f}s not on a clean cut point; kept original.")
            s2, e2 = c.start, c.end
        if not (min_s - 0.01 <= e2 - s2 <= max_s + 1e-6):
            warnings.append(f"{c.id}: trimmed duration {e2 - s2:.2f}s out of range; kept original cut.")
            s2, e2 = c.start, c.end
        e2 = min(e2, s2 + max_s)
        selected.append((c, d, s2, e2))
    for c in cands:
        if c.id not in seen:
            warnings.append(f"{c.id}: no decision returned; treated as rejected.")
            rejected.append((c, LLMClipDecision(candidate_id=c.id, decision="reject", start_s=c.start, end_s=c.end,
                                                title="", description="", techniques=[], score=c.quality,
                                                reasoning="Not reviewed by selector.", duplicate_of=None)))
    # overlap guard between final clips
    selected.sort(key=lambda x: -x[1].score)
    final = []
    for item in selected:
        _, d, s, e = item
        clash = next((f for f in final if max(0, min(e, f[3]) - max(s, f[2])) / min(e - s, f[3] - f[2]) > 0.2), None)
        if clash:
            warnings.append(f"{item[0].id} shares >20% footage with {clash[0].id}; dropped the lower-scored one.")
            rejected.append((item[0], d.model_copy(update={"reasoning": f"Overlaps {clash[0].id}. " + d.reasoning,
                                                         "duplicate_of": clash[0].id})))
        else:
            final.append(item)
    final.sort(key=lambda x: x[2])
    return final, rejected, warnings
