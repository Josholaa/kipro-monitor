#!/bin/bash
# Runs the monitor against simulated decks and checks its behaviour. Takes about ten minutes.
# Uses a throwaway settings file and readings folder, so it never touches a real deck list.
#   bash tests/run_all.sh
cd "$(dirname "$0")/.." || exit 1
CFG=$(mktemp)
RECS=$(mktemp -d)
run() {
  echo "== $2"
  echo '{}' > "$CFG"; rm -f "$RECS"/* "$CFG".*
  python3 "tests/$1" & SIM=$!
  KIPRO_CONFIG="$CFG" KIPRO_RECORDINGS="$RECS" KIPRO_SCAN_PORT=9500 python3 kipro_monitor.py --port 8099 >/dev/null 2>&1 & MON=$!
  sleep 2
  python3 "tests/$2" | grep -v "^   "
  RESULT=${PIPESTATUS[0]}
  kill $SIM $MON 2>/dev/null; wait $SIM $MON 2>/dev/null
  return $RESULT
}
# The show round gives each simulated deck its own address inside this computer. Linux has them all;
# a Mac only has 127.0.0.1 until the rest are added, and they go away again on restart.
SHOW_ADDRS="11 12 13 14 15 16 20 21"
have_addrs() {
  python3 - $SHOW_ADDRS <<'EOF'
import socket,sys
for n in sys.argv[1:]:
    try: s=socket.socket(); s.bind(('127.0.0.'+n,0)); s.close()
    except OSError: sys.exit(1)
EOF
}
python3 kipro_monitor.py --selftest || exit 1
FAIL=0
echo "== test_report.py"; python3 tests/test_report.py || FAIL=1
echo "== test_demo.py"; python3 tests/test_demo.py || FAIL=1
echo "== test_demomode.py"; python3 tests/test_demomode.py || FAIL=1
run sim_record.py test_record.py || FAIL=1
run sim_basic.py test_basic.py || FAIL=1
if have_addrs; then
  run sim_show.py test_show.py || FAIL=1
else
  echo "== test_show.py"
  echo "NOT RUN: this computer is missing the addresses the six simulated decks need."
  echo "On a Mac, paste this into Terminal, type your password, then run the tests again:"
  echo "  for n in $SHOW_ADDRS; do sudo ifconfig lo0 alias 127.0.0.\$n up; done"
  echo "It only affects addresses inside this computer and undoes itself on restart."
  FAIL=1
fi
rm -rf "$CFG" "$CFG".* "$RECS"
[ $FAIL = 0 ] && echo "ALL TESTS PASSED" || echo "SOME TESTS FAILED"
exit $FAIL
