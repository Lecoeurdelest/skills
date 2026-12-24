# Probes

## No event arrives

Go down the list and stop at the first check that fails.

1. `fixbug logs` shows late events of the last run: make the script wait for the work to finish. Events that only `fixbug logs --run all` shows were written before that run started: the script did not trigger them.
2. Find what serves the request: `lsof -nP -iTCP:PORT -sTCP:LISTEN`, then `ps -o user=,lstart=,command= -p PID`.
3. Started before the probe edit, or its binary is older than the edit: rebuild, restart, run again.
4. `lsof -a -p PID -d cwd` or the command path points to another checkout or an installed copy: probe and build that one (`fixbug root DIR`), or start the app from the session root.
5. Put one probe on the first line of the entry point (handler, `main`, event callback). It reports and the others do not: the path breaks further on, so move probes down from the entry to the branch that leaves it.
6. The entry probe is silent too: test the way out. HTTP probes: from where the code runs, `curl http://127.0.0.1:PORT/TAG` must print `fixbug`; if not, run `fixbug status` (it restarts a dead collector) and try again; if the port differs from the one in the probe lines, take the new line from `fixbug probe js`. File probes: the app's user must be able to write the events file, which only your own user can. Neither works: use `fixbug probe text`. An events file over 20 MB drops new Go and HTTP events: see Many events.

## Browser pages

- Read the browser console first: it names a blocked request.
- `Content-Security-Policy`: `connect-src`, or `default-src` when there is no `connect-src`, must allow `http://127.0.0.1:PORT`. Check `curl -sI URL` and the page's `<meta>` tags. Changing the policy is not a probe: use the console.
- Page served from a public address (Chrome 142 or later) or a local-network address: Chrome asks the user for permission before the page calls 127.0.0.1, and refuses without asking when the page is `http://`. Ask the user to allow it, or use the console. A page served from localhost is not affected.
- The page navigates away right after the probe: add `keepalive:true` (body limit 64 KiB).
- Console fallback, one statement so that `clean` removes it:

```
console.log("TAG H1 Cart.tsx:42", JSON.stringify({total,count}));
```

Read the console with your browser tools, filtered by the tag, and pipe the lines into `fixbug add`. Without browser tools, ask the user to paste them and run `add` yourself. For a manual run, `add` before `result`.

## Containers and devices

The events file is a path on this machine. Inside a container the Go probe writes nothing, and the node and python probes throw because the folder does not exist: do not put those two there.

- Docker Desktop, code running in the container: for JavaScript use the `probe js` line with `host.docker.internal` instead of `127.0.0.1`. First check inside the container that `curl http://host.docker.internal:PORT/TAG` prints `fixbug`.
- A page served by a container but running in the host browser keeps `127.0.0.1`.
- Docker Engine on Linux: a container on its own network cannot reach a collector that listens on 127.0.0.1. With `--network host` it can.
- Otherwise print a text probe to the app log and import it:

```
docker logs --since 5m NAME 2>&1 | grep TAG | fixbug add
docker compose logs --no-log-prefix --since 5m SERVICE 2>&1 | grep TAG | fixbug add
```

- Android emulator: `10.0.2.2` is this machine's 127.0.0.1. Apps targeting API 28 or later block plain HTTP unless their config allows it; if it does not, log with `Log.d("fixbug", "TAG H1 Cart.kt:42 total=" + total);` and run `adb logcat -d | grep TAG | fixbug add`.

## Servers you cannot reach

1. `fixbug probe text`. Start the statement with `fmt.`, `log.`, `logger.`, `console.`, `print(` or `println(`, or `clean` leaves it for you to remove by hand.
2. In Go, `println("TAG H1 svc.go:71", "total", total)` needs no import. Pass only strings, numbers and booleans: pointers and maps print as addresses, structs do not compile.
3. The user deploys. If that needs a commit, ask first.
4. `fixbug run --manual "<steps>"`. Ask the user to do the steps and send the lines from `grep TAG app.log`.
5. `fixbug add` (200 lines at most), then `fixbug result bug "<what they saw>" --by user`.
6. `fixbug clean` before the next deployment, unless that one is meant to collect more.

## Bundled and minified code

- Put probes into the source, never into the bundle, and run the development build.
- No events: search the served files for the tag. Not there: the bundle is stale or built from another folder.
- Write `at` as the source file and line.

## Many events

- Put the record id into the values of each probe, then `fixbug logs --run all --find ID`.
- Narrow with `--hyp H2`; raise `--limit` or add `--full` when lines or values are cut.
- `compare` pairs the n-th event of a probe in both runs: make each run process one record of its own, or the first difference is only a different record.
- Keep probes out of hot loops and do not add an `if` around one. Storing stops at 20 MB for the Go and HTTP probes and the file is never emptied: `fixbug clean`, `fixbug end --because "events file full"`, then `start` and reproduce again with fewer probes.
