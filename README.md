# mtg-gauntlet

Plays four Archidekt decks against each other in four-player Commander. The games run in
[Forge](https://github.com/Card-Forge/forge) without a window, its built-in AI plays every seat,
and several games run at once.

## Setup

Needs Linux on x86_64 and Python 3.9+.

    ./setup.sh        # downloads Forge 2.0.16 and its own Java 17, about 350 MB

## Play

    ./gauntlet.py LINK LINK LINK LINK

Any four public Archidekt decks work, as links or ids. Each needs 100 cards, with the commander in
the "Commander" category. If Forge lacks a card, the tool names it and plays nothing.

| Option | Default | Meaning |
|---|---|---|
| `-n`, `--games` | 10 | games to play |
| `-j`, `--jobs` | 10 | games at the same time |
| `-c`, `--clock` | 600 | seconds before a game is stopped |
| `--record` | off | record the AI's decisions |
| `-s`, `--seed` | 1 | seed of the first game; each game adds one |
| `--memory` | 1200 | Java heap per game, in MB |

Example, the four Star Trek precons:

    ./gauntlet.py https://archidekt.com/decks/27859380 https://archidekt.com/decks/27883780 \
                  https://archidekt.com/decks/28009052 https://archidekt.com/decks/27814567

### Let Claude play

    ./gauntlet.py LINK LINK LINK LINK --claude haiku -n 4 -j 4

Every seat gets its own headless Claude Code session, which sees only what that player could see. It uses
your Claude Code login, so it counts toward your plan's limits. A game takes roughly 10 to 17 minutes with four running at once.

Claude picks main-phase plays with their targets, modes, X and multikicker or squad counts, attacks, blocks and
mulligans. At other times Forge's AI proposes a play and Claude agrees or declines, so Claude never responds with something Forge did
not think of, except at the end of the turn before its own. Triggers, payments and smaller choices are Forge's.
If Claude gives no usable answer, Forge's AI makes that decision and the recording marks it. After three in a
row the game is stopped and counts as an error.

Add `--against-forge` to compare the two: Claude plays two of the decks and Forge's AI the other two, with a
different pair each game. Play a multiple of 12 games, so both get every deck and seat equally often.
In games with Claude, Forge's AI may think for 30 seconds instead of 5, so a busy computer does not make it pass.

`--effort medium` or `high` makes Claude think longer. The game is always recorded, and `game-NNN-claude.jsonl`
holds every question and answer.

## Results

Each run gets a folder in `results/`: `summary.json`, one full log per game, and the decks as Forge
played them. The seating order rotates from game to game.

A game ends as `won`, `draw`, `timeout` (clock ran out) or `error` (Forge crashed). Forge can print
a winner after its clock runs out; those games count as `timeout`.

Games with very big boards can need longer than 600 seconds. Timeouts skew results against slow decks,
so if you see several, raise `-c` or lower `-j`.

The AI plays creature decks reasonably and combo or control decks poorly, so results show how decks
do in the AI's hands, not a person's. Ten games are too few to rank decks. The AI also has a time
limit per decision, so a seed may not replay exactly, and an overloaded machine can weaken its play.

## Review the AI's decisions

    ./gauntlet.py LINK LINK LINK LINK --record
    ./replay.py results/RUN/game-001.jsonl      # writes game-001.html; open it in a browser

The page steps through a game one decision at a time. It shows the whole table, what the AI did, what
else it weighed and why not, and what happened next. Mark decisions good, bad or unsure and add notes;
they stay in your browser until you save them to a file. Arrow keys move between decisions. Card
pictures load from Scryfall, so viewing needs internet.

Recording does not change how the AI plays. What to know about the reasons:

- It covers plays, attacks, blocks and mulligans. Smaller choices, such as what to discard or fetch, only
  show up under "What happened next".
- The AI looks at plays in its own order and takes the first one it likes. Later ones are never weighed.
- Reasons are Forge's own codes in plain words; hover to see the code. Attacks and blocks have none.
- "Liked it but didn't take it" usually means it couldn't pay. Forge checks the cost last and doesn't say.
- The count of permanents that can make mana ignores conditions, such as Temple of the False God's.

`recorder/` holds the Java code that does this. It extends Forge and is under Forge's license, GPL v3
or later.

## Tests

    python3 -m unittest
