// Part of mtg-gauntlet. Uses Forge, so GNU GPL v3 or later.
package forge.ai;

import java.util.ArrayList;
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
import forge.game.cost.Cost;
import forge.game.keyword.Keyword;
import forge.game.keyword.KeywordInterface;
import forge.game.mana.ManaCostBeingPaid;
import forge.game.phase.PhaseHandler;
import forge.game.player.Player;
import forge.game.spellability.SpellAbility;
import forge.game.spellability.SpellAbilityStackInstance;
import forge.game.zone.ZoneType;

/** The game in words, as one player sees it: no other hands, no libraries, no face-down cards. */
final class Table {
    private static final Keyword[] KEYWORDS = { Keyword.FLYING, Keyword.REACH, Keyword.FIRST_STRIKE,
        Keyword.DOUBLE_STRIKE, Keyword.DEATHTOUCH, Keyword.LIFELINK, Keyword.TRAMPLE, Keyword.MENACE, Keyword.VIGILANCE,
        Keyword.HASTE, Keyword.INDESTRUCTIBLE, Keyword.HEXPROOF, Keyword.WARD, Keyword.DEFENDER };

    private Table() { }

    static String describe(Player me) {
        Game game = me.getGame();
        PhaseHandler ph = game.getPhaseHandler();
        StringBuilder sb = new StringBuilder();
        sb.append("Turn ").append(ph.getTurn()).append(", ")
          .append(ph.getPlayerTurn() == null ? "before the game" : ph.getPlayerTurn() == me ? "your turn" : ph.getPlayerTurn().getName() + "'s turn")
          .append(", ").append(ph.getPhase() == null ? "opening hands" : ph.getPhase().nameForUi).append('\n');
        player(sb, me, true);
        for (Player p = game.getNextPlayerAfter(me); p != null && p != me; p = game.getNextPlayerAfter(p)) {
            player(sb, p, false);
        }
        for (SpellAbilityStackInstance si : game.getStack()) {
            sb.append("On the stack: ").append(si.getActivatingPlayer() == me ? "your " : si.getActivatingPlayer() + "'s ")
              .append(name(si.getSourceCard())).append(": ").append(si.getStackDescription()).append('\n');
        }
        return sb.toString();
    }

    private static void player(StringBuilder sb, Player p, boolean me) {
        sb.append(me ? "\nYOU (" + p.getName() + ")" : "\nOPPONENT " + p.getName()).append(": ").append(p.getLife()).append(" life, ")
          .append(p.getCardsIn(ZoneType.Hand).size()).append(" cards in hand, ")
          .append(p.getCardsIn(ZoneType.Library).size()).append(" in library");
        if (p.getPoisonCounters() > 0) {
            sb.append(", ").append(p.getPoisonCounters()).append(" poison");
        }
        for (Map.Entry<Card, Integer> e : p.getCommanderDamage()) {
            sb.append(", ").append(e.getValue()).append(" commander damage from ").append(e.getKey().getName());
        }
        sb.append('\n');
        if (me) {
            list(sb, "Hand", p.getCardsIn(ZoneType.Hand), true);
        }
        List<Card> lands = new ArrayList<>();
        Map<String, Integer> others = new LinkedHashMap<>();
        for (Card c : p.getCardsIn(ZoneType.Battlefield)) {
            if (c.isLand() && !c.isCreature() && !c.isFaceDown()) {
                lands.add(c);
            } else {
                others.merge(permanent(c), 1, Integer::sum);
            }
        }
        long untapped = lands.stream().filter(c -> !c.isTapped()).count();
        sb.append("  Lands: ").append(lands.size()).append(" (").append(untapped).append(" untapped)");
        if (me && !lands.isEmpty()) {
            sb.append(": ");
            Map<String, Integer> names = new LinkedHashMap<>();
            lands.forEach(c -> names.merge(name(c) + (c.isTapped() ? " (tapped)" : ""), 1, Integer::sum));
            sb.append(counted(names, ", "));
        }
        sb.append('\n');
        if (!others.isEmpty()) {
            sb.append("  Battlefield: ").append(counted(others, "; ")).append('\n');
        }
        List<String> commanders = new ArrayList<>();
        for (Card c : p.getCardsIn(ZoneType.Command)) {
            if (c.isCommander()) {
                int tax = 2 * p.getCommanderCast(c);
                commanders.add(name(c) + " " + c.getManaCost() + (tax > 0 ? " plus {" + tax + "} commander tax" : ""));
            }
        }
        if (!commanders.isEmpty()) {
            sb.append("  Command zone: ").append(String.join(", ", commanders)).append('\n');
        }
        list(sb, "Graveyard", p.getCardsIn(ZoneType.Graveyard), false);
        list(sb, "Exile", p.getCardsIn(ZoneType.Exile), false);
    }

    private static void list(StringBuilder sb, String title, Iterable<Card> cards, boolean cost) {
        Map<String, Integer> names = new LinkedHashMap<>();
        for (Card c : cards) {
            names.merge(name(c) + (cost && !c.isLand() ? " " + c.getManaCost() : ""), 1, Integer::sum);
        }
        if (!names.isEmpty()) {
            sb.append("  ").append(title).append(": ").append(counted(names, ", ")).append('\n');
        }
    }

    private static String counted(Map<String, Integer> names, String separator) {
        List<String> parts = new ArrayList<>();
        names.forEach((name, n) -> parts.add(n == 1 ? name : n + "x " + name));
        return String.join(separator, parts);
    }

    static String name(Card c) {
        return c.isFaceDown() ? "a face-down card" : c.getName();
    }

    static String permanent(Card c) {
        StringBuilder sb = new StringBuilder(name(c));
        if (c.isCreature()) {
            sb.append(' ').append(c.getNetPower()).append('/').append(c.getNetToughness());
        }
        List<String> notes = new ArrayList<>();
        if (c.isTapped()) {
            notes.add("tapped");
        }
        if (c.isCreature() && c.isSick()) {
            notes.add("summoning sick");
        }
        if (c.getDamage() > 0) {
            notes.add(c.getDamage() + " damage");
        }
        for (Multiset.Entry<CounterType> e : c.getCounters().entrySet()) {
            notes.add(e.getCount() + " " + e.getElement().getName() + " counters");
        }
        if (c.isCreature()) {
            for (Keyword k : KEYWORDS) {
                if (c.hasKeyword(k)) {
                    notes.add(k.toString().toLowerCase());
                }
            }
        }
        if (c.getAttachedTo() != null) {
            notes.add("on " + name(c.getAttachedTo()));
        }
        return notes.isEmpty() ? sb.toString() : sb.append(" (").append(String.join(", ", notes)).append(')').toString();
    }

    static String entity(GameEntity e, Player me) {
        if (e instanceof Player) {
            return e == me ? "you" : ((Player) e).getName() + " (" + ((Player) e).getLife() + " life)";
        }
        Card c = (Card) e;
        Player owner = c.getController();
        return (owner == me ? "your " : owner + "'s ") + permanent(c)
                + (c.isInPlay() ? "" : " in the " + c.getZone().getZoneType().name().toLowerCase());
    }

    static String play(SpellAbility sa) {
        Card c = sa.getHostCard();
        String text = String.valueOf(sa.getDescription()).replace("CARDNAME", c.getName())
                .replace("NICKNAME", c.getName().split(",")[0]).replace('\n', ' ');
        if (sa.isLandAbility()) {
            return "Play land: " + sa.getCardState().getName(); // the back of a two-faced land has its own name
        }
        if (sa.isSpell()) {
            String from = c.isInZone(ZoneType.Hand) || c.getZone() == null ? "" : " from " + c.getZone().getZoneType().name().toLowerCase();
            return "Cast " + sa.getCardState().getName() + from + cost(sa) + extraCost(c);
        }
        return "Use " + permanent(c) + ": " + (text.length() > 300 ? text.substring(0, 300) + "..." : text);
    }

    /** What a spell costs, and what it comes to now with commander tax, discounts and the like. */
    private static String cost(SpellAbility sa) {
        if (sa.getPayCosts() == null) {
            return "";
        }
        String cost = (sa.isKicked() ? " kicked" : "") + " for " + sa.getPayCosts().toSimpleString();
        if (!sa.getPayCosts().hasManaCost() || sa.costHasManaX()) {
            int tax = !sa.getHostCard().isInZone(ZoneType.Command) ? 0 : 2 * sa.getActivatingPlayer().getCommanderCast(sa.getHostCard());
            return tax > 0 ? cost + " plus {" + tax + "} commander tax" : cost;
        }
        try {
            String printed = new ManaCostBeingPaid(sa.getPayCosts().getTotalMana()).toString();
            String now = ComputerUtilMana.calculateManaCost(sa.getPayCosts(), sa, sa.getActivatingPlayer(), true, 0, false).toString();
            return now.equals(printed) ? cost : cost + " (the mana cost is " + (now.isEmpty() ? "{0}" : now) + " now)";
        } catch (RuntimeException e) { // a label is not worth losing the game over
            System.err.println("No current cost for " + sa + ": " + e);
            return cost;
        }
    }

    /** Costs that can be paid several times. The model is asked how often once it has picked the spell. */
    private static String extraCost(Card c) {
        for (KeywordInterface k : c.getKeywords()) {
            String[] parts = k.getOriginal().split(":");
            if (parts.length > 1 && List.of("Multikicker", "Replicate", "Squad").contains(parts[0])) {
                return ", plus " + new Cost(parts[1], false).toSimpleString() + " for each time you want to pay its "
                        + parts[0].toLowerCase() + "";
            }
        }
        return "";
    }

    static String targets(SpellAbility sa) {
        List<String> names = new ArrayList<>();
        for (SpellAbility a = sa; a != null; a = a.getSubAbility()) {
            if (a.usesTargeting()) {
                for (GameObject o : a.getTargets()) {
                    names.add(o instanceof GameEntity ? entity((GameEntity) o, sa.getActivatingPlayer()) : String.valueOf(o));
                }
            }
        }
        return names.isEmpty() ? "" : " targeting " + String.join(", ", names);
    }

    /** Name and rules text of every card this player can see and may need to read. */
    static Map<String, String> texts(Player me) {
        Map<String, String> texts = new LinkedHashMap<>();
        for (Player p : me.getGame().getPlayers()) {
            for (ZoneType z : new ZoneType[] { ZoneType.Hand, ZoneType.Battlefield, ZoneType.Command }) {
                if (z != ZoneType.Hand || p == me) {
                    p.getCardsIn(z).forEach(c -> text(texts, c));
                }
            }
        }
        for (SpellAbilityStackInstance si : me.getGame().getStack()) {
            text(texts, si.getSourceCard());
        }
        return texts;
    }

    private static void text(Map<String, String> texts, Card c) {
        if (!c.isFaceDown() && !c.isBasicLand() && !c.getName().isEmpty() && !c.getOracleText().isEmpty()) {
            texts.putIfAbsent(c.getName(), c.getType() + ". " + c.getOracleText().replace("\\n", " ").replace('\n', ' '));
        }
    }

    /** Log lines from number `seen` on, oldest first. Zone changes are left out: they can name hidden cards. */
    static List<String> log(Game game, int seen) {
        List<GameLogEntry> log = game.getGameLog().getLogEntries(null);
        List<String> lines = new ArrayList<>();
        for (int i = log.size() - seen - 1; i >= 0; i--) {
            GameLogEntryType t = log.get(i).type();
            if (t == GameLogEntryType.STACK_ADD || t == GameLogEntryType.LAND || t == GameLogEntryType.COMBAT
                    || t == GameLogEntryType.LIFE || t == GameLogEntryType.TURN || t == GameLogEntryType.GAME_OUTCOME) {
                String text = log.get(i).message();
                if (!text.contains("[AI did not cast") && !text.startsWith("AI cast of")) { // names a card still in hand
                    lines.add(text);
                }
            }
        }
        return lines;
    }
}
