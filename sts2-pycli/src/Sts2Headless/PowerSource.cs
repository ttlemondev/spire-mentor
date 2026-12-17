using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Models.Powers;

namespace Sts2Headless;

/// <summary>
/// Which enemy put a power on a creature, as a player who watched the fight
/// knows it, and its way back into a fight (GH #2185).
///
/// A power keeps who applied it (<c>PowerModel.Applier</c>), and rules read
/// it: Hex, Constrict, Shrink and Magic Bomb leave when that enemy dies.
/// Dampen keeps a set of casters in private data instead and leaves when the
/// last of them dies; it also keeps the upgrade levels it took from the
/// player's cards, and gives them back when it leaves. With one enemy the
/// board says all of it. With several it does not.
///
/// The view names an enemy only while it is alive and on the board. A rule
/// asks whether the applier dies or is dead, so an applier that is gone and
/// no applier are the same to it.
/// </summary>
internal static class PowerSource
{
    private const BindingFlags AnyInstance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;

    /// <summary>A field of a power's private data (<c>PowerModel._internalData</c>).</summary>
    private static T? Own<T>(PowerModel power, string field) where T : class =>
        typeof(PowerModel).GetField("_internalData", AnyInstance)?.GetValue(power) is { } own
            ? own.GetType().GetField(field, AnyInstance)?.GetValue(own) as T
            : null;

    private static HashSet<Creature>? Casters(PowerModel power) =>
        power is DampenPower ? Own<HashSet<Creature>>(power, "casters") : null;

    private static Dictionary<CardModel, int>? Held(PowerModel power) =>
        power is DampenPower ? Own<Dictionary<CardModel, int>>(power, "downgradedCardsToOldUpgradeLevels") : null;

    /// <summary>A live enemy of the fight: one the view lists under <c>enemies</c>.</summary>
    public static bool OnBoard(Creature creature) =>
        creature.Side == CombatSide.Enemy && creature.IsAlive && creature.CombatId != null
        && creature.CombatState is { } state && state.Enemies.Contains(creature);

    /// <summary>
    /// Adds to a power's entry what the view says of its source:
    /// <c>applied_by</c>, the combat id of the enemy that applied it (not on
    /// a power an enemy gave itself), and <c>casters</c> for Dampen. The
    /// view's alone: a plain host's payload does not change.
    /// </summary>
    public static Dictionary<string, object?> Shown(Dictionary<string, object?> entry, PowerModel power)
    {
        if (!Referee.Keyed) return entry;
        try
        {
            if (power.Applier is { } by && by != power.Owner && OnBoard(by)) entry["applied_by"] = by.CombatId;
            if (Casters(power) is { } casters)
            {
                var ids = casters.Where(OnBoard).Select(c => c.CombatId!.Value).OrderBy(id => id).ToList();
                if (ids.Count > 0) entry["casters"] = ids;
            }
        }
        catch (Exception hostFault) { HostFaults.Swallowed(hostFault); }
        return entry;
    }

    /// <summary>The upgrade levels Dampen holds for a card of its owner, or null.</summary>
    public static int? Dampened(CardModel card)
    {
        if (!Referee.Keyed) return null;
        try
        {
            var power = card.Owner?.Creature?.GetPower<DampenPower>();
            return power != null && Held(power) is { } held && held.TryGetValue(card, out int levels) && levels > 0
                ? levels
                : null;
        }
        catch (Exception hostFault)
        {
            HostFaults.Swallowed(hostFault);
            return null;
        }
    }

    /// <summary>
    /// Sets who applied a power as its entry shows it. With no enemy shown:
    /// a buff its owner applied, what sits on an enemy the player applied,
    /// and a debuff on the player nobody who is still on the board.
    /// <paramref name="isNew"/>: the loader made the power; one the fight
    /// came with keeps its applier unless the view would show it otherwise.
    /// </summary>
    public static void LoadApplier(Creature owner, PowerModel power, JsonElement shown, bool isNew, List<string> rep)
    {
        var state = owner.CombatState;
        if (shown.TryGetProperty("applied_by", out var by) && by.ValueKind == JsonValueKind.Number)
        {
            uint id = by.GetUInt32();
            var enemy = state?.Enemies.FirstOrDefault(e => e.CombatId == id && e.IsAlive && e != owner);
            if (enemy == null) rep.Add($"power {power.Id.Entry}: enemy {id}, which applied it, is not on the board");
            power.Applier = enemy;
            return;
        }
        if (!isNew && !(power.Applier is { } now && now != owner && OnBoard(now))) return;
        power.Applier = power.Type == MegaCrit.Sts2.Core.Entities.Powers.PowerType.Buff ? owner
            : owner.Side == CombatSide.Enemy ? state?.Players.FirstOrDefault()?.Creature
            : null;
    }

    /// <summary>Sets Dampen's casters as its entry shows them.</summary>
    public static void LoadCasters(Creature owner, PowerModel power, JsonElement shown, List<string> rep)
    {
        if (Casters(power) is not { } casters) return;
        casters.Clear();
        if (!shown.TryGetProperty("casters", out var ids) || ids.ValueKind != JsonValueKind.Array) return;
        foreach (var x in ids.EnumerateArray())
        {
            uint id = x.GetUInt32();
            var enemy = owner.CombatState?.Enemies.FirstOrDefault(e => e.CombatId == id && e.IsAlive);
            if (enemy == null) rep.Add($"power {power.Id.Entry}: caster {id} is not on the board");
            else casters.Add(enemy);
        }
    }

    /// <summary>
    /// The counts a power keeps for the turn in private data and nowhere a
    /// player could not have counted them (GH #2176): the cards played since
    /// Void Form was applied (it stops giving free plays at its amount) and
    /// Hellraiser's auto-plays (it stops at nine). By the power's class: the
    /// name the view shows under <c>vars</c>, and the field.
    /// </summary>
    private static readonly Dictionary<string, (string Shown, string Field)> TurnCounts = new()
    {
        ["VoidFormPower"] = ("CardsPlayedThisTurn", "cardsPlayedThisTurn"),
        ["HellraiserPower"] = ("InfiniteAutoPlaysThisTurn", "infiniteAutoPlaysThisTurn"),
    };

    private static (object Own, FieldInfo Field)? TurnCountField(PowerModel power, string? shown)
    {
        if (!TurnCounts.TryGetValue(power.GetType().Name, out var count)) return null;
        if (shown != null && shown != count.Shown) return null;
        return typeof(PowerModel).GetField("_internalData", AnyInstance)?.GetValue(power) is { } own
               && own.GetType().GetField(count.Field, AnyInstance) is { } field && field.FieldType == typeof(int)
            ? (own, field)
            : null;
    }

    /// <summary>A power's count for the turn as the view shows it under <c>vars</c>, or null.</summary>
    public static (string Name, int Value)? TurnCount(PowerModel power) =>
        Referee.Keyed && TurnCountField(power, null) is { } at
            ? (TurnCounts[power.GetType().Name].Shown, (int)at.Field.GetValue(at.Own)!)
            : null;

    /// <summary>Sets a power's count for the turn from a shown var. False: the var is not one.</summary>
    public static bool LoadTurnCount(PowerModel power, string shown, int value)
    {
        if (TurnCountField(power, shown) is not { } at) return false;
        at.Field.SetValue(at.Own, value);
        return true;
    }

    /// <summary>Gives the player's Dampen the upgrade levels the view shows it holds.</summary>
    public static void LoadDampened(Creature player, List<(CardModel card, int levels)> shown, List<string> rep)
    {
        var power = player.GetPower<DampenPower>();
        var held = power == null ? null : Held(power);
        held?.Clear();
        if (shown.Count == 0) return;
        if (held == null)
        {
            rep.Add($"dampened: {shown.Count} cards, and no Dampen power on the player");
            return;
        }
        foreach (var (card, levels) in shown) held[card] = levels;
    }
}
