#!/usr/bin/env bash
# Fail when the workflow file is larger than its size budget: the number of
# bytes in workflow/size-budget, set by the Enhancer's Proposals ticket to the
# file's size at that commit. A Proposal that adds to the workflow file names
# what it removes or shortens, so the file stops growing. Only the user raises
# the number. tests/test_enhancer_parts.py runs this check on a small root.

set -u
cd "${REPO_ROOT:-.}" || exit 1

workflow=workflow/dev-workflow.md
budget_file=workflow/size-budget

[ -f "$workflow" ] || { echo "$workflow: missing"; exit 1; }
budget=$(tr -d '[:space:]' 2>/dev/null < "$budget_file") || { echo "$budget_file: missing"; exit 1; }
case "$budget" in
  ''|*[!0-9]*) echo "$budget_file: not a number of bytes"; exit 1 ;;
esac
# Read the number as decimal, as the Pass does (enhancer/rules.py): 08 is 8, not octal.
budget=$((10#$budget))
size=$(wc -c < "$workflow" | tr -d '[:space:]')
if [ "$size" -gt "$budget" ]; then
  echo "$workflow: $size bytes, over its size budget of $budget by $((size - budget)); name what to remove or shorten"
  exit 1
fi
echo "$workflow: $size bytes, within its size budget of $budget."
