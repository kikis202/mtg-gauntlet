#!/usr/bin/env python3
"""Play four Archidekt decks against each other in Forge, several games at once.

    ./gauntlet.py LINK LINK LINK LINK              # 10 games, 10 at a time
    ./gauntlet.py LINK LINK LINK LINK -n 40 -j 8   # 40 games, 8 at a time
    ./gauntlet.py LINK LINK LINK LINK --record     # also record the AI's decisions
    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku -n 4 -j 4          # Claude plays all four decks
    ./gauntlet.py LINK LINK LINK LINK --players codex:gpt-6-luna forge -n 12    # two decks each, rotating

Forge's built-in AI plays every seat of a four-player Commander game, unless --players names a model.
"""
import argparse
import json
import os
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
from pathlib import Path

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


def fetch(id_):
    req = urllib.request.Request(f"https://archidekt.com/api/decks/{id_}/", headers={"User-Agent": "mtg-gauntlet/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"Archidekt deck {id_}: HTTP {e.code} (is it private or deleted?)")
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
    # Archidekt counts the sideboard as part of the deck; Commander does not use one.
    excluded = {c["name"] for c in deck["categories"] if not c["includedInDeck"]} | {"Sideboard"}
    premier = {c["name"] for c in deck["categories"] if c.get("isPremier")} | {"Commander"}
    commanders, main, unknown = {}, {}, []
    for c in deck["cards"]:
        cats = c["categories"] or []
        if cats and cats[0] in excluded:
            continue
        name = c["card"]["oracleCard"]["name"]
        forge = known.get(name) or known.get(name.split(" // ")[0])
        if not forge:
            unknown.append(name)
            continue
        zone = commanders if premier & set(cats) else main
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


def seat_players(game, players):
    """Who plays in each seat, in the order Forge numbers them."""
    decks = deck_players(game, players)
    return [decks[deck] for deck in seating(game)]


def winning_player(result):
    """Who played the winning deck, or None without a winner."""
    return result["players"][result["winner"] - 1] if result["winner"] else None


def models_in(players):
    return [p for p in players if p != "forge"]


def play(game, args, jar, out):
    """Run one game in its own Forge process and return its result, or None if stopped."""
    seats = seating(game)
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
            who = seat_players(game, args.players)
            # Java starts this in its own process group, so stop_all() and the time limit end it too.
            cmd += ["-Dgauntlet.player.command=" + "\n".join([sys.executable, str(ROOT / "model_player.py"), args.effort,
                                                             str(model_stats(log_path)), *who])]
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
    result["players"] = deck_players(game, args.players)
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


def parse(text, seats):
    r = {"status": "error", "winner": None, "turns": None, "game_s": None}
    turns = re.findall(r"^Turn: Turn (\d+)", text, re.M)
    if turns:
        r["turns"] = max(map(int, turns))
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


def available_mb():
    try:
        return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024
    except (OSError, TypeError):
        return None


def options(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("decks", nargs=4, metavar="LINK", help="Archidekt deck link or id")
    ap.add_argument("-n", "--games", type=int, default=10, help="games to play (default 10)")
    ap.add_argument("-j", "--jobs", type=int, default=10, help="games at the same time (default 10)")
    ap.add_argument("-c", "--clock", type=int, help="seconds before a game is stopped (default 600, with a model 3600)")
    ap.add_argument("-s", "--seed", type=int, default=1, help="seed of the first game (default 1)")
    ap.add_argument("--memory", type=int, default=1200, help="Java heap per game in MB (default 1200)")
    ap.add_argument("--record", action="store_true", help="record the AI's plays, attacks, blocks and mulligans for replay.py")
    ap.add_argument("--players", nargs="+", metavar="PLAYER", help="who plays: " + ", ".join(f"{p}:MODEL" for p in PROVIDERS)
                    + " or forge. One plays all decks; two get two decks each, a different pair each game (fair after 12 "
                    "games, or 24, 36...). Uses your login or key and its limits, and records the game. Put it after the links")
    ap.add_argument("--effort", default="low", choices=["low", "medium", "high"], help="how much the models think (default low)")
    ap.add_argument("--claude", metavar="MODEL", help="short for --players claude:MODEL")
    ap.add_argument("--against-forge", action="store_true", help="with --claude: short for --players claude:MODEL forge")
    args = ap.parse_args(argv)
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
    known = forge_names()
    decks, bad = [], False
    for id_ in ids:
        name, commanders, main_, problems = convert(fetch(id_), known)
        for p in problems:
            bad = True
            print(f"{name}: {p}", file=sys.stderr)
        decks.append({"name": name, "link": f"https://archidekt.com/decks/{id_}",
                      "commanders": list(commanders), "dck": (commanders, main_)})
    with ThreadPoolExecutor(2) as checks:
        for player, trouble in zip(models, checks.map(lambda p: problem(p, args.effort), models)):
            if trouble:
                bad = True
                print(f"{player} {trouble}", file=sys.stderr)
    if bad:
        sys.exit("No games played.")

    jobs = min(args.jobs, args.games)
    need, free = jobs * (args.memory + 300), available_mb()
    if free and need > free:
        print(f"Warning: {jobs} games may need {need} MB and {free} MB is free; consider a lower -j", file=sys.stderr)

    out = ROOT / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    (out / "decks").mkdir(parents=True)
    for i, d in enumerate(decks, 1):
        (out / "decks" / f"deck{i}.dck").write_text(dck(d["name"], d["link"], *d.pop("dck")), encoding="utf-8")
        print(f"Deck {i}: {d['name']} ({' + '.join(d['commanders'])})")
    print(f"\n{args.games} games, {jobs} at a time", flush=True)

    started, results = time.monotonic(), []
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:  # nohup asks for hangups to be ignored
            signal.signal(sig, signal.default_int_handler)  # treat them like Ctrl-C
    pool = ThreadPoolExecutor(jobs)
    try:
        for f in as_completed([pool.submit(play, g, args, jars[0], out) for g in range(args.games)]):
            r = f.result()
            results.append(r)
            who = decks[r["winner"] - 1]["name"] if r["winner"] else f"no winner ({r['status']})"
            if len(args.players) > 1 and r["winner"]:
                who += f" played by {winning_player(r)}"
            print(f"  game {r['game']:>3}: {who}, turn {r['turns']}, {r['wall_s']:.0f}s", flush=True)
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
    for i, d in enumerate(decks, 1):
        print(f"  {sum(r['winner'] == i for r in results):>3} wins  {d['name']}")
    if len(args.players) > 1:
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
