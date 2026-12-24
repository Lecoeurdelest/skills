#!/usr/bin/env python3
import argparse
import collections
import contextlib
import fcntl
import hashlib
import http.client
import http.server
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import time

SCRIPT = os.path.realpath(__file__)
BIG_FILE = 2 * 1024 * 1024
NOTHING_LEFT = hashlib.sha1(b"").hexdigest()
BINARY_PROBE = 8000
EVENTS_LIMIT = 20 * 1024 * 1024
BODY_LIMIT = 256 * 1024
IDLE_LIMIT = 6 * 3600
WALK_LIMIT = 5000
WALK_SKIP = {".git", "node_modules", "vendor", "dist", "build", ".next", ".venv", "venv", "__pycache__", "target"}
DEFAULT_TIMEOUT = 60
CALLER_LIMIT = 100
DOCUMENT_SUFFIXES = (".md", ".txt", ".rst", ".adoc")
TAG_PATTERN = re.compile(r"fixbug[0-9a-f]{6}\Z")


class Refused(Exception):
    pass


class Misuse(Exception):
    pass


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def read_lines(path):
    try:
        text = read_bytes(path).decode("utf-8", "surrogateescape")
    except FileNotFoundError:
        return []
    return [line for line in text.split("\n") if line]


def file_size(path):
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def write_atomically(path, data, mode=0o600):
    descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".fixbug-")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def append_private(path, data):
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(descriptor, data)
    finally:
        os.close(descriptor)


def append_line(path, text):
    append_private(path, (text + "\n").encode("utf-8", "surrogateescape"))


def git(root, *arguments):
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", root, *arguments], capture_output=True)
    except FileNotFoundError:
        return None


def git_output(root, *arguments):
    done = git(root, *arguments)
    return None if done is None or done.returncode else done.stdout


def git_names(root, *arguments):
    output = git_output(root, *arguments)
    if output is None:
        raise Refused(f"git could not read {root}: check that `git status` works there.")
    return [os.fsdecode(name) for name in output.split(b"\0") if name]


def inside(path, folder):
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def same_file(first, second):
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def resolve_in_roots(text, roots):
    if os.path.isabs(text):
        path = os.path.realpath(text)
        return path if os.path.exists(path) else None
    found = []
    for root in roots:
        path = os.path.realpath(os.path.join(root, text))
        if os.path.exists(path) and inside(path, root) and path not in found:
            found.append(path)
    if len(found) > 1:
        raise Refused(f"{text} exists in several roots. Give the absolute path:\n" + "\n".join(found))
    return found[0] if found else None


def short_path(path, roots):
    for root in sorted(roots, key=len, reverse=True):
        if path != root and inside(path, root):
            return os.path.relpath(path, root)
    return path


def names_of(paths, roots):
    return ", ".join(short_path(path, roots) for path in paths)


def script_command():
    return shlex.quote(SCRIPT)


def home_folder():
    return os.path.realpath(os.path.expanduser(os.environ.get("FIXBUG_HOME") or "~/.cache/fix-bug"))


def conversation_id():
    return os.environ.get("CLAUDE_CODE_SESSION_ID", "")


class Session:
    def __init__(self, tag):
        self.tag = tag
        self.folder = os.path.join(home_folder(), tag)

    def path(self, *names):
        return os.path.join(self.folder, *names)

    def events_path(self):
        return self.path("events.ndjson")

    def read(self):
        try:
            return json.loads(read_bytes(self.path("session.json")).decode("utf-8"))
        except (OSError, ValueError) as error:
            raise Refused(f"Session {self.tag} cannot be read: {error}. Check the folder under FIXBUG_HOME.")

    def write(self, state):
        write_atomically(self.path("session.json"), json.dumps(state).encode("utf-8"))

    @contextlib.contextmanager
    def changing(self):
        with open(self.path("lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.read()
            close_dead_runs(state)
            yield state
            self.write(state)


def new_state(tag, bug, expected, source):
    return {
        "tag": tag, "claude_session": conversation_id(), "created": time.time(), "roots": [], "repository_ids": {},
        "bug": bug, "expected": expected, "source": source, "runs": [], "hyps": [], "cause": None, "waiver": None,
        "waivers": [], "failed": [], "undo": [], "states": {}, "gate_edits": 0, "helpers": [], "probed": False,
        "collector": False, "cleaned_run": None, "reproduction": None, "proof": None, "manual_steps": "",
    }


def create_session_folder():
    os.makedirs(home_folder(), mode=0o700, exist_ok=True)
    while True:
        session = Session("fixbug" + secrets.token_hex(3))
        try:
            os.mkdir(session.folder, 0o700)
        except FileExistsError:
            continue
        os.mkdir(session.path("runs"), 0o700)
        for name in ("lock", "events.ndjson", "touched", "edits"):
            append_private(session.path(name), b"")
        return session


def open_sessions():
    try:
        names = os.listdir(home_folder())
    except FileNotFoundError:
        return []
    found = []
    for session in map(Session, filter(TAG_PATTERN.match, names)):
        with contextlib.suppress(Refused):
            found.append((session, session.read()))
    return sorted(found, key=lambda pair: pair[1]["created"])


def session_of_conversation(conversation):
    mine = [pair for pair in open_sessions() if pair[1]["claude_session"] == conversation]
    return mine[-1] if mine else None


def age(created):
    seconds = max(0, int(time.time() - created))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def describe_open_sessions():
    sessions = open_sessions()
    if not sessions:
        return "There is no open session. Start one with: start --bug TEXT --expected TEXT --source TEXT"
    lines = [f"{s['tag']}  {age(s['created'])}  {s['roots'][0]}  {cut(s['bug'], 80)}" for _, s in sessions]
    return "\n".join(["Open sessions:", *lines, "Continue one with: status --session TAG"])


def select_session(tag):
    if tag:
        if not TAG_PATTERN.match(tag) or not os.path.isdir(Session(tag).folder):
            raise Refused(f"No open session {tag}.\n" + describe_open_sessions())
        session = Session(tag)
        adopt(session)
        return session
    mine = session_of_conversation(conversation_id())
    if mine:
        return mine[0]
    raise Refused("This conversation has no open session.\n" + describe_open_sessions())


def adopt(session):
    conversation = conversation_id()
    if conversation and session.read()["claude_session"] != conversation:
        with session.changing() as state:
            state["claude_session"] = conversation
        print(f"Continuing {session.tag}, started in another conversation")


def existing_roots(state):
    return [root for root in state["roots"] if os.path.isdir(root)]


def project_root(folder):
    folder = os.path.realpath(folder)
    if not os.path.isdir(folder):
        raise Refused(f"{folder} is not a folder.")
    top = git_output(folder, "rev-parse", "--show-toplevel")
    root = os.path.realpath(os.fsdecode(top.rstrip(b"\n"))) if top else folder
    if root == os.sep or inside(os.path.realpath(os.path.expanduser("~")), root):
        raise Refused(f"{root} is too wide to be a project root. Give the project folder with --root.")
    return root


def repository_of(folder):
    while True:
        marker = os.path.join(folder, ".git")
        if os.path.isdir(marker):
            return folder, os.path.realpath(marker)
        if os.path.isfile(marker):
            match = re.match(rb"gitdir:[ \t]*([^\r\n]+)", read_bytes(marker))
            if match:
                target = os.path.join(folder, os.fsdecode(match[1]))
                return folder, os.path.realpath(target.split("/worktrees/")[0])
        parent = os.path.dirname(folder)
        if parent == folder:
            return None, None
        folder = parent


def add_root(state, root):
    state["roots"].append(root)
    state["repository_ids"][root] = repository_of(root)[1]
    start = code_state(root, state["tag"])
    state["states"][root] = {"start": start, "gate": start if gate_open(state) else None}


def include_root(state, folder):
    root = project_root(folder)
    if root not in state["roots"]:
        add_root(state, root)
        print(f"Added root {root}")
    return root


def gate_open(state):
    return bool(state["cause"] or state["waiver"])


def undecided_hypotheses(state):
    return [f"H{number}" for number, hyp in enumerate(state["hyps"], 1) if not hyp["verdict"]]


def hypothesis_gaps(state):
    undecided = undecided_hypotheses(state)
    if undecided:
        return ["a verdict for " + ", ".join(undecided)]
    if state["hyps"] and not any(hyp["verdict"] == "confirmed" for hyp in state["hyps"]):
        return ["a confirmed hypothesis (all are rejected)"]
    return []


def missing_conditions(state):
    if gate_open(state):
        return []
    missing = [] if state["reproduction"] else ["a run that shows the bug"]
    return [*missing, *hypothesis_gaps(state), "the cause (cause --at FILE:LINE --wrong EVIDENCE --why TEXT)"]


def gate_line(state):
    if state["waiver"]:
        return "Gate: OPEN (waived)"
    if state["cause"]:
        return "Gate: OPEN"
    return "Gate: CLOSED. Missing: " + "; ".join(missing_conditions(state))


def command_start(arguments):
    mine = session_of_conversation(conversation_id())
    if mine:
        tag = mine[0].tag
        raise Refused(f"This conversation already has the open session {tag} ({cut(mine[1]['bug'], 80)}).\n"
                      f"End it first: clean --session {tag}, then end --session {tag} --because \"<why>\"")
    if not arguments.bug.strip() or not arguments.expected.strip():
        raise Refused("--bug and --expected must say what happens and what should happen.")
    roots = list(dict.fromkeys(project_root(root) for root in arguments.root or [os.getcwd()]))
    check_source(arguments.source, roots)
    session = create_session_folder()
    try:
        state = new_state(session.tag, arguments.bug, arguments.expected, arguments.source)
        for root in roots:
            add_root(state, root)
        session.write(state)
    except BaseException:
        shutil.rmtree(session.folder, ignore_errors=True)
        raise
    print(f"Session {session.tag}")
    for root in roots:
        print(f"Root: {root}")
    warn_about_leftovers(session, roots)
    print("Next: reproduce the bug with `run -` (a script that ends in ok or bug) or `run --manual \"<steps>\"`.")


def check_source(source, roots):
    if source == "crash" or re.match(r"https?://\S+\Z", source):
        return
    if source.startswith("user:"):
        if source[len("user:"):].strip():
            return
    else:
        for path in (source, re.sub(r"(?:#.*|:\d+)\Z", "", source)):
            if path and resolve_in_roots(path, roots):
                return
    raise Refused(f"--source {source!r} does not say where the right result is written. Use \"user: <their words>\", "
                  "crash, a URL or the path of a document. If you have none, ask the user what the right result is.")


def warn_about_leftovers(session, roots):
    for other, state in open_sessions():
        if other.tag != session.tag and set(state["roots"]) & set(roots) and files_with_tag(other, state):
            print(f"Warning: session {other.tag} ({age(state['created'])} old) left probes here. "
                  f"Remove them: {script_command()} clean --session {other.tag}")


def command_root(arguments):
    if not os.path.isabs(arguments.dir):
        raise Misuse("root needs an absolute folder path.")
    session = select_session(arguments.session)
    with session.changing() as state:
        root = include_root(state, arguments.dir)
    print(f"Root of {session.tag}: {root}")


SCRIPT_HEADER = b"""#!/bin/bash
set -euo pipefail
bug() { printf 'BUG: %s\\n' "$*"; exit 10; }
ok() { printf 'OK: %s\\n' "$*"; exit 11; }
"""


def command_run(arguments):
    if arguments.manual is not None:
        if arguments.script or arguments.times or arguments.timeout:
            raise Misuse("run --manual takes only the steps.")
        return open_manual_run(select_session(arguments.session), arguments.manual)
    session = select_session(arguments.session)
    script = session.path("repro.sh")
    if arguments.script == "-":
        store_script(script)
    elif not os.path.exists(script):
        raise Refused("There is no stored script yet. Send one with: run - <<'EOF' ... EOF")
    return run_script(session, script, arguments.times, arguments.timeout or DEFAULT_TIMEOUT)


def store_script(script):
    body = sys.stdin.buffer.read()
    if not body.strip():
        raise Refused("No script on standard input. Send one that ends with ok or bug.")
    write_atomically(script, SCRIPT_HEADER + body.rstrip(b"\n") + b"\n")


def run_script(session, script, requested_times, timeout):
    interrupted = []
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda received, frame: interrupted.append(received))
    with session.changing() as state:
        times = requested_times or default_times(session, state)
        warnings = collector_warnings(session, state)
        run = open_run(session, state, "script")
        run["script_hash"] = hashlib.sha256(read_bytes(script)).hexdigest()
        roots = existing_roots(state)
    if not roots:
        raise Refused("No root of the session exists any more.")
    if times * timeout > CALLER_LIMIT:
        print(f"This can take {times * timeout:g} s: give the calling command a longer time limit, "
              "or run it in the background.", flush=True)
    started = time.monotonic()
    tries = execute_tries(session, script, roots[0], run["n"], times, timeout, interrupted)
    elapsed = time.monotonic() - started
    if not interrupted:
        wait_for_events(session)
    stopped = bool(interrupted)
    bugs = sum(outcome == "bug" for outcome, _ in tries)
    correct = not stopped and len(tries) == times and all(outcome == "correct" for outcome, _ in tries)
    result = "bug" if bugs else "correct" if correct else "inconclusive"
    with session.changing() as state:
        run = state["runs"][run["n"] - 1]
        run.update(result=result, tries=len(tries), bugs=bugs)
        notes = apply_run(session, state, run)
        report = run_report(session, state, run, warnings + notes, output=True)
    print(headline(run, tries, elapsed, timeout))
    if stopped:
        print(f"Interrupted: {len(tries)} of {times} tries finished.")
    print("\n".join(report))
    return 1 if stopped else 0


def default_times(session, state):
    return tries_needed(state["reproduction"]) if fix_files(session, state)[1] else 1


def open_run(session, state, kind):
    for earlier in state["runs"]:
        if earlier["kind"] == "manual" and earlier["result"] is None:
            earlier["result"] = "inconclusive"
    run = {"n": len(state["runs"]) + 1, "kind": kind, "offset": file_size(session.events_path()), "result": None,
           "pid": os.getpid(), "tries": 0, "bugs": 0, "script_hash": None, "seen": ""}
    state["runs"].append(run)
    return run


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def close_dead_runs(state):
    for run in state["runs"]:
        if run["result"] is None and run["kind"] == "script" and not process_alive(run["pid"]):
            run["result"] = "inconclusive"


def execute_tries(session, script, folder, number, times, timeout, interrupted):
    tries = []
    descriptor = os.open(session.path("runs", f"{number}.txt"), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a+b", buffering=0) as output:
        for attempt in range(1, times + 1):
            if interrupted:
                break
            if times > 1:
                separate_try(output, attempt)
            start = os.fstat(descriptor).st_size
            code = execute_once(script, folder, output, timeout, interrupted)
            if interrupted and code is None:
                break
            output.seek(start)
            tries.append((classify(code, output.read().decode("utf-8", "replace")), code))
    return tries


def separate_try(output, attempt):
    size = os.fstat(output.fileno()).st_size
    if size:
        output.seek(size - 1)
        if output.read(1) != b"\n":
            output.write(b"\n")
    output.write(f"--- try {attempt}\n".encode())


def execute_once(script, folder, output, timeout, interrupted):
    process = subprocess.Popen(["/bin/bash", script], cwd=folder, stdin=subprocess.DEVNULL, stdout=output,
                               stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + timeout
    while process.poll() is None and not interrupted and time.monotonic() < deadline:
        time.sleep(0.02)
    code = process.poll()
    end_group(process)
    return code


def signal_group(group, number):
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def end_group(process):
    for number, patience in ((signal.SIGTERM, 2), (signal.SIGKILL, 1)):
        if not signal_group(process.pid, number):
            break
        deadline = time.monotonic() + patience
        while time.monotonic() < deadline and (process.poll() is None or signal_group(process.pid, 0)):
            time.sleep(0.02)
    process.wait()


def classify(code, output):
    lines = output.split("\n")
    if code == 10 and any(line.startswith("BUG: ") for line in lines):
        return "bug"
    if code == 11 and any(line.startswith("OK: ") for line in lines):
        return "correct"
    return "untested"


def headline(run, tries, elapsed, timeout):
    number = run["n"]
    if run["result"] == "bug":
        return f"r{number}: BUG in {run['bugs']} of {run['tries']} tries ({elapsed:.1f}s)"
    if run["result"] == "correct":
        return f"r{number}: OK in {run['tries']} of {run['tries']} tries"
    codes = [code for outcome, code in tries if outcome == "untested"]
    if not codes:
        return f"r{number}: COULD NOT TEST (exit code none, the run did not finish)"
    if codes[0] is None:
        return f"r{number}: COULD NOT TEST (exit code none, timed out after {timeout:g} s)"
    return f"r{number}: COULD NOT TEST (exit code {codes[0]})\nThe script ended without calling ok or bug."


def output_lines(session, run):
    if run["kind"] == "manual":
        return [run["seen"]] if run["seen"] else []
    try:
        text = read_bytes(session.path("runs", f"{run['n']}.txt")).decode("utf-8", "replace")
    except FileNotFoundError:
        return []
    lines = [line.rstrip("\r") for line in text.split("\n")]
    return lines[:-1] if lines[-1] == "" else lines


def run_report(session, state, run, notes, output):
    tag = state["tag"]
    report = []
    if output:
        lines = output_lines(session, run)
        markers = [line for line in lines if line.startswith(("BUG: ", "OK: "))]
        report += [shown(markers[-1], tag, 300)] if markers else []
        left = max(0, len(lines) - 30)
        report += [f"Output ({left} earlier lines left out):" if left else "Output:"] if lines else []
        report += ["  " + shown(line, tag, 300) for line in lines[-30:]]
    events = [event for event in read_events(session, state) if event["run"] == run["n"]]
    report += ["Events:", *format_events(events, state)] if events else ["Events: none"]
    if state["probed"] and not events:
        report.append("Warning: probes were handed out but this run has no events. The app was probably not rebuilt "
                      "or restarted, or it runs from another folder.")
    return [*report, *notes, gate_line(state)]


def open_manual_run(session, steps):
    with session.changing() as state:
        if not state["manual_steps"]:
            state["manual_steps"] = steps
        elif steps and steps != state["manual_steps"]:
            print("The steps stored first are kept.")
        warnings = collector_warnings(session, state)
        run = open_run(session, state, "manual")
    for warning in warnings:
        print(warning)
    print(f"r{run['n']} is open. Steps: {state['manual_steps'] or '(none stored)'}")
    print("Do them, then record: result bug|correct|inconclusive \"<what you saw>\" --by user|claude")


def command_result(arguments):
    session = select_session(arguments.session)
    wait_for_events(session)
    with session.changing() as state:
        waiting = [run for run in state["runs"] if run["kind"] == "manual" and run["result"] is None]
        if not waiting:
            raise Refused("No manual run is waiting for a result. Open one with: run --manual \"<steps>\"")
        run = waiting[-1]
        run.update(result=arguments.result, tries=1, bugs=int(arguments.result == "bug"),
                   seen=" ".join(arguments.text), by=arguments.by)
        notes = apply_run(session, state, run)
        report = run_report(session, state, run, notes, output=False)
    print(f"r{run['n']}: {run['result']} (seen by {run['by']}): {shown(run['seen'], session.tag, 300)}")
    print("\n".join(report))


def edits_since_gate(session, state):
    return read_lines(session.path("edits"))[state["gate_edits"]:]


def fix_files(session, state):
    if not gate_open(state):
        return [], []
    changed = changed_since(state, "gate")
    accepted = set(edits_since_gate(session, state)) | tracked_files(state, changed)
    return changed, [path for path in changed if path in accepted]


def tries_needed(reproduction):
    if not reproduction or reproduction["bugs"] == reproduction["tries"]:
        return 1
    return math.ceil(3 * reproduction["tries"] / reproduction["bugs"])


def apply_run(session, state, run):
    notes = []
    changed, fix = fix_files(session, state)
    if run["result"] == "bug" and fix:
        notes += record_failed_fix(session, state, run, changed)
    elif run["result"] == "bug":
        state["reproduction"] = reproduction_of(run)
    elif run["result"] == "correct" and fix:
        notes.append(judge_proof(state, run))
    elif run["result"] == "correct" and gate_open(state):
        notes.append("The bug is gone although no code changed: it may come and go, "
                     "or something outside the code changed.")
    if not any(states["gate"] for states in state["states"].values()):
        early = changed_since(state, "start")
        if early:
            notes.append(f"Changed before the gate opened: {names_of(early, state['roots'])}. "
                         "Reverse them if you made the change, go on if the user did.")
    return notes


def reproduction_of(run):
    return {"run": run["n"], "kind": run["kind"], "tries": run["tries"], "bugs": run["bugs"],
            "script_hash": run["script_hash"]}


def record_failed_fix(session, state, run, changed):
    edits = set(edits_since_gate(session, state))
    edited = [path for path in changed if path in edits]
    others = [path for path in changed if path not in edits]
    state["failed"].append({"cause": state["cause"], "files": changed, "run": run["n"]})
    state["reproduction"] = state["reproduction"] or reproduction_of(run)
    state.update(cause=None, waiver=None, proof=None, undo=edited)
    count = len(state["failed"])
    notes = [f"Fix {count} of 3 failed. The events of r{run['n']} are the evidence for the next cause."]
    if edited:
        notes.append(f"Reverse your edits in: {names_of(edited, state['roots'])}")
    if others:
        notes.append(f"Also changed, but not through Edit or Write: {names_of(others, state['roots'])}. "
                     "Reverse them only if you made the change.")
    if count >= 3:
        notes.append("Three fixes failed: stop and tell the user what you tried and what each run showed.")
    return notes


def judge_proof(state, run):
    before = state["reproduction"]
    if not before:
        return "No run showed the bug before this fix, so this run proves nothing."
    if (before["kind"], before["script_hash"]) != (run["kind"], run["script_hash"]):
        return (f"This proof does not count: the script or the way of running changed since r{before['run']}. "
                "Take the fix out, run the new script once to show the bug, then put the fix back.")
    needed = tries_needed(before)
    if run["tries"] < needed:
        return (f"Not proven yet: the bug showed in {before['bugs']} of {before['tries']} tries, "
                f"so {needed} tries are needed. Run: run --times {needed}")
    state["proof"] = {"before": before["run"], "after": run["n"], "kind": run["kind"]}
    return f"Proven: r{before['run']} BUG -> r{run['n']} OK"


def hypothesis_lines(state, limit=None):
    lines = []
    for number, hyp in enumerate(state["hyps"][:limit], 1):
        proof = f" ({' '.join(hyp['evidence'])}: {cut(hyp['why'], 80)})" if hyp["verdict"] else ""
        lines.append(f"H{number} [{hyp['verdict'] or 'open'}] {cut(hyp['text'], 120)}{proof}")
    if limit and len(state["hyps"]) > limit:
        lines.append(f"... {len(state['hyps']) - limit} more hypotheses")
    return lines


def command_hyp(arguments):
    session = select_session(arguments.session)
    with session.changing() as state:
        for text in arguments.text:
            state["hyps"].append({"text": text, "verdict": None, "evidence": [], "why": ""})
    print("\n".join(hypothesis_lines(state)))


def command_verdict(arguments):
    session = select_session(arguments.session)
    with session.changing() as state:
        number = int(arguments.hypothesis[1:])
        if not 1 <= number <= len(state["hyps"]):
            raise Refused(f"There is no hypothesis {arguments.hypothesis}. Add it with: hyp TEXT")
        cited, problems = resolve_evidence(session, state, arguments.evidence)
        if problems:
            raise Refused("\n".join(problems))
        state["hyps"][number - 1].update(verdict=arguments.verdict, evidence=arguments.evidence, why=arguments.why)
    print("\n".join([f"{arguments.hypothesis} {arguments.verdict}", *cited_lines(cited), gate_line(state)]))


def resolve_evidence(session, state, references):
    events = read_events(session, state)
    cited, problems = [], []
    for reference in references:
        found = cite(session, state, events, reference)
        cited += found
        if not found:
            problems.append(f"no such evidence: {reference} (see logs, or the output of the run)")
    return cited, problems


def cite(session, state, events, reference):
    match = re.fullmatch(r"e(\d+)(?:-e(\d+))?", reference)
    if match:
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= len(events):
            return []
        return [{"key": f"e{event['id']}", "run": event["run"], "text": event["search"],
                 "line": f"e{event['id']} {event_line(event, state)}"} for event in events[first - 1:last]]
    match = re.fullmatch(r"r(\d+)(?::(.+))?", reference, re.DOTALL)
    if not match or not 1 <= int(match[1]) <= len(state["runs"]):
        return []
    number, wanted, tag = int(match[1]), match[2], state["tag"]
    lines = output_lines(session, state["runs"][number - 1])
    return [{"key": f"r{number}:{position}", "run": number, "text": line, "line": f"r{number}: {shown(line, tag, 300)}"}
            for position, line in enumerate(lines, 1)
            if wanted is None or wanted in line or wanted in redact(line, tag)]


def cited_lines(cited):
    lines = [item["line"] for item in cited]
    if len(lines) > 20:
        return [*lines[:5], f"... {len(lines) - 20} lines left out ...", *lines[-15:]]
    return lines


def locate(state, place):
    match = re.fullmatch(r"(.+):(\d+)", place)
    if not match:
        raise Misuse(f"--at needs FILE:LINE, not {place}")
    try:
        path = resolve_in_roots(match[1], state["roots"])
    except Refused as ambiguous:
        return None, str(ambiguous)
    if not path or not os.path.isfile(path) or not any(inside(path, root) for root in state["roots"]):
        return None, f"{match[1]} is not a file in a root of the session"
    data = read_bytes(path)
    count = data.count(b"\n") + bool(data and not data.endswith(b"\n"))
    number = int(match[2])
    if not 1 <= number <= count:
        return None, f"{match[1]} has {count} lines, so there is no line {number}"
    return (short_path(path, state["roots"]), os.path.basename(path), number), None


def names_a_place(cited, places):
    return any(re.search(rf"(?<![\w.-]){re.escape(os.path.basename(place))}(?!\d)", item["text"])
               for item in cited for place in places)


def still_to_undo(state):
    if not state["undo"]:
        return []
    changed = set(changed_since(state, "gate"))
    return [path for path in state["undo"] if path in changed]


def command_cause(arguments):
    session = select_session(arguments.session)
    with session.changing() as state:
        places, problems = [], []
        if not state["reproduction"] and not state["waiver"]:
            problems.append("no run shows the bug: use run - with a script that ends in ok or bug, or run --manual")
        problems += ["missing " + gap for gap in hypothesis_gaps(state)]
        for at in arguments.at:
            place, problem = locate(state, at)
            places += [place] if place else []
            problems += [problem] if problem else []
        wrong, wrong_problems = resolve_evidence(session, state, arguments.wrong)
        right, right_problems = resolve_evidence(session, state, arguments.right or [])
        problems += wrong_problems + right_problems
        problems += evidence_problems(state, arguments, wrong, right)
        if problems:
            raise Refused("Cannot record the cause:\n- " + "\n- ".join(dict.fromkeys(problems)))
        evidence = [*("wrong: " + line for line in cited_lines(wrong)),
                    *("right: " + line for line in cited_lines(right))]
        state["cause"] = {"at": [f"{path}:{number}" for path, _, number in places], "why": arguments.why,
                          "evidence": evidence}
        open_gate(session, state)
    print("\n".join([*evidence, "GATE OPEN"]))
    print("Next: tell the user the bug, the cause and the planned fix, then edit.")


def evidence_problems(state, arguments, wrong, right):
    problems = []
    if {item["key"] for item in wrong} & {item["key"] for item in right}:
        problems.append("--right and --wrong name the same evidence")
    if not arguments.right and not names_a_place(wrong, arguments.at):
        problems.append("--right is missing: cite the last place where the value was still right "
                        "(or evidence that names FILE:LINE of --at, such as a stack trace)")
    left = still_to_undo(state)
    if left:
        problems.append(f"edits of a failed fix are still in the code: {names_of(left, state['roots'])}. Reverse them. "
                        "If the rest of the difference is the user's own work, the user has to confirm it "
                        "and `waive` records the answer")
    failed = state["failed"]
    if failed and (wrong or right) and not any(item["run"] >= failed[-1]["run"] for item in wrong + right):
        problems.append(f"cite evidence from r{failed[-1]['run']}, the run of the failed fix, or later")
    if len(failed) >= 3 and not state["waiver"]:
        problems.append("three fixes failed: stop and report to the user")
    return problems


def open_gate(session, state):
    for root in existing_roots(state):
        state["states"][root]["gate"] = code_state(root, state["tag"])
    state.update(gate_edits=len(read_lines(session.path("edits"))), undo=[], proof=None)


def command_waive(arguments):
    session = select_session(arguments.session)
    words = " ".join(arguments.text)
    if not words.strip():
        raise Refused("waive needs the user's own words.")
    with session.changing() as state:
        state["waiver"] = words
        state["waivers"].append(words)
        open_gate(session, state)
    print(f"Waiver recorded: {words}")
    print("GATE OPEN for one fix attempt.")


PROBE_RULES = ("Rules: one statement on its own line, nothing else added. Plain values only: no secrets, "
               "no DOM nodes, events or other cyclic objects.")


def command_probe(arguments):
    if arguments.language == "go" and not arguments.dir:
        raise Misuse("probe go needs the folder of each package that gets a probe.")
    if arguments.language != "go" and arguments.dir:
        raise Misuse(f"probe {arguments.language} takes no folder.")
    session = select_session(arguments.session)
    with session.changing() as state:
        state["probed"] = True
        lines = PROBES[arguments.language](session, state, arguments.dir)
    print("\n".join([*lines, PROBE_RULES]))


def probe_go(session, state, folders):
    packages = []
    for text in folders:
        folder = resolve_in_roots(text, state["roots"])
        if not folder or not os.path.isdir(folder):
            raise Refused(f"{text} is not a folder in a root of the session.")
        packages.append((folder, package_name(folder, state["tag"])))
    lines = []
    for folder, package in packages:
        if root_of(os.path.join(folder, "probe.go"), state["roots"]) is None:
            include_root(state, folder)
        helper = os.path.join(folder, f"{state['tag']}_probe.go")
        write_atomically(helper, go_helper(state["tag"], package, session.events_path()), 0o644)
        state["helpers"] = list(dict.fromkeys([*state["helpers"], helper]))
        lines.append(f"Helper written: {helper} (package {package})")
    return [*lines, "Probe line:", f"{state['tag']}(\"H1\", \"total\", total, \"count\", n)"]


def probe_js(session, state, folders):
    state["collector"] = True
    port, warnings = ensure_collector(session)
    if not port:
        raise Refused("\n".join(warnings))
    address = f"http://127.0.0.1:{port}/{session.tag}"
    return [*warnings, "Probe line:",
            f"fetch(\"{address}\",{{method:\"POST\",body:JSON.stringify({{h:\"H1\",at:\"Cart.tsx:42\","
            "d:{total,count}})}).catch(()=>{});",
            "Add keepalive:true when the page navigates away right after the line. Inside a container use "
            "host.docker.internal instead of 127.0.0.1."]


def probe_node(session, state, folders):
    events = json.dumps(session.events_path(), ensure_ascii=False)
    return ["Probe line:", f"process.getBuiltinModule(\"node:fs\").appendFileSync({events},"
            "JSON.stringify({h:\"H1\",at:\"svc.ts:42\",d:{total}})+\"\\n\");"]


def probe_python(session, state, folders):
    events = json.dumps(session.events_path(), ensure_ascii=False)
    return ["Probe line:", f"open({events},\"a\").write(__import__(\"json\").dumps("
            "{\"h\":\"H1\",\"at\":\"svc.py:42\",\"d\":{\"total\":total}},default=str)+\"\\n\")"]


def probe_text(session, state, folders):
    return [f"Append one line to {session.events_path()} :", f"{session.tag} H1 file:line key=value",
            f"Or print that line to the app's own log and import it: grep {session.tag} app.log | fixbug.py add"]


PROBES = {"go": probe_go, "js": probe_js, "node": probe_node, "python": probe_python, "text": probe_text}

PACKAGE_CLAUSE = re.compile(r"\A\ufeff?(?:\s|//[^\n]*\n|/\*(?:[^*]|\*(?!/))*\*/)*package[ \t]+(\w+)")
IGNORED_BUILD = re.compile(r"^//(?:go:build[ \t]+ignore|[ \t]*\+build[ \t]+ignore)\b", re.MULTILINE)


def package_name(folder, tag):
    counts = collections.Counter()
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".go") or name.endswith("_test.go") or name.startswith((".", "_")) or tag in name:
            continue
        source = read_bytes(os.path.join(folder, name)).decode("utf-8", "replace")
        clause = PACKAGE_CLAUSE.match(source)
        if clause and not IGNORED_BUILD.search(source):
            counts[clause[1]] += 1
    if not counts:
        raise Refused(f"{folder} has no Go package.")
    return counts.most_common(1)[0][0]


GO_HELPER = """package __PACKAGE__

import (
\t__TAG___json "encoding/json"
\t__TAG___fmt "fmt"
\t__TAG___os "os"
\t__TAG___reflect "reflect"
\t__TAG___runtime "runtime"
\t__TAG___strconv "strconv"
\t__TAG___strings "strings"
\t__TAG___time "time"
\t__TAG___utf8 "unicode/utf8"
)

func __TAG__(hyp string, pairs ...interface{}) {
\tdefer func() {
\t\t_ = recover()
\t}()
\tpath := __EVENTS__
\tif info, err := __TAG___os.Stat(path); err == nil && info.Size() > __LIMIT__ {
\t\treturn
\t}
\t_, file, line, _ := __TAG___runtime.Caller(1)
\tstack := make([]byte, 64)
\tfields := __TAG___strings.Fields(string(stack[:__TAG___runtime.Stack(stack, false)]))
\tgoroutine := 0
\tif len(fields) > 1 {
\t\tgoroutine, _ = __TAG___strconv.Atoi(fields[1])
\t}
\tevent := []byte(`{"h":`)
\tevent = append(event, __TAG___text(hyp)...)
\tevent = append(event, `,"at":`...)
\tevent = append(event, __TAG___text(file+":"+__TAG___strconv.Itoa(line))...)
\tevent = append(event, `,"d":{`...)
\tfor i := 0; i < len(pairs); i += 2 {
\t\tkey, value := "extra", pairs[i]
\t\tif i+1 < len(pairs) {
\t\t\tkey, value = __TAG___fmt.Sprint(pairs[i]), pairs[i+1]
\t\t}
\t\tif i > 0 {
\t\t\tevent = append(event, ',')
\t\t}
\t\tevent = append(event, __TAG___text(key)...)
\t\tevent = append(event, ':')
\t\tevent = append(event, __TAG___value(value)...)
\t}
\tevent = append(event, `},"t":`...)
\tevent = __TAG___strconv.AppendInt(event, __TAG___time.Now().UnixNano()/1000000, 10)
\tevent = append(event, `,"g":`...)
\tevent = __TAG___strconv.AppendInt(event, int64(goroutine), 10)
\tevent = append(event, "}\\n"...)
\toutput, err := __TAG___os.OpenFile(path, __TAG___os.O_APPEND|__TAG___os.O_CREATE|__TAG___os.O_WRONLY, 0600)
\tif err != nil {
\t\treturn
\t}
\tdefer output.Close()
\t_, _ = output.Write(event)
}

func __TAG___value(value interface{}) (encoded []byte) {
\tdefer func() {
\t\tif recover() != nil {
\t\t\tencoded = __TAG___text("<panic while reading the value>")
\t\t}
\t}()
\tswitch typed := value.(type) {
\tcase string:
\t\treturn __TAG___text(typed)
\tcase error:
\t\treturn __TAG___text(typed.Error())
\tcase []byte:
\t\tif __TAG___utf8.Valid(typed) {
\t\t\treturn __TAG___text(string(typed))
\t\t}
\t}
\tdata, err := __TAG___json.Marshal(value)
\tif err != nil || string(data) == "{}" {
\t\tif __TAG___endless(__TAG___reflect.ValueOf(value), 0) {
\t\t\treturn __TAG___text(__TAG___fmt.Sprintf("<cyclic %T>", value))
\t\t}
\t\treturn __TAG___text(__TAG___fmt.Sprintf("%+v", value))
\t}
\tif len(data) > 2000 {
\t\treturn __TAG___text(string(data))
\t}
\treturn data
}

func __TAG___endless(value __TAG___reflect.Value, depth int) bool {
\tif depth > 1000 {
\t\treturn true
\t}
\tswitch value.Kind() {
\tcase __TAG___reflect.Ptr:
\t\treturn depth == 0 && !value.IsNil() && __TAG___endless(value.Elem(), depth+1)
\tcase __TAG___reflect.Interface:
\t\treturn __TAG___endless(value.Elem(), depth+1)
\tcase __TAG___reflect.Struct:
\t\tfor i := 0; i < value.NumField(); i++ {
\t\t\tif __TAG___endless(value.Field(i), depth+1) {
\t\t\t\treturn true
\t\t\t}
\t\t}
\tcase __TAG___reflect.Array, __TAG___reflect.Slice:
\t\tfor i := 0; i < value.Len(); i++ {
\t\t\tif __TAG___endless(value.Index(i), depth+1) {
\t\t\t\treturn true
\t\t\t}
\t\t}
\tcase __TAG___reflect.Map:
\t\tfor items := value.MapRange(); items.Next(); {
\t\t\tif __TAG___endless(items.Key(), depth+1) || __TAG___endless(items.Value(), depth+1) {
\t\t\t\treturn true
\t\t\t}
\t\t}
\t}
\treturn false
}

func __TAG___text(text string) []byte {
\tif len(text) > 2000 {
\t\tend := 2000
\t\tfor end > 0 && !__TAG___utf8.RuneStart(text[end]) {
\t\t\tend--
\t\t}
\t\ttext = text[:end] + "...(" + __TAG___strconv.Itoa(len(text)) + " bytes)"
\t}
\tdata, _ := __TAG___json.Marshal(text)
\treturn data
}
"""


def go_helper(tag, package, events_path):
    source = GO_HELPER.replace("__TAG__", tag).replace("__PACKAGE__", package).replace("__LIMIT__", "20<<20")
    return source.replace("__EVENTS__", json.dumps(events_path, ensure_ascii=False)).encode("utf-8")


def command_add(arguments):
    session = select_session(arguments.session)
    text = sys.stdin.buffer.read().decode("utf-8", "replace")
    lines = [line.rstrip("\r") for line in text.split("\n") if line.strip()]
    if not lines:
        raise Refused("No text on standard input.")
    with session.changing() as state:
        first = len(read_events(session, state)) + 1
        tagged = re.compile(session.tag + r"(?:[ \t]+(H\d+)\b)?[ \t:]*")
        for line in lines[:200]:
            named = tagged.search(line)
            hyp = arguments.hyp or (named and named[1]) or ""
            text = tagged.sub("", line)
            store_event(session, json.dumps({"h": hyp, "at": "added", "d": text}, ensure_ascii=False))
        last = len(read_events(session, state))
    if last < first:
        raise Refused("Nothing was added: the events file is full.")
    print(f"Added e{first}-e{last}")
    if len(lines) > 200:
        print(f"{len(lines) - 200} lines left out: add takes at most 200 lines.")


def command_logs(arguments):
    session = select_session(arguments.session)
    state = session.read()
    events = read_events(session, state)
    number = len(state["runs"]) if arguments.run is None else arguments.run
    if number != "all":
        events = [event for event in events if event["run"] == number]
    if arguments.hyp:
        events = [event for event in events if event["hyp"] == arguments.hyp]
    if arguments.find:
        events = [event for event in events if arguments.find in event_line(event, state, full=True)]
    title = "all runs" if number == "all" else f"r{number}"
    print(f"Events of {title}: {len(events)}")
    for line in format_events(events, state, arguments.limit or 60, arguments.full):
        print(line)


def command_compare(arguments):
    session = select_session(arguments.session)
    state = session.read()
    for number in (arguments.first, arguments.second):
        if number == "all" or not 1 <= number <= len(state["runs"]):
            raise Refused(f"There is no run {number}. Runs: 1 to {len(state['runs'])}")
    events = read_events(session, state)
    print("\n".join(compare_runs(state, events, arguments.first, arguments.second)))


def probes_left(session, state):
    count, files = 0, []
    for path in files_with_tag(session, state):
        files.append(path)
        if state["tag"] not in os.path.basename(path):
            _, removable, lines = strip(read_bytes(path).decode("latin-1"), state["tag"], path)
            count += removable + len(lines)
    return count, files


def command_status(arguments):
    session = select_session(arguments.session)
    with session.changing() as state:
        warnings = collector_warnings(session, state)
        print("\n".join([*warnings, *status_lines(session, state)]))


def status_lines(session, state):
    reproduction, proof, cause = state["reproduction"], state["proof"], state["cause"]
    roots = state["roots"]
    lines = [f"Session {state['tag']} ({age(state['created'])} old), roots: {', '.join(roots)}",
             f"Bug: {cut(state['bug'], 200)}",
             f"Expected: {cut(state['expected'], 200)} (source: {cut(state['source'], 120)})",
             f"Reproduction: r{reproduction['run']}, BUG in {reproduction['bugs']} of {reproduction['tries']} tries"
             if reproduction else "Reproduction: none"]
    lines += hypothesis_lines(state, limit=10) or ["Hypotheses: none"]
    lines.append(f"Cause: {', '.join(cause['at'])}: {cut(cause['why'], 150)}" if cause else "Cause: none")
    if state["failed"]:
        lines.append(f"Failed fixes: {len(state['failed'])} (last: r{state['failed'][-1]['run']})")
    if state["waiver"]:
        lines.append(f"Waiver: {cut(state['waiver'], 150)}")
    lines.append(f"Proof: r{proof['before']} BUG -> r{proof['after']} OK" if proof else "Proof: none")
    count, files = probes_left(session, state)
    more = f" and {len(files) - 5} more" if len(files) > 5 else ""
    lines.append(f"Probes in the code: {count} in {len(files)} files: {names_of(files[:5], roots)}{more}"
                 if files else "Probes in the code: none")
    lines.append("Hook: seen" if os.path.exists(session.path("hook.seen")) else
                 "Hook: not seen yet (it runs before the first Edit or Write; after one, check the skill's hook)")
    return [*lines, gate_line(state), "Next: " + next_step(session, state, files)]


def next_step(session, state, probe_files):
    undo = still_to_undo(state)
    if undo:
        return f"reverse your edits in {names_of(undo, state['roots'])}"
    if gate_open(state):
        if state["proof"] and probe_files:
            return "clean, rebuild or restart, then run"
        if state["proof"]:
            return "rebuild or restart, then run" if proof_is_stale(state) else "end"
        if fix_files(session, state)[1]:
            return "rebuild or restart, then run"
        return "tell the user the bug, the cause and the planned fix, then edit"
    if not state["reproduction"]:
        return "reproduce the bug with run - or run --manual"
    if undecided_hypotheses(state):
        return "decide every hypothesis from the events with verdict (probe and run for more)"
    return "record the cause with cause, or add hypotheses and probes and run"


def command_clean(arguments):
    session = select_session(arguments.session)
    with session.changing() as state:
        removed, deleted, leftovers = remove_probes(session, state)
        if removed or deleted:
            state["cleaned_run"] = len(state["runs"])
        if not leftovers:
            state["probed"] = False
    for name, count in removed:
        print(f"Removed {count} from {name}")
    for name in deleted:
        print(f"Deleted {name}")
    if removed or deleted:
        print("The app must be rebuilt or restarted, and `run` must be repeated.")
    if leftovers:
        print(f"{state['tag']} is still there. Remove by hand:\n" + "\n".join(leftovers))
        return 1
    print(f"No trace of {state['tag']} left in the code.")


def proof_is_stale(state):
    proof, cleaned = state["proof"], state["cleaned_run"]
    return proof["kind"] == "script" and cleaned is not None and proof["after"] <= cleaned


def command_end(arguments):
    session = select_session(arguments.session)
    with session.changing() as state:
        files = files_with_tag(session, state)
        if files:
            raise Refused(f"{state['tag']} is still in the code: {names_of(files, state['roots'])}. Run clean first.")
        if not (arguments.because or "").strip():
            if not state["proof"]:
                raise Refused("There is no valid proof. Run the script after the fix until it says Proven, "
                              "or say why you end anyway: end --because TEXT")
            if proof_is_stale(state):
                raise Refused(f"clean removed probes after r{state['proof']['after']}. "
                              "Rebuild or restart the app and run again, then end.")
        facts = final_facts(session, state, arguments.because)
    shutil.rmtree(session.folder)
    print("\n".join(facts))


def final_facts(session, state, because):
    roots, cause, proof = state["roots"], state["cause"], state["proof"]
    facts = [f"Facts for the report ({state['tag']})", f"Bug: {state['bug']}",
             f"Expected: {state['expected']} (source: {state['source']})"]
    facts += [f"Cause: {', '.join(cause['at'])}: {cause['why']}", *cause["evidence"]] if cause else ["Cause: none"]
    before = state["reproduction"]
    facts.append(f"Before: r{before['run']} BUG in {before['bugs']} of {before['tries']} tries"
                 if before else "Before: the bug was not reproduced")
    after = state["runs"][proof["after"] - 1] if proof else None
    facts.append(f"After: r{after['n']} OK in {after['tries']} of {after['tries']} tries" if after else
                 "After: not proven")
    for number, failed in enumerate(state["failed"], 1):
        place = ", ".join(failed["cause"]["at"]) if failed["cause"] else "waived"
        facts.append(f"Failed fix {number}: cause {place}, changed {names_of(failed['files'], roots)}, "
                     f"r{failed['run']} showed the bug")
    changed = changed_since(state, "start")
    edits = set(read_lines(session.path("edits")))
    edited = [path for path in changed if path in edits]
    others = [path for path in changed if path not in edits]
    facts.append(f"Files changed: {names_of(edited, roots) or 'none'}")
    if others:
        facts.append(f"also changed, not through Edit or Write: {names_of(others, roots)}")
    facts += [f"Waiver: {words}" for words in state["waivers"]]
    return [*facts, f"Ended because: {because}"] if because else facts


ANSI_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
LINE_BREAKS = re.compile(r"[\r\n\u2028\u2029]+")
SECRET_WORDS = r"password|passwd|pwd|token|secret|authorization|cookie|api[_ -]?key|private[_ -]?key|otp"
SECRET_KEY = re.compile(SECRET_WORDS, re.IGNORECASE)
JWT = re.compile(r"()(eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*)")
COOKIE_HEADER = re.compile(r"(\b(?:set-)?cookie:[ \t]*)([^\"'\n]+)", re.IGNORECASE)
ASSIGNED_SECRET = re.compile(
    r"((?:" + SECRET_WORDS + r")[\w-]*(?:\\?[\"'])?[ \t]*(?:=>|:=|[=:])[ \t]*)"
    r"(\\\"(?:(?!\\\").)*\\\"|\"(?:[^\"\\]|\\.)*\"|'[^']*'|(?:(?:Bearer|Basic|Token)[ \t]+)?[^\s,;&\"'{}\[\])]+"
    r"|\[hidden)", re.IGNORECASE)
BEARER = re.compile(r"(\bbearer[ \t]+)([A-Za-z0-9._~+/=-]+)", re.IGNORECASE)


def printable(text):
    return CONTROL.sub("", LINE_BREAKS.sub(" ", ANSI_SEQUENCE.sub("", text)))


def cut(text, limit):
    return text if len(text) <= limit else text[:limit - 3] + "..."


def hidden(value, tag):
    mark = hashlib.sha256((tag + value).encode("utf-8", "surrogatepass")).hexdigest()[:4]
    return f"[hidden {len(value)} chars #{mark}]"


def hide_match(match, tag):
    prefix, value = match[1], match[2]
    for quote in ('\\"', '"', "'"):
        if len(value) >= 2 * len(quote) and value.startswith(quote) and value.endswith(quote):
            inner = value[len(quote):-len(quote)]
            return prefix + quote + (hidden(inner, tag) if inner else "") + quote
    return match[0] if value.startswith("[hidden") else prefix + hidden(value, tag)


def redact(text, tag):
    for pattern in (JWT, COOKIE_HEADER, ASSIGNED_SECRET, BEARER):
        text = pattern.sub(lambda match: hide_match(match, tag), text)
    return text


def shown(text, tag, limit):
    return cut(redact(printable(text), tag), limit)


def redact_value(value, tag):
    if isinstance(value, dict):
        return {key: redact_member(key, member, tag) for key, member in value.items()}
    if isinstance(value, list):
        return [redact_value(member, tag) for member in value]
    return redact(value, tag) if isinstance(value, str) else value


def redact_member(key, value, tag):
    if SECRET_KEY.search(key) and value not in (None, ""):
        return hidden(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), tag)
    return redact_value(value, tag)


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_event(line, tag):
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        record = None
    if isinstance(record, dict) and {"h", "at", "d"} & set(record):
        data = record.get("d")
        search = data if isinstance(data, str) else compact_json(data)
        return {"hyp": str(record.get("h") or ""), "at": str(record.get("at") or ""), "data": data, "search": search,
                "extra": {key: record[key] for key in ("t", "g") if key in record}}
    text = line.replace(tag, "").strip(" \t")
    hyp = re.match(r"(H\d+)\b[ \t:]*", text)
    text = text[hyp.end():] if hyp else text
    place = re.match(r"([^\s=]+:\d+)\b[ \t:]*", text)
    text = text[place.end():] if place else text
    return {"hyp": hyp[1] if hyp else "", "at": place[1] if place else "", "data": text, "search": line, "extra": {}}


def read_events(session, state):
    try:
        pieces = read_bytes(session.events_path()).split(b"\n")
    except FileNotFoundError:
        return []
    if pieces[-1] == b"":
        pieces.pop()
    events, offset = [], 0
    for number, piece in enumerate(pieces, 1):
        event = parse_event(piece.decode("utf-8", "replace").rstrip("\r"), state["tag"])
        event["id"] = number
        event["run"] = max((run["n"] for run in state["runs"] if run["offset"] <= offset), default=0)
        events.append(event)
        offset += len(piece) + 1
    return events


def short_place(place, roots):
    path, colon, number = place.rpartition(":")
    if colon and os.path.isabs(path):
        return short_path(os.path.realpath(path), roots) + colon + number
    return place


def shown_value(key, value, tag):
    return compact_json(redact_member(key, value, tag))


def event_values(event, tag, limit):
    data = event["data"]
    if isinstance(data, dict):
        return " ".join(f"{key}={cut(shown_value(key, value, tag), limit)}" for key, value in data.items())
    if data is None:
        return ""
    if isinstance(data, str):
        return redact(printable(data), tag)
    return cut(compact_json(redact_value(data, tag)), limit)


def event_line(event, state, full=False):
    value_limit, line_limit = (4000, 4000) if full else (160, 400)
    extra = [f"{key}={value}" for key, value in event["extra"].items()] if full else []
    parts = [event["hyp"], short_place(event["at"], state["roots"]),
             event_values(event, state["tag"], value_limit), *extra]
    return cut(printable(" ".join(part for part in parts if part)), line_limit)


def format_events(events, state, limit=60, full=False):
    groups = []
    for event in events:
        line = event_line(event, state, full)
        if groups and groups[-1][1] == line:
            groups[-1][2] += 1
        else:
            groups.append([event["id"], line, 1])
    lines = [f"e{number} {line}" + (f" x{count}" if count > 1 else "") for number, line, count in groups]
    if len(lines) <= limit:
        return lines
    head = limit // 3
    return [*lines[:head], f"... {len(lines) - limit} lines left out ...", *lines[head - limit:]]


def probe_identity(event):
    name = os.path.basename(event["at"].rsplit(":", 1)[0])
    keys = tuple(sorted(event["data"])) if isinstance(event["data"], dict) else ()
    return event["hyp"], name, keys


def events_by_probe(events):
    probes = {}
    for position, event in enumerate(events):
        probes.setdefault(probe_identity(event), []).append((position, event))
    return probes


def difference(first, second, state):
    tag = state["tag"]
    left, right = first["data"], second["data"]
    if isinstance(left, dict) and isinstance(right, dict):
        keys = [key for key in left if left[key] != right[key]]
        return [" ".join(f"{key}={cut(shown_value(key, data[key], tag), 160)}" for key in keys)
                for data in (left, right)]
    return [cut(event_values(event, tag, 160), 160) for event in (first, second)]


def probe_name(event, state):
    return " ".join(part for part in (event["hyp"], short_place(event["at"], state["roots"])) if part)


def compare_runs(state, events, first, second):
    probes = [events_by_probe([event for event in events if event["run"] == number]) for number in (first, second)]
    differences, lonely = [], []
    for identity in dict.fromkeys([*probes[0], *probes[1]]):
        left, right = probes[0].get(identity, []), probes[1].get(identity, [])
        if not left or not right:
            number, only = (first, left) if left else (second, right)
            event = only[0][1]
            lonely.append(f"Only in r{number}: {probe_name(event, state)} ({len(only)} times, e{event['id']})")
            continue
        for index, ((position, one), (_, other)) in enumerate(zip(left, right), 1):
            if one["data"] != other["data"]:
                values = difference(one, other, state)
                differences.append((position, f"{probe_name(one, state)} #{index}: r{first} e{one['id']} {values[0]} | "
                                              f"r{second} e{other['id']} {values[1]}"))
        if len(left) != len(right):
            position = max(left, right, key=len)[min(len(left), len(right))][0]
            differences.append((position, f"{probe_name(left[0][1], state)} fired {len(left)} times in r{first}, "
                                          f"{len(right)} times in r{second}"))
    lines = [cut(printable(line), 400) for _, line in sorted(differences, key=lambda pair: pair[0])]
    if lines:
        lines[0] = "FIRST DIFFERENCE " + lines[0]
    else:
        lines = ["No difference in the probes that both runs fired."]
    if len(lines) > 20:
        lines = [*lines[:19], f"... {len(lines) - 19} more differences ..."]
    return [*lines, *lonely[:20]]


PROBE_CALLS = (
    r"fetch", r"navigator[ \t\r\n]*\.[ \t\r\n]*sendBeacon", r"process[ \t\r\n]*\.[ \t\r\n]*getBuiltinModule",
    r"open", r"console\.\w+", r"print", r"println", r"println!", r"eprintln!", r"printf", r"fmt\.\w+",
    r"log\.\w+", r"logger\.\w+", r"System\.(?:out|err)\.\w+", r"Log\.\w+", r"Timber\.\w+", r"NSLog",
    r"Console\.Write\w*", r"error_log", r"file_put_contents", r"puts", r"Debug\.Log\w*", r"debugPrint",
)
STATEMENT_LIMIT = 5000
BRACKETS = {"(": ")", "[": "]", "{": "}"}
REGEX_MAY_FOLLOW = set("(,=:[!&|?{};>+-*%<^~")
CHAINED_CALL = re.compile(r"(?:[ \t\r\n]*\??\.[ \t\r\n]*[A-Za-z_$][A-Za-z0-9_$]*)+[ \t]*\(")
STATEMENT_END = re.compile(r"[ \t]*;?[ \t\r]*(?:\n|\Z)")
SEPARATES_STATEMENTS = re.compile(r";|=>|->|\b(?:lambda|function|func|do)\b", re.ASCII)
BRACELESS_WORD = re.compile(r"(?:^|[ \t}])(?:else|do)$")
BRACELESS_CONDITION = re.compile(r"(?![ \t]*\}[ \t]*while\b)[ \t}]*(?:else[ \t]+)?(?:if|while|for)[ \t]*\(")
CONDITION_OPENING = re.compile(r"\b(?:if|while|for)[ \t]*\(")
JAVASCRIPT_CALLS = ("console", "fetch", "navigator", "process")
COMMENT_LINE = re.compile(r"(?://|#|/\*|\*(?:[ \t/]|$))")
LEAVES_OPEN = re.compile(r"(?:[(\[=?\\|&.]|=>|->|(?<!\+)\+|(?<!-)-|(?<![*/])\*)$")
CONTINUATION = re.compile(r"[)\].,?]|&&|\|\||[=!<>]=|[+\-*/%|&<>=^:](?=[ \t])")
ENDS_WITH_COLON = re.compile(r"(?<!:):$")
CASE_LABEL = re.compile(r"[ \t]*(?:case\b.*|default[ \t]*):$")
PYTHON_SUFFIXES = (".py", ".pyi", ".pyw", ".ipynb")
KEEPS_CASE_BODY = (*PYTHON_SUFFIXES, ".swift")
ENDS_PROCESS = re.compile(r"\b(?:exit|fatal\w*|panic\w*)[ \t\r\n]*\(", re.ASCII | re.IGNORECASE)
REAL_CODE_WORD = re.compile(r"\b(?:(?:return|throw|exit)\b|panic|fatal)", re.ASCII | re.IGNORECASE)
AFTER_STATEMENT = re.compile(r"[ \t\r;)\]}]*(?:\?>[ \t\r]*)?(?:(?:#|--[ \t]).*)?")
BLANKS = re.compile(r"[ \t\r\n]*")
FILE_APPEND = re.compile(r"""[ \t\r\n]*(["'])(?:node:)?fs\1[ \t\r\n]*\)"""
                         r"[ \t\r\n]*\.[ \t\r\n]*appendFileSync[ \t]*(?=\()")
WRITE_CALL = re.compile(r"[ \t\r\n]*\.[ \t\r\n]*write[ \t]*\(")
OUTPUT_WORD = re.compile(r"print|echo|puts|log|write|output|debug|dbg|trace|tracing|info|warn|notice|inspect|dump|"
                         r"cerr|stderr|timber", re.IGNORECASE)
SHELL_PROBE = re.compile(r"[ \t]*(?:echo|printf) ")
SHELL_HARMLESS_REDIRECT = re.compile(r">>(?![>&|(])|>&2(?![^ \t])")
SHELL_LEAVES_OPEN = re.compile(r"(?:\\|\||&&|\()$")
SHELL_BLOCK_START = re.compile(r"(?:\bthen|\bdo|\belse|\{)$", re.ASCII)
SHELL_BLOCK_END = re.compile(r"(?:fi|done|else|elif|\})(?![A-Za-z0-9_])")


def strip(text, tag, path):
    lines = text.split("\n")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    call = re.compile(r"[ \t]*(?:(?:void|await)[ \t]+)?(" + "|".join((re.escape(tag), *PROBE_CALLS)) + r")\(",
                      re.ASCII)
    found = []
    for index, line in enumerate(lines):
        floor = found[-1][0].stop if found else 0
        if tag not in line or index < floor:
            continue
        probe = shell_span(lines, index) or call_span(text, lines, starts, index, call, tag, floor, path)
        if probe:
            found.append(probe)
    probes = {number for rows, _ in found for number in rows}
    bounds = [*starts, len(text)]
    spans = [(bounds[rows.start], bounds[rows.stop]) for rows, joined in found if not joined(probes)]
    result = remove_spans(text, spans)
    leftovers = [number for number, line in enumerate(result.split("\n"), 1) if tag in line]
    return result, len(spans), leftovers


def remove_spans(text, spans):
    pieces, position = [], 0
    for start, end in spans:
        pieces.append(text[position:start])
        position = end
    result = "".join([*pieces, text[position:]])
    if spans and spans[-1][1] == len(text) and not text.endswith("\n"):
        result = re.sub(r"\r?\n\Z", "", result)
    return result


def call_span(text, lines, starts, index, call, tag, floor, path):
    tag_position = starts[index] + lines[index].find(tag)
    for first in range(index, max(index - 5, -1), -1):
        match = call.match(text, starts[first]) if first >= floor else None
        if not match:
            continue
        literals = []
        close = probe_close(text, match, tag, literals)
        if close is None:
            return None
        if close <= tag_position:
            continue
        if not is_probe_call(text, match, tag):
            return None
        ending = STATEMENT_END.match(text, close)
        code = code_outside(text, match.start(1), close, literals)
        if not ending or code.count(tag) != (match[1] == tag) or ENDS_PROCESS.search(code):
            return None
        if wraps_other_code(code_outside(text, match.end(), tag_position, literals), first < index):
            return None
        last = first + text.count("\n", starts[first], ending.end() - 1)
        return range(first, last + 1), lambda probes: joined_to_neighbours(
            lines, first, last, probes, ";" in ending[0], path)
    return None


def wraps_other_code(before_tag, spans_lines):
    return bool(SEPARATES_STATEMENTS.search(before_tag)) or (spans_lines and "{" in before_tag)


def probe_close(text, match, tag, literals):
    opening = match.end() - 1
    if match[1].startswith(JAVASCRIPT_CALLS):
        return call_close(text, opening, False, literals)
    close = call_close(text, opening, True, literals)
    if match[1] != tag and call_close(text, opening, False, []) != close:
        return None
    return close


def is_probe_call(text, match, tag):
    name = "".join(match[1].split())
    opening = match.end() - 1
    if name in ("fetch", "navigator.sendBeacon"):
        address = string_argument(text, opening)
        return address is not None and address[0].endswith("/" + tag)
    if name == "process.getBuiltinModule":
        appended = FILE_APPEND.match(text, match.end())
        target = appended and string_argument(text, appended.end())
        return bool(target) and tag in target[0]
    if name == "open":
        target = string_argument(text, opening)
        if target is None or tag not in target[0] or target[1] != ",":
            return False
        return bool(WRITE_CALL.match(text, closing_bracket(text, opening, True, [])))
    return True


def string_argument(text, opening):
    start = BLANKS.match(text, opening + 1).end()
    if text[start:start + 1] not in ("\"", "'", "`"):
        return None
    end = quoted_end(text, start)
    if end is None:
        return None
    content, following = text[start + 1:end - 1], text[BLANKS.match(text, end).end():][:1]
    if following not in (",", ")") or (text[start] == "`" and "${" in content):
        return None
    return content, following


def call_close(text, opening, raw_backticks, literals):
    position = closing_bracket(text, opening, raw_backticks, literals)
    while position is not None:
        chained = CHAINED_CALL.match(text, position)
        if not chained:
            return position
        position = closing_bracket(text, chained.end() - 1, raw_backticks, literals)
    return None


def closing_bracket(text, opening, raw_backticks, literals):
    expected, previous, position = [], "", opening
    limit = min(len(text), opening + STATEMENT_LIMIT)
    while position < limit:
        char = text[position]
        end = position + 1
        if char in BRACKETS:
            expected.append(BRACKETS[char])
        elif char in ")]}":
            if not expected or expected.pop() != char:
                return None
            if not expected:
                return end
        elif char in "\"'`" or (char == "/" and previous in REGEX_MAY_FOLLOW
                                and not text.startswith(("//", "/*"), position)):
            if char == "/":
                end = regex_end(text, position)
            elif char == "`":
                end = template_end(text, position, raw_backticks, literals)
            else:
                end = quoted_end(text, position)
            if end is None:
                return None
            literals.append((position, end))
        elif text.startswith(("//", "/*"), position) or (char == "#" and text[position - 1] in " \t\n"):
            return None
        if char not in " \t\r\n":
            previous = char
        position = end
    return None


def quoted_end(text, opening):
    position = opening + 1
    while position < len(text) and text[position] != "\n":
        if text[position] == text[opening]:
            return position + 1
        position += 2 if text[position] == "\\" else 1
    return None


def template_end(text, opening, raw_backticks, literals):
    if raw_backticks:
        found = text.find("`", opening + 1, opening + STATEMENT_LIMIT)
        return found + 1 if found >= 0 else None
    position = opening + 1
    while position is not None and position < min(len(text), opening + STATEMENT_LIMIT):
        if text[position] == "`":
            return position + 1
        if text.startswith("${", position):
            position = closing_bracket(text, position + 1, raw_backticks, literals)
        else:
            position += 2 if text[position] == "\\" else 1
    return None


def regex_end(text, opening):
    position, in_class = opening + 1, False
    while position < len(text) and text[position] != "\n":
        char = text[position]
        if char == "/" and not in_class:
            return position + 1
        in_class = char == "[" or (in_class and char != "]")
        position += 2 if char == "\\" else 1
    return None


def code_outside(text, start, end, literals):
    pieces, position = [], start
    for opening, closing in sorted(literals):
        if position <= opening < end:
            pieces += [text[position:opening], '""']
            position = closing
    pieces.append(text[position:end])
    return "".join(pieces)


def starts_hash_comment(line, position):
    return line[position] == "#" and line[position - 1:position] in ("", " ", "\t")


def code_part(line, path=""):
    slashes_divide = path.lower().endswith(PYTHON_SUFFIXES)
    position = 0
    while position < len(line):
        if line[position] in "\"'`":
            position = quoted_end(line, position) or len(line)
        elif (line.startswith("//", position) and not slashes_divide) or starts_hash_comment(line, position):
            break
        else:
            position += 1
    return re.sub(r"/\*.*?\*/", "", line[:position]).rstrip(" \t\r")


def neighbour(lines, index, step, skipped=()):
    position = index + step
    while 0 <= position < len(lines):
        content = lines[position].strip(" \t\r")
        if content and not COMMENT_LINE.match(content) and position not in skipped:
            return lines[position]
        position += step
    return ""


def indentation(line):
    return len(line) - len(line.lstrip(" \t"))


def joined_to_neighbours(lines, first, last, probes, terminated, path):
    previous = code_part(neighbour(lines, first, -1), path)
    following = code_part(neighbour(lines, last, 1), path).lstrip(" \t")
    if LEAVES_OPEN.search(previous) or (not terminated and CONTINUATION.match(following)):
        return True
    header = braceless_header(lines, first)
    if header is not None:
        return indentation(neighbour(lines, last, 1, probes)) <= indentation(header)
    opener = code_part(neighbour(lines, first, -1, probes), path)
    if not ENDS_WITH_COLON.search(opener):
        return False
    if CASE_LABEL.match(opener) and not path.lower().endswith(KEEPS_CASE_BODY):
        return False
    after = neighbour(lines, last, 1, probes)
    return not after or indentation(after) < indentation(lines[first])


def braceless_header(lines, first):
    condition = ""
    for position in range(first - 1, max(first - 8, -1), -1):
        line = code_part(lines[position])
        if not line or COMMENT_LINE.match(line.lstrip(" \t")):
            continue
        if not condition and BRACELESS_WORD.search(line):
            return lines[position]
        if not condition and not line.endswith(")"):
            return None
        condition = line + condition
        if BRACELESS_CONDITION.match(line):
            closes_at_end = any(closing_bracket(condition, opening.end() - 1, False, []) == len(condition)
                                for opening in CONDITION_OPENING.finditer(line))
            return lines[position] if closes_at_end else None
    return None


def shell_span(lines, index):
    line = lines[index]
    if not SHELL_PROBE.match(line) or has_shell_operator(line.rstrip("\r")):
        return None
    return range(index, index + 1), lambda probes: empties_shell_block(lines, index, probes)


def empties_shell_block(lines, index, probes):
    if SHELL_LEAVES_OPEN.search(code_part(neighbour(lines, index, -1))):
        return True
    opener = code_part(neighbour(lines, index, -1, probes))
    following = neighbour(lines, index, 1, probes).strip(" \t\r")
    return bool(SHELL_BLOCK_START.search(opener) and SHELL_BLOCK_END.match(following))


def has_shell_operator(line):
    quote, position = "", 0
    while position < len(line):
        char = line[position]
        if char == "\\" and quote != "'":
            if position == len(line) - 1:
                return True
            position += 1
        elif quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == ">":
            redirect = SHELL_HARMLESS_REDIRECT.match(line, position)
            if not redirect:
                return True
            position = redirect.end() - 1
        elif char in ";|&":
            return True
        position += 1
    return bool(quote)


def walk_files(root):
    home = home_folder()
    for folder, folders, names in os.walk(root):
        folders[:] = sorted(name for name in folders
                            if name not in WALK_SKIP and os.path.join(folder, name) != home)
        for name in sorted(names):
            yield os.path.join(folder, name)


def holds_tag(path, tag):
    if tag in os.path.basename(path):
        return True
    data = read_bytes(path)
    return tag.encode() in data and b"\0" not in data[:BINARY_PROBE]


def searched_files(root, tag):
    if not is_git_root(root):
        return [path for path in walk_files(root)
                if tag in os.path.basename(path) or (os.path.isfile(path) and file_size(path) <= BIG_FILE)]
    done = git(root, "grep", "-lzF", "--untracked", "-e", tag)
    if done.returncode > 1:
        raise Refused(f"git grep failed in {root}: {done.stderr.decode('utf-8', 'replace').strip()}")
    return [os.path.join(root, os.fsdecode(name)) for name in done.stdout.split(b"\0") if name]


def files_with_tag(session, state):
    tag, home = state["tag"], home_folder()
    candidates = [*state["helpers"], *read_lines(session.path("touched"))]
    for root in existing_roots(state):
        candidates += searched_files(root, tag)
    found = []
    for path in dict.fromkeys(os.path.realpath(candidate) for candidate in candidates):
        if os.path.isfile(path) and not inside(path, home) and holds_tag(path, tag):
            found.append(path)
    return found


def remove_probes(session, state):
    removed, deleted, leftovers = [], [], []
    tag = state["tag"]
    for path in files_with_tag(session, state):
        name = short_path(path, state["roots"])
        if tag in os.path.basename(path):
            os.remove(path)
            deleted.append(name)
            continue
        text, count, lines = strip(read_bytes(path).decode("latin-1"), tag, path)
        if count:
            write_atomically(path, text.encode("latin-1"), stat.S_IMODE(os.stat(path).st_mode))
            removed.append((name, count))
        leftovers += [f"{name}:{line}" for line in lines]
    return removed, deleted, leftovers


def is_git_root(root):
    top = git_output(root, "rev-parse", "--show-toplevel")
    return top is not None and same_file(os.fsdecode(top.rstrip(b"\n")), root)


def significant(text):
    return "\n".join(line.rstrip(" \t\r") for line in text.split("\n") if line.strip(" \t\r"))


def without_tag_lines(text, tag):
    return "\n".join(line for line in text.split("\n") if tag not in line)


def content_digest(data, tag, path):
    if b"\0" in data[:BINARY_PROBE]:
        return None
    text = strip(data.decode("latin-1"), tag, path)[0]
    return hashlib.sha1(significant(without_tag_lines(text, tag)).encode("latin-1")).hexdigest()


def file_digest(path, tag):
    if tag in os.path.basename(path):
        return None
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "deleted"
    if stat.S_ISLNK(info.st_mode):
        return content_digest(os.fsencode(os.readlink(path)), tag, path)
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > BIG_FILE:
        return f"big {info.st_size} {info.st_mtime_ns}"
    return content_digest(read_bytes(path), tag, path)


def committed_digest(root, head, relative, tag):
    blob = git_output(root, "cat-file", "blob", f"{head}:{relative}") if head else None
    if blob is None:
        return "deleted"
    return f"big {len(blob)}" if len(blob) > BIG_FILE else content_digest(blob, tag, relative)


def current_head(root):
    return (git_output(root, "rev-parse", "-q", "--verify", "HEAD") or b"").decode().strip()


def dirty_paths(root):
    entries = git_names(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    return [entry[3:] for entry in entries]


def walked_paths(root):
    paths = []
    for path in walk_files(root):
        paths.append(os.path.relpath(path, root))
        if len(paths) == WALK_LIMIT:
            break
    return paths


def code_state(root, tag):
    head = current_head(root) if is_git_root(root) else None
    files, home = {}, home_folder()
    for relative in walked_paths(root) if head is None else dirty_paths(root):
        path = os.path.join(root, relative)
        digest = None if inside(path, home) else file_digest(path, tag)
        if digest:
            files[relative] = digest
    return {"head": head, "files": files}


def candidate_paths(root, stored):
    head = stored["head"]
    candidates = set(stored["files"])
    if head is None:
        return candidates | set(walked_paths(root))
    candidates |= set(dirty_paths(root))
    if current_head(root) != head:
        listing = ["diff", "--name-only", "-z", head] if head else ["ls-files", "-z"]
        candidates |= set(git_names(root, *listing))
    return candidates


def changed_paths(root, stored, tag):
    changed, home = [], home_folder()
    for relative in sorted(candidate_paths(root, stored)):
        path = os.path.join(root, relative)
        now = None if inside(path, home) else file_digest(path, tag)
        if now is None:
            continue
        before = stored["files"].get(relative)
        if before is None:
            before = committed_digest(root, stored["head"], relative, tag)
        if now != before and (before, now) != ("deleted", NOTHING_LEFT):
            changed.append(path)
    return changed


def changed_since(state, name):
    changed = []
    for root in existing_roots(state):
        stored = state["states"][root][name]
        if stored:
            changed += changed_paths(root, stored, state["tag"])
    return list(dict.fromkeys(changed))


def tracked_files(state, paths):
    tracked = set()
    for root in existing_roots(state):
        own = [path for path in paths if inside(path, root)]
        if own and not is_git_root(root):
            tracked.update(own)
        elif own:
            relatives = [os.path.relpath(path, root) for path in own]
            names = git_names(root, "--literal-pathspecs", "ls-files", "-z", "--", *relatives)
            tracked.update(os.path.join(root, name) for name in names)
    return tracked


def run_hook():
    try:
        request = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
        reason = hook_refusal(request)
        if reason:
            decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
            sys.stdout.write(json.dumps({"hookSpecificOutput": decision}))
            sys.stdout.flush()
    except BaseException:
        pass
    return 0


def hook_refusal(request):
    conversation = request.get("session_id")
    found = session_of_conversation(conversation) if conversation else None
    if not found:
        return None
    session, state = found
    append_private(session.path("hook.seen"), b"")
    tool, given = request.get("tool_name"), request["tool_input"]
    target = given["notebook_path" if tool == "NotebookEdit" else "file_path"]
    path = os.path.realpath(os.path.join(request.get("cwd") or os.sep, target))
    if path.lower().endswith(DOCUMENT_SUFFIXES) or is_claude_setting(path, state["roots"]):
        return None
    if root_of(path, state["roots"]) is None:
        worktree = other_worktree(path, state)
        return worktree_reason(worktree, state) if worktree else None
    tag = state["tag"]
    before, after = edit_contents(path, tool, given)
    if is_probe_edit(before, after, tag, path):
        append_line(session.path("touched"), path)
        return None
    if gate_open(state) or any(same_file(path, undone) for undone in state["undo"]):
        if tag in after:
            append_line(session.path("touched"), path)
        append_line(session.path("edits"), path)
        return None
    return closed_reason(state)


def is_claude_setting(path, roots):
    return any(inside(path, os.path.join(root, ".claude"))
               and not inside(path, os.path.join(root, ".claude", "worktrees")) for root in roots)


def root_of(path, roots):
    folder = os.path.dirname(path)
    while True:
        for root in roots:
            if same_file(folder, root):
                parts = os.path.relpath(path, folder).split(os.sep)
                return None if parts[:2] == [".claude", "worktrees"] and len(parts) > 3 else root
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def other_worktree(path, state):
    folder, identity = repository_of(os.path.dirname(path))
    known = [other for other in state["repository_ids"].values() if other]
    return folder if identity and any(same_file(identity, other) for other in known) else None


def edit_contents(path, tool, given):
    def as_latin_text(text):
        return text.encode("utf-8", "surrogatepass").decode("latin-1").replace("\r\n", "\n")

    def as_bytes_text(key):
        return as_latin_text(given[key])

    if tool == "NotebookEdit":
        mode = given.get("edit_mode")
        before = "" if mode == "insert" else cell_source(path, given.get("cell_id"))
        return as_latin_text(before), "" if mode == "delete" else as_bytes_text("new_source")
    before = read_bytes(path).decode("latin-1").replace("\r\n", "\n") if os.path.exists(path) else ""
    if tool == "Write":
        return before, as_bytes_text("content")
    old, new = as_bytes_text("old_string"), as_bytes_text("new_string")
    if old in before:
        return before, before.replace(old, new, -1 if given.get("replace_all") else 1)
    return old, new


def cell_source(path, cell_id):
    if not cell_id or not os.path.exists(path):
        return ""
    cells = json.loads(read_bytes(path))["cells"]
    found = next((cell for cell in cells if cell.get("id") == cell_id), None)
    numbered = re.fullmatch(r"cell-([0-9]+)", cell_id)
    if found is None and numbered and int(numbered[1]) < len(cells):
        found = cells[int(numbered[1])]
    return "".join(found["source"]) if found else ""


def is_probe_edit(before, after, tag, path):
    if significant(strip(before, tag, path)[0]) == significant(strip(after, tag, path)[0]):
        return True
    added = tagged_lines(after, tag) - tagged_lines(before, tag)
    return (significant(without_tag_lines(before, tag)) == significant(without_tag_lines(after, tag))
            and all(is_print_line(line, tag, path) for line in added))


def tagged_lines(text, tag):
    return collections.Counter(line.rstrip(" \t\r") for line in text.split("\n") if tag in line)


def is_print_line(line, tag, path):
    code = code_part(line, path)
    literals = quoted_spans(code)
    outside = code_outside(code, 0, len(code), literals)
    if REAL_CODE_WORD.search(outside):
        return False
    _, semicolon, rest = outside.partition(";")
    if semicolon and (tag in rest or line.count(tag) != code.count(tag) or not AFTER_STATEMENT.fullmatch(rest)):
        return False
    if tag + "(" in outside:
        return True
    return any(tag in code[start:end] and OUTPUT_WORD.search(code_outside(code, 0, start, literals))
               for start, end in literals)


def quoted_spans(line):
    spans, position = [], 0
    while position < len(line):
        end = quoted_end(line, position) if line[position] in "\"'`" else None
        if end:
            spans.append((position, end))
        position = end or position + 1
    return spans


def worktree_reason(worktree, state):
    reason = (f"fix-bug: {worktree} is another worktree of this project. The session works in "
              f"{', '.join(state['roots'])}. If the app runs from that worktree, run "
              f"`{script_command()} root {shlex.quote(worktree)}` first, otherwise edit the file under "
              f"{state['roots'][0]}.")
    return cut(reason, 700)


def closed_reason(state):
    reason = (f"fix-bug gate is closed ({state['tag']}). Missing: {cut('; '.join(missing_conditions(state)), 220)}. "
              f"Probe lines are still allowed (one print or log statement with {state['tag']} on its own line). "
              f"If the user told you to go on: "
              f"`{script_command()} waive \"<their words>\"`. If this is a different task: clean, then "
              f"`{script_command()} end --because \"<why>\"`.")
    return cut(reason, 700)


class CollectorHandler(http.server.BaseHTTPRequestHandler):
    timeout = 5

    def setup(self):
        super().setup()
        self.server.last_request = time.monotonic()

    def log_message(self, *arguments):
        pass

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def answer(self, status, body=b""):
        self.send_response(status)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def is_for_session(self):
        return self.path.split("?")[0] == "/" + self.server.session.tag

    def do_GET(self):
        if self.is_for_session():
            self.answer(200, b"fixbug")
        else:
            self.answer(404)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "POST")
        requested = self.headers.get("Access-Control-Request-Headers") or "*"
        self.send_header("Access-Control-Allow-Headers", printable(requested))
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_POST(self):
        if not self.is_for_session():
            self.answer(404)
            return
        body, size = self.read_body()
        line = event_of_body(body, size)
        if line:
            store_event(self.server.session, line)
        self.answer(204)

    def read_body(self):
        try:
            remaining = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            remaining = 0
        kept, size = [], 0
        while remaining:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
            size += len(chunk)
            if size <= BODY_LIMIT:
                kept.append(chunk)
        return b"".join(kept), size


def event_of_body(body, size):
    if size > BODY_LIMIT:
        return compact_json({"h": "", "at": "collector", "d": f"a body of {size} bytes was too large to store"})
    text = body.decode("utf-8", "replace")
    try:
        return compact_json(json.loads(text))
    except (ValueError, RecursionError):
        return LINE_BREAKS.sub(" ", text).strip(" \t")


def store_event(session, line):
    if file_size(session.events_path()) <= EVENTS_LIMIT:
        append_private(session.events_path(), (line + "\n").encode("utf-8", "replace"))


class Collector(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, session, port):
        self.session = session
        self.last_request = time.monotonic()
        super().__init__(("127.0.0.1", port), CollectorHandler)

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def port_in_use(port):
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def listen(session, port):
    if port and not port_in_use(port):
        with contextlib.suppress(OSError):
            return Collector(session, port)
    return Collector(session, 0)


def collector_port(session):
    try:
        port = int(read_bytes(session.path("port")))
    except (OSError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def collector_answers(session, port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", "/" + session.tag)
        response = connection.getresponse()
        return response.status == 200 and response.read() == b"fixbug"
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def ensure_collector(session):
    previous = collector_port(session)
    if previous and collector_answers(session, previous):
        return previous, []
    subprocess.Popen([sys.executable, SCRIPT, "serve", "--session", session.tag], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                     env=dict(os.environ, FIXBUG_HOME=home_folder()))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        port = collector_port(session)
        if port and collector_answers(session, port):
            moved = previous and port != previous
            return port, [f"Warning: the collector port changed from {previous} to {port}. "
                          "Probes in the code still send to the old one: update them."] if moved else []
        time.sleep(0.05)
    return None, ["Warning: the collector did not start on 127.0.0.1."]


def collector_warnings(session, state):
    return ensure_collector(session)[1] if state["collector"] else []


def wait_for_events(session):
    started = quiet_since = time.monotonic()
    size = file_size(session.events_path())
    while time.monotonic() - quiet_since < 0.3 and time.monotonic() - started < 3:
        time.sleep(0.05)
        grown = file_size(session.events_path())
        if grown != size:
            size, quiet_since = grown, time.monotonic()


def command_serve(arguments):
    if not arguments.session or not TAG_PATTERN.match(arguments.session):
        raise Misuse("serve needs --session TAG.")
    session = Session(arguments.session)
    server = listen(session, collector_port(session))
    write_atomically(session.path("port"), str(server.server_port).encode())
    server.timeout = 1
    while os.path.isdir(session.folder) and time.monotonic() - server.last_request < IDLE_LIMIT:
        server.handle_request()
    server.server_close()


def positive(kind):
    def convert(text):
        value = kind(text)
        if not 0 < value < float("inf"):
            raise argparse.ArgumentTypeError(f"{text} is not a positive number")
        return value

    return convert


def run_number(text):
    if text == "all":
        return text
    match = re.fullmatch(r"r?(\d+)", text)
    if not match:
        raise argparse.ArgumentTypeError(f"{text} is not a run number or all")
    return int(match[1])


def hypothesis_id(text):
    match = re.fullmatch(r"[Hh](\d+)", text)
    if not match:
        raise argparse.ArgumentTypeError(f"{text} is not a hypothesis such as H1")
    return f"H{int(match[1])}"


def build_parser():
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument("--session", metavar="TAG", help="use this session")
    parser = argparse.ArgumentParser(prog="fixbug.py", description="Evidence before code changes.", allow_abbrev=False)
    parser.color = False
    commands = parser.add_subparsers(metavar="COMMAND")
    commands.required = True

    def command(name, handler, summary):
        added = commands.add_parser(name, parents=[common], help=summary, description=summary, allow_abbrev=False)
        added.color = False
        added.set_defaults(handler=handler)
        return added

    start = command("start", command_start, "open a session for one bug")
    start.add_argument("--bug", required=True, help="what happens")
    start.add_argument("--expected", required=True, help="what should happen")
    start.add_argument("--source", required=True, help="user: WORDS, crash, a URL or a document path")
    start.add_argument("--root", action="append", metavar="DIR", help="project folder, repeatable")
    command("root", command_root, "add another project to the session").add_argument("dir", metavar="DIR")
    run = command("run", command_run, "run the reproduction")
    run.add_argument("script", nargs="?", choices=["-"], help="read a new script from standard input")
    run.add_argument("--times", type=positive(int), metavar="N", help="number of tries")
    run.add_argument("--timeout", type=positive(float), metavar="SECONDS", help="time limit of one try")
    run.add_argument("--manual", nargs="?", const="", metavar="STEPS", help="open a run that is done by hand")
    result = command("result", command_result, "record the result of a manual run")
    result.add_argument("result", choices=["bug", "correct", "inconclusive"])
    result.add_argument("text", nargs="+", metavar="TEXT", help="what was seen")
    result.add_argument("--by", choices=["user", "claude"], default="claude", help="who saw it")
    command("hyp", command_hyp, "add hypotheses").add_argument("text", nargs="+", metavar="TEXT")
    verdict = command("verdict", command_verdict, "decide a hypothesis")
    verdict.add_argument("hypothesis", type=hypothesis_id, metavar="H1")
    verdict.add_argument("verdict", choices=["confirmed", "rejected"])
    verdict.add_argument("evidence", nargs="+", metavar="EVIDENCE", help="e12, e5-e9, r3 or r3:text")
    verdict.add_argument("--why", required=True)
    cause = command("cause", command_cause, "record the cause and open the gate")
    cause.add_argument("--at", action="append", required=True, metavar="FILE:LINE")
    cause.add_argument("--wrong", nargs="+", action="extend", required=True, metavar="EVIDENCE",
                       help="first place where the value is wrong")
    cause.add_argument("--right", nargs="+", action="extend", metavar="EVIDENCE",
                       help="last place where it was still right")
    cause.add_argument("--why", required=True)
    command("waive", command_waive, "open the gate because the user said so").add_argument(
        "text", nargs="+", metavar="TEXT", help="the user's own words")
    probe = command("probe", command_probe, "get the probe line for a language")
    probe.add_argument("language", choices=sorted(PROBES))
    probe.add_argument("dir", nargs="*", metavar="DIR", help="package folders, for go only")
    command("add", command_add, "store pasted text as events").add_argument("--hyp", type=hypothesis_id)
    logs = command("logs", command_logs, "print events")
    logs.add_argument("--run", type=run_number, metavar="N", help="run number or all")
    logs.add_argument("--hyp", type=hypothesis_id)
    logs.add_argument("--find", metavar="TEXT")
    logs.add_argument("--limit", type=positive(int), metavar="N")
    logs.add_argument("--full", action="store_true", help="longer values")
    compare = command("compare", command_compare, "compare the events of two runs")
    compare.add_argument("first", type=run_number, metavar="RUN_A")
    compare.add_argument("second", type=run_number, metavar="RUN_B")
    command("status", command_status, "show what is on record and the next step")
    command("clean", command_clean, "remove the probes")
    command("end", command_end, "close the session").add_argument("--because", metavar="TEXT",
                                                                 help="why it ends without a proof")
    command("serve", command_serve, "internal: the collector")
    return parser


def main():
    if sys.argv[1:2] == ["hook"]:
        return run_hook()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    arguments = build_parser().parse_args()
    try:
        return arguments.handler(arguments) or 0
    except Misuse as error:
        print(error, file=sys.stderr)
        return 2
    except Refused as error:
        print(error, file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Cannot read or write {error.filename or 'a file'}: {error.strerror or error}. If it is in the "
              "session folder, point FIXBUG_HOME to a folder that can be written.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 1


if __name__ == "__main__":
    sys.exit(main())
