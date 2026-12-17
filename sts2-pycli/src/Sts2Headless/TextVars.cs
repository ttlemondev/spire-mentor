using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.RegularExpressions;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.Localization;
using MegaCrit.Sts2.Core.Localization.DynamicVars;
using MegaCrit.Sts2.Core.Models;

namespace Sts2Headless;

internal static class KeyedPayload
{
    /// <summary>
    /// Adds a field to the referee's and the keyed host's payload only. The
    /// default payload keeps its shape: it feeds measured pipelines.
    /// </summary>
    public static Dictionary<string, object?> Keyed(this Dictionary<string, object?> payload, string key, object? value)
    {
        if (Referee.Keyed && value != null) payload[key] = value;
        return payload;
    }
}

/// <summary>
/// The values the game substitutes into a text, as data (Spire Bench view
/// contract, part 1: no fact only in text).
///
/// The game fills a title or description from a template and the variables
/// on its <see cref="LocString"/>. A number is still a number there, but a
/// card, relic or rarity is already a localized word ("Kunai", "Rare"). This
/// turns each variable a template uses back into data:
///
/// * a number stays a JSON number, with its full value;
/// * a flag stays a JSON boolean;
/// * a model's title becomes <c>{"model": "RELIC.KUNAI"}</c>;
/// * an enum's word becomes <c>{"enum": "CardType", "value": "Power"}</c>;
/// * a variable on <see cref="FreeText"/> becomes <c>{"text": "..."}</c>:
///   flavour or a rendering detail, which holds no game fact;
/// * anything else becomes <c>{"unresolved": true}</c> and is recorded in
///   <see cref="Unresolved"/>, which the tests require to stay empty. A new
///   templated value therefore fails a test instead of living in text only.
/// </summary>
internal static class TextVars
{
    /// <summary>
    /// Variables that carry no game fact. Keyed by variable name; a value
    /// names why, for the reader of this list.
    /// </summary>
    internal static readonly Dictionary<string, string> FreeText = new()
    {
        // Rendering: the energy icon's colour prefix and the star sprite.
        ["energyPrefix"] = "icon",
        ["singleStarIcon"] = "icon",
    };

    /// <summary>
    /// The enum a word belongs to where the word alone does not say: "Rare"
    /// is a potion rarity in The Future of Potions' title and a card rarity
    /// in its description. Keyed by "<loc key>:<variable>".
    /// </summary>
    private static readonly Dictionary<string, string> EnumHints = new()
    {
        ["THE_FUTURE_OF_POTIONS.pages.INITIAL.options.POTION.title:Rarity"] = "PotionRarity",
        ["THE_FUTURE_OF_POTIONS.pages.INITIAL.options.POTION.description:Rarity"] = "CardRarity",
    };

    /// <summary>
    /// Variables a model's text reads that are not one of the model's own
    /// variables, with the view field that carries the same value. Keyed by
    /// "<kind>:<variable>".
    /// </summary>
    internal static readonly Dictionary<string, string> Twins = new()
    {
        // Cards (CardModel.GetDescriptionForPile adds these to the template).
        ["card:IfUpgraded"] = "upgraded",
        ["card:CardType"] = "type",
        ["card:TargetType"] = "target_type",
        ["card:InCombat"] = "decision: the card is in a combat pile",
        ["card:IsOstyAlive"] = "osty.alive",
        ["card:IsTargeting"] = "legal_actions: the target is the client's own choice",
        ["card:GainsBlock"] = "id: a property of the card itself",
        // Mad Science prints the rider Tinker Time gave it.
        ["card:HasRider"] = "tinker_time_rider",
        ["card:Sapping"] = "tinker_time_rider",
        ["card:Choking"] = "tinker_time_rider",
        ["card:Energized"] = "tinker_time_rider",
        ["card:Wisdom"] = "tinker_time_rider",
        ["card:Chaos"] = "tinker_time_rider",
        ["card:Expertise"] = "tinker_time_rider",
        ["card:Curious"] = "tinker_time_rider",
        ["card:Improvement"] = "tinker_time_rider",
        ["card:Violence"] = "tinker_time_rider",
        // Enchantments print on the card that carries them.
        ["enchantment:Amount"] = "enchantment_amount",
        ["enchantment:TargetType"] = "target_type",
        // Powers (PowerModel.HoverTips adds these).
        ["power:Amount"] = "amount",
        ["power:OnPlayer"] = "player_powers[] or enemies[].powers[]: the list the power is in",
        ["power:OwnerName"] = "name of the creature whose powers[] holds it",
        ["power:ApplierName"] = "player.name: the only player",
        ["power:IsMultiplayer"] = "always false: one player",
    };

    public static bool HasTwin(string kind, string name) =>
        FreeText.ContainsKey(name) || Twins.ContainsKey(kind + ":" + name);

    private static readonly object Gate = new();
    private static readonly SortedSet<string> UnresolvedSet = new();

    /// <summary>Variables no rule turned into data: "<loc key>:<variable>".</summary>
    public static string[] Unresolved()
    {
        lock (Gate) return UnresolvedSet.ToArray();
    }

    /// <summary>
    /// The names a SmartFormat template reads, at any nesting depth:
    /// <c>{Gold}</c>, <c>{Cards:plural:card|cards}</c>,
    /// <c>{IsMultiplayer:cond:...{Gold}...}</c>. An empty placeholder
    /// (<c>{}</c>, the value being formatted) names nothing.
    /// </summary>
    public static List<string> Placeholders(string? template)
    {
        var names = new List<string>();
        if (string.IsNullOrEmpty(template)) return names;
        for (int i = 0; i < template.Length; i++)
        {
            if (template[i] == '\\') { i++; continue; }
            if (template[i] != '{') continue;
            int start = i + 1, end = start;
            while (end < template.Length && (char.IsLetterOrDigit(template[end]) || template[end] is '_' or '-'))
                end++;
            if (end > start && end < template.Length && template[end] is '}' or ':' or '.' or ',')
            {
                string name = template[start..end];
                if (!names.Contains(name)) names.Add(name);
            }
        }
        return names;
    }

    /// <summary>
    /// The variables <paramref name="text"/>'s template uses, as data.
    /// Null when it uses none.
    /// </summary>
    /// <param name="carried">
    /// Models the text's owner points at (an event option's relic and hover
    /// tips). A title is matched against these first, so a name two models
    /// share resolves to the one on the screen.
    /// </param>
    public static Dictionary<string, object?>? Structured(LocString? text, IEnumerable<AbstractModel?>? carried = null)
    {
        if (text == null || text.IsEmpty) return null;
        string raw;
        try { raw = text.GetRawText(); }
        catch (Exception) { return null; }
        var names = Placeholders(raw);
        if (names.Count == 0) return null;
        var models = (carried ?? Array.Empty<AbstractModel?>()).Where(m => m != null).Select(m => m!).ToList();
        var result = new Dictionary<string, object?>();
        foreach (var name in names)
        {
            string site = text.LocEntryKey + ":" + name;
            object? value = null;
            bool known = text.Variables.TryGetValue(name, out var held) && held != null;
            if (FreeText.ContainsKey(name))
                value = new Dictionary<string, object?> { ["text"] = known ? Plain(held!.ToString() ?? "") : "" };
            else if (known)
                value = Convert(held!, site, models);
            if (value == null)
            {
                lock (Gate) UnresolvedSet.Add(site);
                value = new Dictionary<string, object?> { ["unresolved"] = true };
            }
            result[name] = value;
        }
        return result;
    }

    /// <summary>A number with its full value: an integer when it is one.</summary>
    public static object Number(decimal value) =>
        value == Math.Truncate(value) && Math.Abs(value) < long.MaxValue ? (long)value : value;

    /// <summary>
    /// A model variable as a payload sends it. The referee's view keeps the
    /// full value (Vulnerable's 1.5). The default payload keeps the integer
    /// it always sent: it feeds measured pipelines (parity fixtures, the PPO
    /// encoder), so changing it there is a separate decision.
    /// </summary>
    public static object Shown(decimal value) => Referee.Keyed ? Number(value) : (int)value;

    private static object? Convert(object held, string site, List<AbstractModel> models)
    {
        switch (held)
        {
            case StringVar text: return Word(text.StringValue, site, models);
            case BoolVar flag: return flag.BoolVal;
            case DynamicVar number: return Number(number.BaseValue);
            case bool flag: return flag;
            case string text: return Word(text, site, models);
            case decimal or int or long or float or double:
                return Number(System.Convert.ToDecimal(held));
            default: return null;
        }
    }

    private static object? Word(string shown, string site, List<AbstractModel> models)
    {
        string word = Plain(shown);
        if (word.Length == 0) return null;
        // Enums first when the site names one; otherwise a model's title wins.
        if (EnumHints.TryGetValue(site, out var hinted) && EnumWords.Value.TryGetValue(word, out var hintedHits))
        {
            var hit = hintedHits.FirstOrDefault(h => h.Enum == hinted);
            if (hit.Enum != null) return EnumValue(hit);
        }
        var carried = models.Where(m => TitleOf(m) == word).Select(m => m.Id.ToString()).Distinct().ToList();
        if (carried.Count == 1) return Model(carried[0]);
        if (Titles.Value.TryGetValue(word, out var ids) && ids.Count == 1) return Model(ids[0]);
        if (EnumWords.Value.TryGetValue(word, out var hits) && hits.Count == 1) return EnumValue(hits[0]);
        // A relic's whole description, quoted in the text (Tea Master).
        if (Descriptions.Value.TryGetValue(word, out var described) && described.Count == 1) return Model(described[0]);
        return null;
    }

    // Every relic's description as the game shows it, with the relic.
    private static readonly Lazy<Dictionary<string, List<string>>> Descriptions = new(() =>
    {
        var index = new Dictionary<string, List<string>>();
        foreach (var relic in AllModels().OfType<RelicModel>())
        {
            string text;
            try { text = Plain(relic.DynamicDescription.GetFormattedText()); }
            catch (Exception) { continue; }
            if (text.Length == 0) continue;
            if (!index.TryGetValue(text, out var ids)) index[text] = ids = new List<string>();
            ids.Add(relic.Id.ToString());
        }
        return index;
    });

    /// <summary>Every model the game registers.</summary>
    internal static IEnumerable<AbstractModel> AllModels()
    {
#if GAME_V0111
        return ModelDb.All;
#else
        // v0.107.1 has no ModelDb.All: the kinds a text can name or belong to.
        return ModelDb.AllCards.Cast<AbstractModel>()
            .Concat(ModelDb.AllRelics)
            .Concat(ModelDb.AllPotions)
            .Concat(ModelDb.AllPowers)
            .Concat(ModelDb.DebugEnchantments)
            .Concat(ModelDb.DebugAfflictions);
#endif
    }

    private static Dictionary<string, object?> Model(string id) => new() { ["model"] = id };

    private static Dictionary<string, object?> EnumValue((string Enum, string Member) hit) =>
        new() { ["enum"] = hit.Enum, ["value"] = hit.Member };

    private static readonly Regex Tags = new(@"\[/?[a-zA-Z_][a-zA-Z0-9_=#]*\]", RegexOptions.Compiled);

    private static string Plain(string text) => Tags.Replace(text ?? "", "").Trim();

    /// <summary>A model's name as the game shows it, or null if it has none.</summary>
    private static string? TitleOf(AbstractModel model)
    {
        try
        {
            object? title = model.GetType().GetProperty("Title")?.GetValue(model);
            return title switch
            {
                string s => Plain(s),
                LocString loc => Plain(loc.GetFormattedText()),
                _ => null,
            };
        }
        catch (Exception) { return null; }
    }

    // Every title a card, relic, potion, enchantment, power or affliction
    // has, with the models that carry it.
    private static readonly Lazy<Dictionary<string, List<string>>> Titles = new(() =>
    {
        var index = new Dictionary<string, List<string>>();
        foreach (var model in AllModels())
        {
            if (model is not (CardModel or RelicModel or PotionModel or EnchantmentModel or PowerModel or AfflictionModel))
                continue;
            string? title = TitleOf(model);
            if (string.IsNullOrEmpty(title)) continue;
            if (!index.TryGetValue(title, out var ids)) index[title] = ids = new List<string>();
            string id = model.Id.ToString();
            if (!ids.Contains(id)) ids.Add(id);
        }
        return index;
    });

    // The localized word of every member of the enums the game prints.
    private static readonly Lazy<Dictionary<string, List<(string Enum, string Member)>>> EnumWords = new(() =>
    {
        var index = new Dictionary<string, List<(string, string)>>();
        void Add<T>(Func<T, LocString> word) where T : struct, Enum
        {
            foreach (var member in Enum.GetValues<T>())
            {
                string? shown;
                try { shown = Plain(word(member).GetFormattedText()); }
                catch (Exception) { continue; }
                if (string.IsNullOrEmpty(shown)) continue;
                if (!index.TryGetValue(shown, out var hits)) index[shown] = hits = new List<(string, string)>();
                hits.Add((typeof(T).Name, member.ToString()));
            }
        }
        Add<CardType>(m => m.ToLocString());
        Add<CardRarity>(m => m.ToLocString());
        Add<PotionRarity>(m => m.ToLocString());
        return index;
    });
}
