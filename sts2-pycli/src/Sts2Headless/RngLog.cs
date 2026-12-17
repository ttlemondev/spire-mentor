using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Runtime.CompilerServices;
using HarmonyLib;
using MegaCrit.Sts2.Core.Random;

namespace Sts2Headless;

/// <summary>
/// Diagnostic: logs every Rng construction, restore and draw, with the game
/// call site, to <c>$STS2_RNG_LOG/&lt;pid&gt;.tsv</c>. Works with and without
/// keyed dice (postfixes run after RefereeRng's skipping prefixes), so the two
/// can be diffed call site by call site (GH #2125). Off unless the variable
/// is set. Never run it for scored episodes.
///
/// Lines (tab-separated):
///   R seed keyed                       a start_run
///   C obj label site                   Rng(ulong) built
///   S obj counter site                 Rng(SerializableRng) / LoadFromSerializable
///   D obj counter method args result site
/// </summary>
internal static class RngLog
{
    public static readonly string? Dir = Environment.GetEnvironmentVariable("STS2_RNG_LOG");
    public static bool On => Dir != null;

    private static readonly object Gate = new();
    private static StreamWriter? _out;
    private static readonly ConditionalWeakTable<Rng, object> Ids = new();
    private static long _next;

#if GAME_V0111
    private static readonly AccessTools.FieldRef<Rng, int> CounterRef =
        AccessTools.FieldRefAccess<Rng, int>("_counter");

    public static void Install()
    {
        if (!On) return;
        Directory.CreateDirectory(Dir!);
        _out = new StreamWriter(Path.Combine(Dir!, $"{Environment.ProcessId}.tsv"), append: true);
        var h = new Harmony("sts2headless.rnglog");
        var rng = typeof(Rng);
        var self = typeof(RngLog);
        HarmonyMethod P(string n) => new(self.GetMethod(n, AccessTools.all)) { priority = Priority.Last };

        h.Patch(rng.GetConstructor(new[] { typeof(ulong) }), postfix: P(nameof(CtorPost)));
        var saved = Array.Find(rng.GetConstructors(), c =>
            c.GetParameters() is [var only] && only.ParameterType.Name == "SerializableRng")!;
        h.Patch(saved, postfix: P(nameof(RestorePost)));
        h.Patch(AccessTools.Method(rng, "LoadFromSerializable"), postfix: P(nameof(RestorePost)));

        void D(string m, Type[] sig, string post) => h.Patch(rng.GetMethod(m, sig), postfix: P(post));
        D("NextUnsignedLong", Type.EmptyTypes, nameof(PostU64));
        D("NextUnsignedLong", new[] { typeof(ulong), typeof(ulong) }, nameof(PostU64));
        D("NextBool", Type.EmptyTypes, nameof(PostBool));
        D("NextInt", new[] { typeof(int) }, nameof(PostInt));
        D("NextInt", new[] { typeof(int), typeof(int) }, nameof(PostInt));
        D("NextUnsignedInt", new[] { typeof(uint), typeof(uint) }, nameof(PostU32));
        D("NextFloat", new[] { typeof(float), typeof(float) }, nameof(PostFloat));
        D("NextDouble", Type.EmptyTypes, nameof(PostDouble));
        D("NextDouble", new[] { typeof(double), typeof(double) }, nameof(PostDouble));
    }

    private static long Id(Rng r)
    {
        lock (Gate)
        {
            if (Ids.TryGetValue(r, out var o)) return (long)o;
            var id = ++_next;
            Ids.Add(r, id);
            return id;
        }
    }

    private static void W(string line)
    {
        lock (Gate) _out?.WriteLine(line);
    }

    public static void Flush()
    {
        lock (Gate) _out?.Flush();
    }

    public static void Mark(string? seed, bool keyed)
    {
        if (!On) return;
        W($"R\t{seed}\t{(keyed ? 1 : 0)}");
    }

    private static void CtorPost(Rng __instance, ulong seed) =>
        W($"C\t{Id(__instance)}\t{seed:x}\t{Site()}");

    private static void RestorePost(Rng __instance) =>
        W($"S\t{Id(__instance)}\t{CounterRef(__instance)}\t{Site()}");

    private static void Draw(Rng r, MethodBase m, object[] args, string result)
    {
        var a = string.Join(",", Array.ConvertAll(args, x => Convert.ToString(x, CultureInfo.InvariantCulture)));
        var obj = ReferenceEquals(r, Rng.Chaotic) ? -1 : Id(r);
        W($"D\t{obj}\t{CounterRef(r)}\t{m.Name}\t{a}\t{result}\t{Site()}");
    }

    private static void PostU64(Rng __instance, MethodBase __originalMethod, object[] __args, ulong __result) =>
        Draw(__instance, __originalMethod, __args, __result.ToString(CultureInfo.InvariantCulture));
    private static void PostBool(Rng __instance, MethodBase __originalMethod, object[] __args, bool __result) =>
        Draw(__instance, __originalMethod, __args, __result ? "1" : "0");
    private static void PostInt(Rng __instance, MethodBase __originalMethod, object[] __args, int __result) =>
        Draw(__instance, __originalMethod, __args, __result.ToString(CultureInfo.InvariantCulture));
    private static void PostU32(Rng __instance, MethodBase __originalMethod, object[] __args, uint __result) =>
        Draw(__instance, __originalMethod, __args, __result.ToString(CultureInfo.InvariantCulture));
    private static void PostFloat(Rng __instance, MethodBase __originalMethod, object[] __args, float __result) =>
        Draw(__instance, __originalMethod, __args, __result.ToString("R", CultureInfo.InvariantCulture));
    private static void PostDouble(Rng __instance, MethodBase __originalMethod, object[] __args, double __result) =>
        Draw(__instance, __originalMethod, __args, __result.ToString("R", CultureInfo.InvariantCulture));

    /// <summary>The first three frames outside Rng, Harmony and the BCL.</summary>
    private static string Site()
    {
        var frames = new StackTrace(2, false).GetFrames();
        var parts = new System.Collections.Generic.List<string>(3);
        foreach (var f in frames)
        {
            var m = f.GetMethod();
            var t = m?.DeclaringType;
            if (m == null || t == null) continue;
            var ns = t.Namespace ?? "";
            if (t == typeof(Rng) || t == typeof(RngLog) || t == typeof(RefereeRng)) continue;
            if (ns.StartsWith("System") || ns.StartsWith("HarmonyLib") || ns.StartsWith("MonoMod")) continue;
            var name = m.Name;
            // Compiler-generated: <Method>d__N.MoveNext, <>c.<Method>b__N_M.
            if (t.Name.StartsWith('<') && t.DeclaringType != null)
            {
                var close = t.Name.IndexOf('>');
                if (close > 1) name = t.Name[1..close];
                t = t.DeclaringType;
            }
            if (name.StartsWith('<'))
            {
                var close = name.IndexOf('>');
                if (close > 1) name = name[1..close] + "~";
            }
            var s = $"{t.Name}.{name}";
            if (parts.Count == 0 || parts[^1] != s) parts.Add(s);
            if (parts.Count == 3) break;
        }
        return string.Join("<", parts);
    }
#else
    public static void Install() { }
    public static void Flush() { }
    public static void Mark(string? seed, bool keyed) { }
#endif
}
