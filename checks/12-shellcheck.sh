#!/usr/bin/env bash
# Lint every shell script with shellcheck: each .sh file and each extensionless
# file with a bash or sh shebang, tracked or untracked and not ignored (the same
# set checks/10-syntax.sh parses). Prints shellcheck's findings as file:line.
#
# check.sh does not require shellcheck, so where it is not installed this
# check is skipped and passes. The exception is CI on Linux, where the runner
# image ships it: there a missing shellcheck fails, so the lint cannot quietly
# stop running. Install it locally with: brew install shellcheck

set -u
cd "${REPO_ROOT:-.}" || exit 1

if ! command -v shellcheck > /dev/null 2>&1; then
  if [ -n "${CI:-}" ] && [ "$(uname)" = Linux ]; then
    echo "shellcheck is not installed on this CI runner"
    exit 1
  fi
  echo "skip: shellcheck is not installed (brew install shellcheck)"
  exit 0
fi

files=()
while IFS= read -r -d '' file; do
  [ -f "$file" ] || continue
  case "$file" in
    *.sh) ;;
    *.*) continue ;;
    *)
      case "$(head -n 1 "$file" 2>/dev/null)" in
        '#!'*bash*|'#!'*/sh|'#!'*' sh') ;;
        *) continue ;;
      esac
      ;;
  esac
  files+=("$file")
done < <(git ls-files -z --cached --others --exclude-standard)

if [ "${#files[@]}" -eq 0 ]; then
  echo "no shell scripts to lint: git ls-files listed none (is this a git repository?)"
  exit 1
fi

shellcheck --format=gcc "${files[@]}" || exit 1
echo "${#files[@]} shell scripts linted."
