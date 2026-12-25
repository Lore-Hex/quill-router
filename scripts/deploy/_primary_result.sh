#!/usr/bin/env bash
# How us-central1's rollout ended, once and for all four regions, in the file
# TR_PRIMARY_RESULT_FILE: `passed` or `failed`. Its own worker says it as soon
# as it knows, and coordinate_secondaries.py says `failed` for one that ended,
# or was given up, without a word. The coordinator has put both words beside
# the file before any traffic moves, so that to say one is a hard link: whoever
# is first says it, whole, and nobody changes it. Without the variable no
# region waits for another (an older workflow file, a run by hand).

primary_passed() {
  [ -n "${TR_PRIMARY_RESULT_FILE:-}" ] &&
    [ "$(cat "$TR_PRIMARY_RESULT_FILE" 2>/dev/null)" = passed ]
}

# Also when there is a word that cannot be read.
primary_failed() {
  [ -n "${TR_PRIMARY_RESULT_FILE:-}" ] && [ -e "$TR_PRIMARY_RESULT_FILE" ] && ! primary_passed
}

# say_primary passed|failed REGION: nothing for another region.
say_primary() {
  [ "$2" = us-central1 ] && [ -n "${TR_PRIMARY_RESULT_FILE:-}" ] || return 0
  ln "${TR_PRIMARY_RESULT_FILE}.$1" "$TR_PRIMARY_RESULT_FILE" 2>/dev/null
}
