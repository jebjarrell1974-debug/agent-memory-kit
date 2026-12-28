#!/usr/bin/env python3
"""memkit: shared memory for a team of AI agents, kept in plain Markdown files.

One file, standard library only. Run `python3 memkit.py --help`.

What it protects against, all learned the hard way:
  * two agents writing at once          -> a lock, plus a quiet period for writers that skip it
  * a crash half way through a write    -> write a temp file, then swap it in
  * trimming that loses a message       -> archive first, read it back, only then trim
  * "all clear" when nothing was read   -> UNKNOWN is its own answer, never a pass
"""
import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULTS = {
    "todo_files": ["TODO.md"],      # one per project or machine if you like
    "relay_max_bytes": 34000,       # trim RELAY.md when it grows past this
    "relay_target_bytes": 30000,    # ... down to about this
    "relay_min_keep": 3,            # the newest messages are never trimmed
    "relay_open_days": 14,          # an open message this old may be archived too
    "memory_days": 30,              # MEMORY.md entries older than this are archived
    "quiet_seconds": 50,            # leave a file alone if it changed this recently
    "state_days": 4,                # how far back STATE.md looks in the relay
    "max_bytes": {"TODO.md": 30000, "RELAY.md": 40000, "STATIC.md": 250000},
    "checks": [],                   # your own facts to verify, see the README
}


class Problem(Exception):
    """Something the person running this should read. Printed without a traceback."""


# ---------------------------------------------------------------- settings
class Kit:
    def __init__(self, folder):
        self.dir = Path(folder).expanduser().resolve()
        self.cfg = dict(DEFAULTS)
        cfg = self.dir / "memkit.json"
        if cfg.exists():
            try:
                mine = json.loads(cfg.read_text(encoding="utf-8"))
            except ValueError as e:
                raise Problem(f"{cfg} is not valid JSON: {e}")
            unknown = set(mine) - set(DEFAULTS)
            if unknown:
                raise Problem(f"{cfg} has settings I don't know: {', '.join(sorted(unknown))}")
            self.cfg.update(mine)

    def __truediv__(self, name):
        return self.dir / name

    def need(self):
        if not (self / "RELAY.md").exists():
            raise Problem(f"No RELAY.md in {self.dir}. Run `memkit.py init {self.dir}` first, "
                          "or set MEMKIT_DIR.")
        return self


def utcnow():
    return datetime.now(timezone.utc)


def stamp():
    return utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def read(path):
    """The file's text, or None when it isn't there. Newlines are kept as they are."""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except FileNotFoundError:
        return None


# ------------------------------------------------- locking and safe writes
class Busy(Exception):
    pass


@contextmanager
def lock(path, wait=10.0):
    """One writer at a time per file. The system frees the lock if the holder dies, so there
    is no stale lock to clean up. It only stops writers that take it, on the same computer."""
    path = Path(path)
    lockfile = path.parent / f".{path.name}.lock"
    deadline = time.monotonic() + wait
    with open(lockfile, "w") as fh:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise Busy(f"{path.name} is being written by someone else")
                time.sleep(0.05)
        yield


def atomic_write(path, text):
    """A reader sees the whole old file or the whole new one, never half of either."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".memkit_tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def signature(path):
    st = os.stat(path)
    return st.st_mtime_ns, st.st_size, st.st_ino


# ------------------------------------------------------------ secret check
SECRETS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("OpenAI or Anthropic style key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,})")),
    ("AWS key id", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("Google key", re.compile(r"\bAIza[A-Za-z0-9_-]{30,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("signed token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("password or key", re.compile(
        r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)\b[\"'`]?\s*[:=]\s*[\"'`]?(?![$<{*])"
        r"(?=[^\s\"'`]*\d)[^\s\"'`]{8,}")),
]


def find_secrets(text):
    """[(line number, kind)]. Never returns the secret itself."""
    return [(n, kind) for n, line in enumerate(text.splitlines(), 1)
            for kind, rx in SECRETS if rx.search(line)]


# --------------------------------------------------------------- the relay
NAME = r"[A-Za-z0-9_.-]+"
HEADER = re.compile(rf"(?m)^## \[({NAME})->({NAME})\] (\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ) #([0-9a-f]{{6}})[ \t]*$")
MARK = re.compile(r"(?m)^> (DONE|BLOCKED|OPEN|SUPERSEDED) \d{4}-\d\d-\d\d by .*$")


class Message:
    def __init__(self, m, end, text):
        self.start, self.end = m.start(), end
        self.sender, self.to, self.when, self.id = m.groups()
        self.text = text[m.start():end]
        self.body = text[m.end():end].strip()
        marks = MARK.findall(self.text)
        self.status = marks[-1] if marks else "OPEN"
        self.time = datetime.strptime(self.when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    @property
    def settled(self):
        return self.status in ("DONE", "SUPERSEDED")

    @property
    def title(self):
        first = next((l.strip() for l in self.body.splitlines()
                      if l.strip() and not MARK.match(l)), "(empty)")
        return clip(first)


def clip(s, n=150):
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def messages(text):
    heads = list(HEADER.finditer(text or ""))
    return [Message(m, heads[i + 1].start() if i + 1 < len(heads) else len(text), text)
            for i, m in enumerate(heads)]


def defuse(body):
    """Text inside a message can't fake a message header or a status line."""
    return re.sub(r"(?m)^(?=## \[|> (?:DONE|BLOCKED|OPEN|SUPERSEDED) )", r"\\", body.strip())


def refuse_secrets(text):
    found = find_secrets(text)
    if found:
        raise Problem("Not written: this looks like it holds a " + ", ".join(sorted({k for _, k in found}))
                      + ". Keep the value in your secrets store and write only its name here.")


def cmd_post(kit, a):
    kit.need()
    for who in (a.sender, a.to):
        if not re.fullmatch(NAME, who):
            raise Problem(f"'{who}' can't be a name. Use letters, numbers, dots, dashes or underscores.")
    body = a.text if a.text != "-" else sys.stdin.read()
    if not body.strip():
        raise Problem("There is nothing to post.")
    refuse_secrets(body)
    relay, mid = kit / "RELAY.md", secrets.token_hex(3)
    with lock(relay):
        text = read(relay)
        gap = "" if text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
        with open(relay, "a", encoding="utf-8", newline="") as f:
            f.write(f"{gap}## [{a.sender}->{a.to}] {stamp()} #{mid}\n\n{defuse(body)}\n")
            f.flush()
            os.fsync(f.fileno())
    print(f"posted #{mid}")


def cmd_inbox(kit, a):
    kit.need()
    mine = [m for m in messages(read(kit / "RELAY.md"))
            if m.to.lower() in (a.name.lower(), "all") and (a.everything or not m.settled)]
    for m in mine:
        print(m.text.rstrip() + "\n")
    if not mine:
        print(f"Nothing open for {a.name}.")


def cmd_mark(kit, a):
    kit.need()
    if not re.fullmatch(NAME, a.by):
        raise Problem(f"'{a.by}' can't be a name.")
    note = re.sub(r"\s+", " ", a.note or "").strip()
    refuse_secrets(note)
    relay = kit / "RELAY.md"
    with lock(relay):
        text, before = read(relay), signature(relay)
        hit = [m for m in messages(text) if m.id == a.id.lstrip("#")]
        if not hit:
            raise Problem(f"No message #{a.id.lstrip('#')} in RELAY.md. It may be in the archive.")
        m = hit[0]
        line = f"> {a.status.upper()} {utcnow():%Y-%m-%d} by {a.by}" + (f": {note}" if note else ":")
        new = text[:m.start] + m.text.rstrip() + f"\n\n{line}\n\n" + text[m.end:]
        if signature(relay) != before:
            raise Busy("RELAY.md changed while I was reading it")
        atomic_write(relay, new.rstrip("\n") + "\n")
    print(f"#{m.id} is now {a.status.upper()}")


# --------------------------------------------------- moving old text out
def move_out(path, archive, spans, title, live, quiet):
    """Cut `spans` out of `path` and into `archive`. Nothing is cut until the archive has been
    read back and holds every piece, character for character."""
    text, before = read(path), signature(path)
    pieces = [text[s:e] for s, e in spans]
    kept = text
    for s, e in sorted(spans, reverse=True):
        kept = kept[:s] + kept[e:]
    if len(kept) + sum(map(len, pieces)) != len(text):
        raise Problem(f"{path.name}: the sizes don't add up, so nothing was moved.")
    line = f"{len(pieces)} entries, {len(text):,} -> {len(kept):,} characters"
    if not live:
        return f"would move {line}"
    age = time.time() - before[0] / 1e9
    if age < quiet:
        return f"skipped: it changed {age:.0f}s ago, next run will catch it"
    old = read(archive)
    base = f"# {title}\n\n" if old is None else old.rstrip("\n") + "\n\n"
    fresh = [p for p in pieces if old is None or p.strip() not in old]   # a rerun after a crash
    atomic_write(archive, base + "".join(p.rstrip("\n") + "\n\n" for p in fresh))
    back = read(archive)
    if (old is not None and old.rstrip("\n") not in back) or any(p.strip() not in back for p in pieces):
        raise Problem(f"{archive.name} did not read back whole. {path.name} was not touched.")
    if signature(path) != before:
        return "skipped: someone wrote to it meanwhile. The archive copy is safe, next run will finish"
    atomic_write(path, kept)
    return f"moved {line} into {archive.name}"


def trim_relay(kit, live):
    path, c = kit / "RELAY.md", kit.cfg
    with lock(path, wait=0 if live else 10):
        text = read(path)
        size = len(text.encode())
        if size <= c["relay_max_bytes"]:
            return f"{size:,} bytes, under the limit"
        msgs = messages(text)
        older = msgs[:max(0, len(msgs) - c["relay_min_keep"])]
        cutoff = utcnow() - timedelta(days=c["relay_open_days"])
        # Finished messages go first, then open ones nobody has touched for a long time.
        order = [m for m in older if m.settled] + [m for m in older if not m.settled and m.time < cutoff]
        move = []
        for m in order:
            if size <= c["relay_target_bytes"]:
                break
            move.append((m.start, m.end))
            size -= len(m.text.encode())
        if not move:
            return (f"OVER THE LIMIT at {size:,} bytes and nothing can go: "
                    "the messages are open or among the newest. Mark finished ones done")
        out = move_out(path, kit / f"RELAY_ARCHIVE_{utcnow():%Y-%m}.md", move,
                       f"Relay archive {utcnow():%Y-%m}", live, c["quiet_seconds"])
        if size > c["relay_target_bytes"]:
            out += f". Still {size:,} bytes: the rest is open or new"
        return out


SECTION = re.compile(r"(?m)^## .*$")
DATE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")


def date_in(s):
    m = DATE.search(s)
    try:
        return datetime.strptime(m[1], "%Y-%m-%d").date() if m else None
    except ValueError:
        return None


def sections(text):
    """[(start, end, heading, date)]. The date comes from the heading only: a note written today
    about something in July is not a July note."""
    heads = list(SECTION.finditer(text or ""))
    return [(h.start(), heads[i + 1].start() if i + 1 < len(heads) else len(text), h[0][3:].strip(), date_in(h[0]))
            for i, h in enumerate(heads)]


def trim_memory(kit, live):
    path, days = kit / "MEMORY.md", kit.cfg["memory_days"]
    if not path.exists():
        return "UNKNOWN: MEMORY.md is missing"
    with lock(path, wait=0 if live else 10):
        secs = sections(read(path))
        old = [(s, e) for s, e, _, d in secs if d and (utcnow().date() - d).days > days]
        undated = sum(1 for *_, d in secs if d is None)
        tail = f" ({undated} without a date in the heading, never moved)" if undated else ""
        if not old:
            return "nothing old enough to move" + tail
        return move_out(path, kit / f"MEMORY_ARCHIVE_{utcnow():%Y-%m}.md", old,
                        f"Memory archive {utcnow():%Y-%m}", live, kit.cfg["quiet_seconds"]) + tail


# ------------------------------------------------------------------ search
def index(kit):
    """Rebuild the search index from the files. It's only a cache: delete it any time."""
    db, tmp = kit / ".memkit-search.db", kit / ".memkit-search.tmp"
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.execute("CREATE VIRTUAL TABLE notes USING fts5(file UNINDEXED, heading, body, tokenize='porter')")
    n = 0
    for p in sorted(kit.dir.glob("*.md")):
        if p.name == "STATE.md":
            continue
        text = read(p)
        cuts = [(0, len(text), p.stem, None)] if not SECTION.search(text) else sections(text)
        for s, e, heading, _ in cuts:
            con.execute("INSERT INTO notes VALUES (?,?,?)", (p.name, heading, text[s:e]))
            n += 1
    con.commit()
    con.close()
    os.replace(tmp, db)
    return f"{n} entries searchable"


def cmd_search(kit, a):
    kit.need()
    index(kit)
    words = re.findall(r"\w+", " ".join(a.words))
    if not words:
        raise Problem("Give me at least one word to look for.")
    con = sqlite3.connect(kit / ".memkit-search.db")
    sql = ("SELECT file, heading, snippet(notes, 2, '', '', ' … ', 24) FROM notes "
           "WHERE notes MATCH ? ORDER BY rank LIMIT ?")
    quoted = [f'"{w}"' for w in words]
    rows = con.execute(sql, (" ".join(quoted), a.limit)).fetchall() \
        or con.execute(sql, (" OR ".join(quoted), a.limit)).fetchall()
    con.close()
    for file, heading, snip in rows:
        print(f"{file} | {heading}\n    {clip(snip, 240)}")
    if not rows:
        print("Nothing found.")


# ------------------------------------------------------- the catch-up page
KEEP_A, KEEP_B = "<!-- KEEP:BEGIN written by hand, survives every rebuild -->", "<!-- KEEP:END -->"
SHUT = re.compile(r"^#+\W*(parked|done|closed|archive|status|someday)\b", re.I)


def todos(text):
    """(open items, None) or ([], why it's unknown). An empty answer is not taken as 'all done'."""
    if text is None:
        return [], "the file is missing"
    items, boxes, shut = [], 0, False
    for line in text.splitlines():
        if re.match(r"^#{1,2} ", line):
            shut = bool(SHUT.match(line))
        m = re.match(r"^\s*[-*] \[([ xX])\] (.+)", line)
        if m:
            boxes += 1
            if m[1] == " " and not shut:
                items.append(clip(m[2].replace("**", "")))
    return (items, None) if boxes else ([], "it has no checkboxes")


def write_state(kit):
    path, days = kit / "STATE.md", kit.cfg["state_days"]
    recent = [m for m in messages(read(kit / "RELAY.md")) if utcnow() - m.time <= timedelta(days=days)]
    show = lambda ms: [f"- {m.when[:10]} {m.sender} to {m.to}: {m.title} (#{m.id})" for m in ms]
    L = ["# STATE", f"_Built {stamp()} by memkit. Read this first. Edit only the KEEP block at the end._", ""]
    active = [m for m in recent if m.status == "OPEN"]
    # An old message that is still blocked matters more, not less, so blocked ones have no age limit.
    blocked = [m for m in messages(read(kit / "RELAY.md")) if m.status == "BLOCKED"]
    L += ["## Active now", *(show(active) or [f"- No open message in the last {days} days of RELAY.md."]), ""]
    L += ["## Blocked or waiting", *(show(blocked) or ["- Nothing in RELAY.md is marked BLOCKED."]), ""]
    L += ["## To do"]
    for name in kit.cfg["todo_files"]:
        items, why = todos(read(kit / name))
        tag = f"[{Path(name).stem}] " if len(kit.cfg["todo_files"]) > 1 else ""
        L += [f"- {tag}{i}" for i in items] or [f"- {name}: UNKNOWN, {why}" if why else f"- {name}: nothing open."]
    decided = [(d, h) for _, _, h, d in sections(read(kit / "MEMORY.md")) if d and (utcnow().date() - d).days <= 10]
    L += ["", "## Written to memory in the last 10 days"]
    L += [f"- {h}" for _, h in sorted(decided, key=lambda x: x[0], reverse=True)[:12]] or ["- Nothing dated."]
    old = read(path) or ""
    i, j = old.find(KEEP_A), old.find(KEEP_B)
    keep = old[i:j + len(KEEP_B)] if 0 <= i < j else f"{KEEP_A}\n## In your own words\n\n{KEEP_B}"
    with lock(path):
        atomic_write(path, "\n".join(L) + f"\n\n{keep}\n")
    return f"{len(active)} active, {len(blocked)} blocked"


# ----------------------------------------------------- does it match reality
def run_check(c):
    """One of your own checks. True, False, or None when it could not be answered."""
    try:
        r = subprocess.run([os.path.expanduser(x) for x in c["command"]], capture_output=True, text=True,
                           timeout=c.get("timeout", 15))
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"could not run ({type(e).__name__})"
    out = r.stdout.strip()
    if not out:
        return None, f"no answer (exit {r.returncode})"
    ok = bool(re.search(c["expect"], out))
    return ok, clip(out, 80) if ok else f"got '{clip(out, 80)}', the notes say '{c['expect']}'"


def checks(kit):
    for name, limit in kit.cfg["max_bytes"].items():
        p = kit / name
        if not p.exists():
            yield f"size of {name}", None, "the file is missing"
        else:
            n = p.stat().st_size
            yield f"size of {name}", n <= limit, f"{n:,} of {limit:,} bytes"
    p = kit / "STATE.md"
    if p.exists():
        h = (time.time() - p.stat().st_mtime) / 3600
        yield "STATE.md is fresh", h <= 48, f"{h:.0f} hours old"
    else:
        yield "STATE.md is fresh", None, "never built"
    leaks = [f"{p.name} line {n}: {kind}" for p in sorted(kit.dir.glob("*.md")) for n, kind in find_secrets(read(p))]
    yield "no secrets in the notes", not leaks, "; ".join(leaks) or "none found"
    for c in kit.cfg["checks"]:
        if not {"name", "command", "expect"} <= set(c) or not isinstance(c.get("command"), list):
            yield c.get("name", "a check"), None, "needs name, command (a list) and expect"
        else:
            yield (c["name"], *run_check(c))


def do_check(kit, write=True):
    bad = []
    for name, ok, msg in checks(kit):
        word = {True: "ok", False: "WRONG", None: "UNKNOWN"}[ok]
        print(f"  {word:8}{name}: {msg}")
        if ok is not True:
            bad.append(f"{word} {name}: {msg}")
    if bad and write:
        signal(kit, "CHECK", " | ".join(bad))
    return bad


def signal(kit, kind, text):
    path = kit / "SIGNALS.md"
    line = re.sub(r"\s+", " ", text)
    with lock(path), open(path, "a", encoding="utf-8") as f:
        f.write(f"- {stamp()} [{kind}] {line}\n")


# ------------------------------------------------------------ the routines
def cmd_nightly(kit, a):
    """Every step runs even if one before it fails.."""
    kit.need()
    failed = []
    steps = [("trim relay", lambda: trim_relay(kit, a.live)), ("trim memory", lambda: trim_memory(kit, a.live))]
    if a.live:
        steps += [("search index", lambda: index(kit)), ("catch-up page", lambda: write_state(kit))]
    print("memkit nightly, " + ("live" if a.live else "practice run, nothing is changed (add --live)"))
    for name, step in steps:
        try:
            print(f"  {name}: {step()}")
        except Busy as e:
            print(f"  {name}: skipped, {e}")
        except Exception as e:
            failed.append(f"{name}: {e}")
            print(f"  {name}: FAILED, {e}")
    print("check against reality")
    do_check(kit, write=a.live)
    if a.live:
        if failed:
            signal(kit, "NIGHTLY FAILED", " | ".join(failed))
        with open(kit / ".memkit-runs.log", "a", encoding="utf-8") as f:
            f.write(f"{stamp()} {'FAILED' if failed else 'ok'}\n")
    return 1 if failed else 0


def cmd_weekly(kit, a):
    kit.need()
    today = utcnow().date()
    week = {(today - timedelta(days=i)).isoformat() for i in range(7)}
    ran = {l[:10] for l in (read(kit / ".memkit-runs.log") or "").splitlines() if l.endswith(" ok")} & week
    msgs = messages(read(kit / "RELAY.md"))
    stale = [m for m in msgs if not m.settled and utcnow() - m.time > timedelta(days=10)]
    wrote = [h for _, _, h, d in sections(read(kit / "MEMORY.md")) if d and d.isoformat() in week]
    L = [f"# Week ending {today}", "", "## Written to memory", *([f"- {h}" for h in wrote] or ["- Nothing dated."]), "",
         "## Open for more than 10 days", *([f"- {m.when[:10]} {m.sender} to {m.to}: {m.title} (#{m.id})" for m in stale] or ["- None."]),
         "", "## Nightly run", f"- Finished on {len(ran)} of the last 7 days."]
    if week - ran:
        L.append(f"- No good run on: {', '.join(sorted(week - ran))}")
    atomic_write(kit / "WEEKLY.md", "\n".join(L) + "\n")
    print(f"WEEKLY.md: {len(wrote)} notes, {len(stale)} stale, nightly ran {len(ran)} of 7 days")


def cmd_init(kit, a):
    kit.dir.mkdir(parents=True, exist_ok=True)
    for src in sorted((HERE / "template").iterdir()):
        dst = kit / src.name
        if dst.exists():
            print(f"  kept yours: {dst.name}")
        else:
            shutil.copyfile(src, dst)
            print(f"  made: {dst.name}")
    write_state(kit)
    print(f"Ready in {kit.dir}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="memkit.py", description="Shared memory for a team of AI agents, in plain Markdown.")
    ap.add_argument("--dir", default=os.environ.get("MEMKIT_DIR", "~/shared-memory"), help="the shared folder (or set MEMKIT_DIR)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="set up a new shared folder"); p.add_argument("folder", nargs="?"); p.set_defaults(fn=cmd_init)
    p = sub.add_parser("post", help="leave a message for another agent"); p.set_defaults(fn=cmd_post)
    p.add_argument("sender"); p.add_argument("to"); p.add_argument("text", help="the message, or - to read it from standard input")
    p = sub.add_parser("inbox", help="open messages for one agent"); p.set_defaults(fn=cmd_inbox)
    p.add_argument("name"); p.add_argument("--everything", action="store_true", help="finished ones too")
    p = sub.add_parser("mark", help="set a message's status"); p.set_defaults(fn=cmd_mark)
    p.add_argument("id"); p.add_argument("status", choices=["done", "blocked", "open", "superseded"])
    p.add_argument("--by", required=True); p.add_argument("--note")
    p = sub.add_parser("search", help="search every note, archives included"); p.set_defaults(fn=cmd_search)
    p.add_argument("words", nargs="+"); p.add_argument("--limit", type=int, default=8)
    p = sub.add_parser("state", help="rebuild the catch-up page now"); p.set_defaults(fn=lambda k, a: print(write_state(k.need())))
    p = sub.add_parser("check", help="compare the notes with reality"); p.set_defaults(fn=lambda k, a: 1 if do_check(k.need(), False) else 0)
    p = sub.add_parser("nightly", help="the nightly upkeep"); p.set_defaults(fn=cmd_nightly)
    p.add_argument("--live", action="store_true", help="really change files (without it, a practice run)")
    p = sub.add_parser("weekly", help="write WEEKLY.md"); p.set_defaults(fn=cmd_weekly)
    a = ap.parse_args(argv)
    try:
        return a.fn(Kit(getattr(a, "folder", None) or a.dir), a) or 0
    except (Problem, Busy) as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
