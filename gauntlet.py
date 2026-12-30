#!/usr/bin/env python3
"""Play four Archidekt decks against each other in Forge, several games at once, or test one deck against many.

    ./gauntlet.py LINK LINK LINK LINK              # 10 games, 10 at a time
    ./gauntlet.py LINK LINK LINK LINK -n 40 -j 8   # 40 games, 8 at a time
    ./gauntlet.py LINK LINK LINK LINK --record     # also record the AI's decisions
    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku -n 4 -j 4          # Claude plays all four decks
    ./gauntlet.py LINK LINK LINK LINK --players codex:gpt-6-luna forge -n 12    # two decks each, rotating
    ./gauntlet.py LINK --against decks.txt -n 60   # one deck in every game, against three others from the file

Forge's built-in AI plays every seat of a four-player Commander game, unless --players names a model.
"""
import argparse
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from itertools import permutations
from pathlib import Path

import deck_notes
from deck_notes import ReviewError, cached, included, review, saved
from model_player import PROVIDERS, problem

ROOT = Path(__file__).resolve().parent
FORGE = ROOT / "forge"
JAVA = ROOT / "java/bin/java"
RECORDER = ROOT / "build/recorder"
STARTUP_GRACE = 120  # seconds Forge may spend loading, on top of the game clock

running = set()  # Forge processes in progress
running_lock = threading.Lock()
stopping = threading.Event()


# --- decks -------------------------------------------------------------------

def deck_id(link):
    m = re.fullmatch(r"(?:(?:https?://)?(?:www\.)?archidekt\.com/(?:api/)?decks/)?(\d+)(?:[/?#].*)?", link.strip())
    if not m:
        sys.exit(f"Not an Archidekt deck link: {link}")
    return m[1]


def read_opponents(path, tested):
    """Deck ids from a file with one link per line. The tested deck and repeats are left out."""
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as e:
        sys.exit(f"Cannot read {path}: {e}")
    ids = []
    for number, line in enumerate(lines, 1):
        link = re.sub(r"(^|\s)#.*", "", line).strip()  # a # inside a link is part of it
        if not link:
            continue
        try:
            id_ = deck_id(link)
        except SystemExit as e:
            sys.exit(f"{path}, line {number}: {e}")
        if id_ == tested:
            print(f"{path}, line {number}: skipped, this is the deck being tested")
        elif id_ in ids:
            print(f"{path}, line {number}: skipped, deck {id_} is already in the file")
        else:
            ids.append(id_)
    if len(ids) < 3:
        sys.exit(f"{path} needs at least 3 decks to play against, has {len(ids)}")
    return ids


def fetch(id_):
    req = urllib.request.Request(f"https://archidekt.com/api/decks/{id_}/", headers={"User-Agent": "mtg-gauntlet/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"Archidekt deck {id_}: HTTP {e.code}{' (is it private or deleted?)' if e.code in (400, 403, 404) else ''}")
    except urllib.error.URLError as e:
        sys.exit(f"Archidekt deck {id_}: {e.reason}")


def forge_names():
    """Every card name Forge knows, mapped to the name its deck files use."""
    names = {}
    with zipfile.ZipFile(FORGE / "res/cardsfolder/cardsfolder.zip") as z:
        for entry in z.namelist():
            if not entry.endswith(".txt"):
                continue
            text = z.read(entry).decode("utf-8", "replace")
            faces = re.findall(r"^(?:Name|CopyFaceFrom):(.*?)\r?$", text, re.M)
            if not faces:
                continue
            full = " // ".join(faces)
            names[full] = full if re.search(r"^AlternateMode:\s*Split", text, re.M) else faces[0]
            names.setdefault(faces[0], names[full])
    return names


def convert(deck, known):
    """Turn Archidekt deck JSON into (name, commanders, main, problems)."""
    commanders, main, unknown = {}, {}, []
    for c, commander in included(deck):
        name = c["card"]["oracleCard"]["name"]
        forge = known.get(name) or known.get(name.split(" // ")[0])
        if not forge:
            unknown.append(name)
            continue
        zone = commanders if commander else main
        zone[forge] = zone.get(forge, 0) + c["quantity"]
    problems = []
    if unknown:
        problems.append(f"Forge does not have: {', '.join(sorted(unknown))}")
    else:
        total = sum(commanders.values()) + sum(main.values())
        if total != 100:
            problems.append(f"{total} cards instead of 100")
        if not 1 <= sum(commanders.values()) <= 2:
            problems.append(f"needs 1 or 2 cards in the Commander category, has {sum(commanders.values())}")
    return re.sub(r"\s+", " ", deck["name"]).strip(), commanders, main, problems


def dck(name, link, commanders, main):
    lines = ["[metadata]", f"Name={name}", f"Comment={link}", "[Commander]"]
    lines += [f"{q} {n}" for n, q in commanders.items()]
    lines += ["[Main]"] + [f"{q} {n}" for n, q in sorted(main.items())]
    return "\n".join(lines) + "\n"


# --- games -------------------------------------------------------------------

def stop_all():
    """Kill every running game and keep queued ones from starting."""
    stopping.set()
    with running_lock:
        for proc in running:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)


def deck_players(game, players):
    """Who plays each deck in this game. Two players get two decks each, another pair each time."""
    pairs = [(0, 1), (0, 2), (0, 3), (1, 2), (2, 3), (1, 3)]  # this order also evens out the seats in 12 games
    return [players[0] if deck in pairs[game % len(pairs)] else players[-1] for deck in range(4)]


def seating(game):
    """The deck (from 0) in each seat. It rotates so no deck always sits in the same place."""
    return [(game + i) % 4 for i in range(4)]


def pool_seatings(opponents, games):
    """The deck in each seat, for every game of one deck (0) against a pool (1 and up).

    Opponents play equally often, give or take one game. Beyond that, each should meet the tested deck in
    every seat, sit in every seat and at every distance after it, and share games with all the others. The
    order never changes, so two decks tested against the same pool face the same tables.
    """
    pick = random.Random(0)
    pool = range(1, opponents + 1)
    played, met, sat, after, together = {}, {}, {}, {}, {}  # how often each thing has happened so far
    result = []
    for game in range(games):
        mine, chosen = game % 4, []
        while len(chosen) < 3:
            chosen.append(min((d for d in pool if d not in chosen), key=lambda d: (
                played.get(d, 0), met.get((d, mine), 0),
                sum(together.get(frozenset((d, c)), 0) for c in chosen), pick.random())))
        free = [seat for seat in range(4) if seat != mine]
        order = min(permutations(chosen), key=lambda o: (
            sum(sat.get((d, s), 0) + after.get((d, (s - mine) % 4), 0) for d, s in zip(o, free)), pick.random()))
        for deck, seat in zip(order, free):
            played[deck] = played.get(deck, 0) + 1
            met[deck, mine] = met.get((deck, mine), 0) + 1
            sat[deck, seat] = sat.get((deck, seat), 0) + 1
            after[deck, (seat - mine) % 4] = after.get((deck, (seat - mine) % 4), 0) + 1
        for pair in (order[:2], order[1:], order[::2]):
            together[frozenset(pair)] = together.get(frozenset(pair), 0) + 1
        result.append([*order[:mine], 0, *order[mine:]])
    return result


def schedule(args, decks):
    """For every game: the deck in each seat, and who plays each deck."""
    if args.against:  # the first player has the tested deck, the last one all the others
        by_deck = [args.players[0]] + [args.players[-1]] * (decks - 1)
        return [(seats, by_deck) for seats in pool_seatings(decks - 1, args.games)]
    return [(seating(game), deck_players(game, args.players)) for game in range(args.games)]


def seat_players(seats, by_deck):
    """Who plays in each seat, in the order Forge numbers them."""
    return [by_deck[deck] for deck in seats]


def winning_player(result):
    """Who played the winning deck, or None without a winner."""
    return result["players"][result["winner"] - 1] if result["winner"] else None


def decks_to_review(tables):
    """The decks (from 0) that a model plays in at least one game. Forge's AI cannot read notes."""
    return sorted({deck for seats, by_deck in tables for deck in seats if by_deck[deck] != "forge"})


NOTES_HINT = "Another --reviewer can write the notes, or --no-notes plays without them."


def catch_signals():
    """Treat being told to stop like Ctrl-C."""
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:  # nohup asks for hangups to be ignored
            signal.signal(sig, signal.default_int_handler)


def write_notes(todo, decks, reviewer):
    """Have the decks in todo reviewed, a few at a time, and add the notes."""
    bad = []
    same = {}  # the same deck can be in the game twice
    for i in todo:
        same.setdefault(cached(decks[i]["source"], reviewer), []).append(decks[i])
    deck_notes.stopping.clear()
    pool, jobs = ThreadPoolExecutor(4), {}
    try:
        jobs = {pool.submit(review, group[0]["source"], reviewer): group for group in same.values()}
        for job in as_completed(jobs):
            try:
                note, _ = job.result()
                for deck in jobs[job]:
                    deck["notes"] = note
            except ReviewError as e:
                if not deck_notes.stopping.is_set():
                    bad.append(f"{jobs[job][0]['name']}: {reviewer} wrote no usable notes: {e}")
                    if e.unreachable:  # the other decks would only fail the same way, slowly
                        deck_notes.stop_all()
    except KeyboardInterrupt:
        bad = ["Stopped."]
    finally:
        deck_notes.stop_all()
        pool.shutdown(cancel_futures=True)
    ended = [(job.exception(), job) for job in jobs if job.done() and not job.cancelled()]
    if total := sum(getattr(e, "cost", 0) if e else job.result()[1] for e, job in ended):
        print(f"The notes are worth ${total:.2f} at API prices")
    if bad:
        sys.exit("\n".join([*bad, "No games played. Finished notes are kept. " + NOTES_HINT]))


def note_files(seats, by_deck, out):
    """For each seat the file with notes on its deck, or - for none."""
    files = [out / "notes" / f"deck{deck + 1}.md" for deck in seats]
    return [str(f) if by_deck[deck] != "forge" and f.exists() else "-" for deck, f in zip(seats, files)]


def models_in(players):
    return [p for p in players if p != "forge"]


def play(game, seats, by_deck, args, jar, out):
    """Run one game in its own Forge process and return its result, or None if stopped."""
    seed = args.seed + game
    log_path = out / f"game-{game + 1:03}.log"
    started = time.monotonic()
    # Each process gets a private home, so games never share Forge's settings
    # or cache files and a normal Forge install is left alone.
    with tempfile.TemporaryDirectory(prefix="gauntlet-") as home, open(log_path, "w") as log:
        # The light compiler (C1) needs far less CPU per game, which wins once all cores are busy.
        cmd = [str(JAVA), f"-Xmx{args.memory}m", "-XX:+UseSerialGC", "-XX:TieredStopAtLevel=1",
               "-Djava.awt.headless=true", f"-Duser.home={home}", "-Dfile.encoding=UTF-8",
               "-Dsentry.enabled=false"]  # no crash reports to Forge's server
        if args.record:
            cmd += [f"-Dgauntlet.record={log_path.with_suffix('.jsonl')}"]
        if models_in(args.players):
            who = seat_players(seats, by_deck)
            # Java starts this in its own process group, so stop_all() and the time limit end it too.
            cmd += ["-Dgauntlet.player.command=" + "\n".join([sys.executable, str(ROOT / "model_player.py"), args.effort,
                                                             str(model_stats(log_path)), *who, *note_files(seats, by_deck, out)])]
            cmd += ["-Dgauntlet.players=" + ",".join(who)]
        cmd += ["-cp", f"{RECORDER}:{jar}" if args.record else str(jar), "forge.view.Main",
                "sim", "-f", "commander", "-D", str(out / "decks"),
                "-d", *[f"deck{s + 1}.dck" for s in seats],
                "-n", "1", "-c", str(args.clock), "-s", str(seed)]
        with running_lock:
            if stopping.is_set():
                return None
            proc = subprocess.Popen(cmd, cwd=FORGE, stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True,
                                    env={**os.environ, "TMPDIR": home})  # so nothing is left behind
            running.add(proc)
        killed = False
        try:
            proc.wait(timeout=args.clock + STARTUP_GRACE)
        except subprocess.TimeoutExpired:
            killed = True
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        with running_lock:
            running.discard(proc)
        if stopping.is_set():
            return None
    result = parse(log_path.read_text(errors="replace"), seats)
    if killed and result["status"] == "error":
        result["status"] = "timeout"
    result["players"] = by_deck
    if models := models_in(args.players):
        try:
            result["models"] = json.loads(model_stats(log_path).read_text())
        except (OSError, ValueError):
            result["models"] = {}
        if not all(result["models"].get(m, {}).get("questions") for m in models):
            result.update(status="error", winner=None)  # a model never played, so the game says nothing about it
    return {"game": game + 1, "seed": seed, "seats": [s + 1 for s in seats],
            "wall_s": round(time.monotonic() - started, 1), "log": log_path.name, **result}


def recorder_is_built():
    """False if a source is newer than its class: an old build could quietly let Forge play for a model."""
    for source in (ROOT / "recorder").rglob("*.java"):
        built = RECORDER / source.relative_to(ROOT / "recorder").with_suffix(".class")
        if not built.exists() or built.stat().st_mtime < source.stat().st_mtime:
            return False
    return True


def model_stats(log_path):
    return log_path.with_name(log_path.stem + "-models.json")


def rounds(turns):
    """The round of the table each turn belongs to, from (turn number, player) in order.

    Forge numbers every player's turn. Dividing by four goes wrong once a player is out, so this counts the turns
    of whoever has had the most. An extra turn right after that player's own does not start a new round; one taken
    in the middle of someone else's round, which is rare, does.
    """
    taken, last, result = {}, None, {}
    for number, player in turns:
        if player != last:
            taken[player] = taken.get(player, 0) + 1
        last = player
        result[number] = max(taken.values())
    return result


def parse(text, seats):
    r = {"status": "error", "winner": None, "turns": None, "rounds": None, "game_s": None}
    turns = re.findall(r"^Turn: Turn (\d+) \(Ai\((\d)\)", text, re.M)
    if turns:
        r["turns"] = max(int(number) for number, _ in turns)
        r["rounds"] = max(rounds(turns).values())
    end = re.search(r"^Game Result: Game \d+ ended in (?:a Draw! Took )?(\d+) ms", text, re.M)
    if not end:
        return r
    r["game_s"] = int(end[1]) / 1000
    # When the clock expires or a game crashes, Forge can still print "has won!"
    # and list all four players as winners. Only trust a single, unforced winner.
    winners = set(re.findall(
        r"^Game Outcome: Ai\((\d)\)-.* has won (?:because all opponents have lost|due to effect of '.*')$", text, re.M))
    if "Stopping slow match as draw" in text:
        r["status"] = "timeout"
    elif len(winners) == 1:
        r.update(status="won", winner=seats[int(winners.pop()) - 1] + 1)
    elif winners or crashed(text):
        r["status"] = "error"
    else:
        r["status"] = "draw"
    return r


def crashed(text):
    """True if the log has a stack trace other than the AI running out of thinking time."""
    for trace in re.findall(r"^(?:Exception in thread .*|[\w.$]+(?:Exception|Error)\b.*)\n(?:\s+at .*\n)+", text, re.M):
        frame = re.search(r"^\s+at (forge\..*)", trace, re.M)
        if not (frame and "AiController.chooseSpellAbilitiesToPlayFromList" in frame[1]):
            return True
    return False


def pool_report(results, decks):
    """Lines on how the tested deck (the first) did, overall and with each opponent at the table."""
    counted = [r for r in results if r["status"] in ("won", "draw")]
    if not counted:
        return ["No game was played to the end."]
    wins = sum(r["winner"] == 1 for r in counted)
    lines = [f"{decks[0]['name']}: {wins} of {len(counted)} wins ({wins / len(counted):.0%}; an even share is 25%)", ""]
    rows = []
    for i, d in enumerate(decks[1:], 2):
        games = [r for r in counted if i in r["seats"]]
        ours, theirs = (sum(r["winner"] == w for r in games) for w in (1, i))
        rows.append((ours / len(games) if games else 2, -theirs, len(games), ours, f"{d['name']} (deck {i})"))  # unplayed ones go last
    lines += ["With this deck at the table, hardest first:", f"  {'games':>5}  {'you won':>9}  {'it won':>9}"]
    for rate, theirs, games, ours, name in sorted(rows):
        share = [f"{n} ({n / games:.0%})" if games else "-" for n in (ours, -theirs)]
        lines.append(f"  {games:>5}  {share[0]:>9}  {share[1]:>9}  {name}")
    return lines


def available_mb():
    try:
        return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024
    except (OSError, TypeError):
        return None


def options(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("decks", nargs="+", metavar="LINK", help="Archidekt deck link or id: four, or one with --against")
    ap.add_argument("--against", metavar="FILE", help="test one deck against the decks in this file, one link per line. It plays "
                    "every game, and the other three seats rotate through the file")
    ap.add_argument("-n", "--games", type=int, default=10, help="games to play (default 10)")
    ap.add_argument("-j", "--jobs", type=int, default=10, help="games at the same time (default 10)")
    ap.add_argument("-c", "--clock", type=int, help="seconds before a game is stopped (default 600, with a model 3600)")
    ap.add_argument("-s", "--seed", type=int, default=1, help="seed of the first game (default 1)")
    ap.add_argument("--memory", type=int, default=1200, help="Java heap per game in MB (default 1200)")
    ap.add_argument("--record", action="store_true", help="record the AI's plays, attacks, blocks and mulligans for replay.py")
    ap.add_argument("--players", nargs="+", metavar="PLAYER", help="who plays: " + ", ".join(f"{p}:MODEL" for p in PROVIDERS)
                    + " or forge. One plays all decks; two get two decks each, a different pair each game (fair after 12 "
                    "games, or 24, 36...). With --against, the first plays the tested deck and the second all others. Uses your login or key and its limits, and records the game. Put it after the links")
    ap.add_argument("--effort", default="low", choices=["low", "medium", "high"], help="how much the models think (default low)")
    ap.add_argument("--reviewer", metavar="PLAYER", help="the model that reads each deck first and notes its themes and gameplan "
                    "for the models that play it (default claude:opus if Claude plays, otherwise the first model)")
    ap.add_argument("--no-notes", action="store_true", help="let the models play without notes on their decks")
    ap.add_argument("--claude", metavar="MODEL", help="short for --players claude:MODEL")
    ap.add_argument("--against-forge", action="store_true", help="with --claude: short for --players claude:MODEL forge")
    args = ap.parse_args(argv)
    if args.against == "":
        ap.error("--against needs a file")
    if args.against and len(args.decks) != 1:
        ap.error("--against tests one deck: give one link, and put the others in the file")
    if not args.against and len(args.decks) != 4:
        ap.error("give four deck links, or one with --against FILE")
    if args.against_forge and not args.claude:
        ap.error("--against-forge needs --claude")
    if args.claude and args.players:
        ap.error("use --players or --claude, not both")
    if args.claude:
        args.players = [f"claude:{args.claude}"] + ["forge"] * args.against_forge
    args.players = args.players or ["forge"]
    if len(args.players) > 2 or len(set(args.players)) < len(args.players):
        ap.error("--players takes one player, or two different ones")
    models = models_in(args.players)
    if args.reviewer and (args.no_notes or not models):
        ap.error("--reviewer needs a model among the --players, and no --no-notes")
    if args.reviewer == "forge":
        ap.error("Forge's AI cannot write notes; --reviewer takes a model")
    if models and not args.no_notes and not args.reviewer:
        args.reviewer = "claude:opus" if any(m.startswith("claude:") for m in models) else models[0]
    args.clock = (3600 if models else 600) if args.clock is None else args.clock
    args.record = args.record or bool(models)
    if min(args.games, args.jobs, args.clock, args.memory) < 1:
        ap.error("games, jobs, clock and memory must be positive")
    if args.seed < 0:
        ap.error("the seed cannot be negative")
    return args


def main():
    args = options()
    models = models_in(args.players)

    jars = list(FORGE.glob("forge-gui-desktop-*-jar-with-dependencies.jar"))
    if len(jars) != 1 or not JAVA.exists():
        sys.exit("Forge is not installed: run ./setup.sh first")

    if args.record and not recorder_is_built():
        sys.exit("The recorder is missing or out of date: run ./setup.sh first")

    ids = [deck_id(link) for link in args.decks]
    if args.against:
        ids += read_opponents(args.against, ids[0])
    known = forge_names()
    decks, bad = [], False
    for id_ in ids:
        try:
            deck = fetch(id_)
        except SystemExit as e:  # keep going, to name every bad deck at once
            bad = True
            print(e, file=sys.stderr)
            continue
        name, commanders, main_, problems = convert(deck, known)
        for p in problems:
            bad = True
            print(f"{name}: {p}", file=sys.stderr)
        decks.append({"name": name, "link": f"https://archidekt.com/decks/{id_}",
                      "commanders": list(commanders), "dck": (commanders, main_), "source": deck})
    todo = []
    if not bad and args.reviewer:
        for i in decks_to_review(schedule(args, len(decks))):
            decks[i]["notes"] = saved(decks[i]["source"], args.reviewer)
            if not decks[i]["notes"]:
                todo.append(i)
    ask = [(m, args.effort) for m in models]
    if todo and (args.reviewer, deck_notes.EFFORT) not in ask:
        ask.append((args.reviewer, deck_notes.EFFORT))
    with ThreadPoolExecutor(3) as checks:
        failed = set()
        for (player, effort), trouble in zip(ask, checks.map(lambda a: problem(*a), ask)):
            if trouble and player not in failed:
                bad = True
                failed.add(player)
                print(f"{player} {trouble}", file=sys.stderr)
                if (player, effort) not in [(m, args.effort) for m in models]:
                    print(f"It was to write the notes on the decks. {NOTES_HINT}", file=sys.stderr)
    if bad:
        sys.exit("No games played.")
    if todo:
        print(f"{args.reviewer} is reading {len(todo)} deck{'s' * (len(todo) > 1)}", flush=True)
        catch_signals()
        write_notes(todo, decks, args.reviewer)

    jobs = min(args.jobs, args.games)
    need, free = jobs * (args.memory + 300), available_mb()
    if free and need > free:
        print(f"Warning: {jobs} games may need {need} MB and {free} MB is free; consider a lower -j", file=sys.stderr)

    out = ROOT / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    (out / "decks").mkdir(parents=True)
    if args.reviewer:
        (out / "notes").mkdir()
    for i, d in enumerate(decks, 1):
        (out / "decks" / f"deck{i}.dck").write_text(dck(d["name"], d["link"], *d.pop("dck")), encoding="utf-8")
        print(f"Deck {i}: {d['name']} ({' + '.join(d['commanders'])})")
    for i, d in enumerate(decks, 1):
        del d["source"]
        if note := d.pop("notes", None):
            (out / "notes" / f"deck{i}.md").write_text(note + "\n", encoding="utf-8")
            if args.against and i == 1:
                print(f"\nNotes on {d['name']}:\n{note}")
    if args.reviewer:
        print(f"\nNotes by {args.reviewer}: {out.relative_to(ROOT)}/notes/")
    print(f"\n{args.games} games, {jobs} at a time", flush=True)
    if args.against and args.games * 3 < len(decks) - 1:
        print(f"Warning: {args.games} games leave some opponents out; every one plays from {-(-(len(decks) - 1) // 3)} games up", file=sys.stderr)

    started, results = time.monotonic(), []
    catch_signals()
    pool = ThreadPoolExecutor(jobs)
    try:
        for f in as_completed([pool.submit(play, g, *table, args, jars[0], out) for g, table in enumerate(schedule(args, len(decks)))]):
            r = f.result()
            results.append(r)
            who = decks[r["winner"] - 1]["name"] if r["winner"] else f"no winner ({r['status']})"
            if len(args.players) > 1 and r["winner"]:
                who += f" played by {winning_player(r)}"
            print(f"  game {r['game']:>3}: {who}, round {r['rounds']}, {r['wall_s']:.0f}s", flush=True)
    except KeyboardInterrupt:
        print("\nStopping; unfinished games are not counted", flush=True)
    finally:
        stop_all()
        pool.shutdown(cancel_futures=True)
    results.sort(key=lambda r: r["game"])
    wall = round(time.monotonic() - started, 1)

    settings = {k: v for k, v in vars(args).items() if k not in ("decks", "claude", "against_forge")}
    (out / "summary.json").write_text(json.dumps(
        {"forge": jars[0].name, "settings": settings, "wall_s": wall, "decks": decks, "games": results}, indent=2))

    print(f"\nFinished in {wall:.0f}s")
    if args.against:
        print("\n".join(pool_report(results, decks)))
    else:
        for i, d in enumerate(decks, 1):
            print(f"  {sum(r['winner'] == i for r in results):>3} wins  {d['name']}")
    if len(args.players) > 1 and not args.against:  # there the first player has one seat and the other three
        won = [winning_player(r) for r in results]
        print("  " + ", ".join(f"{p} won {won.count(p)}" for p in args.players))
    for status in ("draw", "timeout", "error"):
        if count := sum(r["status"] == status for r in results):
            print(f"  {count:>3} {status}")
    for m in models:
        used = [r["models"][m] for r in results if m in r["models"]]
        total = {k: sum(u[k] or 0 for u in used) for k in ("questions", "fallbacks", "cost_usd", "input_tokens", "cached_tokens", "output_tokens")}
        worth = (f"worth ${total['cost_usd']:.2f} at API prices" if total["cost_usd"] else
                 f"{total['input_tokens']:,} tokens in, {total['cached_tokens']:,} cached, {total['output_tokens']:,} out")
        print(f"{m}: {total['questions']} decisions, Forge had to step in for {total['fallbacks']}, {worth}")
    print(f"Logs: {out.relative_to(ROOT)}/")
    if stopping_early := len(results) < args.games:
        print(f"Stopped after {len(results)} of {args.games} games")
    elif args.record:
        print(f"Review a game with: ./replay.py {out.relative_to(ROOT)}/game-001.jsonl")
    return 130 if stopping_early else 0


if __name__ == "__main__":
    sys.exit(main())
