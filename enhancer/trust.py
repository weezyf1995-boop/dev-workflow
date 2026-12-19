"""Measuring the real Judge against a labelled set, and the trust gate.

The measure is a separate command (enhancer/measure.py), run by hand because
it costs model calls. It reads the labelled set from the private store, makes
RUNS full runs of the Judge over it, keeps the worst score for each Bar on its
own, and writes the result file beside the set. A Pass begins with
refusal(): it fails with the reason when there is no result, when the result
was made with another model or effort than the pinned ones, or when either
score is under its Bar.

The two Bars, both required:
  real_precision: of the labelled Candidates the Judge calls real, the share
      labelled real. A run that calls none real scores 0, since it vouches
      for nothing.
  mistakes_found: of the mistakes marked in the fully read sessions, the
      share that come out of the Filter and the Judge as real.

The labelled set is <store>/labelled/set.json, a JSON object:
  "candidates": Candidates as the Filter writes them (signal, session as
      [kind, id], position, grouping_key, before, event, after), each with a
      human "label": "real", "harness" or "none".
  "sessions": the fully read sessions, each {"transcript": a transcript file
      name in <store>/labelled/sessions/, in the raw shape the CLI writes, with
      any subagent transcripts in the folder of the same name, as on the VPS;
      "mistakes": [{"positions": [...]}, ...]}. A marked mistake is found when
      a Candidate the Judge calls real sits on one of its positions: a line of
      the transcript, or "<subagent transcript name>:<line>" for a subagent's.

The result file, <store>/judge-result.json, is this module's own format and
holds no labelled text: format, measured_at, model, effort, runs, the worst
real_precision and mistakes_found, each run's scores and counts, and the
labelled set's size. Both live outside the repository.
"""
import datetime
import json
import os
from collections import namedtuple

from enhancer import candidates as filters
from enhancer import ledger as ledgers
from enhancer import sessions
from enhancer.judge import VERDICTS, JudgeError

# Opened at 0.70; reset once to 0.60 by the user on 2026-12-19 (#58), after the
# first real measure scored 63-65% with a worst run of 62%.
REAL_PRECISION_BAR = 0.60
MISTAKES_FOUND_BAR = 0.50
RUNS = 3
FORMAT = "enhancer judge measure 1"
RESULT_FILE = "judge-result.json"
LABELLED_FOLDER = "labelled"
SET_FILE = "set.json"
SESSIONS_FOLDER = "sessions"
SESSION_KIND = "labelled"

# A labelled Candidate is the Filter's dict plus its label; marks is one set
# of positions per marked mistake; session is the Session read from the
# transcript (None where scoring needs only the marks).
LabelledSet = namedtuple("LabelledSet", "candidates sessions")
LabelledSession = namedtuple("LabelledSession", "name session marks")
Score = namedtuple("Score", "real_precision mistakes_found called_real called_real_right "
                            "marked found failed_calls")


class MeasureFailed(Exception):
    pass


def score(labelled, verdicts, real_positions, session_failures=0):
    """One run's Score. verdicts holds the Judge's verdict for each labelled
    Candidate, in order (None for a failed call); real_positions maps each
    labelled session's name to the positions of the Candidates it called real
    there; session_failures counts failed calls on those sessions' Candidates,
    which count as not real."""
    labels = [c["label"] for c in labelled.candidates]
    called = [label for label, verdict in zip(labels, verdicts) if verdict == "real"]
    right = called.count("real")
    marked = found = 0
    for s in labelled.sessions:
        hits = real_positions.get(s.name, set())
        marked += len(s.marks)
        found += sum(1 for positions in s.marks if positions & hits)
    return Score(right / len(called) if called else 0.0, found / marked if marked else 0.0,
                 len(called), right, marked, found, verdicts.count(None) + session_failures)


def worst(runs):
    """(worst real_precision, worst mistakes_found), each over every run."""
    return min(r.real_precision for r in runs), min(r.mistakes_found for r in runs)


def under_bars(real_precision, mistakes_found):
    """The reason for each Bar the scores fall under; empty when both clear."""
    reasons = []
    if real_precision < REAL_PRECISION_BAR:
        reasons.append("%.0f%% of its real verdicts are labelled real, under the Bar of %.0f%%"
                       % (100 * real_precision, 100 * REAL_PRECISION_BAR))
    if mistakes_found < MISTAKES_FOUND_BAR:
        reasons.append("it found %.0f%% of the marked mistakes, under the Bar of %.0f%%"
                       % (100 * mistakes_found, 100 * MISTAKES_FOUND_BAR))
    return reasons


def _read_result(path):
    with open(path, encoding="utf-8") as f:
        result = json.load(f)
    if not isinstance(result, dict) or result.get("format") != FORMAT:
        raise ValueError("not a Judge result in this format")
    for key in ("real_precision", "mistakes_found"):
        value = result.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("no %s score" % key)
    return result


def refusal(store, model, effort):
    """Why a Pass may not trust the Judge that runs on model and effort, or
    None when the result in the store clears both Bars with them."""
    path = os.path.join(store, RESULT_FILE)
    if not os.path.exists(path):
        return "no Judge result in the private store; measure the Judge with enhancer/measure.py"
    try:
        result = _read_result(path)
    except (OSError, ValueError) as err:
        return "the Judge result could not be read: %s" % err
    if (result.get("model"), result.get("effort")) != (model, effort):
        return ("the Judge result was made with model %s, effort %s, not the pinned model %s, "
                "effort %s" % (result.get("model"), result.get("effort"), model, effort))
    reasons = under_bars(result["real_precision"], result["mistakes_found"])
    return "the Judge is under a Bar: %s" % "; ".join(reasons) if reasons else None


def _labelled_candidate(data):
    if not isinstance(data, dict) or data.get("label") not in VERDICTS:
        raise ValueError("a Candidate's label is not one of %s" % ", ".join(VERDICTS))
    if data.get("signal") not in filters.SIGNALS:
        raise ValueError("a Candidate's signal is not one of %s" % ", ".join(filters.SIGNALS))
    return filters.Candidate(data["signal"], sessions.SessionRef(*data["session"]),
                             data["position"], data.get("grouping_key"), data.get("before", ""),
                             data["event"], data.get("after", ""))


def _labelled_session(folder, data):
    name = data.get("transcript")
    if not isinstance(name, str) or os.path.basename(name) != name or not name.endswith(".jsonl"):
        raise ValueError("a session's transcript must be a .jsonl file name in %s/"
                         % SESSIONS_FOLDER)
    path = os.path.join(folder, SESSIONS_FOLDER, name)
    try:
        start, cwd, turns = sessions.read_transcript(path)
    except (OSError, ValueError) as err:
        raise ValueError("a session's transcript could not be read: %s" % type(err).__name__)
    stem = name[:-len(".jsonl")]
    marks = [set(m["positions"]) for m in data["mistakes"]]
    session = sessions.Session(sessions.SessionRef(SESSION_KIND, stem), start, cwd, turns,
                               sessions.subagent_turns(path))
    return LabelledSession(stem, session, marks)


def load_set(store):
    """The labelled set in the store, with its sessions read. Raises
    MeasureFailed. Errors never quote the set's text."""
    folder = os.path.join(store, LABELLED_FOLDER)
    try:
        with open(os.path.join(folder, SET_FILE), encoding="utf-8") as f:
            data = json.load(f)
        found = [_labelled_candidate(c) for c in data["candidates"]]
        labelled = LabelledSet(data["candidates"],
                               [_labelled_session(folder, s) for s in data["sessions"]])
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise MeasureFailed("the labelled set could not be read: %s"
                            % (err if isinstance(err, ValueError) else type(err).__name__))
    if not found:
        raise MeasureFailed("the labelled set has no labelled Candidates")
    if not any(s.marks for s in labelled.sessions):
        raise MeasureFailed("the labelled set has no marked mistakes")
    return labelled, found


def _verdict(judge, candidate, known):
    """The verdict, or None for a failed call. A signature the Judge coins is
    offered to later Candidates in the run, as in a Pass."""
    try:
        verdict = judge.judge(candidate, known)
    except JudgeError:
        return None
    except Exception as err:
        raise MeasureFailed("the Judge failed: %s: %s" % (type(err).__name__, err))
    if verdict.verdict == "real" and verdict.signature not in (s for s, _ in known):
        known.append((verdict.signature, verdict.description))
    return verdict.verdict


def _one_run(judge, labelled, found):
    known = []
    verdicts = [_verdict(judge, c, known) for c in found]
    real_positions, failures = {}, 0
    for s in labelled.sessions:
        real_positions[s.name] = set()
        for c in filters.find_candidates([s.session]):
            verdict = _verdict(judge, c, known)
            failures += verdict is None
            if verdict == "real":
                real_positions[s.name].add(c.position)
    return score(labelled, verdicts, real_positions, failures)


def measure(store, judge, model, effort, now, runs=RUNS):
    """Make `runs` full runs of the Judge (running on model and effort) over
    the store's labelled set, write the result file and return it. Raises
    MeasureFailed, and then writes nothing."""
    labelled, found = load_set(store)
    scores = [_one_run(judge, labelled, found) for _ in range(runs)]
    real_precision, mistakes_found = worst(scores)
    result = {"format": FORMAT,
              "measured_at": now.astimezone(datetime.timezone.utc).isoformat(),
              "model": model, "effort": effort, "runs": runs,
              "real_precision": real_precision, "mistakes_found": mistakes_found,
              "per_run": [s._asdict() for s in scores],
              "labelled_set": {"candidates": len(found), "sessions": len(labelled.sessions),
                               "marked": sum(len(s.marks) for s in labelled.sessions)}}
    try:
        ledgers.write_json(os.path.join(store, RESULT_FILE), result)
    except OSError as err:
        raise MeasureFailed("the result could not be written: %s" % err)
    return result
