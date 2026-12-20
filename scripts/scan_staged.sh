#!/usr/bin/env bash
#
# Refuse to commit anything that looks like a credential.
#
#   scripts/scan_staged.sh            # scans `git diff --cached`
#   scripts/scan_staged.sh FILE...    # scans the named files instead (for tests)
#
# Scans the *staged* diff, not `git diff HEAD`: the latter skips untracked files, which
# in this project once meant every new script in a PR went unscanned while the scan
# reported clean.
#
# Patterns:
#   AWS access keys (AKIA/ASIA + 16 chars), the AWS secret-key and session-token
#   variable names, PEM private key headers
#   generic  secret|password|api_key|access_key|bearer = <12+ chars>
#   JWTs (eyJ...)
#   Hugging Face tokens: hf_ + 20 or more alphanumerics
#   Modal API tokens: ak- (id) and as- (secret) + 16 or more alphanumerics -- the prefixes
#   are from the modal client itself (modal/config.py, cli/workspace.py: "API tokens
#   (which use `ak-` and `as-` prefixes)")
#
# A line that deliberately contains one of these shapes -- this script's own pattern, a
# test fixture -- carries the marker `scan:allow` and is skipped. Per line, never per
# file: a path exclusion would let a real secret hide in a test file.
#
# Exit 1 on any match and print the offending lines. Exit 0 when clean.
#
# A second pattern set, LOCAL_PATTERN below, refuses local directory structure.

set -uo pipefail

ALLOW='scan:allow'

# Local directory structure must never be committed either: no macOS or Linux home
# directory paths, not this machine's host names, and not the folders between $HOME and
# the repo appearing as path segments. The host names and folder names are derived from
# the machine running the scan, so this file contains none of them.
_repo_top="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
_hosts="$( (hostname -s; hostname; scutil --get LocalHostName; scutil --get ComputerName) 2>/dev/null \
           | grep -vE '^(localhost)?$' | sed -E 's/[][\.|*?+(){}^$\\]/\\&/g; s/ /\\ /g' | sort -u | paste -sd'|' -)"
_parents="$(printf '%s' "${_repo_top#"$HOME"/}" | tr '/' '\n' | sed '$d' | grep -v '^$' | sort -u | paste -sd'|' -)"
LOCAL_PATTERN='/Users/|/home/[^/[:space:]]+'   # scan:allow
[[ -n "$_hosts" ]]   && LOCAL_PATTERN="$LOCAL_PATTERN|(^|[^A-Za-z0-9._-])($_hosts)([.]local)?([^A-Za-z0-9-]|\$)"
[[ -n "$_parents" ]] && LOCAL_PATTERN="$LOCAL_PATTERN|/($_parents)/"
PATTERN='AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|aws_secret_access_key|aws_session_token|-----BEGIN [A-Z ]*PRIVATE KEY|(secret|password|passwd|api_?key|access_?key|bearer)["'"'"' ]*[:=]["'"'"' ]*[A-Za-z0-9/+=_-]{12,}|eyJ[A-Za-z0-9_-]{10,}\.|\bhf_[A-Za-z0-9]{20,}\b|\bak-[A-Za-z0-9]{16,}\b|\bas-[A-Za-z0-9]{16,}\b'  # scan:allow

# Fail closed. grep exits 0 on a match, 1 on no match, 2 on an error (bad pattern,
# unreadable file). An error must refuse, not report clean: the first version of this
# script printed "scan clean" after macOS grep rejected one of its own patterns.
# Every line skipped because it carries the marker is printed, so an allow can never be
# silent: a secret hidden behind `# scan:allow` would still show up in the commit output.
scan_input() {
    local input skipped rc
    input="$(cat)"
    skipped="$(printf '%s\n' "$input" | grep -- "$ALLOW" || true)"
    if [[ -n "$skipped" ]]; then
        echo "scan: skipping $(printf '%s\n' "$skipped" | wc -l | tr -d ' ') line(s) marked $ALLOW:" >&2
        printf '%s\n' "$skipped" | sed 's/^/  skipped: /' | cut -c1-160 >&2
    fi
    printf '%s\n' "$input" | grep -v -- "$ALLOW" | grep -nE -- "$PATTERN|$LOCAL_PATTERN"
    rc=${PIPESTATUS[2]}
    if [[ $rc -eq 2 ]]; then
        echo "REFUSING: the scan itself failed (grep exit 2); not treating that as clean" >&2
        exit 2
    fi
    return 0
}

if [[ $# -gt 0 ]]; then
    for f in "$@"; do
        [[ -r "$f" ]] || { echo "REFUSING: cannot read $f" >&2; exit 2; }
    done
    hits="$(cat -- "$@" | scan_input)"
else
    # Added lines only, so a *removal* of a leaked secret does not block its own fix.
    # `grep '^+'` is a basic-regex literal plus; `-E '^\+'` is rejected by BSD grep.
    hits="$(git diff --cached -U0 | grep '^+' | grep -v '^+++' | scan_input)"
fi

if [[ -n "$hits" ]]; then
    echo "REFUSING: possible credential in staged changes:" >&2
    echo "$hits" >&2
    exit 1
fi
echo "scan clean"
