#!/bin/bash
# Runs the monitor against simulated decks and checks its behaviour. Takes about eight minutes.
# Uses a throwaway settings file, so it never touches a real deck list.
#   bash tests/run_all.sh
cd "$(dirname "$0")/.." || exit 1
CFG=$(mktemp)
run() {
  echo "== $2"
  echo '{}' > "$CFG"
  python3 "tests/$1" & SIM=$!
  KIPRO_CONFIG="$CFG" KIPRO_SCAN_PORT=9500 python3 kipro_monitor.py --port 8099 >/dev/null 2>&1 & MON=$!
  sleep 2
  python3 "tests/$2" | grep -v "^   "
  RESULT=${PIPESTATUS[0]}
  kill $SIM $MON 2>/dev/null; wait $SIM $MON 2>/dev/null
  return $RESULT
}
python3 kipro_monitor.py --selftest || exit 1
FAIL=0
run sim_basic.py test_basic.py || FAIL=1
run sim_show.py test_show.py || FAIL=1
rm -f "$CFG" "$CFG.tmp"
[ $FAIL = 0 ] && echo "ALL TESTS PASSED" || echo "SOME TESTS FAILED"
exit $FAIL
