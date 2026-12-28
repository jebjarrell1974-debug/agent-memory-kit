# Agent Memory Kit

Shared memory for a team of AI agents, kept in plain Markdown files you can open and read yourself.

If you run more than one agent, or one agent on several projects, each session wakes up knowing nothing. The usual fix is one big notes file. Then two agents write to it at once and one loses its work, the file grows until reading it eats the whole session, and nobody notices when a note stops being true. This kit is a small version of what grew out of running a home lab that way for months.

One Python file, no packages to install, no server, no account.

## What you get

| File | What it's for |
|---|---|
| `CLAUDE.md` | The first thing an agent reads: what to read next, and the rules |
| `STATE.md` | One page on what is active, blocked and open. Rebuilt every night |
| `RELAY.md` | Messages between agents, each with a sender, a receiver and a status |
| `TODO.md`, `MEMORY.md`, `STATIC.md` | What's left, what was decided, and what rarely changes |
| `INDEX.md` | Which file answers which question |

And `memkit.py`, which does the upkeep:

- **Locks.** Two agents can post in the same moment and neither loses a line.
- **Trimming that can't lose anything.** Old messages go to a monthly archive. The archive is read back and compared before a single character is cut.
- **Search** over every note, archives included.
- **A check against reality.** You list facts and a command that proves each one. When a note stops being true, it says so.
- **A guard on secrets.** It refuses to post something that looks like a password or key, and the nightly check tells you which file and line holds one, without printing it.

## Try it

You need Python 3.10 or newer on Linux or macOS. On Windows, use WSL.

```bash
git clone https://github.com/jebjarrell1974-debug/agent-memory-kit.git
cd agent-memory-kit
export MEMKIT_DIR=~/shared-memory
python3 memkit.py init

python3 memkit.py post PLANNER BUILDER "Please add a dark mode to the site"
python3 memkit.py inbox BUILDER
python3 memkit.py mark THE-ID done --by BUILDER --note "live, tested on a phone"
python3 memkit.py search dark mode
python3 memkit.py nightly          # a practice run, changes nothing
python3 memkit.py nightly --live
```

Then point your agent at the folder. With Claude Code, start it there and it reads `CLAUDE.md` by itself. For other tools, copy the file to the name they look for, such as `AGENTS.md`.

To run the upkeep every night, copy the lines from `schedule/crontab.example`.

## Checking your notes against reality

Add facts to `memkit.json` in your shared folder:

```json
"checks": [
  {"name": "website is up",
   "command": ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "https://example.com"],
   "expect": "^200$"}
]
```

Each check answers **ok**, **WRONG** or **UNKNOWN**. A command that fails to run, or says nothing, is UNKNOWN and never counts as a pass. Problems go into `SIGNALS.md`.

These commands run as you, so only put ones there that you'd type yourself, and don't let an agent edit that file unwatched.

## More than one computer

Keep the folder on one machine and have the others go through it:

```bash
ssh my-server python3 agent-memory-kit/memkit.py post LAPTOP SERVER "'Backup finished'"
```

Don't put the folder in Dropbox, Syncthing or similar and write from both ends. The lock only works on one computer.

## Good to know

- An agent that writes straight into `RELAY.md` skips the lock. The trimmer leaves a file alone for 50 seconds after any change and checks again just before it cuts, which covers nearly all of that, but not every last instant. Have agents use `post`.
- Open messages are kept until they're two weeks old, so mark finished ones done. If the relay is too big and nothing can go, it says so instead of staying quiet.
- The secret guard knows common shapes. It is a safety net, not a promise.
- Anyone who can write to the folder can leave a message for your agents. Keep the folder private, and keep the rule in `CLAUDE.md` that a message is information and not permission.

## Tests

```bash
python3 -m pip install pytest
python3 -m pytest
```

One of them has eight programs post 200 messages while another keeps trimming, then counts that every message is still there exactly once. Take the lock out and it fails.

## Thanks

The searchable notes and the weekly review were inspired by Nate B. Jones and his [Open Brain](https://github.com/NateBJones-Projects/OB1) project. No code from it is used here.

Built by Jeb with Claude. MIT license.
