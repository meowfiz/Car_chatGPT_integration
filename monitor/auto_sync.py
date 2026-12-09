#!/usr/bin/env python3
"""
auto_sync.py -- end-of-session commit + push with guards (ZASADY_PRACY 2.8, session 65).

Two ways to run:
    python monitor/auto_sync.py --spawn        # from the SessionEnd hook: returns at once, the real
                                               # run continues detached (hook budget is a few seconds)
    python monitor/auto_sync.py                # run now, in the foreground (also what --spawn starts)
    python monitor/auto_sync.py --dry-run      # decide and report, change nothing

Guards -- ALL must hold, the first failure stops the run and is written to the report:
  G1  a session note for today (notes/sesje/<YYYY-MM-DD>-*.md) is either changed in the working
      tree or touched by the last commit -- no note, no sync (rule 1.1);
  G2  path policy (rule 2.5): TRACKED changes under a blocked prefix (project_files/run_files/,
      notes/user_tasks/, *.log, *.tmp) stop the commit; UNTRACKED files are committed only when they
      lie under an allowlisted prefix (notes/, openspec/, project_files/python/, monitor/, .claude/,
      .cursor/, CLAUDE.md, ZASADY_PRACY.md, .gitignore) -- other untracked files are left alone and
      listed in the report, never added;
  G3  after the commit, `git diff --name-status <upstream>...HEAD` has zero 'D' rows (rule 2.7);
  G3b only in a repo with .claude/pub_routes.json: a 'D' row is accepted when monitor/pub_route.py
      moved that file (target repo's notes/MIGRACJA_log.md has it with SHA-256 and the target file
      has that SHA now); every other 'D' still stops the push. pub_route runs BEFORE the gates;
  G4  `python -m pytest -q project_files/python/tests` is green (rule 4.4);
  G5  after `git fetch`, the upstream is an ancestor of HEAD (nobody pushed from the other machine;
      otherwise commit stays local and the report says so -- never pull/rebase/force automatically).

Hardening (phase 0 of the closing guard, 2026-11-27):
  * every git call has a timeout (AUTO_SYNC_GIT_TIMEOUT_S, network AUTO_SYNC_GIT_NET_TIMEOUT_S) and the
    whole process tree is killed; a timeout is a GitTimeout, reported as "git TIMEOUT";
  * a lock older than AUTO_SYNC_RUN_MAX_S whose pid is alive AND looks like auto_sync is killed (tree),
    logged and sent as a heartbeat label instead of "another auto-sync is running" forever;
  * push-only (G1 guards only new commits) pushes existing commits ONLY when today's session note is in
    HEAD or in the [ahead] commits; otherwise outcome "niedomkniete" (alarm) -- never a faked note.
    Repos with "note": false keep their behaviour. Generated state files (notes/STAN*.json,
    notes/STAN_KORPUSU.*) alone never count as "something to commit";
  * after G4 the upstream is fetched again; if it moved: pull --rebase, G3 again, G4 again only when the
    rebase brought code (non-notes source files); a conflict aborts the rebase and lists the files.

Every run appends one block to project_files/run_files/auto_sync.log (not in the repo) and posts a
`label` heartbeat "auto-sync: pushed|local|skipped (<reason>)" so the phone shows the outcome.
Standard library only, ASCII only. Never raises out of main(): exit code 0 unless --strict.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time

# auto_sync.py runs as a DETACHED process (spawned via --spawn, no console of its own), so every
# git subprocess it starts would otherwise pop its own new visible console window on Windows.
# Found live (2026-09-17): a user watched "a bunch of black windows" flash for one question --
# this file fires far more often (every gated session end / long task), so it is the biggest
# single contributor. No-op on non-Windows.
QUIET_SUBPROCESS = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}

ALLOWED_PREFIXES = ("notes/", "openspec/", "project_files/python/", "monitor/", ".cursor/", ".claude/")
ALLOWED_FILES = ("CLAUDE.md", "ZASADY_PRACY.md", ".gitignore")
# .claude/worktrees/: an Agent worktree (its own checkout) sits under the allowlisted .claude/ and was
# picked as "1 path to commit" in vESSA, 2026-10-28 -- never commit another checkout into the repo.
BLOCKED_PREFIXES = ("project_files/run_files/", "notes/user_tasks/", ".claude/worktrees/")
BLOCKED_SUFFIXES = (".log", ".tmp", ".pyc", ".pyo")
NOTE_DIR = "notes/sesje/"
# --untracked-files=all: plain `git status --porcelain` collapses a NEW directory to one row
# ("?? notes/sesje/"), so the first session note of a repo never matched NOTE_DIR + today and gate
# G1 refused to sync exactly the repo that had just started keeping notes (HA repo, 2026-09-16).
STATUS_ARGS = ["status", "--porcelain", "--untracked-files=all"]
TESTS = ["python", "-m", "pytest", "-q", "project_files/python/tests"]
LOG_REL = os.path.join("project_files", "run_files", "auto_sync.log")
GIT_CMD = ["git"]          # tests replace it with a hanging fake
GIT_TIMEOUT_S = 120        # AUTO_SYNC_GIT_TIMEOUT_S
GIT_NET_TIMEOUT_S = 300    # AUTO_SYNC_GIT_NET_TIMEOUT_S: fetch / push / pull / ls-remote / clone
NET_COMMANDS = ("fetch", "push", "pull", "ls-remote", "clone")
RUN_MAX_S = 5400           # AUTO_SYNC_RUN_MAX_S: a run older than this is hung
RESYNC_ROUNDS = 3          # post-G4 fetch/rebase/push rounds
STATE_FILE_PREFIXES = ("notes/STAN.json", "notes/STAN_KORPUSU.")
G4_TIMEOUT_S = 5400   # whole suite (26.11: 1800 s hit under load; 1.12: 2400 s hit twice, suite alone 33-41 min); a hung test is reported as G4 TIMEOUT, not as an exception


# ---------------------------------------------------------------------------------------------
# pure decisions (tested in project_files/python/tests/test_auto_sync.py)
# ---------------------------------------------------------------------------------------------

def resolve_python(root, tests, exists=os.path.exists):
    """Same command, but run by the interpreter that can actually import the project.
    A repo-local virtualenv wins over the interpreter running this hook (which on Windows is
    whatever python Claude Code found -- here anaconda, without the server dependencies)."""
    if not tests or os.path.basename(tests[0]).lower() not in ("python", "python3", "python.exe", "python3.exe"):
        return list(tests)
    for rel in (os.path.join(".venv", "Scripts", "python.exe"), os.path.join(".venv", "bin", "python"),
                os.path.join("venv", "Scripts", "python.exe"), os.path.join("venv", "bin", "python")):
        if exists(os.path.join(root, rel)):
            return [os.path.join(root, rel)] + list(tests[1:])
    return [sys.executable or tests[0]] + list(tests[1:])


def test_paths(tests: list) -> list:
    """The path-looking arguments of a pytest command, i.e. everything after the last flag
    that is not itself a flag or a flag value."""
    skip = {"-m", "-p", "-k", "-o", "--rootdir"}
    out, prev = [], ""
    for arg in tests[1:]:
        if not arg.startswith("-") and prev not in skip and arg != "pytest":
            out.append(_norm(arg))
        prev = arg
    return out


def _norm(p: str) -> str:
    return p.replace("\\", "/").strip().strip('"')


def parse_status(porcelain: str) -> list:
    """`git status --porcelain` -> list of (status, path). status '??' = untracked; renames give
    the new name. The caller must NOT strip the output: the first column may be a space."""
    out = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        status, path = line[:2], line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        out.append((status, _norm(path)))
    return out


CONFIG_REL = os.path.join(".claude", "auto_sync.json")


def load_config(root):
    """Optional per-repo overrides: {"allow": ["server/", ...], "tests": ["python", "-m", ...]}.
    Absent or unreadable file = the defaults above, so no repo changes behaviour by accident."""
    cfg = {"allow": list(ALLOWED_PREFIXES), "files": list(ALLOWED_FILES), "tests": list(TESTS),
           "rebase": True, "note": True}  # an unpushed commit is invisible from the other machine (2.8, 2026-09-16)
    try:
        with open(os.path.join(root, CONFIG_REL), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return cfg
    if isinstance(data.get("allow"), list):
        cfg["allow"] = sorted(set(cfg["allow"]) | {_norm(p) for p in data["allow"] if p})
    if isinstance(data.get("files"), list):
        cfg["files"] = sorted(set(cfg["files"]) | {_norm(p) for p in data["files"] if p})
    if isinstance(data.get("tests"), list) and data["tests"]:
        cfg["tests"] = [str(x) for x in data["tests"]]
    if isinstance(data.get("rebase"), bool):
        cfg["rebase"] = data["rebase"]
    if isinstance(data.get("note"), bool):
        cfg["note"] = data["note"]
    return cfg


def is_allowed(p: str, allow=None, files=None) -> bool:
    p = _norm(p)
    return p in (files or ALLOWED_FILES) or any(p.startswith(pre) for pre in (allow or ALLOWED_PREFIXES))


def is_blocked(p: str) -> bool:
    p = _norm(p)
    # __pycache__ anywhere: with --untracked-files=all a .pyc under an allowlisted monitor/ would
    # otherwise ride along (it did, HA repo 2026-09-16, commit 7a8b601 -- reverted by hand)
    if "__pycache__/" in p or p.startswith("__pycache__"):
        return True
    return any(p.startswith(pre) for pre in BLOCKED_PREFIXES) or p.endswith(BLOCKED_SUFFIXES)


def is_new(status: str) -> bool:
    """True when `git status --porcelain` says the path is not in HEAD yet: untracked ("??")
    or added to the index ("A "). Both must pass the allowlist; a modification of an already
    tracked file is a past human decision and travels with the session."""
    return status == "??" or status[:1] == "A"


def commit_command(paths: list, message: str) -> list:
    """`git commit -- <paths>` commits exactly those paths and leaves the rest of the index
    alone. Without the `--`, git commits the WHOLE index, so anything staged before the run
    (by the user or by a `stash pop`) rides along and silently bypasses G2."""
    return ["commit", "-q", "-m", message, "--"] + list(paths)


def classify(entries: list, allow=None, files=None) -> dict:
    """Split status entries into what to commit, what to leave, what blocks the run (G2)."""
    commit, leave, blocked = [], [], []
    for status, p in entries:
        if is_new(status):
            # not in HEAD yet: never ADD anything under run_files or outside the allowlist.
            # 'A ' counts as new even though git calls it staged -- `git stash pop` and a plain
            # `git add` both stage files the automat was never meant to decide about (2026-09-15).
            (commit if is_allowed(p, allow, files) and not is_blocked(p) else leave).append(p)
        elif _norm(p).endswith(BLOCKED_SUFFIXES):
            blocked.append(p)
        else:
            # already tracked = a past human decision (e.g. the small model JSONs under run_files
            # that the literature tables cite by SHA); a modification travels with the session
            commit.append(p)
    return {"commit": commit, "leave": leave, "blocked": blocked}


# A commit can pass every gate and still push a tree that does not run. Found by the Car session,
# 2026-09-16: `poc/ask_server.py` was tracked, so its edit was committed, while the brand-new
# `poc/intent.py` and `poc/aliases.json` it imports were left alone (poc/ is outside the allowlist).
# The work PC pulls hourly, would have taken an ask_server.py importing a missing module, and the
# watchdog would have restarted it silently. Half a change is worse than none: stop instead.
RISKY_SUFFIXES = (".py", ".json", ".yaml", ".yml", ".ps1", ".sh", ".js", ".ts", ".css", ".html", ".sql")


def _dirname(p: str) -> str:
    n = _norm(p)
    return n.rsplit("/", 1)[0] if "/" in n else ""


def risky_leftovers(commit: list, leave: list) -> list:
    """New source files sitting in a directory we are committing source into, left outside the
    allowlist. Deliberately narrow: only source-like next to source-like, same directory, so a
    stray backup next to a committed .gitignore does not stop the sync."""
    dirs = {_dirname(p) for p in commit if _norm(p).endswith(RISKY_SUFFIXES)}
    out = []
    for p in leave:
        n = _norm(p)
        if not is_blocked(n) and n.endswith(RISKY_SUFFIXES) and _dirname(n) in dirs:
            out.append(n)
    return sorted(out)


def has_today_note(paths: list, today: str) -> bool:
    """G1 on a list of paths (changed in tree or in the last commit)."""
    prefix = NOTE_DIR + today
    return any(_norm(p).startswith(prefix) and p.endswith(".md") for p in paths)


def deleted_rows(name_status: str) -> list:
    """Rows of `git diff --name-status` whose status starts with D. Empty == G3 holds."""
    return [ln for ln in name_status.splitlines() if ln[:1] == "D"]


CONFLICT_EXEMPT = ("notes/ROZWIAZYWANIE_KONFLIKTOW.md",)
_CONF_OPEN = "<" * 7 + " "
_CONF_CLOSE = ">" * 7 + " "
_CONF_MID = "=" * 7


def znaczniki_konfliktu(files: dict, exempt=CONFLICT_EXEMPT) -> list:
    """G2b (incident 2026-11-24, commit a038517): merge-conflict markers committed into YAML broke
    12 tests, noticed 22 min later at G4. `files` = {path: added/changed text}. Returns
    [(path, line_no)] for lines STARTING with the open marker, the close marker or (only when both
    of those occur in the same text) a lone separator. A lone separator (Markdown/RST heading
    underline) is ignored. Lines inside ``` fences of *.md files are quotes, not conflicts."""
    out = []
    for path, text in sorted(files.items()):
        p = _norm(path)
        if p in exempt or not text:
            continue
        lines = text.splitlines()
        fenced, marks, mids = False, [], []
        for i, ln in enumerate(lines, 1):
            if p.endswith(".md") and ln.lstrip().startswith("```"):
                fenced = not fenced
                continue
            if fenced:
                continue
            if ln.startswith(_CONF_OPEN):
                marks.append((i, "o"))
            elif ln.startswith(_CONF_CLOSE):
                marks.append((i, "c"))
            elif ln.rstrip() == _CONF_MID:
                mids.append(i)
        kinds = {k for _i, k in marks}
        if "o" in kinds and "c" in kinds:
            out.extend((path, i) for i in sorted([i for i, _k in marks] + mids))
    return out


def added_text_by_file(diff_text: str) -> dict:
    """Pure: added lines per file from `git diff -U0` output ({path: '\\n'-joined added lines})."""
    res, cur = {}, None
    for ln in diff_text.splitlines():
        if ln.startswith("+++ "):
            cur = ln[4:].strip()
            cur = cur[2:] if cur.startswith("b/") else (None if cur == "/dev/null" else cur)
            if cur is not None:
                res.setdefault(cur, [])
        elif ln.startswith("+") and cur is not None:
            res[cur].append(ln[1:])
    return {k: "\n".join(v) for k, v in res.items()}


def read_text_files(root: str, paths: list, limit=2_000_000) -> dict:
    """Working-tree text of `paths`; binary (NUL), missing and huge files are skipped."""
    out = {}
    for p in paths:
        try:
            fp = os.path.join(root, p)
            if os.path.getsize(fp) > limit:
                continue
            with open(fp, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        if b"\0" in data:
            continue
        out[p] = data.decode("utf-8", "replace")
    return out


def conflict_report(hits: list) -> str:
    return "G2b znaczniki konfliktu merge: %s -- rozwiaz konflikt" % ", ".join(
        "%s:%d" % h for h in hits[:6])


def g4_passed(rc: int) -> bool:
    """pytest exit 0 = green; 5 = "no tests collected" (an empty tests/ directory in a young
    publication repo, 2026-10-22: publikacja---jadra-kostnienia stayed local for that). Nothing
    else counts as green -- 1 (failures), 2 (interrupted), 3, 4 (usage) stop the push."""
    return rc in (0, 5)


def split_deletions(rows: list, check) -> tuple:
    """G3b (ZASADY 6.4): (allowed rows, refused rows). A deletion is allowed ONLY when `check`
    (monitor/pub_route.g3b_for) confirms the path was moved by a publication route: it is in the
    target repo's migration log with its SHA-256 and the target file has that SHA now. Without a
    routes file there is no check and every deletion is refused -- G3 as before."""
    if not rows:
        return [], []
    if check is None:
        return [], list(rows)
    paths = [r.split("\t", 1)[1] if "\t" in r else r[1:].strip() for r in rows]
    allowed, _refused = check(paths)
    ok = set(allowed)
    return ([r for r, p in zip(rows, paths) if p in ok], [r for r, p in zip(rows, paths) if p not in ok])


def _pub_route_module(root):
    """monitor/pub_route.py next to this file, only when the repo declares routes; else None."""
    if not os.path.exists(os.path.join(root, ".claude", "pub_routes.json")):
        return None
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        import pub_route
        return pub_route
    except Exception:  # noqa: BLE001 - no module = no routes = G3 as before
        return None


def is_state_file(p: str) -> bool:
    """Generated per-repo state (notes/STAN.json, notes/STAN_KORPUSU.*): never a reason to commit or to
    stop a push on its own (spoiwo 2026-11-26: 216 commits unpushed for 48 h)."""
    n = _norm(p)
    return any(n.startswith(pre) for pre in STATE_FILE_PREFIXES)


def env_seconds(name, default):
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def git_timeout(args):
    """Seconds allowed for `git <args>` (network commands get the longer limit)."""
    first = next((x for x in args if not x.startswith("-")), "")
    if first in NET_COMMANDS:
        return env_seconds("AUTO_SYNC_GIT_NET_TIMEOUT_S", GIT_NET_TIMEOUT_S)
    return env_seconds("AUTO_SYNC_GIT_TIMEOUT_S", GIT_TIMEOUT_S)


def code_changed(paths) -> bool:
    """Did a rebase bring code (rule 2.8: G4 is repeated on the new tree)? Source-like files outside
    notes/ and outside generated state count; notes, docs and state do not."""
    for p in paths:
        n = _norm(p)
        if not n or n.startswith("notes/") or is_state_file(n):
            continue
        if n.endswith(RISKY_SUFFIXES) or n.startswith(("monitor/", "project_files/python/", "server/", "tools/", "pack/")):
            return True
    return False


def is_push_rejected(err: str) -> bool:
    e = (err or "").lower()
    return "fetch first" in e or "non-fast-forward" in e or "[rejected]" in e or "failed to push" in e


def decide(entries: list, last_commit_paths: list, today: str, allow=None, files=None,
           need_note=True, ahead_paths=None, n_ahead=None) -> tuple:
    """(action, reason, classification). action: 'commit' | 'push-only' | 'skip'.

    need_note=False (`"note": false` in .claude/auto_sync.json) switches G1 off for a CONTENT repo
    edited outside Claude sessions (nihongo: lessons in Obsidian, user 2026-10-06 "must commit by
    itself"). G2 (allowlist), G3 (no deletions), G4 and G5 stay."""
    c = classify(entries, allow, files)
    if c["blocked"]:
        return "skip", "G2 tracked artefacts changed: %s" % ", ".join(c["blocked"][:5]), c
    real = [p for p in c["commit"] if not is_state_file(p)]
    note_in_ahead = has_today_note(last_commit_paths, today) or has_today_note(ahead_paths or [], today)
    if c["commit"] and not real and not note_in_ahead and need_note:
        c = dict(c, state_only=list(c["commit"]), commit=[])   # state files alone: tree counts as clean
    if c["commit"]:
        if need_note and not has_today_note(c["commit"], today) and not note_in_ahead:
            if n_ahead and not has_today_note(ahead_paths or [], today):
                return "skip", ("niedomkniete: brak notatki %s (G1), %d commitow [ahead] bez notatki dnia"
                                % (today, n_ahead)), c
            return "skip", "G1 no session note for %s" % today, c
        risky = risky_leftovers(c["commit"], c["leave"])
        if risky:
            return "skip", ("G2 new source next to committed source would be left behind: %s "
                            "-- add its prefix to .claude/auto_sync.json or move the files"
                            % ", ".join(risky[:5])), c
        return "commit", "%d paths to commit, %d untracked left alone" % (len(c["commit"]), len(c["leave"])), c
    if has_today_note(last_commit_paths, today):
        return "push-only", "tree clean, last commit carries the session note", c
    if not need_note:
        return "push-only", "tree clean, G1 off for this repo (.claude/auto_sync.json)", c
    if has_today_note(ahead_paths or [], today):
        return "push-only", "tree clean, a [ahead] commit carries the session note", c
    if n_ahead == 0:
        return "push-only", "tree clean, nothing ahead", c
    # Owner decision 2026-11-27: existing commits WITHOUT today's note are NOT pushed (no fake note, no
    # silent push): alarm "niedomkniete" so the missing note gets written by a human or by Claude.
    return "skip", ("niedomkniete: brak notatki %s w HEAD ani w commitach [ahead]%s -- napisz notatke sesji"
                    % (today, "" if n_ahead is None else " (%d commitow)" % n_ahead)), c


# ---------------------------------------------------------------------------------------------
# git plumbing
# ---------------------------------------------------------------------------------------------

class GitTimeout(RuntimeError):
    """A git call ran past its limit; its whole process tree was killed."""


def kill_tree(pid):
    """Kill pid and its children (git fetch spawns ssh / git-remote-https that keep the pipes open)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True,
                           timeout=20, **QUIET_SUBPROCESS)
        else:
            import signal
            try:
                os.killpg(int(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                os.kill(int(pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001 - best effort
        pass


def _run_git(args, cwd):
    """-> (returncode, stdout, stderr); raises GitTimeout after git_timeout(args) seconds."""
    limit = git_timeout(args)
    kw = dict(QUIET_SUBPROCESS)
    if os.name != "nt":
        kw["start_new_session"] = True
    p = subprocess.Popen(list(GIT_CMD) + list(args), cwd=cwd, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, **kw)
    try:
        out, err = p.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        try:
            p.communicate(timeout=10)
        except Exception:  # noqa: BLE001
            pass
        raise GitTimeout("git %s TIMEOUT po %d s" % (" ".join(args[:3]), limit))
    return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def git(args, cwd, check=False, raw=False):
    rc, out, err = _run_git(args, cwd)
    if check and rc != 0:
        raise RuntimeError("git %s failed (%d): %s" % (" ".join(args), rc, err.strip()))
    return out if raw else out.strip()


def repo_root(start):
    try:
        return git(["rev-parse", "--show-toplevel"], start) or start
    except GitTimeout:
        return start


def log_block(root, lines):
    try:
        path = os.path.join(root, LOG_REL)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n=== %s\n" % _dt.datetime.now().isoformat(timespec="seconds"))
            for ln in lines:
                f.write(ln + "\n")
    except OSError:
        pass


def heartbeat_label(root, text):
    hb = os.path.join(root, "monitor", "heartbeat.py")
    if os.path.exists(hb):
        try:
            subprocess.run([sys.executable, hb, "--event", "label", "--label", text[:80]], cwd=root,
                           timeout=10, capture_output=True, **QUIET_SUBPROCESS)
        except Exception:
            pass


def report_unpushed(root):
    """Tell the monitor how many commits are stranded here (change unpushed-alert). Right now,
    not at the worker's next report: the machine may be switched off a minute after the session
    ends, and a commit that stayed local is exactly what the other machine must hear about."""
    hb = os.path.join(root, "monitor", "heartbeat.py")
    if os.path.exists(hb):
        try:
            subprocess.run([sys.executable, hb, "--event", "unpushed"], cwd=root, timeout=20,
                           capture_output=True, **QUIET_SUBPROCESS)
        except (OSError, subprocess.SubprocessError):
            pass


def run(root, dry_run=False):
    today = _dt.date.today().isoformat()
    cfg = load_config(root)
    report = ["root=%s dry_run=%s" % (root, dry_run)]
    outcome = "skipped"
    try:
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], root, check=True)
        upstream = git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], root)
        if not upstream:
            report.append("skip: no upstream for %s" % branch)
            return outcome, report
        pr = _pub_route_module(root)
        if pr is not None:
            # publication routes BEFORE the gates: files moved out are committed (removal) here,
            # and G3b below accepts exactly those removals (ZASADY 6.4)
            try:
                if dry_run:
                    plan = pr.build_plan(root, pr.load_cfg(root), pr.load_repo_map())
                    report.append("pub_route (dry-run): %d plikow na trasach" % len(plan))
                else:
                    _s, lines = pr.apply(root, push=True)
                    report.extend(lines[:12])
            except Exception as e:  # noqa: BLE001 - a broken route must not stop the session sync
                report.append("pub_route: blad %r -- pliki zostaja tutaj" % (e,))
        if not dry_run:
            # notes/STAN.json for the HA emergency mode: written before staging so it rides in the
            # session-note commit; must never stop the sync
            try:
                here = os.path.dirname(os.path.abspath(__file__))
                if here not in sys.path:
                    sys.path.insert(0, here)
                import stan_repo
                report.append("STAN.json: %s" % stan_repo.write_stan(root))
            except Exception as e:  # noqa: BLE001
                report.append("STAN.json: blad %r -- pomijam" % (e,))
        entries = parse_status(git(STATUS_ARGS, root, check=True, raw=True))
        last_paths = git(["show", "--pretty=format:", "--name-only", "HEAD"], root).splitlines()
        ahead_paths = [ln for ln in git(["log", "--name-only", "--pretty=format:", "%s..HEAD" % upstream],
                                        root).splitlines() if ln.strip()]
        n_ahead = int(git(["rev-list", "--count", "%s..HEAD" % upstream], root) or "0")
        action, reason, c = decide(entries, last_paths, today, cfg["allow"], cfg["files"], cfg["note"],
                                   ahead_paths, n_ahead)
        report.append("decision=%s (%s)" % (action, reason))
        if c["leave"]:
            report.append("untracked left alone: %d (e.g. %s)" % (len(c["leave"]), ", ".join(c["leave"][:3])))
        if c.get("state_only"):
            report.append("pliki stanu nie blokuja (%d): %s" % (len(c["state_only"]), ", ".join(c["state_only"][:3])))
        if action == "skip":
            return outcome, report

        if action == "commit":
            hits = znaczniki_konfliktu(read_text_files(root, c["commit"]))
            if hits:
                report.append(conflict_report(hits))
                return outcome, report
            report.append("to commit:%s" % ", ".join(c["commit"][:12]) + (" ..." if len(c["commit"]) > 12 else ""))
            if not dry_run:
                git(["add", "-A", "--"] + c["commit"], root, check=True)
                msg = ("auto-sync %s: session notes and tracked work (ZASADY 2.8)\n\n"
                       "Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>" % today)
                git(commit_command(c["commit"], msg), root, check=True)
                report.append("committed %s" % git(["rev-parse", "--short", "HEAD"], root))

        # push guards
        git_rc(["fetch", "-q", "origin"], root)
        verdict, why = verify_remote_ref(root, branch, upstream, dry_run)
        if verdict != "ok":
            report.append("remote ref: %s" % why)
            outcome = "local"
            return outcome, report
        ahead = git(["rev-list", "--count", "%s..HEAD" % upstream], root) or "0"
        behind = git(["rev-list", "--count", "HEAD..%s" % upstream], root) or "0"
        report.append("ahead=%s behind=%s" % (ahead, behind))
        if ahead == "0" and not (action == "commit" and dry_run):
            report.append("nothing to push")
            outcome = "local"
            return outcome, report
        if behind != "0":
            # An unpushed commit is invisible from the other machine, so leaving it local is not a
            # safe default -- it is a lost commit waiting to happen (user decision 2026-09-16).
            # Rule 2.3 already prescribes the safe move: fetch, look, then pull --rebase (autostash),
            # never --force. The automat can do the "look" mechanically: the rebase must apply
            # cleanly, and afterwards G3 and G4 are re-checked against the NEW tree, because a push
            # of a rebase nobody tested is exactly what G4 exists to prevent.
            if cfg["rebase"] and not dry_run:
                ok, note = rebase_onto_upstream(root)
                report.append("G5 upstream moved (behind %s): %s" % (behind, note))
                if not ok:
                    outcome = "local"
                    return outcome, report
                behind = git(["rev-list", "--count", "HEAD..%s" % upstream], root) or "0"
                ahead = git(["rev-list", "--count", "%s..HEAD" % upstream], root) or "0"
                report.append("po rebase: ahead=%s behind=%s" % (ahead, behind))
            else:
                report.append("G5 upstream moved (behind %s): commit stays local (rebase off%s)"
                              % (behind, ", dry-run" if dry_run else ""))
                outcome = "local"
                return outcome, report
        if not _g3(root, upstream, pr, report):
            return "local", report
        if not _g4(root, cfg, report):
            return "local", report
        if dry_run:
            report.append("dry-run: would push %s -> %s" % (branch, upstream))
            outcome = "local"
            return outcome, report
        ok, outcome = _resync_and_push(root, branch, upstream, cfg, pr, report)
        if ok:
            _sync_pack(root, report)
        return outcome, report
    except GitTimeout as e:
        report.append("git TIMEOUT: %s -- commit zostaje lokalny" % (e,))
        return "local", report
    except Exception as e:  # never break a session end
        report.append("error: %r" % (e,))
        return outcome, report


def _g3(root, upstream, pr, report):
    """G3 (no deletions vs upstream, G3b exceptions) and G2b (conflict markers in added text). True = holds."""
    dels = deleted_rows(git(["diff", "--name-status", "%s...HEAD" % upstream], root))
    if dels:
        allowed, dels = split_deletions(dels, (lambda ps: pr.g3b_for(root, ps)) if pr is not None else None)
        if allowed:
            report.append("G3b usuniecia z logiem migracji i plikiem w celu: %d" % len(allowed))
    if dels:
        report.append("G3 deletions vs upstream (%d): %s" % (len(dels), "; ".join(dels[:5])))
        return False
    hits = znaczniki_konfliktu(added_text_by_file(
        git(["diff", "-U0", "--no-color", "%s...HEAD" % upstream], root, raw=True)))
    if hits:
        report.append(conflict_report(hits))
        return False
    return True


def _g4(root, cfg, report):
    """G4: the repo's tests. True = green (or no tests at all)."""
    missing = [p for p in test_paths(cfg["tests"]) if not os.path.exists(os.path.join(root, p))]
    if missing and len(missing) == len(test_paths(cfg["tests"])):
        # a repo with no tests at all: say so, do not fake a green run and do not block
        # forever on pytest exit code 4 ("no tests ran") -- that killed rule 2.9 here
        report.append("G4 brak testow (%s) -- pominieta" % ", ".join(missing))
        return True
    cmd = with_hang_dump(resolve_python(root, cfg["tests"]))
    report.append("G4 interpreter: %s" % os.path.basename(cmd[0]))
    try:
        t = subprocess.run(cmd, cwd=root, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=G4_TIMEOUT_S, **QUIET_SUBPROCESS)
    except subprocess.TimeoutExpired as exc:
        # said as a gate, not as "error: TimeoutExpired([...])": the report must name G4
        report.append("G4 pytest TIMEOUT po %d s -- commit zostaje lokalny" % G4_TIMEOUT_S)
        hung = hung_test(exc.stderr)
        if hung:
            report.append("G4 zawieszony test (faulthandler): %s" % hung)
        return False
    tail = (t.stdout.strip().splitlines() or [""])[-1]
    report.append("G4 pytest rc=%d: %s" % (t.returncode, tail))
    names = [ln.strip()[:160] for ln in t.stdout.splitlines() if ln.startswith("FAILED ")]
    if names:
        report.append("G4 failed tests: %s" % "; ".join(names[:8]))
    return g4_passed(t.returncode)


def _resync_and_push(root, branch, upstream, cfg, pr, report):
    """After G3/G4 (which can take 30 min and the other machine pushes meanwhile): fetch again; when the
    upstream moved -> pull --rebase (a conflict aborts and lists the files), G3 again, and G4 again ONLY when
    the rebase brought code (rule 2.8: after a rebase G3 and G4 are re-checked on the new tree; a rebase that
    only brought notes cannot change a test result, and repeating a 30-min G4 forever would never converge).
    Push; a rejected push (fetch first) goes round again, at most RESYNC_ROUNDS times.
    -> (pushed?, outcome)."""
    for rnd in range(RESYNC_ROUNDS):
        old_up = git(["rev-parse", upstream], root)
        git_rc(["fetch", "-q", "origin"], root)
        new_up = git(["rev-parse", upstream], root)
        behind = git(["rev-list", "--count", "HEAD..%s" % upstream], root) or "0"
        if behind != "0":
            if not cfg["rebase"]:
                report.append("G5 upstream ruszyl w trakcie G4 (behind %s): rebase wylaczony, commit lokalny" % behind)
                return False, "local"
            ok, note = rebase_onto_upstream(root)
            report.append("G5 upstream ruszyl w trakcie G4 (runda %d, behind %s): %s" % (rnd + 1, behind, note))
            if not ok:      # note already names the conflicting files (rebase was aborted)
                return False, "local"
            changed = git(["diff", "--name-only", old_up, new_up], root).splitlines() if old_up != new_up else []
            if not _g3(root, upstream, pr, report):
                return False, "local"
            if code_changed(changed):
                report.append("rebase przyniosl kod (%d plikow) -- G4 od nowa" % len(changed))
                if not _g4(root, cfg, report):
                    return False, "local"
                continue      # G4 took time again: look at the upstream once more before pushing
            report.append("rebase przyniosl tylko notatki/stan (%d plikow) -- G3 ok, G4 bez powtorki" % len(changed))
        rc, _out = git_rc(["push", "-q", "origin", "HEAD"], root)
        if rc == 0:
            remote = git(["ls-remote", "origin", branch], root).split()[0:1]
            head = git(["rev-parse", "HEAD"], root)
            ok = bool(remote) and remote[0] == head
            report.append("pushed; ls-remote %s HEAD" % ("==" if ok else "!="))
            return ok, ("pushed" if ok else "local")
        if is_push_rejected(_LAST_ERR[0]):
            report.append("push odrzucony (druga maszyna pushuje), runda %d: ponawiam fetch/rebase" % (rnd + 1))
            continue
        report.append("push nieudany (rc=%d): %s" % (rc, _LAST_ERR[0][:160]))
        return False, "local"
    report.append("upstream rusza sie szybciej niz bramki (%d rundy) -- commit zostaje lokalny" % RESYNC_ROUNDS)
    return False, "local"


def remote_ref_action(ls_ok, ls_sha, tracking_sha):
    """Pure: may ahead/behind be computed from the local tracking ref? ZASADY 2.2: the remote is
    asked directly (ls-remote). -> 'ok' | 'repair' | 'unreadable' | 'no-remote-branch'.
    F14/J30: a tracking ref of 40 zeros made rev-list fail, the empty answer was read as 0 and
    auto_sync said 'nothing to push' while the commit was not on the remote."""
    if not ls_ok:
        return "unreadable"
    if not ls_sha:
        return "no-remote-branch"
    if tracking_sha == ls_sha:
        return "ok"
    return "repair"


def _sha_of(text):
    w = (text or "").split()[0:1]
    return w[0] if w and re.match(r"^[0-9a-f]{40}$", w[0]) else ""


def verify_remote_ref(root, branch, upstream, dry_run=False):
    """Impure: ask the remote (ls-remote), compare with the tracking ref, repair the local tracking
    ref with fetch when they differ (never deletes anything on the remote, never --force).
    -> (verdict, text) with verdict 'ok' or a reason to stay local."""
    rbranch = upstream.split("/", 1)[1] if upstream.startswith("origin/") else branch
    rc, out = git_rc(["ls-remote", "origin", "refs/heads/%s" % rbranch], root)
    ls_sha = _sha_of(out) if rc == 0 else ""
    trk_rc, trk = git_rc(["rev-parse", "--verify", "-q", "%s^{commit}" % upstream], root)
    tracking = _sha_of(trk) if trk_rc == 0 else ""
    act = remote_ref_action(rc == 0, ls_sha, tracking)
    if act == "ok":
        return "ok", ""
    if act == "unreadable":
        return "unreadable", "local (remote ref unreadable: ls-remote rc=%d)" % rc
    if act == "no-remote-branch":
        return "no-remote-branch", "local (remote branch %s missing on origin)" % branch
    if dry_run:
        return "repair", "local (dry-run: tracking ref %s != remote %s)" % (tracking[:8] or "BAD", ls_sha[:8])
    if not tracking:
        # corrupt local ref (zeros / bad object): it blocks fetch itself ("bad object"), drop the local copy
        git_rc(["update-ref", "-d", "refs/remotes/%s" % upstream], root)
    frc, _o = git_rc(["fetch", "-q", "origin"], root)
    trk_rc, trk = git_rc(["rev-parse", "--verify", "-q", "%s^{commit}" % upstream], root)
    tracking = _sha_of(trk) if trk_rc == 0 else ""
    if tracking == ls_sha:
        return "ok", ""
    return "unreadable", ("local (remote ref unreadable: tracking %s != remote %s after fetch rc=%d)"
                          % (tracking[:8] or "BAD", ls_sha[:8], frc))


def stale_rebase_state(files):
    """Pure: is a .git/rebase-merge (or rebase-apply) directory a leftover? `files` = {name: content}.
    A running rebase always has head-name and onto with content; a directory holding only `autostash`
    (or empty head-name / onto) is what an interrupted `pull --rebase --autostash` leaves behind.
    -> (stale?, autostash sha or ''). 2026-11-12: spoiwo kept such a directory from 2026-11-09, every
    `pull --rebase` died with rc=128 and 190 commits stayed on one machine for three days."""
    if files is None:
        return False, ""
    running = (files.get("head-name") or "").strip() and (files.get("onto") or "").strip()
    if running:
        return False, ""
    sha = (files.get("autostash") or "").strip()
    return True, sha if re.match(r"^[0-9a-f]{40}$", sha) else ""


def stale_rebase_dir(root):
    """Path of a leftover rebase directory in `root`, or ''. Reads at most a few small files."""
    gitdir = git(["rev-parse", "--absolute-git-dir"], root) or os.path.join(root, ".git")
    for sub in ("rebase-merge", "rebase-apply"):
        d = os.path.join(gitdir, sub)
        if not os.path.isdir(d):
            continue
        files = {}
        for n in ("head-name", "onto", "autostash"):
            try:
                with open(os.path.join(d, n), encoding="utf-8", errors="replace") as fh:
                    files[n] = fh.read(200)
            except OSError:
                pass
        if stale_rebase_state(files)[0]:
            return d
    return ""


def heal_stale_rebase(root):
    """Keep the autostash in `git stash list` (nothing is lost), then remove the leftover directory.
    -> note for the report, '' when there was nothing to do."""
    d = stale_rebase_dir(root)
    if not d:
        return ""
    files = {}
    try:
        with open(os.path.join(d, "autostash"), encoding="utf-8", errors="replace") as fh:
            files["autostash"] = fh.read(200)
    except OSError:
        pass
    _stale, sha = stale_rebase_state(files)
    kept = ""
    if sha:
        rc, _ = git_rc(["stash", "store", "-m", "autostash z porzuconego rebase (auto_sync)", sha], root)
        if rc != 0:
            return "porzucony %s z autostash %s: stash store nieudany -- zostawiam" % (os.path.basename(d), sha[:8])
        kept = ", autostash %s w git stash list" % sha[:8]
    import shutil
    shutil.rmtree(d, ignore_errors=True)
    return "usunieto porzucony %s%s" % (os.path.basename(d), kept)


RUN_LOCK_STALE_S = RUN_MAX_S   # a run never lasts longer (90 min); an older lock is a hung or dead process
_LOCK_NOTE = [""]              # what acquire_run_lock did to a stale holder (main() reports it)


def run_max_s():
    return env_seconds("AUTO_SYNC_RUN_MAX_S", RUN_MAX_S)


def lock_decision(info, now, stale_s=None):
    """Pure: (run?, why). `info` = (pid, started epoch) of the lock held by another run, or None.
    2026-11-12: Stop/SessionEnd hooks of several windows started auto-sync on the hub at 15:27, 15:35 and
    16:00; three full pytest runs on one tree overlapped and each hit the 1800 s limit (alone: 1053 s)."""
    if not info:
        return True, "wolne"
    stale_s = run_max_s() if stale_s is None else stale_s
    age = now - info[1]
    if age >= stale_s:
        return True, "zamek po martwym przebiegu (%d s) -- przejmuje" % age
    return False, "inny auto-sync tego repo trwa od %d s (pid %s)" % (age, info[0])


def pid_dead(pid):
    """True only when `pid` is certainly not running (Windows: OpenProcess fails or exit code != STILL_ACTIVE;
    elsewhere: os.kill(pid, 0)). Unknown or unparsable pid -> False. 2026-11-24: a system crash killed a run at
    11:05 and its lock blocked every later run for the full stale window (60 min) although the pid was gone."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)           # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() != 5 and k32.GetLastError() != 5   # 5 = access denied = exists
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value != 259   # 259 = STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def pid_cmdline(pid):
    """Command line of a live pid ('' when unknown). Used so a stale lock whose pid was REUSED by some
    other program is never killed."""
    try:
        pid = int(pid)
        if os.name == "nt":
            r = subprocess.run(["powershell", "-NoProfile", "-Command",
                                "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % pid],
                               capture_output=True, timeout=30, **QUIET_SUBPROCESS)
            return r.stdout.decode("utf-8", "replace").strip()
        with open("/proc/%d/cmdline" % pid, "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def stale_holder_action(pid, alive, cmdline):
    """Pure: what to do with the holder of a lock older than the run limit.
    'dead' (nothing to kill), 'kill' (alive and looks like auto_sync), 'foreign' (alive, not auto_sync or
    unknown: only take the lock over, never kill an unrelated process that reused the pid)."""
    if not alive:
        return "dead"
    return "kill" if "auto_sync" in (cmdline or "") else "foreign"


def handle_stale_holder(pid, age, cmdline_of=None, kill=None):
    """Kill a hung auto_sync (whole tree) and return the note for log/heartbeat; '' when nothing was done."""
    alive = not pid_dead(pid)
    act = stale_holder_action(pid, alive, (cmdline_of or pid_cmdline)(pid) if alive else "")
    if act == "kill":
        (kill or kill_tree)(pid)
        return "zawieszony auto-sync (pid %s, %d min) ubity -- przejmuje zamek" % (pid, age // 60)
    if act == "foreign":
        return "zamek po pid %s (%d min) zyje, ale to nie auto-sync -- nie ubijam, przejmuje zamek" % (pid, age // 60)
    return ""


def _lock_path(root):
    try:
        gd = git(["rev-parse", "--absolute-git-dir"], root)
    except GitTimeout:
        gd = ""
    return os.path.join(gd or os.path.join(root, ".git"), "auto_sync.lock")


def acquire_run_lock(root):
    """Takes the lock when it is free (O_EXCL), else returns (pid, started) of the holder."""
    path = _lock_path(root)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w") as fh:
            fh.write("%d %f" % (os.getpid(), time.time()))
        return None
    except FileExistsError:
        try:
            with open(path, encoding="ascii", errors="replace") as fh:
                pid, started = fh.read().split()[:2]
            info = (pid, float(started))
        except (OSError, ValueError):
            info = ("?", os.path.getmtime(path) if os.path.exists(path) else 0.0)
        age = time.time() - info[1]
        if age >= run_max_s():
            _LOCK_NOTE[0] = handle_stale_holder(info[0], int(age))
        if age >= run_max_s() or pid_dead(info[0]):
            with open(path, "w", encoding="ascii") as fh:
                fh.write("%d %f" % (os.getpid(), time.time()))
        return info
    except OSError:
        return None


def release_run_lock(root):
    try:
        path = _lock_path(root)
        with open(path, encoding="ascii", errors="replace") as fh:
            mine = fh.read().split()[:1] == [str(os.getpid())]
        if mine:
            os.remove(path)
    except (OSError, ValueError):
        pass


def with_hang_dump(cmd):
    """pytest prints the stack of every thread when one test runs longer than 300 s, so a G4 TIMEOUT
    names the hung test instead of 'rc=143' and a row of dots. Pure."""
    if any("pytest" in str(c) for c in cmd) and not any("faulthandler_timeout" in str(c) for c in cmd):
        return list(cmd) + ["-o", "faulthandler_timeout=300"]
    return list(cmd)


def hung_test(stderr):
    """Last test file line of a faulthandler dump, '' when none. Pure."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    hits = [l.strip() for l in (stderr or "").splitlines() if "File " in l and "test_" in l]
    return hits[-1][:200] if hits else ""


def rebase_outcome(rc, conflicts):
    """Pure: (ok, note) for a `git pull --rebase --autostash` result. A conflict is not a failure to
    hide -- it is the one case a human has to look at, so the commit stays local and says why."""
    if rc == 0 and not conflicts:
        return True, "pull --rebase czysty, probuje push"
    if conflicts:
        return False, "KONFLIKT przy rebase (%s) -- commit zostaje lokalny, rozwiaz recznie" % (
            ", ".join(conflicts[:3]))
    return False, "pull --rebase nieudany (rc=%s) -- commit zostaje lokalny" % rc


def git_rc(args, cwd):
    """(returncode, stdout) -- git() swallows the code, and here the code is the decision."""
    rc, out, err = _run_git(args, cwd)
    _LAST_ERR[0] = (err or "").strip()
    return rc, out


_LAST_ERR = [""]   # stderr of the last git_rc: "rc=128" alone hid a leftover rebase dir for 3 days


# Files where conflicts are always resolvable without human input:
#   notes/start.md  -- current-state file; upstream wins (newer session always on the pushing machine)
#   .gitignore      -- additive; keep all lines from both sides
_AUTO_RESOLVE_THEIRS = {"notes/start.md"}
_AUTO_RESOLVE_SUM = {".gitignore"}


def _merge_conflict_sum(text):
    """Remove conflict markers keeping unique lines from both sides (for additive files)."""
    out = []
    seen = set()
    skip = False
    for line in text.splitlines(keepends=True):
        if line.startswith("<<<<<<<") or line.startswith("=======") or line.startswith(">>>>>>>"):
            skip = False
            continue
        if line not in seen:
            seen.add(line)
            out.append(line)
    return "".join(out)


def _try_auto_resolve(root, conflicts):
    """Resolve known conflict patterns in-place; returns (resolved_list, remaining_list)."""
    resolved = []
    for path in conflicts:
        basename = os.path.basename(path)
        full = os.path.join(root, path)
        if path in _AUTO_RESOLVE_THEIRS or basename in _AUTO_RESOLVE_THEIRS:
            git(["checkout", "--theirs", path], root)
            git(["add", path], root)
            resolved.append(path + ":theirs")
        elif path in _AUTO_RESOLVE_SUM or basename in _AUTO_RESOLVE_SUM:
            try:
                with open(full, encoding="utf-8", errors="replace") as f:
                    raw = f.read()
                with open(full, "w", encoding="utf-8") as f:
                    f.write(_merge_conflict_sum(raw))
                git(["add", path], root)
                resolved.append(path + ":sum")
            except Exception:
                pass
    remaining = [c for c in conflicts if not any(c in r for r in resolved)]
    return resolved, remaining


def _rebase_running(root):
    gitdir = git(["rev-parse", "--absolute-git-dir"], root) or os.path.join(root, ".git")
    return any(os.path.isdir(os.path.join(gitdir, d)) for d in ("rebase-merge", "rebase-apply"))


def _abort_rebase(root, tries=3, pause=3.0):
    """`rebase --abort` until no rebase directory is left. 2026-11-12: an abort that met another
    process's index.lock left spoiwo detached in the middle of a 190-commit rebase."""
    for _ in range(tries):
        git(["rebase", "--abort"], root)
        if not _rebase_running(root):
            return True
        time.sleep(pause)
    return False


def lock_collision(note):
    """Pure: the rebase failed only because another git process held index.lock (spoiwo commits every
    10 min from the voice gateway) -- worth one retry, not a human."""
    return "index.lock" in (note or "")


def rebase_onto_upstream(root, retry_pause=10.0):
    """Heal a leftover rebase dir, pull --rebase; one retry after an index.lock collision."""
    healed = heal_stale_rebase(root)
    ok, note = _pull_rebase_once(root)
    if not ok and lock_collision(note):
        time.sleep(retry_pause)
        ok, note = _pull_rebase_once(root)
        note = "po kolizji index.lock ponowiono: " + note
    if not ok and _rebase_running(root):
        note += " ; UWAGA: rebase nadal w toku, repo do sprawdzenia recznie"
    if healed:
        note = healed + "; " + note
    return ok, note


def _pull_rebase_once(root):
    """pull --rebase --autostash; tries to auto-resolve known conflict patterns before aborting."""
    rc, _ = git_rc(["pull", "--rebase", "--autostash"], root)
    err = _LAST_ERR[0]
    conflicts = [ln for ln in git(["diff", "--name-only", "--diff-filter=U"], root).splitlines()
                 if ln.strip()]
    if conflicts:
        resolved, remaining = _try_auto_resolve(root, conflicts)
        if resolved and not remaining:
            rc2, _ = git_rc(["rebase", "--continue"], root)
            if rc2 == 0:
                return True, "pull --rebase z auto-rozwiazaniem (%s)" % ", ".join(resolved)
            _abort_rebase(root)
            return False, "rebase --continue nieudany po auto-rozwiazaniu -- commit lokalny"
        _abort_rebase(root)
        label = ", ".join(remaining[:10]) if remaining else ", ".join(c.split(":")[0] for c in resolved)
        return False, "KONFLIKT przy rebase (%s) -- commit zostaje lokalny, rozwiaz recznie" % label
    ok, note = rebase_outcome(rc, [])
    if not ok:
        _abort_rebase(root)
        if err:
            lines = err.splitlines()
            key = [l for l in lines if l.startswith(("fatal:", "error:"))] or lines[-1:]
            note += " [%s]" % key[0][:160]
    return ok, note


def _sync_pack(root, report):
    """After push: rebuild local inventory so other machines see fresh data (design sync-cross-machine).
    sync.py is in project_integration/tools/ -- look there first, then next to root."""
    candidates = [
        os.path.join(root, "tools", "sync.py"),
        os.path.join(os.path.dirname(root), "project_integration", "tools", "sync.py"),
    ]
    sync_py = next((p for p in candidates if os.path.exists(p)), None)
    if not sync_py:
        return
    try:
        r = subprocess.run([sys.executable, sync_py, "pack"], cwd=root, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=180,
                           **QUIET_SUBPROCESS)
        last = (r.stdout.strip().splitlines() or ["(brak wyjscia)"])[-1]
        report.append("sync pack rc=%d: %s" % (r.returncode, last[:80]))
    except Exception as exc:
        report.append("sync pack: blad %r" % (exc,))


def spawn_detached(root):
    args = [sys.executable, os.path.abspath(__file__), "--root", root]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
          "close_fds": True, "cwd": root}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen(args, **kw)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    ap.add_argument("--spawn", action="store_true", help="return immediately, run detached")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--strict", action="store_true", help="exit 1 when not pushed")
    a = ap.parse_args(argv)
    root = repo_root(a.root)
    if a.spawn:
        spawn_detached(root)
        return 0
    _LOCK_NOTE[0] = ""
    take, why = lock_decision(acquire_run_lock(root), time.time())
    if _LOCK_NOTE[0]:
        heartbeat_label(root, "auto-sync: " + _LOCK_NOTE[0])
    if not take:
        outcome, report = "skipped", ["root=%s" % root, "skip: %s" % why]
    else:
        try:
            outcome, report = run(root, dry_run=a.dry_run)
        finally:
            release_run_lock(root)
        if _LOCK_NOTE[0]:
            report.insert(1, "zamek: " + _LOCK_NOTE[0])
    log_block(root, [outcome] + report)
    reason = report[-1] if report else ""
    if not a.dry_run:
        heartbeat_label(root, "auto-sync: %s (%s)" % (outcome, reason[:50]))
        if outcome == "skipped" and "niedomkniete" in reason:
            heartbeat_label(root, "auto-sync ALARM: niedomkniete, brak notatki dnia")
        report_unpushed(root)
    for ln in [outcome] + report:
        print(ln)
    return 0 if (outcome == "pushed" or not a.strict) else 1


if __name__ == "__main__":
    sys.exit(main())
