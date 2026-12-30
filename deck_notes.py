"""Has a model read each deck before the games and write a short note on its themes and gameplan.

The players only know their deck as a list of names, and see what a card does once it shows up. gauntlet.py puts
the note in front of every model that plays the deck. Notes are kept, and written anew when the deck changes.
"""
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path

from model_player import open_session

CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "mtg-gauntlet-dl/deck-notes"
EFFORT = "medium"
PATIENCE = 300  # seconds for one note: a hundred cards take longer to think about than one play
sessions = set()  # reviews in progress
stopping = threading.Event()
PARTS = ("THEMES", "GAMEPLAN", "KEY CARDS", "OPENING HANDS", "WATCH FOR")

REVIEWER = """You are an expert Commander deck reviewer. You get a complete 100-card deck with the text of every card. \
Write a note for the player who will pilot it in a four-player game. The player is capable but has never seen the \
deck, and otherwise knows it only as a list of names.

Go by the card texts, not by what decks with this commander usually do; many cards are new to you. Say what this \
particular list is built to do and how it wins.

The player decides its own main-phase plays, attacks, blocks and mulligans. It can seldom choose to act on other \
players' turns, so do not build the plan on holding up mana or instant-speed tricks. Give timing in mana or lands, \
never in turn numbers.

Answer in exactly this form, with nothing before or after it and no other formatting, 150 to 220 words in all:
THEMES: <two to four main themes, most important first>
GAMEPLAN: <what to do early, in the middle and to finish, in order, and how the deck actually wins>
KEY CARDS: <four to eight exact card names from the deck, separated by semicolons, names only>
OPENING HANDS: <what a good hand for this deck has beyond enough lands>
WATCH FOR: <what stops this deck, its own cards that can hurt it, and what to protect>"""


def included(deck):
    """The cards of an Archidekt deck that are played, each with whether it is a commander."""
    # Archidekt counts the sideboard as part of the deck; Commander does not use one.
    excluded = {c["name"] for c in deck["categories"] if not c["includedInDeck"]} | {"Sideboard"}
    premier = {c["name"] for c in deck["categories"] if c.get("isPremier")} | {"Commander"}
    for c in deck["cards"]:
        cats = c["categories"] or []
        if not (cats and cats[0] in excluded):
            yield c, bool(premier & set(cats))


def card_text(card):
    """One line with everything the rules say about a card, both faces if it has two."""
    faces = []
    for f in card.get("faces") or [card]:
        kind = " ".join([*(f.get("superTypes") or []), *(f.get("types") or [])])
        if f.get("subTypes"):
            kind += " - " + " ".join(f["subTypes"])
        size = f" {f['power']}/{f['toughness']}" if f.get("power") else f" (loyalty {f['loyalty']})" if f.get("loyalty") else ""
        text = " ".join((f.get("text") or "").split())
        faces.append(f"{f['name']} {f.get('manaCost') or ''}".strip() + f": {kind}{size}. {text}".rstrip())
    return " // ".join(faces)


def sheet(deck):
    """The deck as the reviewer reads it. The order is fixed, so an unchanged deck gives the same text."""
    commanders, main = [], []
    for c, commander in included(deck):
        (commanders if commander else main).append(f"{c['quantity']} {card_text(c['card']['oracleCard'])}")
    return "\n".join(["Commander:", *sorted(commanders), "", "Deck:", *sorted(main)])


def names(deck):
    """Every name a card in the deck goes by, in lower case."""
    found = set()
    for c, _ in included(deck):
        card = c["card"]["oracleCard"]
        found |= {n.lower() for n in [card["name"], *card["name"].split(" // "), *(f["name"] for f in card.get("faces") or [])]}
    return found


def trouble(note, known):
    """What is wrong with a note, or None."""
    parts = re.split(rf"^({'|'.join(PARTS)}):", note, flags=re.M)
    if parts[0].strip() or tuple(parts[1::2]) != PARTS or not all(p.strip() for p in parts[2::2]):
        return "It has to consist of these parts, in this order, each at the start of a line: " + ", ".join(p + ":" for p in PARTS)
    cards = [c.strip().replace("\u2019", "'") for c in parts[2 * PARTS.index("KEY CARDS") + 2].split(";")]
    # The last one may end the sentence, but some names end in a period themselves.
    if wrong := [c for c in cards if c and not {c.lower(), c.lower().removesuffix(".")} & known]:
        return "These key cards are not in the deck under that name: " + "; ".join(wrong)


def cached(deck, reviewer):
    """Where the note for exactly this deck, reviewer and instruction is kept."""
    key = "\n".join([reviewer, EFFORT, REVIEWER, sheet(deck)])
    return CACHE / (hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")


def saved(deck, reviewer):
    """The note from an earlier run, or None."""
    try:
        return json.loads(cached(deck, reviewer).read_text(encoding="utf-8"))["note"]
    except (OSError, ValueError, LookupError, TypeError):
        return None


class ReviewError(RuntimeError):
    """No usable note. It may still have cost something, and the model may be the problem rather than the deck."""

    def __init__(self, message, cost, unreachable):
        super().__init__(message)
        self.cost, self.unreachable = cost, unreachable


def stop_all():
    """End the reviews in progress and keep others from starting."""
    stopping.set()
    for session in list(sessions):
        session.close()


def review(deck, reviewer):
    """Have the deck reviewed and keep the note. Returns it and its cost in dollars, 0 if unknown, or raises ReviewError."""
    known, session, cost, wrong, unreachable = names(deck), None, 0, "stopped", True  # until it answers once

    def close():
        nonlocal session, cost
        if session:
            cost += session.cost or 0
            sessions.discard(session)
            session.close()
            session = None

    with tempfile.TemporaryDirectory(prefix="gauntlet-review-") as cwd:
        try:
            for _ in range(2):
                if stopping.is_set():
                    break
                try:
                    if not session:
                        session, ask = open_session(reviewer, EFFORT, REVIEWER, cwd), sheet(deck)
                        session.patience = PATIENCE
                        sessions.add(session)
                        if stopping.is_set():  # while it was starting
                            break
                    note = session.ask(ask).text.strip()
                    wrong, unreachable = trouble(note, known), False
                    if not wrong:
                        break
                    ask = f"{wrong}\nWrite the whole note again with that corrected."
                except (TimeoutError, RuntimeError) as e:
                    wrong = str(e)
                    close()  # start over with a fresh one
        finally:
            close()
    if wrong:
        raise ReviewError(wrong, cost, unreachable)
    keep(deck, reviewer, note)
    return note, cost


def keep(deck, reviewer, note):
    path = cached(deck, reviewer)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
            json.dump({"deck": deck["name"], "reviewer": reviewer, "note": note}, f, ensure_ascii=False, indent=2)
        os.replace(f.name, path)  # so nobody reads half a file
    except OSError as e:  # this run has the note, only the next one has to pay again
        print(f"Could not keep the notes on {deck['name']} for later runs: {e}", file=sys.stderr)
