using System;
using System.Collections.Generic;
using System.Linq;
using MegaCrit.Sts2.Core.Models;

namespace Sts2Headless;

public partial class RunSimulator
{
    /// <summary>
    /// The view contract's gate over the models (part 1): for every card,
    /// relic, potion, power and enchantment, the variables its text
    /// templates read that the view carries neither as one of the model's
    /// own variables (<c>stats</c> / <c>vars</c>) nor as a field named in
    /// <see cref="TextVars.Twins"/>. The tests require the list to be empty.
    /// </summary>
    public Dictionary<string, object?> DumpTextVars()
    {
        var missing = new List<object?>();
        int checkedTexts = 0;
        void Check(string kind, AbstractModel model, string table, IEnumerable<string> suffixes, IEnumerable<string> own)
        {
            var have = new HashSet<string>(own, StringComparer.OrdinalIgnoreCase);
            foreach (var suffix in suffixes)
            {
                string key = model.Id.Entry + "." + suffix;
                string? template = _loc.En(table, key);
                if (template == null) continue;
                checkedTexts++;
                var lacking = TextVars.Placeholders(template)
                    .Where(name => !have.Contains(name) && !TextVars.HasTwin(kind, name))
                    .ToList();
                if (lacking.Count > 0)
                    missing.Add(new Dictionary<string, object?> { ["kind"] = kind, ["key"] = key, ["missing"] = lacking });
            }
        }
        static IEnumerable<string> Names(AbstractModel model)
        {
            try
            {
                var set = model.GetType().GetProperty("DynamicVars")?.GetValue(model)
                    as MegaCrit.Sts2.Core.Localization.DynamicVars.DynamicVarSet;
                return set?.Values.Select(v => v.Name).ToList() ?? new List<string>();
            }
            catch (Exception) { return new List<string>(); }
        }
        foreach (var model in TextVars.AllModels().OrderBy(m => m.Id.ToString(), StringComparer.Ordinal))
        {
            switch (model)
            {
                case CardModel: Check("card", model, "cards", new[] { "title", "description" }, Names(model)); break;
                case RelicModel: Check("relic", model, "relics", new[] { "title", "description", "eventDescription" }, Names(model)); break;
                case PotionModel: Check("potion", model, "potions", new[] { "title", "description" }, Names(model)); break;
                case PowerModel: Check("power", model, "powers", new[] { "title", "description", "smartDescription" }, Names(model)); break;
                case EnchantmentModel: Check("enchantment", model, "enchantments", new[] { "title", "description", "extraCardText" }, Names(model)); break;
            }
        }
        return new Dictionary<string, object?>
        {
            ["type"] = "text_vars",
            ["texts"] = checkedTexts,
            ["missing"] = missing,
        };
    }
}
