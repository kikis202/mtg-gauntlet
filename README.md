# mtg-gauntlet

Playtest Commander decks without a table. Give it four [Archidekt](https://archidekt.com) decks and it plays
them against each other in full four-player games, several at once, then tells you who won.

The rules come from [Forge](https://github.com/Card-Forge/forge), a free Magic engine, running without a window.
Each deck is played by Forge's built-in AI or by a language model: Claude, Codex or Gemini. You can also put two
of them against each other, and step through any recorded game to see what each player did and why.

## Quick start

Needs Linux on x86_64 and Python 3.9 or newer. There is nothing to install with pip.

    git clone git@github.com:kikis202/mtg-gauntlet.git
    cd mtg-gauntlet
    ./setup.sh        # downloads Forge 2.0.16 and its own Java 17 into this folder, about 350 MB

    ./gauntlet.py LINK LINK LINK LINK

Any four public Archidekt decks work, as links or ids. Each needs 100 cards, with the commander in the
"Commander" category. If Forge lacks a card, the tool names it and plays nothing.

To try it with four Star Trek precons:

    ./gauntlet.py 27859380 27883780 28009052 27814567

This plays 10 games with Forge's AI in every seat. It is free and needs no account.

## Test one deck against many

Put the opponents in a text file, one Archidekt deck per line. Copy the full link from your browser, or give only the
deck's id, which is the number in the link. Both work, and you can mix them:

    # my playgroup
    https://archidekt.com/decks/27883780/klingon_fury
    https://archidekt.com/decks/28009052    # the name at the end is optional
    27814567                                # only the id

Anything after a `#` is a note for yourself.

Then give your own deck and the file:

    ./gauntlet.py LINK --against decks.txt -n 60

Your deck plays every game. The other three seats rotate through the file, so all opponents play equally often,
give or take a game, and nobody is stuck in one seat. The file needs at least three other decks. If your own deck
is in it, it is skipped, so one file with all your decks works for testing each of them.

At the end you see how often your deck won, where 25% is an even share, and how it did with each opponent at the
table.

To compare two versions of a deck, test each against the same file and keep both versions out of it. Then they face
the same opponents in the same seats. Only a big difference means anything: with 100 games each, two equally good
versions can end up about 12 points apart by luck.

With two `--players`, the first plays your deck and the second plays all the others.

## Let a model play

Name the players after the deck links:

    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku -n 4 -j 4
    ./gauntlet.py LINK LINK LINK LINK --players codex:gpt-6-luna forge -n 12 -j 6
    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku gemini:gemini-helium -n 12 -j 6

One player plays all four decks. Without `--against`, two players get two decks each, a different pair every game. Play a multiple
of 12 games, so both get every deck and every seat equally often.

| Player | What it needs | Who pays |
|---|---|---|
| `forge` | nothing | free |
| `claude:MODEL` | [Claude Code](https://code.claude.com), logged in | counts toward your Claude plan |
| `codex:MODEL` | [Codex CLI](https://github.com/openai/codex), logged in with `codex login` | counts toward your ChatGPT plan |
| `gemini:MODEL` | a [Gemini API key](https://aistudio.google.com/apikey) in `GEMINI_API_KEY` | Google bills the key, unless its free limits cover it |

`MODEL` is the name the provider uses, such as `haiku`, `gpt-6-luna` or `gemini-helium`. Before the first game the
tool asks each model one small question, so a missing login or a wrong name shows up at once.

Gemini needs a key because its command-line tool
[no longer serves personal Google accounts](https://github.com/google-gemini/gemini-cli/discussions/28017).
**Gemini has not played a full game yet.** Only its connection and error handling have been tested.

A game asks a model roughly 100 to 300 questions and takes about 5 to 30 minutes. Try one game before you start
twelve, to see what it does to your limits. `--effort medium` or `high` makes the models think longer.

### What the model decides

It picks main-phase plays with their targets, modes, X and extra costs, and attacks, blocks and mulligans. At other
times Forge's AI proposes a play and the model agrees or declines, so it never responds with something Forge did not
think of, except at the end of the turn before its own. Triggers, payments and smaller choices are Forge's.

Each seat has its own conversation and sees only what that player could see. If a model gives no usable answer,
Forge's AI makes that decision and the recording marks it. After three in a row from one model, the game is stopped
and counts as an error.

### Notes on the decks

A player only knows its deck as a list of names, and sees what a card does once it shows up. So before the first game
another model reads each deck, with the text of every card, and writes a short note: its themes, its gameplan, the
key cards, what to look for in an opening hand and what to watch out for. Every model gets the note on its own deck
and never sees the others. With `--against`, the note on your deck is also printed.

Claude Opus writes the notes, whoever plays. Choose another model with `--reviewer`, named like the players above:

    ./gauntlet.py LINK LINK LINK LINK --players codex:gpt-6-luna --reviewer codex:gpt-6-luna
    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku --reviewer gemini:gemini-helium

So without Claude Code, pick a `--reviewer` you do have, or the run stops before the first game and says so. It is
one longer question per deck, on the reviewer's plan or key, and the note is kept in `~/.cache/mtg-gauntlet-dl/`
until the deck or the reviewer changes. Decks that only Forge's AI plays are not read, because it cannot use notes.

Whether the notes make a model play better has not been measured. Results with and without them are not comparable;
`--no-notes` turns them off.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--players` | `forge` | one or two players, see above |
| `--against` | none | file with the decks to test one deck against, see above |
| `--effort` | low | how much the models think: `low`, `medium` or `high` |
| `--reviewer` | `claude:opus` | who writes the notes on the decks, see above |
| `--no-notes` | off | let the models play without notes |
| `-n`, `--games` | 10 | games to play |
| `-j`, `--jobs` | 10 | games at the same time; each needs about 1.5 GB of memory |
| `-c`, `--clock` | 600, or 3600 with a model | seconds before a game is stopped |
| `--record` | off | record the decisions; always on with a model |
| `-s`, `--seed` | 1 | seed of the first game; each game adds one |
| `--memory` | 1200 | Java heap per game, in MB |

`--claude haiku` is short for `--players claude:haiku`, and `--claude haiku --against-forge` for
`--players claude:haiku forge`.

## Results

Each run gets a folder in `results/`:

| File | What it holds |
|---|---|
| `summary.json` | settings, decks, and every game's winner, length and players; `rounds` are full loops around the table, `turns` counts each player's turn |
| `game-001.log` | the full game log |
| `game-001.jsonl` | the recorded decisions, for `replay.py` |
| `game-001-models.json` | how many questions each model got, its tokens, time and failures |
| `game-001-models.jsonl` | every question and answer |
| `notes/` | the notes on the decks, unless only Forge's AI played or `--no-notes` was used |
| `decks/` | the decks as Forge played them |

A game ends as `won`, `draw`, `timeout` (clock ran out) or `error`. Forge can print a winner after its clock runs
out; those games count as `timeout`.

### How far to trust them

- **Ten games are too few to rank decks.** They show how decks do in the AI's hands, not a person's. Forge's AI
  plays creature decks reasonably, and combo or control decks poorly.
- **With `--against`, trust the total more than the rows.** After 100 games the total can still be off by about 8
  points either way. Each opponent is in only some of the games, and the other two decks at the table affect those too.
  Timeouts and errors are left out of these percentages.
- **Timeouts skew results against slow decks.** Games with very big boards can need longer. If you see several,
  raise `-c` or lower `-j`.
- **A seed may not replay exactly,** because Forge's AI has a time limit per decision. An overloaded machine can
  weaken its play. In games with a model it may think for 30 seconds instead of 5, to prevent that.

As an example, Claude Haiku 5.5 at low effort won all 12 games against Forge's AI with the four decks above
(December 2026).

## Watch a game back

    ./gauntlet.py LINK LINK LINK LINK --record  # games with a model are always recorded
    ./replay.py results/RUN/game-001.jsonl      # writes game-001.html; open it in a browser

The page steps through a game one decision at a time. It shows the whole table, what the AI did, what
else it weighed and why not, and what happened next. Mark decisions good, bad or unsure and add notes;
they stay in your browser until you save them to a file. Arrow keys move between decisions. Card
pictures load from Scryfall, so viewing needs internet.

Models give a reason for each decision. Forge's AI does not, so for its seats the page shows what it weighed:

- It covers plays, attacks, blocks and mulligans. Smaller choices, such as what to discard or fetch, only
  show up under "What happened next".
- The AI looks at plays in its own order and takes the first one it likes. Later ones are never weighed.
- Reasons are Forge's own codes in plain words; hover to see the code. Attacks and blocks have none.
- "Liked it but didn't take it" usually means it couldn't pay. Forge checks the cost last and doesn't say.
- The count of permanents that can make mana ignores conditions, such as Temple of the False God's.

## How it works

| File | Job |
|---|---|
| `gauntlet.py` | fetches the decks, runs the games and counts the results |
| `deck_notes.py` | has a model read each deck and write the note for its player |
| `model_player.py` | turns each question into a prompt and talks to the models |
| `recorder/` | Java that is loaded ahead of Forge's own: records decisions and asks the models |
| `replay.py`, `replay.html` | build the page for watching a game back |

To add a provider, write a `Session` class in `model_player.py` and add it to `PROVIDERS`. Run `./setup.sh` again
after changing anything in `recorder/`.

`recorder/` extends Forge and is under Forge's license, GPL v3 or later.

## Tests

    python3 -m unittest
