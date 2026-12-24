# Hard bugs
## Races
Build with `go build -race -o BIN ./cmd/svc`, restart from that binary with stderr in a log file, then `fixbug run`.
- A server keeps running after a report, so look for `WARNING: DATA RACE` in its log. Exit code 66 appears only when the program exits by itself after a race (`GORACE=exitcode=N` changes it).
- Each racing pair is reported once per process: restart before every run that counts reports.
- No report proves nothing about code the run did not execute.
- In a script that runs the binary itself, write `code=0; BIN || code=$?`, then `[ "$code" = 66 ] && bug "data race"` and `[ "$code" = 0 ] && ok "no race"`.
- The report names both accesses (file:line) and where each goroutine was started. It is evidence for `cause` by itself: print it in the script and record `fixbug cause --at order/svc.go:71 --wrong "r2:svc.go:71" --why "..."`, or `grep -A30 'WARNING: DATA RACE' app.log | fixbug add` and cite the event that holds the `--at` file:line. No `--right` is needed then.

Probes on shared data:
- Pass `len(m)`, not `m`, and no struct or pointer that contains `m`. The Go probe serialises its values, and reading a map while another goroutine writes it stops the program with `fatal error: concurrent map ... and map write`.
- `maps.Clone(m)` reads the whole map too. Copy a map or slice only where the lock the writers take is already held.
- `-race` also reports unlocked reads made by probes. A report with a probe line on one side still names the other writer on the other side.
## Hangs and deadlocks
Dump while the request is still hanging. Take the first way that works.
1. The app serves pprof (`curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://HOST:PORT/debug/pprof/` prints 200): `curl -s --max-time 20 'http://HOST:PORT/debug/pprof/goroutine?debug=2' > dump.txt`. The app keeps running. Do not add the endpoint while the gate is closed.
2. Attach Delve to the PID, dump and detach:
```
printf 'goroutines -t\nexit\n' > dlv.init
printf 'n\n' | TERM=dumb dlv attach PID --init dlv.init --allow-non-terminal-interactive=true > dump.txt 2>&1
```
The piped `n` answers "Would you like to kill the process?"; keep it. For a stack cut at `(truncated)`, put `goroutine N stack 50` in the init file.
3. Restart is acceptable: `kill -QUIT PID`. The program prints its goroutines to its stderr and ends with status 2.

In the dump, search for your own package paths. Goroutines parked in `Lock`, `chan send`, `chan receive` or `select` on your lines are the waiters; then find which goroutine should unlock or receive.

PostgreSQL, while it hangs:
```sql
SELECT pid, pg_blocking_pids(pid) AS blocked_by, state, wait_event_type, wait_event,
       now() - xact_start AS xact_age, left(query, 200) AS query
FROM pg_stat_activity
WHERE cardinality(pg_blocking_pids(pid)) > 0
   OR pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity);
```
- A row with an empty `blocked_by` is the head of the chain.
- Head is `idle in transaction`: `query` is only its last statement. Find the code path that left the transaction open.
- `blocked_by` contains 0: a prepared transaction holds the lock.
- Columns of other users' sessions are NULL: the role needs `pg_read_all_stats`.
## Slow code
Measure first. Make the reproduction decide with a number, with a limit between the normal time and the reported one:
```
API=${API:-http://localhost:8080}
t=$(curl -fsS -o /dev/null -w '%{time_total}' --max-time 50 "$API/report")
awk -v t="$t" 'BEGIN{exit !(t<2)}' && ok "${t}s" || bug "${t}s, limit 2s"
```
For a request that never answers, treat curl exit 28 as the bug:
```
code=0; curl -fsS -o /dev/null --max-time 10 "$API/report" || code=$?
[ "$code" = 28 ] && bug "no answer in 10s"
[ "$code" = 0 ] && ok "answered"
```
SQL: `EXPLAIN (ANALYZE, BUFFERS)` really runs the statement. Wrap every write (sequence values consumed inside stay consumed):
```sql
BEGIN;
EXPLAIN (ANALYZE, BUFFERS) UPDATE orders SET total = total WHERE id = 42;
ROLLBACK;
```
Go with pprof:
```
curl -s -o cpu.out --max-time 40 'http://HOST:PORT/debug/pprof/profile?seconds=10' &
sleep 1
curl -s -o /dev/null -w '%{time_total}\n' --max-time 40 http://HOST:PORT/report
wait
go tool pprof -top BIN cpu.out
go tool pprof -list 'FuncName' BIN cpu.out
```
`Total samples` far below the request time printed by `curl` (not the profile duration) means the request is waiting (database, network, lock), not in CPU: put probes with timestamps around the calls.

Node: `node --cpu-prof --cpu-prof-dir=DIR script.js` writes the profile when the process exits by itself or through `process.exit`. A SIGINT or SIGTERM with no handler leaves no file, so profile a script that runs the slow function and ends. Top self time:
```
python3 -c 'import json,sys,collections;p=json.load(open(sys.argv[1]));n={x["id"]:x["callFrame"] for x in p["nodes"]};t=collections.Counter()
for i,d in zip(p["samples"],p["timeDeltas"]):t[(n[i]["functionName"],n[i]["url"],n[i]["lineNumber"]+1)]+=d
for k,v in t.most_common(10):print(v//1000,"ms",k)' DIR/*.cpuprofile
```
## Bugs that come and go
- `fixbug run --times 20`, and give the Bash call more time than tries x timeout.
- After the fix, plain `fixbug run` repeats `ceil(3 x tries / bug count)` times: 2 bugs in 20 means 30 tries. If the bug still came as often as before, that many OK in a row would happen in less than 5 % of cases. A bug that only became rarer can still pass, so say in the report how many tries it was. Fewer tries do not count as proof.
- Low rate: add load in the script, the checked request between the loop and `wait`, and reproduce again before fixing. A script changed after the fix voids the proof.
```
for i in $(seq 20); do curl -s -o /dev/null --max-time 10 "$API/orders" & done
code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "$API/orders/42")
wait
```
- Do not widen the window with a sleep in project code: it is not a probe, and the gate refuses it.
## It worked before
Bisect in a separate worktree. Keep the wrapper and the build output outside it, in one temporary folder:
```
#!/bin/bash
here=$(cd "$(dirname "$0")" && pwd)
go build -o "$here/app" ./cmd/svc || exit 125
PORT=18777 "$here/app" & app=$!
trap 'kill $app; wait $app' EXIT
for i in $(seq 50); do curl -s -o /dev/null http://127.0.0.1:18777/ && break; sleep 0.2; done
kill -0 $app || exit 125
code=0; API=http://127.0.0.1:18777 bash REPRO || code=$?
case $code in 11) exit 0 ;; 10) exit 1 ;; *) exit 125 ;; esac
```
- `REPRO` is `$FIXBUG_HOME/<tag>/repro.sh` (default home `~/.cache/fix-bug`). `fixbug end` deletes it.
- Replace the build, start and port lines with the project's own. Use a free port and make the script read it (`API=${API:-...}`), or every step tests the app that is already running.
- Copy untracked files the build or start needs (`.env`, local config) into the worktree.
```
git -C REPO worktree add --detach TMP/wt BAD
cd TMP/wt
git bisect start BAD GOOD
git bisect run TMP/step.sh
git bisect reset
git -C REPO worktree remove TMP/wt
```
- Before `bisect run`, check that the wrapper exits 0 at GOOD and 1 at BAD.
- `worktree remove` refuses when untracked files are left: add `--force` for this throwaway worktree only.
- The first bad commit narrows the search; `cause` still needs the file:line and runtime evidence.

## Debugger
Use it instead of probes when you do not know which variables matter, need the stack that reaches a line, or cannot rebuild and restart. For a few known values, use probes. Do not set up `node --inspect` when probes can log the value.

Build with `-gcflags='all=-N -l'` when you can. Init file `dlv.init`:
```
break svc.go:71
continue
print total
locals
stack 5
clearall
exit
```
- Running server: start `printf 'n\n' | TERM=dumb dlv attach PID --init dlv.init --allow-non-terminal-interactive=true > dlv.txt 2>&1` in the background, wait for `Breakpoint 1 set`, then `fixbug run`, then `fixbug add < dlv.txt`.
- One-shot program: `TERM=dumb dlv exec BIN --init dlv.init --allow-non-terminal-interactive=true </dev/null > dlv.txt 2>&1`.
- The whole process is stopped while the breakpoint is being handled, so the request waits.
- Breakpoint never hit: `kill -INT` the dlv PID. It runs the rest of the init file and detaches. That line was not reached.
- A local assigned on the breakpoint line does not hold its new value yet: break on the next line.
