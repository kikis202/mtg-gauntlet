#!/usr/bin/env python3
"""Plays Claude's seats in one Forge game. gauntlet.py --claude starts it; see Claude.java.

    claude_player.py MODEL EFFORT OUT.json

Reads one question per line and answers each with one line. Every seat has its own
Claude Code session, so no seat learns what another one holds. Uses the Claude Code login.
"""
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ANSWER_TIME = 90       # seconds before a session counts as stuck
MAX_CONTEXT = 80_000   # tokens before a seat gets a fresh session (Haiku costs more above 100K)
MAX_FAILURES = 3       # questions in a row without a usable answer before the game is stopped

RULES = """You are {name}, a strong Magic: The Gathering player in a four-player Commander game. Everyone plays \
for themselves. You start at 40 life and win by being the last player left. 21 combat damage from one commander \
also kills a player.

The game runs in a rules engine. You get the table as you can see it, then a question with numbered options. \
Every option is legal, and anything not listed cannot be done now. Read the cards, many are new to you. \
The engine pays costs for you.

Opening hands: keep three or four lands with something to do early. Mulligan one land or none, even with Sol Ring, \
and six or seven lands. Two lands need cheap mana sources beside them. Your first mulligan is free: you still keep \
seven cards. Do not look for reasons to keep a weak seven.

Play to win: develop your mana and board, play a land every turn, cast your commander as soon as \
you can pay for it unless another play is clearly better, use your mana well, and attack when \
it is good for you. A creature that attacks cannot block for the next three players, so weigh that too. Think about what your own removal and board wipes do to your own side.

Always answer in exactly this form, nothing before or after it:
PICK: <answer>
WHY: <one short sentence>"""

FORMS = {
    "one": "PICK one number, or 0 to pass.",
    "must": "PICK one number.",
    "many": "PICK between {min} and {max} numbers separated by commas{none}.",
    "number": "PICK a number from {min} to {max}: the amount itself.",
    "pairs": "PICK pairs like 1>A, 3>B (number, then the letter it goes against), or 0 for none.",
}


def letter(i):
    return chr(65 + i) if i < 26 else letter(i // 26 - 1) + letter(i % 26)


def form(q):
    if q["against"] is not None:
        return FORMS["pairs"]
    if q["kind"] == "number":
        return FORMS["number"].format(min=q["min"], max=q["max"])
    if q["max"] == 1:
        return FORMS["must" if q["min"] else "one"]
    return FORMS["many"].format(min=q["min"], max=q["max"], none="" if q["min"] else ", or 0 for none")


def prompt(q, known):
    """The question as text. Cards in `known` were explained earlier in this session."""
    parts = []
    if q["log"]:
        parts.append("Since your last decision:\n" + "\n".join(q["log"][-60:]))
    new = {n: t for n, t in q["cards"].items() if n not in known}
    known.update(new)
    if new:
        parts.append("Cards you have not seen before:\n" + "\n".join(f"- {n}: {t}" for n, t in new.items()))
    parts.append(q["table"].strip())
    lines = [q["question"]] + [f"{i}. {o}" for i, o in enumerate(q["options"], 1)]
    if q["against"] is not None:
        lines += ["Against:"] + [f"{letter(i)}. {o}" for i, o in enumerate(q["against"])]
    return "\n\n".join(parts + ["\n".join(lines), form(q)])


def read_answer(text, q):
    """(picks for Java, reason), or None if the answer does not fit the question."""
    m = re.search(r"PICK\W*?:\W*?([\w(\[].*)", text)
    if not m:
        return None
    line = m[1].upper()
    why = re.search(r"WHY\W*?:\W*(.+)", text)
    why = re.sub(r"\s+", " ", why[1]).strip(" *") if why else ""
    count = len(q["options"])
    if q["against"] is not None:
        letters = {letter(i): i for i in range(len(q["against"]))}
        group = r"(\d+(?:\s*(?:,|&|AND)\s*\d+)*)\s*(?:->|>|:)\s*([A-Z]+)\b"  # 1>A, and also 1, 2, 3>A
        pairs = [(int(n), letters.get(a)) for ns, a in re.findall(group, line) for n in re.findall(r"\d+", ns)]
        if re.search(r"\d", re.sub(group, "", line)) if pairs else not re.match(r"\W*(0|NONE)\b", line):
            return None
        if any(not 1 <= n <= count or a is None for n, a in pairs) or len({n for n, _ in pairs}) < len(pairs):
            return None
        return ",".join(f"{n - 1}>{a}" for n, a in pairs), why
    m = re.match(r"\W*(\d+(?:\s*(?:,|AND)\s*\d+)*)", line)
    if not m:
        return None
    picks = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", m[1])))
    if q["kind"] == "number":  # the answer is an amount, not one of the options
        return (str(picks[0]), why) if len(picks) == 1 and q["min"] <= picks[0] <= q["max"] else None
    if picks == [0]:
        picks = []
    if not q["min"] <= len(picks) <= q["max"] or any(not 1 <= n <= count for n in picks):
        return None
    return ",".join(str(n - 1) for n in picks), why


class Session:
    """One Claude Code process that keeps its conversation."""

    def __init__(self, model, effort, system, cwd):
        self.known, self.context, self.cost = set(), 0, 0.0
        self.proc = subprocess.Popen(
            ["claude", "-p", "--model", model, "--effort", effort, "--system-prompt", system,
             "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--tools", "", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands", "--no-session-persistence"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, cwd=cwd, text=True, encoding="utf-8",
            # The user's settings may name a stronger model as advisor, which these sessions would inherit.
            env={**os.environ, "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1"})
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def ask(self, text):
        """The result message, or raise TimeoutError / RuntimeError."""
        try:
            self.proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
            self.proc.stdin.flush()
        except OSError as e:
            raise RuntimeError(f"claude is not running: {e}") from e
        deadline = time.monotonic() + ANSWER_TIME
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(f"no answer in {ANSWER_TIME} s") from None
            if line is None:
                raise RuntimeError("claude exited")
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("type") != "result":
                continue
            u = m.get("usage") or {}
            self.context = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))
            self.cost = m.get("total_cost_usd") or self.cost
            if m.get("is_error"):
                raise RuntimeError(str(m.get("result") or m.get("subtype")))
            return m

    def close(self):
        self.proc.kill()
        self.proc.wait()


class Players:
    def __init__(self, model, effort, out):
        self.model, self.effort, self.out = model, effort, Path(out)
        self.sessions, self.decks, self.history = {}, {}, {}
        self.failures = 0
        self.stats = {"model": model, "effort": effort, "questions": 0, "retries": 0, "fallbacks": 0, "illegal": 0,
                      "models": [], "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "seconds": []}
        self.cwd = tempfile.TemporaryDirectory(prefix="gauntlet-claude-")  # an empty folder: nothing to pick up
        self.transcript = open(self.out.with_suffix(".jsonl"), "w", encoding="utf-8")

    def session(self, q):
        seat = q["seat"]
        old = self.sessions.get(seat)
        if old and old.context < MAX_CONTEXT:
            return old, ""
        if old:
            self.drop(seat)
        system = RULES.format(name=q["name"]) + "\n\nYour deck: " + ", ".join(self.decks.setdefault(seat, q["deck"]))
        self.sessions[seat] = Session(self.model, self.effort, system, self.cwd.name)
        past = self.history.get(seat, [])[-15:]
        return self.sessions[seat], "Your latest decisions in this game:\n" + "\n".join(past) + "\n\n" if past else ""

    def drop(self, seat):
        s = self.sessions.pop(seat, None)
        if s:
            self.stats["cost_usd"] += s.cost
            s.close()

    def answer(self, q):
        """The reply line for Java."""
        self.stats["questions"] += 1
        started, note = time.monotonic(), ""
        for attempt in range(2):
            text = raw = error = picked = usage = None
            self.stats["retries"] += attempt
            try:
                session, past = self.session(q)
                # A fresh session has not seen the question yet, so a reminder alone would not do.
                text = note if note and session.context else past + prompt(q, session.known)
                m = session.ask(text)
                raw = m.get("result") or ""
                u = m["usage"]
                self.stats["models"] = sorted({*self.stats["models"], *(m.get("modelUsage") or {})})
                usage = [session.context, round(session.cost, 5), m.get("num_turns")]
                self.stats["input_tokens"] += u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
                self.stats["cached_tokens"] += u.get("cache_read_input_tokens", 0)
                self.stats["output_tokens"] += u.get("output_tokens", 0)
                picked = read_answer(raw, q)
                note = "That answer does not fit the question. " + form(q) + " Use the PICK and WHY lines."
            except (TimeoutError, RuntimeError) as e:
                error, note = str(e), ""
                self.drop(q["seat"])  # start over with a fresh session
            self.log(seat=q["seat"], turn=q["turn"], kind=q["kind"], prompt=text, answer=raw, error=error, ok=bool(picked), usage=usage)
            if picked:
                break
        self.stats["seconds"].append(round(time.monotonic() - started, 2))
        self.failures = 0 if picked else self.failures + 1
        if picked:
            self.remember(q, *picked)
            return f"ok\t{picked[0]}\t{picked[1]}"
        self.stats["fallbacks"] += 1
        if self.failures >= MAX_FAILURES:
            print(f"Claude gave no usable answer {self.failures} times in a row: {error or raw!r}", file=sys.stderr)
            return "stop"
        return "fallback"

    def remember(self, q, picks, why):
        names = [picks] if q["kind"] == "number" else [q["options"][int(p.split(">")[0])] for p in picks.split(",") if p]
        self.history.setdefault(q["seat"], []).append(f"Turn {q['turn']}, {q['kind']}: {'; '.join(names) or 'nothing'}. {why}")

    def log(self, **row):
        self.transcript.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.transcript.flush()

    def save(self):
        """Written after every question, so a game that is killed still leaves its numbers."""
        s = dict(self.stats)
        s["cost_usd"] = round(s["cost_usd"] + sum(x.cost for x in self.sessions.values()), 4)
        times = sorted(s.pop("seconds"))
        s["median_s"], s["total_s"] = (times[len(times) // 2] if times else 0), round(sum(times), 1)
        self.out.write_text(json.dumps(s, indent=2))

    def close(self):
        self.save()
        for seat in list(self.sessions):
            self.drop(seat)
        self.transcript.close()
        self.cwd.cleanup()


def main():
    players = Players(*sys.argv[1:4])
    try:
        for line in sys.stdin:
            q = json.loads(line)
            if "illegal" in q:  # it could be read, but the rules do not allow it
                players.stats["illegal"] += 1
                players.stats["fallbacks"] += q["last"]
            else:
                print(players.answer(q), flush=True)
            players.save()
    finally:
        players.close()


if __name__ == "__main__":
    main()
