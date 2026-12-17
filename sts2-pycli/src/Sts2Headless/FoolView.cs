using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Combat.History.Entries;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
#if GAME_V0113
using MegaCrit.Sts2.Core.Entities.FoolArrows;
using MegaCrit.Sts2.Core.Models.Powers;
#endif

namespace Sts2Headless;

/// <summary>
/// The Fool's arrows and melody (v0.113.0 on), as a player sees them, and
/// their way back into a fight (GH #2177).
///
/// A player has arrow slots (<c>PlayerCombatState._arrows</c>): the Fool
/// starts with one, Quiver adds more, and any character gets one when a Shoot
/// card enters a pile. A slot's arrow is in the quiver (<c>Retrieved</c>) or
/// out of it (<c>Away</c>; on v0.113.0 also <c>Destroyed</c>). An arrow that
/// hit sits in the enemy's Impaled power, which keeps its arrows in the order
/// they landed and gives the first one back first. Both orders are rules: the
/// last slot that holds an arrow is the one shot next.
///
/// A melody card carries one to three notes (Wah, Cho, Ki). Cards and powers
/// ask the fight's history which notes were played this turn and how often,
/// so the view names this turn's melody plays, each by its notes.
/// </summary>
internal static class FoolView
{
    /// <summary>The words for a melody play: its notes, in the order Wah, Cho, Ki.</summary>
    public const string MelodyWords = "Wah Cho Ki WahCho WahKi ChoKi WahChoKi";

#if GAME_V0113
    private const BindingFlags Private = BindingFlags.NonPublic | BindingFlags.Instance;

    /// <summary>The slots in the order the player got them, or null for a player with none.</summary>
    public static List<Dictionary<string, object?>>? Slots(PlayerCombatState? pcs)
    {
        var arrows = pcs?.Arrows;
        if (arrows == null || arrows.Count == 0) return null;
        return arrows.Select((a, i) => new Dictionary<string, object?>
        {
            ["index"] = i,
            ["status"] = a.Status.ToString(),
        }).ToList();
    }

    /// <summary>The player's arrows stuck in an enemy, by slot, the one that leaves first at the front.</summary>
    public static List<int>? Stuck(Creature enemy, Player player)
    {
        var slots = player.PlayerCombatState?.Arrows;
        var power = Impaled(enemy, player);
        if (slots == null || power == null) return null;
        var stuck = power.Arrows.Select(a => IndexOf(slots, a)).ToList();
        return stuck.Count > 0 ? stuck : null;
    }

    private static int IndexOf(IReadOnlyList<ArrowSlot> slots, ArrowSlot slot)
    {
        for (int i = 0; i < slots.Count; i++) if (ReferenceEquals(slots[i], slot)) return i;
        return -1;
    }

    private static ImpaledPower? Impaled(Creature enemy, Player player) =>
        enemy.GetPowerInstances<ImpaledPower>().FirstOrDefault(p => p.Applier == player.Creature);

    /// <summary>A card's notes as one word ("WahKi"), or null for a card with none.</summary>
    public static string? Notes(CardModel card)
    {
        string notes = (card.Tags.Contains(CardTag.Wah) ? "Wah" : "")
                       + (card.Tags.Contains(CardTag.Cho) ? "Cho" : "")
                       + (card.Tags.Contains(CardTag.Ki) ? "Ki" : "");
        return notes.Length > 0 ? notes : null;
    }

    /// <summary>This turn's melody plays of a player, in the order they were played.</summary>
    public static List<string> MelodyPlays(Player player, CombatState state) =>
        CombatManager.Instance.History.CardPlaysStarted
            .Where(e => e.HappenedThisTurn(state) && e.CardPlay.Player == player)
            .Select(e => Notes(e.CardPlay.Card))
            .Where(n => n != null).Select(n => n!).ToList();

    /// <summary>
    /// Sets the slots and each enemy's arrows as the observation shows them.
    /// The slots are built anew and the powers hold those same objects: a
    /// dislodged arrow goes back by changing the slot the power holds.
    /// </summary>
    public static void Load(Player me, PlayerCombatState pcs, CombatState cs, JsonElement obs, List<string> rep)
    {
        if (typeof(PlayerCombatState).GetField("_arrows", Private)?.GetValue(pcs) is not List<ArrowSlot> slots)
        {
            rep.Add("arrows: no list of slots to write to");
            return;
        }
        slots.Clear();
        if (obs.TryGetProperty("arrows", out var shown) && shown.ValueKind == JsonValueKind.Array)
            foreach (var s in shown.EnumerateArray())
            {
                string word = s.TryGetProperty("status", out var w) ? w.GetString() ?? "" : "";
                if (!Enum.TryParse<ArrowStatus>(word, out var status))
                {
                    rep.Add($"arrows: no status '{word}' on this build");
                    status = ArrowStatus.Away;
                }
                slots.Add(new ArrowSlot(me) { Status = status });
            }

        if (!obs.TryGetProperty("enemies", out var enemies) || enemies.ValueKind != JsonValueKind.Array) return;
        var held = new HashSet<int>();
        foreach (var e in enemies.EnumerateArray())
        {
            uint id = e.GetProperty("combat_id").GetUInt32();
            var cr = cs.Enemies.FirstOrDefault(c => c.CombatId == id);
            if (cr == null) continue;
            var want = new List<ArrowSlot>();
            if (e.TryGetProperty("arrows", out var stuck) && stuck.ValueKind == JsonValueKind.Array)
                foreach (var k in stuck.EnumerateArray())
                {
                    int index = k.ValueKind == JsonValueKind.Number ? k.GetInt32() : -1;
                    if (index < 0 || index >= slots.Count || !held.Add(index))
                        rep.Add($"arrows: enemy {id} holds slot {index}, which is not a free slot of {slots.Count}");
                    else if (slots[index].Status != ArrowStatus.Away)
                        rep.Add($"arrows: enemy {id} holds slot {index}, which is {slots[index].Status}");
                    else want.Add(slots[index]);
                }
            var power = Impaled(cr, me);
            if (power == null)
            {
                if (want.Count > 0) rep.Add($"arrows: enemy {id} holds {want.Count} and has no Impaled power");
                continue;
            }
            object? data = typeof(PowerModel).GetField("_internalData", Private)?.GetValue(power);
            if (data?.GetType().GetField("arrowSources", BindingFlags.Public | Private)?.GetValue(data) is List<ArrowSlot> sources)
            {
                sources.Clear();
                sources.AddRange(want);
            }
            else rep.Add("arrows: the Impaled power has no list of arrows to write to");
            if (want.Count == 0) rep.Add($"arrows: enemy {id} has an Impaled power and no arrow");
        }
    }

    /// <summary>The melody plays an observation names for this turn.</summary>
    public static List<string> ShownMelodyPlays(JsonElement shownPlayer)
    {
        var plays = new List<string>();
        if (shownPlayer.TryGetProperty("melody_plays_this_turn", out var list) && list.ValueKind == JsonValueKind.Array)
            foreach (var p in list.EnumerateArray())
                if (p.ValueKind == JsonValueKind.String) plays.Add(p.GetString() ?? "");
        return plays;
    }
#else
    public static string? Notes(CardModel card) => null;

    public static List<string> ShownMelodyPlays(JsonElement shownPlayer) => new();
#endif
}
