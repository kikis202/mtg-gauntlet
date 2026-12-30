// Part of mtg-gauntlet. Uses Forge, so GNU GPL v3 or later.
package forge.ai;

import java.io.BufferedWriter;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collection;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import com.google.common.collect.Multiset;

import forge.game.Game;
import forge.game.GameEntity;
import forge.game.GameLogEntry;
import forge.game.GameLogEntryType;
import forge.game.GameObject;
import forge.game.card.Card;
import forge.game.card.CounterType;
import forge.game.combat.Combat;
import forge.game.combat.CombatUtil;
import forge.game.phase.PhaseHandler;
import forge.game.player.Player;
import forge.game.spellability.SpellAbility;
import forge.game.spellability.SpellAbilityStackInstance;
import forge.game.zone.ZoneType;

/**
 * Writes one JSON object per line: the players, then each card once, then the decisions.
 * A decision holds the board as it was before the choice; zones are written only when they changed.
 * The recorder only reads the game. If it fails it stops recording and leaves the game alone.
 */
final class Recorder {
    private static final String FILE = System.getProperty("gauntlet.record");
    private static final ZoneType[] ZONES = {
        ZoneType.Hand, ZoneType.Battlefield, ZoneType.Graveyard, ZoneType.Exile, ZoneType.Command };

    private static Game game;
    private static BufferedWriter out;
    private static boolean broken;
    private static Decision open;
    private static int logSeen;
    private static boolean fallbackNext;
    private static final Map<Integer, List<String>> faces = new HashMap<>();
    private static final Map<String, String> lastZones = new HashMap<>();
    // Changes not written yet. They carry over when a decision is left out.
    private static final Map<String, String> newZones = new LinkedHashMap<>();
    private static final List<String> newLog = new ArrayList<>();

    static final class Decision {
        String kind;
        Player player;
        String before;
        long started;
        String why;       // The model's reason, when the model decided
        boolean fallback; // The model should have decided, but Forge's AI had to
        boolean helped;   // the play is the model's, but Forge's AI chose its targets, modes or X
        boolean failed;   // the play could not be completed and was taken back
        String targets;   // of the model's play, noted when it chose them
        final Map<String, String> considered = new LinkedHashMap<>();
    }

    private Recorder() { }

    /** Record the first real game of this process, not the copies the AI makes to look ahead. */
    static synchronized boolean wants(Game g) {
        if (FILE == null || g.isSimulationCopy()) {
            return false;
        }
        if (game == null) {
            game = g;
            Runtime.getRuntime().addShutdownHook(new Thread(Recorder::finish));
        }
        return game == g;
    }

    static synchronized Decision begin(String kind, Player player) {
        if (broken) {
            return null;
        }
        try {
            if (out == null) {
                out = Files.newBufferedWriter(Path.of(FILE));
                writePlayers();
            }
            Decision d = new Decision();
            d.kind = kind;
            d.player = player;
            d.before = snapshot();
            d.started = System.nanoTime();
            d.fallback = fallbackNext;
            fallbackNext = false;
            open = d;
            return d;
        } catch (Exception e) {
            return fail(e);
        }
    }

    static synchronized void byModel(Decision d, String why, long started) {
        if (d != null) {
            d.why = why;
            d.started = started;
        }
    }

    static synchronized void markFallback(Decision d) {
        fallbackNext = false;
        if (d != null) {
            d.fallback = true;
        }
    }

    /** The next decision was meant for the model, but Forge's AI makes it. */
    static synchronized void nextIsFallback() {
        fallbackNext = true;
    }

    /** Called by the AI's thinking thread, which can outlive the decision it was started for. */
    static synchronized void considered(Player player, SpellAbility sa, String opinion) {
        Decision d = open;
        if (broken || d == null || d.player != player || !d.kind.equals("play")) {
            return;
        }
        try {
            String play = play(sa, "[]");
            d.considered.put(play, "[" + play + "," + quote(opinion) + "]");
        } catch (Exception e) {
            fail(e);
        }
    }

    static synchronized void targets(Decision d, SpellAbility root) {
        if (broken || d == null) {
            return;
        }
        try {
            d.targets = targets(root);
        } catch (Exception e) {
            fail(e);
        }
    }

    /** Leave a decision out, for example a question the model already answered. */
    static synchronized void discard(Decision d) {
        if (open == d) {
            open = null;
        }
    }

    static synchronized void endPlay(Decision d, List<SpellAbility> chosen) {
        boolean passed = chosen == null || chosen.isEmpty();
        // Forge also passes when the AI runs out of thinking time.
        boolean outOfTime = d != null && passed && d.why == null
                && System.nanoTime() - d.started >= game.getAITimeout() * 980_000_000L;
        PhaseHandler ph = game.getPhaseHandler();
        boolean ownMain = d != null && ph.getPlayerTurn() == d.player && ph.getPhase() != null
                && ph.getPhase().isMain() && game.getStack().isEmpty();
        if (d != null && passed && d.considered.isEmpty() && !ownMain && !outOfTime && d.why == null) {
            open = null; // nothing to decide: leave it out
            return;
        }
        end(d, () -> {
            List<String> plays = new ArrayList<>();
            if (!passed) {
                for (SpellAbility sa : chosen) {
                    plays.add(play(sa, d.targets != null ? d.targets : targets(sa)));
                }
            }
            return "\"considered\":" + array(d.considered.values()) + ",\"chosen\":" + array(plays)
                    + (outOfTime ? ",\"outOfTime\":true" : "");
        });
    }

    static synchronized void endAttack(Decision d, Combat combat, int aggression) {
        end(d, () -> {
            List<String> able = new ArrayList<>();
            List<String> attacks = new ArrayList<>();
            for (Card c : d.player.getCardsIn(ZoneType.Battlefield)) {
                if (c.isCreature() && (combat.isAttacking(c) || CombatUtil.canAttack(c))) {
                    able.add(card(c));
                }
            }
            for (Card c : combat.getAttackers()) {
                attacks.add("[" + card(c) + "," + entity(combat.getDefenderByAttacker(c)) + "]");
            }
            return "\"able\":" + array(able) + ",\"attacks\":" + array(attacks) + ",\"aggression\":" + aggression;
        });
    }

    static synchronized void endBlock(Decision d, Combat combat) {
        end(d, () -> {
            List<String> incoming = new ArrayList<>();
            // The combat is shared: leave out attacks on, and blocks by, the other players.
            for (Card c : combat.getAttackers()) {
                if (combat.getDefenderPlayerByAttacker(c) != d.player) {
                    continue;
                }
                List<String> blockers = new ArrayList<>();
                for (Card b : combat.getBlockers(c)) {
                    if (b.getController() == d.player) {
                        blockers.add(card(b));
                    }
                }
                incoming.add("[" + card(c) + "," + entity(combat.getDefenderByAttacker(c)) + "," + array(blockers) + "]");
            }
            return "\"incoming\":" + array(incoming);
        });
    }

    static synchronized void endMulligan(Decision d, boolean keep) {
        end(d, () -> "\"keep\":" + keep);
    }

    private interface Body {
        String get() throws Exception;
    }

    private static void end(Decision d, Body body) {
        open = null;
        if (broken || d == null) {
            return;
        }
        try {
            long ms = (System.nanoTime() - d.started) / 1_000_000;
            String text = body.get(); // may write cards that are new
            line("{\"kind\":" + quote(d.kind) + ",\"player\":" + d.player.getId() + ",\"ms\":" + ms
                    + (d.why == null ? "" : ",\"by\":\"model\",\"why\":" + quote(d.why))
                    + (d.fallback ? ",\"fallback\":true" : "")
                    + (d.helped ? ",\"helped\":true" : "") + (d.failed ? ",\"failed\":true" : "")
                    + "," + d.before + changes() + "," + text + "}");
        } catch (Exception e) {
            fail(e);
        }
    }

    private static synchronized void finish() {
        if (out == null) {
            return;
        }
        try {
            if (!broken) {
                String state = snapshot();
                line("{\"kind\":\"end\"," + state + changes() + "}");
            }
            out.close();
        } catch (Exception e) {
            fail(e);
        }
    }

    private static Decision fail(Exception e) {
        broken = true;
        open = null;
        System.err.println("Recorder stopped: " + e);
        try {
            if (out != null) {
                out.flush();
            }
        } catch (IOException ignored) {
            // nothing more to do
        }
        return null;
    }

    // --- reading the game ----------------------------------------------------

    private static void writePlayers() throws IOException {
        List<String> players = new ArrayList<>();
        for (Player p : game.getRegisteredPlayers()) {
            List<String> commanders = new ArrayList<>();
            for (Card c : p.getCommanders()) {
                commanders.add(quote(c.getName()));
            }
            players.add("{\"id\":" + p.getId() + ",\"name\":" + quote(p.getName())
                    + ",\"model\":" + (Model.name(p) == null ? "null" : quote(Model.name(p)))
                    + ",\"commanders\":" + array(commanders) + "}");
        }
        line("{\"kind\":\"players\",\"players\":" + array(players) + "}");
    }

    private static String snapshot() throws IOException {
        PhaseHandler ph = game.getPhaseHandler();
        StringBuilder sb = new StringBuilder();
        sb.append("\"turn\":").append(ph.getTurn());
        sb.append(",\"active\":").append(ph.getPlayerTurn() == null ? -1 : ph.getPlayerTurn().getId());
        sb.append(",\"phase\":").append(quote(String.valueOf(ph.getPhase())));

        List<String> players = new ArrayList<>();
        for (Player p : game.getRegisteredPlayers()) {
            List<String> damage = new ArrayList<>();
            for (Map.Entry<Card, Integer> e : p.getCommanderDamage()) {
                damage.add("[" + quote(e.getKey().getName()) + "," + e.getValue() + "]");
            }
            players.add("[" + p.getId() + "," + p.getLife() + "," + p.getCardsIn(ZoneType.Library).size() + ","
                    + p.getPoisonCounters() + "," + (p.isInGame() ? 1 : 0) + "," + array(damage) + "]");
            for (ZoneType zone : ZONES) {
                List<String> cards = new ArrayList<>();
                for (Card c : p.getCardsIn(zone)) {
                    if (zone != ZoneType.Command || c.isCommander()) {
                        cards.add(zone == ZoneType.Battlefield ? permanent(c) : card(c));
                    }
                }
                String key = p.getId() + "-" + zone;
                String value = array(cards);
                if (!value.equals(lastZones.put(key, value))) {
                    newZones.put(key, value);
                }
            }
        }
        sb.append(",\"players\":").append(array(players));

        List<String> stack = new ArrayList<>();
        for (SpellAbilityStackInstance si : game.getStack()) {
            Player who = si.getActivatingPlayer();
            stack.add("[" + card(si.getSourceCard()) + "," + (who == null ? -1 : who.getId()) + ","
                    + quote(si.getStackDescription()) + "]");
        }
        sb.append(",\"stack\":").append(array(stack));

        // Forge lists the newest entry first. These happened since the previous decision.
        List<GameLogEntry> log = game.getGameLog().getLogEntries(null);
        for (int i = log.size() - logSeen - 1; i >= 0; i--) {
            GameLogEntry e = log.get(i);
            if (e.type() != GameLogEntryType.PHASE && e.type() != GameLogEntryType.MANA) {
                newLog.add("[" + quote(e.type().name()) + "," + quote(e.message()) + "]");
            }
        }
        logSeen = log.size();
        return sb.toString();
    }

    private static String changes() {
        List<String> zones = new ArrayList<>();
        newZones.forEach((key, value) -> zones.add(quote(key) + ":" + value));
        String text = ",\"zones\":{" + String.join(",", zones) + "},\"log\":" + array(newLog);
        newZones.clear();
        newLog.clear();
        return text;
    }

    /** [card, tapped, sick, power, toughness, damage, attached to, can make mana, counters] */
    private static String permanent(Card c) throws IOException {
        List<String> counters = new ArrayList<>();
        for (Multiset.Entry<CounterType> e : c.getCounters().entrySet()) {
            counters.add("[" + quote(e.getElement().getName()) + "," + e.getCount() + "]");
        }
        boolean creature = c.isCreature();
        return "[" + card(c) + "," + (c.isTapped() ? 1 : 0) + "," + (creature && c.hasSickness() ? 1 : 0) + ","
                + (creature ? c.getNetPower() : "null") + "," + (creature ? c.getNetToughness() : "null") + ","
                + c.getDamage() + "," + (c.getAttachedTo() == null ? "null" : card(c.getAttachedTo())) + ","
                + (c.getManaAbilities().isEmpty() ? 0 : 1) + "," + array(counters) + "]";
    }

    /**
     * A reference to the card as it looks now: its id, plus a number once it has shown another
     * name (a copy, or its other face). The card's text goes out before its first reference.
     */
    private static String card(Card c) throws IOException {
        List<String> names = faces.computeIfAbsent(c.getId(), id -> new ArrayList<>());
        int face = names.indexOf(c.getName());
        boolean isNew = face < 0;
        if (isNew) {
            face = names.size();
            names.add(c.getName());
        }
        String ref = quote(face == 0 ? String.valueOf(c.getId()) : c.getId() + "~" + face);
        if (isNew) {
            line("{\"kind\":\"card\",\"id\":" + ref + ",\"name\":" + quote(c.getName())
                    + ",\"cost\":" + quote(c.getManaCost() == null ? "" : c.getManaCost().toString())
                    + ",\"type\":" + quote(c.getType().toString()) + ",\"text\":" + quote(c.getOracleText())
                    + ",\"token\":" + c.isToken() + ",\"commander\":" + c.isCommander()
                    + ",\"owner\":" + (c.getOwner() == null ? -1 : c.getOwner().getId()) + "}");
        }
        return ref;
    }

    /** [card, kind of play, description, targets] */
    private static String play(SpellAbility sa, String targets) throws IOException {
        String kind = sa.isLandAbility() ? "land" : sa.isSpell() ? "spell" : "ability";
        String text = sa.getDescription();
        return "[" + card(sa.getHostCard()) + "," + quote(kind) + ","
                + quote(text != null && text.length() > 400 ? text.substring(0, 400) : text) + "," + targets + "]";
    }

    private static String targets(SpellAbility sa) throws IOException {
        List<String> targets = new ArrayList<>();
        for (SpellAbility a = sa; a != null; a = a.getSubAbility()) {
            if (a.usesTargeting() && a.getTargets() != null) {
                for (GameObject o : a.getTargets()) {
                    targets.add(o instanceof GameEntity ? entity((GameEntity) o) : quote(String.valueOf(o)));
                }
            }
        }
        return array(targets);
    }

    private static String entity(GameEntity e) throws IOException {
        if (e instanceof Player) {
            return "{\"player\":" + ((Player) e).getId() + "}";
        }
        return e instanceof Card ? "{\"card\":" + card((Card) e) + "}" : "null";
    }

    // --- JSON ----------------------------------------------------------------

    private static void line(String s) throws IOException {
        out.write(s);
        out.write('\n');
    }

    private static String array(Collection<String> items) {
        return "[" + String.join(",", items) + "]";
    }

    static String quote(String s) {
        if (s == null) {
            return "null";
        }
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < s.length(); i++) {
            char ch = s.charAt(i);
            if (ch == '"' || ch == '\\') {
                sb.append('\\').append(ch);
            } else if (ch < 0x20) {
                sb.append(String.format("\\u%04x", (int) ch));
            } else {
                sb.append(ch);
            }
        }
        return sb.append('"').toString();
    }
}
