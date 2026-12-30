#!/usr/bin/env python3
"""Plays the AI models' seats in one Forge game. gauntlet.py --players starts it; see Model.java.

    model_player.py EFFORT OUT.json PLAYER PLAYER PLAYER PLAYER [NOTES NOTES NOTES NOTES]

One player per seat, such as codex:gpt-6-luna or forge, then for each seat a file with notes on its deck, or - for none.

Reads one question per line and answers each with one line. Every seat has its own
conversation, so no seat learns what another one holds.
"""
import functools
import http.client
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import namedtuple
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

NOTES = """

A reviewer who read every card in your deck wrote these notes. Where they differ from the general advice above, \
follow the notes. The table in front of you comes before both.
"""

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


Reply = namedtuple("Reply", "text models input cached output")  # models that answered, then tokens


class Session:
    """One seat's conversation with a model. ask() returns a Reply, or raises TimeoutError / RuntimeError."""
    cost = None  # in dollars, if the provider tells
    patience = ANSWER_TIME

    def __init__(self):
        self.known, self.context = set(), 0

    @staticmethod
    def missing():
        """What the user has to set up first, or None."""

    def close(self):
        pass


class ProcessSession(Session):
    """A command-line tool that stays open and talks in JSON lines."""

    def __init__(self, command, cwd, **popen):
        super().__init__()
        self.name = command[0]
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=cwd, text=True, encoding="utf-8", **popen)
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message):
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
        except OSError as e:
            raise RuntimeError(f"{self.name} is not running: {e}") from e

    def receive(self, deadline):
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(f"no answer in {self.patience} s") from None
            if line is None:
                raise RuntimeError(f"{self.name} exited")
            try:
                return json.loads(line)
            except ValueError:
                continue

    def close(self):
        """Ask first: an installed command can be a wrapper that has to stop the real program."""
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


class ClaudeSession(ProcessSession):
    """Claude Code, with its own login."""

    def __init__(self, model, effort, system, cwd):
        super().__init__(
            ["claude", "-p", "--model", model, "--effort", effort, "--system-prompt", system,
             "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--tools", "", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands", "--no-session-persistence"],
            cwd, stderr=sys.stderr,
            # The user's settings may name a stronger model as advisor, which these sessions would inherit.
            env={**os.environ, "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1"})
        self.cost = 0.0

    @staticmethod
    def missing():
        return None if shutil.which("claude") else "needs Claude Code: the claude command was not found"

    def ask(self, text):
        self.send({"type": "user", "message": {"role": "user", "content": text}})
        deadline = time.monotonic() + self.patience
        while (m := self.receive(deadline)).get("type") != "result":
            pass
        u = {k: v or 0 for k, v in (m.get("usage") or {}).items() if k.endswith("_tokens")}
        new = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
        cached, output = u.get("cache_read_input_tokens", 0), u.get("output_tokens", 0)
        self.context = new + cached + output
        self.cost = m.get("total_cost_usd") or self.cost
        if m.get("is_error"):
            raise RuntimeError(str(m.get("result") or m.get("subtype")))
        return Reply(m.get("result") or "", list(m.get("modelUsage") or {}), new, cached, output)


class CodexSession(ProcessSession):
    """Codex's app server, with its own login. The conversation is not saved."""
    # Codex is built to run commands, and a player that could read files could read the other hands.
    OFF = ("shell_tool", "unified_exec", "apps", "plugins", "multi_agent", "browser_use", "computer_use", "image_generation",
           "view_image", "in_app_browser", "code_mode_host", "multi_agent_v2", "hooks", "memories", "goals", "tool_suggest", "sleep_tool", "workspace_dependencies")
    HARMLESS = {"userMessage", "agentMessage", "reasoning", "contextCompaction"}

    def __init__(self, model, effort, system, cwd):
        off = [f"mcp_servers.{json.dumps(name)}.enabled=false" for name in self.servers()]
        settings = ["project_doc_max_bytes=0", 'web_search="disabled"', "agents.enabled=false", *off]
        super().__init__(["codex", "app-server", *(x for s in settings for x in ("-c", s))],
                         cwd, stderr=subprocess.DEVNULL)  # its errors also arrive as messages
        self.effort, self.requests = effort, 0
        try:
            self.call("initialize", clientInfo={"name": "mtg-gauntlet", "version": "1.0"})
            self.send({"method": "initialized"})
            thread = self.call("thread/start", model=model, cwd=cwd, ephemeral=True, sandbox="read-only", approvalPolicy="never",
                               baseInstructions=system, config={"features": {name: False for name in self.OFF}})
        except (TimeoutError, RuntimeError):
            self.close()
            raise
        self.thread, self.model = thread["thread"]["id"], thread["model"]

    @staticmethod
    def missing():
        return None if shutil.which("codex") else "needs Codex: the codex command was not found"

    @staticmethod
    @functools.cache
    def servers():
        """The user's MCP servers. Codex can only switch them off by name."""
        try:
            found = subprocess.run(["codex", "mcp", "list", "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            return [server["name"] for server in json.loads(found.stdout)]
        except (OSError, subprocess.TimeoutExpired, ValueError, LookupError, TypeError) as e:
            raise RuntimeError(f"cannot list Codex's MCP servers, so they cannot be switched off: {e}") from e

    def request(self, method, **params):
        self.requests += 1
        self.send({"id": self.requests, "method": method, "params": params})
        return self.requests

    def call(self, method, **params):
        number, deadline = self.request(method, **params), time.monotonic() + self.patience
        while True:
            m = self.receive(deadline)
            if m.get("id") == number and "method" not in m:
                if "error" in m:
                    raise RuntimeError(m["error"].get("message") or f"{method} failed")
                return m["result"]

    def ask(self, text):
        number = self.request("turn/start", threadId=self.thread, input=[{"type": "text", "text": text}], effort=self.effort)
        deadline, answer, new, cached, output = time.monotonic() + self.patience, "", 0, 0, 0
        while True:
            m = self.receive(deadline)
            method, params = m.get("method"), m.get("params") or {}
            if "error" in m and m.get("id") == number:
                raise RuntimeError(m["error"].get("message") or "turn/start failed")
            if method in ("item/started", "item/completed"):
                item = params["item"]
                if item["type"] not in self.HARMLESS:
                    raise RuntimeError(f"tried to use a tool ({item['type']})")
                if item["type"] == "agentMessage" and method == "item/completed":
                    answer = item["text"]
            elif method == "thread/tokenUsage/updated":  # once per request to the model
                u = params["tokenUsage"]["last"]
                self.context = u["totalTokens"]
                new, cached, output = new + u["inputTokens"] - u["cachedInputTokens"], cached + u["cachedInputTokens"], output + u["outputTokens"]
            elif method == "model/rerouted":
                self.model = params.get("toModel") or self.model
            elif method == "turn/completed":
                if params["turn"]["status"] != "completed":
                    raise RuntimeError((params["turn"].get("error") or {}).get("message") or params["turn"]["status"])
                return Reply(answer, [self.model], new, cached, output)


class GeminiSession(Session):
    """Google's API, with the key in GEMINI_API_KEY. It keeps nothing, so each question sends the whole conversation."""
    URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    BUSY = (429, 500, 502, 503, 504)

    def __init__(self, model, effort, system, cwd):
        super().__init__()
        self.model, self.effort = model, effort
        self.messages = [{"role": "system", "content": system}]
        self.answers = queue.Queue()

    @staticmethod
    def missing():
        return None if os.environ.get("GEMINI_API_KEY", "").strip() else "needs an API key from https://aistudio.google.com/apikey in GEMINI_API_KEY"

    def ask(self, text):
        messages = [*self.messages, {"role": "user", "content": text}]
        m = self.post({"model": self.model, "reasoning_effort": self.effort, "messages": messages})
        answer = ((m.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        self.messages = [*messages, {"role": "assistant", "content": answer}]
        u = m.get("usage") or {}
        total, sent = u.get("total_tokens") or 0, u.get("prompt_tokens") or 0
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        self.context = total
        return Reply(answer, [m.get("model") or self.model], sent - cached, cached, total - sent)  # the rest is answer and thinking

    def post(self, body):
        """Waits for the answer in a way that close() can end; a web request itself cannot be called off."""
        def work():
            try:
                self.answers.put(self.request(body))
            except Exception as e:
                self.answers.put(e)
        threading.Thread(target=work, daemon=True).start()
        answer = self.answers.get()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def close(self):
        self.answers.put(RuntimeError("stopped"))

    def request(self, body):
        key = os.environ["GEMINI_API_KEY"].strip()
        request = urllib.request.Request(self.URL, json.dumps(body).encode(), {
            "Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "mtg-gauntlet/1.0"})
        deadline, pause = time.monotonic() + self.patience, 2
        while True:
            try:
                try:
                    with urllib.request.urlopen(request, timeout=max(1, deadline - time.monotonic())) as r:
                        return json.load(r)
                except urllib.error.HTTPError as e:
                    with e:
                        trouble, again = f"HTTP {e.code}: {self.reason(e.read())}", e.code in self.BUSY
            except (OSError, ValueError, http.client.HTTPException) as e:  # also an answer that breaks off
                trouble, again = str(e) or type(e).__name__, True
            if not again or time.monotonic() + pause > deadline:
                raise RuntimeError(trouble.replace(key, "***"))
            time.sleep(pause)
            pause *= 2

    @staticmethod
    def reason(body):
        try:
            m = json.loads(body)
            return (m[0] if isinstance(m, list) else m)["error"]["message"][:300]
        except (ValueError, LookupError, TypeError):
            return body[:300].decode("utf-8", "replace")


PROVIDERS = {"claude": ClaudeSession, "codex": CodexSession, "gemini": GeminiSession}


def open_session(player, effort, system, cwd):
    provider, _, model = player.partition(":")
    return PROVIDERS[provider](model, effort, system, cwd)


def problem(player, effort):
    """Why this player cannot play, or None. Asks the model one small question."""
    provider, _, model = player.partition(":")
    if provider not in PROVIDERS or not re.fullmatch(r"[\w.:/@\[\]-]+", model):
        return "is not a player; use forge, or " + ", ".join(f"{p}:MODEL" for p in PROVIDERS)
    if missing := PROVIDERS[provider].missing():
        return missing
    session = None
    with tempfile.TemporaryDirectory(prefix="gauntlet-check-") as cwd:
        try:
            session = open_session(player, effort, "Follow the user's instruction exactly.", cwd)
            if not session.ask("Answer with exactly this: PICK: 1").text.strip():
                return "gave an empty answer"
        except (TimeoutError, RuntimeError) as e:
            return f"does not answer: {e}"
        finally:
            if session:
                session.close()


class Players:
    def __init__(self, effort, out, seats, notes=()):
        self.effort, self.out, self.seats = effort, Path(out), seats
        self.notes = [NOTES + Path(n).read_text(encoding="utf-8") if n != "-" else "" for n in notes or ["-"] * len(seats)]
        self.sessions, self.decks, self.history = {}, {}, {}
        models = [p for p in dict.fromkeys(seats) if p != "forge"]
        self.failures = [0] * len(seats)  # per seat, or a good one would hide that another is gone
        self.stats = {p: {"effort": effort, "questions": 0, "retries": 0, "fallbacks": 0, "illegal": 0, "models": [], "input_tokens": 0,
                          "cached_tokens": 0, "output_tokens": 0, "cost_usd": None, "seconds": []} for p in models}
        self.cwd = tempfile.TemporaryDirectory(prefix="gauntlet-player-")  # an empty folder: nothing to pick up
        self.transcript = open(self.out.with_suffix(".jsonl"), "w", encoding="utf-8")

    def session(self, q):
        seat = q["seat"]
        old = self.sessions.get(seat)
        if old and old.context < MAX_CONTEXT:
            return old, ""
        if old:
            self.drop(seat)
        system = RULES.format(name=q["name"]) + "\n\nYour deck: " + ", ".join(self.decks.setdefault(seat, q["deck"])) + self.notes[seat]
        self.sessions[seat] = open_session(self.seats[seat], self.effort, system, self.cwd.name)
        past = self.history.get(seat, [])[-15:]
        return self.sessions[seat], "Your latest decisions in this game:\n" + "\n".join(past) + "\n\n" if past else ""

    def drop(self, seat):
        s = self.sessions.pop(seat, None)
        if s:
            if s.cost is not None:
                stats = self.stats[self.seats[seat]]
                stats["cost_usd"] = (stats["cost_usd"] or 0) + s.cost
            s.close()

    def answer(self, q):
        """The reply line for Java."""
        player = self.seats[q["seat"]]
        stats = self.stats[player]
        stats["questions"] += 1
        started, note = time.monotonic(), ""
        for attempt in range(2):
            text = raw = error = picked = usage = None
            stats["retries"] += attempt
            try:
                session, past = self.session(q)
                # A fresh session has not seen the question yet, so a reminder alone would not do.
                text = note if note and session.context else past + prompt(q, session.known)
                reply = session.ask(text)
                raw = reply.text
                usage = [session.context, session.cost and round(session.cost, 5)]
                stats["models"] = sorted({*stats["models"], *reply.models})
                stats["input_tokens"] += reply.input
                stats["cached_tokens"] += reply.cached
                stats["output_tokens"] += reply.output
                picked = read_answer(raw, q)
                note = "That answer does not fit the question. " + form(q) + " Use the PICK and WHY lines."
            except (TimeoutError, RuntimeError) as e:
                error, note = str(e), ""
                self.drop(q["seat"])  # start over with a fresh session
            self.log(seat=q["seat"], player=player, turn=q["turn"], kind=q["kind"], prompt=text, answer=raw, error=error, ok=bool(picked), usage=usage)
            if picked:
                break
        stats["seconds"].append(round(time.monotonic() - started, 2))
        self.failures[q["seat"]] = 0 if picked else self.failures[q["seat"]] + 1
        if picked:
            self.remember(q, *picked)
            return f"ok\t{picked[0]}\t{picked[1]}"
        stats["fallbacks"] += 1
        if self.failures[q["seat"]] >= MAX_FAILURES:
            print(f"{player} gave no usable answer {MAX_FAILURES} times in a row: {error or raw!r}", file=sys.stderr)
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
        out = {}
        for player, stats in self.stats.items():
            s = out[player] = dict(stats)
            costs = [x.cost for seat, x in self.sessions.items() if self.seats[seat] == player] + [s["cost_usd"]]
            known = [c for c in costs if c is not None]
            s["cost_usd"] = round(sum(known), 4) if known else None
            times = sorted(s.pop("seconds"))
            s["median_s"], s["total_s"] = (times[len(times) // 2] if times else 0), round(sum(times), 1)
        part = self.out.with_suffix(".tmp")
        part.write_text(json.dumps(out, indent=2))
        os.replace(part, self.out)  # so nobody reads half a file

    def close(self):
        self.save()
        for seat in list(self.sessions):
            self.drop(seat)
        self.transcript.close()
        self.cwd.cleanup()


def main():
    players = Players(*sys.argv[1:3], sys.argv[3:7], sys.argv[7:])
    try:
        for line in sys.stdin:
            q = json.loads(line)
            if "illegal" in q:  # it could be read, but the rules do not allow it
                stats = players.stats[players.seats[q["seat"]]]
                stats["illegal"] += 1
                stats["fallbacks"] += q["last"]
            else:
                print(players.answer(q), flush=True)
            players.save()
    finally:
        players.close()


if __name__ == "__main__":
    main()
