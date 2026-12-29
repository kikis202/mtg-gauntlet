/*
 * Based on forge.ai.AiAbilityDecision from Forge 2.0.16 (https://github.com/Card-Forge/forge),
 * Copyright (C) Forge Team, GNU GPL v3 or later. Changed for mtg-gauntlet: remembers the last
 * decision asked about on each thread. Forge turns it into a plain yes or no right afterwards,
 * which would lose the reason. The answers themselves are unchanged.
 */
package forge.ai;

import forge.game.card.CardUtil;
import forge.game.phase.PhaseHandler;
import forge.game.phase.PhaseType;
import forge.game.player.Player;
import forge.game.spellability.SpellAbility;

public record AiAbilityDecision(int rating, AiPlayDecision decision) {
    private static int MIN_RATING = 30;
    static final ThreadLocal<AiAbilityDecision> LAST = new ThreadLocal<>();

    public boolean willingToPlay() {
        LAST.set(this);
        return willingToPlay(null);
    }
    public boolean willingToPlay(SpellAbility sa) {
        if (!decision.willingToPlay()) {
            return false;
        }
        if (rating > MIN_RATING) {
            return true;
        }
        if (sa == null) {
            return false;
        }
        // passive turns don't win games
        int boosted = rating;
        Player ai = sa.getActivatingPlayer();
        // TODO turn into proactive AI profile preference
        int actionsThisTurn = CardUtil.getThisTurnActivated("Ability.YouCtrl", sa.getHostCard(), sa, ai).size()
                + CardUtil.getThisTurnCast("Spell.YouCtrl", sa.getHostCard(), sa, ai).size();
        if (actionsThisTurn == 0) {
            PhaseHandler ph = sa.getHostCard().getGame().getPhaseHandler();
            if (ph.isPlayerNextTurn(ai)) {
                // try not to waste open mana
                boosted += 10;
            } else if (ph.getPhase() == PhaseType.MAIN2 && SpellAbilityAi.isSorcerySpeed(sa, ai)) {
                boosted = 2;
            }
            if (ph.getPhase() == PhaseType.END_OF_TURN) {
                boosted = 5;
            }
        }
        return boosted > MIN_RATING;
    }
}
