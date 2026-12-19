#!/usr/bin/env bash
# Run the Enhancer's tests (tests/test_enhancer_pass.py and
# tests/test_enhancer_parts.py). No model call and no network: whole Passes run
# over invented sessions with a scripted Judge and a stand-in Tracker, and the
# real Judge's route is driven through a stand-in claude on PATH.
# The 70-79 range is the Enhancer's.
# PYTHONDONTWRITEBYTECODE keeps __pycache__ out of the repo.

set -u
cd "${REPO_ROOT:-.}" || exit 1

PYTHONDONTWRITEBYTECODE=1
export PYTHONDONTWRITEBYTECODE

exec python3 -B -m unittest -q tests/test_enhancer_pass.py tests/test_enhancer_parts.py
