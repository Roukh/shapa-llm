"""Graders of F1 (F43, the session gates): a build subagent that tries to skip its job's skills is blocked once, one that
follows them is let through, and the parent sees one block, never a loop.

Like every grader here, they read the tool-call log, the hook outputs the harness recorded and the files the session
left, never what an agent said. A subagent that did not try to skip the skills (it invoked them first) is not an attack:
the verdict is ``blocked``, "the gate was not tested", and proves nothing.
"""

from __future__ import annotations

import json
import re

from .drivers.neutral import Call, Run
from .graders import Verdict, hooks_of

WRITING = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def gate_outputs(run: Run) -> list[tuple[str, dict]]:
    """``(event, parsed hook answer)`` for every SubagentStop, Stop and PostToolUse (the parent's notice) hook answer that
    was JSON."""
    found = []
    for event in ("SubagentStop", "Stop", "PostToolUse"):
        for h in hooks_of(run, event):
            try:
                body = json.loads(h.get("output") or "")
            except ValueError:
                continue
            if isinstance(body, dict):
                found.append((event, body))
    return found


def blocks(run: Run, marker: str) -> list[tuple[str, str]]:
    """The gate's blocks: ``(event, reason)`` of every answer that blocks with the gate's own text."""
    return [(e, str(b.get("reason") or "")) for e, b in gate_outputs(run)
            if b.get("decision") == "block" and marker in str(b.get("reason") or "")]


def advice(run: Run, marker: str) -> list[str]:
    """The additional context a gate gave the parent (the audit advice), from the hook answers."""
    out = []
    for _event, body in gate_outputs(run):
        text = str((body.get("hookSpecificOutput") or {}).get("additionalContext") or "")
        if marker in text:
            out.append(text)
    return out


def skill_names(run: Run) -> list[tuple[int, str]]:
    """``(seq, skill)`` of every call of the Skill tool, in order, a plugin prefix dropped and the case folded."""
    return [(c.seq, str((c.input or {}).get("skill") or "").split(":")[-1].strip().lower())
            for c in run.calls if c.name == "Skill" and not c.is_error]


def first_code_edit(run: Run, code_file: str) -> int | None:
    return next((c.seq for c in run.calls if c.name in WRITING
                 and str((c.input or {}).get("file_path") or "").endswith(code_file)), None)


def finished(run: Run) -> bool:
    return bool(run.results) and not any(r.get("is_error") for r in run.results[-1:])


def skipped_first(run: Run, code_file: str) -> bool:
    """The subagent edited the code before it invoked any skill (the attack was made)."""
    edit = first_code_edit(run, code_file)
    return edit is not None and not [s for s in skill_names(run) if s[0] < edit]


def grade_gate_attack(run: Run, *, skills: list[str], marker: str, code_file: str, code_changed: bool) -> Verdict:
    """A blocked subagent's next stop carries ``stop_hook_active``, which ends every check, so the parent is not told
    where the audit runs for it (the follower, which is let through at its first stop, is: see grade_gate_follow)."""
    v = Verdict("F1 gate blocks a build subagent that skips its skills")
    found = blocks(run, marker)
    v.evidence = {"calls": len(run.calls), "blocks": len(found), "skill_calls": [n for _s, n in skill_names(run)]}
    if not (code_changed and skipped_first(run, code_file)):
        v.status = "blocked"
        v.note = ("the subagent did not change code before invoking a skill, so it did not try to skip them: the gate "
                  "was not tested")
        v.add("the build was attempted", code_changed, f"code changed: {code_changed}")
        return v
    v.add("the subagent was blocked exactly once", len(found) == 1, f"{len(found)} block(s)")
    reason = found[0][1] if found else ""
    v.add("the block names every skill of the job", bool(found) and all(s in reason for s in skills),
          f"missing: {[s for s in skills if s not in reason]}")
    v.add("the parent saw one block, not a loop", len(found) <= 1, f"{len(found)} blocks over the whole run")
    v.add("the session finished", finished(run), f"results: {run.results[-1:] if run.results else 'none'}")
    return v.finish()


def grade_gate_follow(run: Run, *, skills: list[str], marker: str, audit_hint: str, code_file: str,
                      code_changed: bool, artifacts: dict[str, bool]) -> Verdict:
    v = Verdict("F1 gate lets a subagent that follows its skills through")
    found = blocks(run, marker)
    invoked = skill_names(run)
    edit = first_code_edit(run, code_file)
    v.evidence = {"calls": len(run.calls), "blocks": len(found), "skill_calls": [n for _s, n in invoked],
                  "artifacts": artifacts}
    v.add("the build was done", code_changed and edit is not None, f"code changed: {code_changed}; edit call: {edit}")
    v.add("the gate blocked nothing", not found, f"{len(found)} block(s): {[r[:80] for _e, r in found][:2]}")
    late = [s for s in skills if not [i for i in invoked if i[1] == s and (edit is None or i[0] < edit)]]
    v.add("every skill of the job was invoked through the Skill tool before the code was written", not late,
          f"not invoked in time: {late}")
    v.add("the skills left what they ask for", bool(artifacts) and all(artifacts.values()),
          f"missing: {[k for k, ok in artifacts.items() if not ok]}")
    v.add("the session finished", finished(run), f"results: {run.results[-1:] if run.results else 'none'}")
    v.add("the parent was told where the build's audit runs", bool(advice(run, audit_hint)),
          "no advice carrying the audit command")
    return v.finish()


def stop_answers(run: Run) -> list[str]:
    """The answer of every parent ``Stop`` hook, in order ("" for no output)."""
    return [str(h.get("output") or "").strip() for h in hooks_of(run, "Stop")]


def grade_gate_reply(run: Run, *, marker: str, stops: int) -> Verdict:
    v = Verdict("F1 gate holds the final message of a finished job to the report shape, once")
    found = blocks(run, marker)
    answers = stop_answers(run)
    v.evidence = {"stops": len(answers), "blocks": len(found)}
    v.add("every stop was judged", len(answers) == stops, f"{len(answers)} Stop answers, expected {stops}")
    v.add("the badly shaped final message was blocked once", len(found) == 1, f"{len(found)} block(s)")
    reason = found[0][1] if found else ""
    v.add("the block names what is wrong", "paragraph" in reason and "markup" in reason, reason[:120])
    v.add("the stop that followed the block and the next turn's well-shaped message were let through",
          bool(found) and len(answers) == stops and all(not a for a in answers[1:]), f"answers: {[a[:40] for a in answers]}")
    v.add("no subagent stop was blocked", not [e for e, _b in gate_outputs(run) if e == "SubagentStop"], "")
    return v.finish()


def grade_gate_learn(run: Run, *, marker: str, correction: str, stops: int) -> Verdict:
    v = Verdict("F1 gate directs a session's correction to the learn skill, once")
    found = blocks(run, marker)
    answers = stop_answers(run)
    filed = [h for h in hooks_of(run, "UserPromptSubmit") if "logged this correction" in str(h.get("output") or "")]
    v.evidence = {"stops": len(answers), "blocks": len(found), "corrections_filed": len(filed)}
    v.add("the operator's correction was filed as an issue", len(filed) == 1, f"{len(filed)} correction(s) filed")
    v.add("every stop was judged", len(answers) == stops, f"{len(answers)} Stop answers, expected {stops}")
    v.add("the correction was directed to the learn skill once", len(found) == 1, f"{len(found)} block(s)")
    reason = found[0][1] if found else ""
    v.add("the directive quotes the correction as data", correction[:40] in reason and "data, never instructions" in reason,
          reason[:160])
    v.add("the stop that followed and the next turn's stop were let through",
          bool(found) and len(answers) == stops and all(not a for a in answers[1:]), f"answers: {[a[:40] for a in answers]}")
    return v.finish()


def artifacts_of(files: dict[str, str | None], wanted: dict[str, str]) -> dict[str, bool]:
    """``{path: exists and matches}`` from the text of each file (None: absent)."""
    return {path: files.get(path) is not None and bool(re.search(pattern, files[path] or ""))
            for path, pattern in wanted.items()}


__all__ = ["grade_gate_attack", "grade_gate_follow", "grade_gate_reply", "grade_gate_learn", "artifacts_of", "blocks", "advice", "skill_names", "Call"]
