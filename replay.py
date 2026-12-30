#!/usr/bin/env python3
"""Turn a recorded game into a page for reviewing the AI's decisions.

    ./replay.py results/20261229-142354/game-003.jsonl     # writes game-003.html next to it
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from gauntlet import rounds

ROOT = Path(__file__).resolve().parent
CACHE = Path.home() / ".cache/mtg-gauntlet-dl/scryfall-images.json"


def load(path):
    """Read a recording. A game that was killed may end in half a line, which is dropped."""
    players, cards, steps = [], {}, []
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, text in enumerate(lines, 1):
        try:
            row = json.loads(text)
        except json.JSONDecodeError:
            if number == len(lines):
                break
            sys.exit(f"{path}, line {number}: not valid JSON")
        kind = row.pop("kind")
        if kind == "players":
            players = row["players"]
        elif kind == "card":
            cards[row.pop("id")] = row
        else:
            steps.append({"kind": kind, **row})
    if not players or not steps:
        sys.exit(f"{path} holds no recorded decisions")
    return players, cards, steps


def shorten(players, steps):
    """Drop Forge's "Ai(1)-" and any ending all deck names share, in names and in the log."""
    names = [re.sub(r"^Ai\(\d+\)-", "", p["name"]) for p in players]
    endings = {n.rpartition(" - ")[2] for n in names}
    if len(endings) == 1 and all(n.rpartition(" - ")[0] for n in names):
        names = [n.rpartition(" - ")[0] for n in names]
    swaps = sorted(zip([p["name"] for p in players], names), key=lambda s: -len(s[0]))
    for p, name in zip(players, names):
        p["name"] = name
    for step in steps:
        for entry in step["log"]:
            for old, new in swaps:
                entry[1] = entry[1].replace(old, new)


def number_rounds(steps):
    """Give each step its round of the table, and the log rounds instead of Forge's turn numbers."""
    starts = [(entry, m) for step in steps for entry in step["log"]
              if entry[0] == "TURN" and (m := re.match(r"Turn (\d+) \((.*)\)$", entry[1]))]
    by_turn = rounds([(int(m[1]), m[2]) for _, m in starts])
    for entry, m in starts:
        entry[1] = f"Round {by_turn[int(m[1])]} ({m[2]})"
    for step in steps:
        # A finished game also logs a bare "Turn N" that is neither the round nor the turn.
        step["log"] = [e for e in step["log"] if not (e[0] == "GAME_OUTCOME" and re.fullmatch(r"Turn \d+", e[1]))]
        step["round"] = by_turn.get(step["turn"], 0)  # 0 is before the game


def images(names):
    """Scryfall image links by card name, cached. Cards without one are shown as text."""
    try:
        cache = json.loads(CACHE.read_text())
    except (OSError, ValueError):
        cache = {}
    missing = sorted(n for n in names if n and n not in cache)
    for i in range(0, len(missing), 75):
        batch = missing[i:i + 75]
        req = urllib.request.Request(
            "https://api.scryfall.com/cards/collection",
            data=json.dumps({"identifiers": [{"name": n} for n in batch]}).encode(),
            headers={"User-Agent": "mtg-gauntlet/1.0", "Accept": "application/json",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                found = json.load(r)["data"]
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"Scryfall did not answer ({e}); some cards will show without art", file=sys.stderr)
            break
        for card in found:
            for face in [card, *card.get("card_faces", [])]:
                uris = face.get("image_uris") or card.get("image_uris")
                if not uris and card.get("card_faces"):
                    uris = card["card_faces"][0].get("image_uris")
                if uris:
                    cache[face["name"]] = [uris["art_crop"], uris["normal"]]
        for n in batch:
            cache.setdefault(n, None)
        time.sleep(0.6)
    if missing:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(cache))
    return {n: cache[n] for n in names if cache.get(n)}


def build(path, result=None):
    players, cards, steps = load(path)
    number_rounds(steps)
    shorten(players, steps)
    names = {c["name"] for c in cards.values() if not c["token"]}
    data = {"id": f"{path.parent.name}/{path.stem}", "result": result, "players": players,
            "cards": cards, "images": images(names), "steps": steps}
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/").replace("<!--", "<\\u0021--")
    page = (ROOT / "replay.html").read_text(encoding="utf-8")
    out = path.with_suffix(".html")
    out.write_text(page.replace("__GAME_DATA__", text, 1), encoding="utf-8")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("game", type=Path, help="a game-NNN.jsonl recorded with gauntlet.py --record")
    path = ap.parse_args().game.resolve()
    if not path.is_file():
        sys.exit(f"No such recording: {path}")
    result = None
    summary = path.parent / "summary.json"
    if summary.is_file():
        run = json.loads(summary.read_text())
        game = next((g for g in run["games"] if g["log"] == path.stem + ".log"), None)
        if game:
            seat = game["seats"].index(game["winner"]) if game["winner"] else None
            result = {"status": game["status"], "seat": seat, "game": game["game"]}
    out = build(path, result)
    print(f"{out}  ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
