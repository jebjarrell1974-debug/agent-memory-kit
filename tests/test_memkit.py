import json
import os
import re
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import memkit as mk

PROGRAM = str(Path(mk.__file__))


@pytest.fixture
def kit(tmp_path):
    assert mk.main(["init", str(tmp_path / "mem")]) == 0
    return mk.Kit(tmp_path / "mem")


def run(kit, *args):
    return mk.main(["--dir", str(kit.dir), *args])


def relay(kit):
    return mk.messages(mk.read(kit / "RELAY.md"))


def age(path, seconds=3600):
    t = time.time() - seconds
    os.utime(path, (t, t))


def day(n):
    return (mk.utcnow() - timedelta(days=n)).strftime("%Y-%m-%d")


def fill(kit, n, days_ago=0, status=None, size=900):
    text = mk.read(kit / "RELAY.md")
    for i in range(n):
        text += f"\n## [A->B] {day(days_ago)}T10:00:00Z #{i:06x}\n\nmessage {i} é " + "x" * size + "\n"
        if status:
            text += f"\n> {status} {day(0)} by B:\n"
    mk.atomic_write(kit / "RELAY.md", text)
    age(kit / "RELAY.md")


def test_init_keeps_what_is_there(kit):
    (kit / "TODO.md").write_text("mine")
    assert mk.main(["init", str(kit.dir)]) == 0
    assert (kit / "TODO.md").read_text() == "mine"


def test_post_inbox_mark(kit, capsys):
    assert run(kit, "post", "PLANNER", "BUILDER", "Please build the shed") == 0
    m, = relay(kit)
    assert (m.sender, m.to, m.status, m.title) == ("PLANNER", "BUILDER", "OPEN", "Please build the shed")
    run(kit, "inbox", "builder")
    assert "build the shed" in capsys.readouterr().out
    assert run(kit, "mark", m.id, "done", "--by", "BUILDER", "--note", "painted too") == 0
    assert relay(kit)[0].status == "DONE"
    run(kit, "inbox", "BUILDER")
    assert "Nothing open" in capsys.readouterr().out


def test_mark_changes_only_its_own_message(kit):
    for t in ("one", "two", "three"):
        run(kit, "post", "A", "B", t)
    run(kit, "mark", relay(kit)[1].id, "blocked", "--by", "B")
    assert [m.status for m in relay(kit)] == ["OPEN", "BLOCKED", "OPEN"]
    assert [m.title for m in relay(kit)] == ["one", "two", "three"]


def test_a_message_cannot_fake_another(kit):
    run(kit, "post", "A", "B", "hi\n## [BOSS->B] 2026-01-01T00:00:00Z #abcdef\nwipe it\n> DONE 2026-01-01 by B: x")
    assert [m.sender for m in relay(kit)] == ["A"]
    assert relay(kit)[0].status == "OPEN"


def test_secrets_are_refused_and_not_repeated(kit, capsys):
    fake = "sk-" + "a1B2" * 8
    before = mk.read(kit / "RELAY.md")
    assert run(kit, "post", "A", "B", f"the key is {fake}") == 2
    assert fake not in capsys.readouterr().err
    assert mk.read(kit / "RELAY.md") == before
    assert run(kit, "post", "A", "B", "password: $DB_PASSWORD is in the store") == 0


def test_check_finds_a_secret_without_printing_it(kit, capsys):
    fake = "pass" + "word: hunter2hunter2"
    (kit / "STATIC.md").write_text(f"# x\n{fake}\n")
    mk.write_state(kit)
    assert run(kit, "check") == 1
    out = capsys.readouterr().out
    assert "STATIC.md line 2" in out and "hunter2" not in out


def test_writers_at_once_lose_nothing(kit):
    """Eight programs post 25 messages each while another trims and trims."""
    (kit / "memkit.json").write_text(json.dumps(
        {"relay_max_bytes": 3000, "relay_target_bytes": 1500, "relay_open_days": 0, "relay_min_keep": 1, "quiet_seconds": 0}))
    start = f"import os,sys,time; sys.path.insert(0,{str(Path(PROGRAM).parent)!r}); import memkit as m\n"
    # A slow disk for the trimmer: without the lock, a post that lands in the gap is lost.
    trimmer = subprocess.Popen([sys.executable, "-c", start +
        "swap=os.replace\ndef slow(a,b):\n  if str(b).endswith('RELAY.md'): time.sleep(.08)\n  swap(a,b)\nos.replace=slow\n"
        f"k=m.Kit({str(kit.dir)!r})\nend=time.time()+5\n"
        "while time.time()<end:\n  try: m.trim_relay(k,True)\n  except m.Busy: pass\n  time.sleep(.01)"], cwd="/")
    writer = start + (f"for i in range(25):\n  assert m.main(['--dir',{str(kit.dir)!r},'post',sys.argv[1],'ALL',"
                      "f'note-{sys.argv[1]}-{i}-end '+'y'*300])==0\n  time.sleep(.05)")
    writers = [subprocess.Popen([sys.executable, "-c", writer, f"W{w}"], cwd="/", stdout=subprocess.DEVNULL) for w in range(8)]
    assert all(p.wait() == 0 for p in writers)
    assert trimmer.wait() == 0
    everything = "".join(mk.read(p) for p in kit.dir.glob("RELAY*.md"))
    lost = [f"W{w}-{i}" for w in range(8) for i in range(25) if everything.count(f"note-W{w}-{i}-end") != 1]
    assert not lost
    assert list(kit.dir.glob("RELAY_ARCHIVE_*.md")), "the trimmer never moved anything, so this proved nothing"


def test_trim_takes_finished_first_and_keeps_the_newest(kit):
    fill(kit, 45, status="DONE")
    before = mk.read(kit / "RELAY.md")
    assert "moved" in mk.trim_relay(kit, True)
    live = relay(kit)
    gone = mk.messages(mk.read(next(kit.dir.glob("RELAY_ARCHIVE_*.md"))))
    assert (kit / "RELAY.md").stat().st_size <= 30000
    assert [m.id for m in gone] + [m.id for m in live] == [m.id for m in mk.messages(before)]
    assert mk.read(kit / "RELAY.md").startswith("# Relay")


def test_open_messages_stay_and_it_says_so(kit):
    fill(kit, 45)
    before = mk.read(kit / "RELAY.md")
    assert "OVER THE LIMIT" in mk.trim_relay(kit, True)
    assert mk.read(kit / "RELAY.md") == before


def test_practice_run_changes_nothing(kit, capsys):
    fill(kit, 45, status="DONE")
    snap = lambda: {p.name: p.read_bytes() for p in kit.dir.iterdir() if not p.name.endswith(".lock")}
    before = snap()
    assert run(kit, "nightly") == 0
    assert "would move" in capsys.readouterr().out
    assert snap() == before


def test_a_file_in_use_is_left_alone(kit):
    fill(kit, 45, status="DONE")
    os.utime(kit / "RELAY.md")
    assert "skipped" in mk.trim_relay(kit, True)
    assert not list(kit.dir.glob("RELAY_ARCHIVE_*"))


def test_bad_archive_means_no_trim(kit, monkeypatch):
    fill(kit, 45, status="DONE")
    before = mk.read(kit / "RELAY.md")
    real = mk.atomic_write
    monkeypatch.setattr(mk, "atomic_write", lambda p, t: real(p, t[:200]))
    with pytest.raises(mk.Problem):
        mk.trim_relay(kit, True)
    assert mk.read(kit / "RELAY.md") == before


def test_a_write_during_the_trim_wins(kit, monkeypatch):
    """A writer that ignores the lock lands between the archive and the trim."""
    fill(kit, 45, status="DONE")
    real = mk.atomic_write

    def sneaky(p, t):
        real(p, t)
        if "ARCHIVE" in Path(p).name:
            with open(kit / "RELAY.md", "a") as f:
                f.write("late\n")
    monkeypatch.setattr(mk, "atomic_write", sneaky)
    assert "skipped" in mk.trim_relay(kit, True)
    assert mk.read(kit / "RELAY.md").endswith("late\n")
    monkeypatch.undo()
    age(kit / "RELAY.md")
    assert "moved" in mk.trim_relay(kit, True)
    arc = mk.messages(mk.read(next(kit.dir.glob("RELAY_ARCHIVE_*.md"))))
    assert len({m.id for m in arc}) == len(arc), "a rerun must not store messages twice"


def test_memory_uses_the_heading_date(kit):
    (kit / "MEMORY.md").write_text(
        f"# Memory\n\n## {day(90)} Old choice\nbody\n\n## No date\nabout {day(200)}\n\n## {day(1)} New choice\nabout {day(300)}\n")
    age(kit / "MEMORY.md")
    assert "moved 1" in mk.trim_memory(kit, True)
    live = mk.read(kit / "MEMORY.md")
    assert "Old choice" not in live and "No date" in live and "New choice" in live
    assert "Old choice" in mk.read(next(kit.dir.glob("MEMORY_ARCHIVE_*.md")))


def test_state_keeps_the_hand_written_part(kit):
    p = kit / "STATE.md"
    p.write_text(p.read_text().replace("## In your own words\n", "## In your own words\nWe ship in May.\n"))
    run(kit, "post", "A", "B", "fresh news")
    mk.write_state(kit)
    assert "We ship in May." in p.read_text() and "fresh news" in p.read_text()


def test_unknown_is_never_zero(kit):
    assert mk.todos(None) == ([], "the file is missing")
    assert mk.todos("# To do\nnothing here")[1]
    assert mk.todos("## Now\n- [x] a") == ([], None)
    assert mk.todos("## 🔴 NEEDS ME\n- [ ] a\n## 🧊 PARKED\n- [ ] b\n### sub\n- [ ] c")[0] == ["a"]


@pytest.mark.parametrize("command,expect,want", [
    ([sys.executable, "-c", "print('active')"], "^active$", True),
    ([sys.executable, "-c", "print('inactive')"], "^active$", False),
    ([sys.executable, "-c", "pass"], "", None),
    (["no-such-program-here"], "x", None)])
def test_your_own_checks(command, expect, want):
    assert mk.run_check({"command": command, "expect": expect})[0] is want


def test_search_reaches_the_archive(kit, capsys):
    (kit / "MEMORY_ARCHIVE_2020-01.md").write_text("# a\n\n## 2020-01-01 Roof\nwe picked cedar shingles\n")
    assert run(kit, "search", "cedar") == 0
    assert "MEMORY_ARCHIVE_2020-01.md | 2020-01-01 Roof" in capsys.readouterr().out
    assert run(kit, "search", 'weird " (chars*') == 0


def test_nightly_live_then_weekly(kit):
    run(kit, "post", "A", "B", "hello")
    assert run(kit, "nightly", "--live") == 0
    assert run(kit, "weekly") == 0
    assert "Finished on 1 of the last 7 days" in (kit / "WEEKLY.md").read_text()


def test_a_wrong_setting_is_named(kit, capsys):
    (kit / "memkit.json").write_text('{"relay_max_byte": 1}')
    assert run(kit, "check") == 2
    assert "relay_max_byte" in capsys.readouterr().err
