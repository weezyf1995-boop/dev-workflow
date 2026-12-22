#!/usr/bin/env python3
"""Measure the real Judge against the labelled set and write its result.

Usage: python3 -B enhancer/measure.py [--store DIR]

--store is the private folder that holds the labelled set (labelled/set.json
and labelled/sessions/) and receives the result file. It must be outside this
repository; without the flag the ENHANCER_STORE environment variable names it.

Makes three full runs of the Judge on its pinned model and effort, keeps the
worst score for each Bar, and writes judge-result.json, which every Pass reads
first. It costs model calls, so it runs only by hand. Run it again after any
change to the Judge prompt or to enhancer/candidates.py: until then every Pass
refuses.

Prints one line with the scores and whether they clear both Bars. Exits 0
when the result was written (whatever the scores), 1 when the measure failed
(nothing written), and 2 on a usage error.
"""
import argparse
import datetime
import functools
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from enhancer import judge as judges  # noqa: E402
from enhancer.run import resolve_store  # noqa: E402
from enhancer import trust  # noqa: E402


def main(argv=None, now=None, judge=None):
    parser = argparse.ArgumentParser(description="Measure the Judge against the labelled set.")
    parser.add_argument("--store")
    args = parser.parse_args(argv)
    store, problem = resolve_store(args.store)
    if problem:
        print("enhancer: %s" % problem, file=sys.stderr)
        return 2
    model, effort = judges.JUDGE_MODEL, judges.JUDGE_EFFORT
    judge = judge or judges.ClaudeJudge(functools.partial(judges.ask, model=model, effort=effort))
    try:
        result = trust.measure(store, judge, model, effort,
                               now or datetime.datetime.now(datetime.timezone.utc))
    except trust.MeasureFailed as err:
        print("enhancer: measure failed: %s" % err, file=sys.stderr)
        return 1
    reasons = trust.under_bars(result["real_precision"], result["mistakes_found"])
    print("Judge %s, effort %s: real verdicts right %.0f%%, marked mistakes found %.0f%% "
          "(worst of %d runs); %s" % (model, effort, 100 * result["real_precision"],
                                      100 * result["mistakes_found"], result["runs"],
                                      "; ".join(reasons) if reasons else "clears both Bars"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
