// GameVersionFormat.cs -- the wire spelling of a game build ("v0.111.0").
//
// Deliberately free of game types so tests/unit can compile it on its own.

namespace SpireMentor;

internal static class GameVersionFormat
{
    /// <summary>
    /// The build the advisor assumes when the envelope carries no
    /// <c>game_version</c> (every mod before the field). PROTOCOL.md section 1.
    /// </summary>
    public const string Default = "v0.107.1";

    /// <summary>
    /// <c>ReleaseInfo.Version</c> (release_info.json <c>"version"</c>, e.g.
    /// <c>"v0.111.0"</c>) in the wire form: a lowercase <c>v</c> and three
    /// dot-separated integers without leading zeros, so <c>"0.111.0"</c>,
    /// <c>" V0.111.0 "</c> and <c>"v0.111.0"</c> all become <c>"v0.111.0"</c>.
    /// Null for null or blank input. Any other shape (a suffix, a fourth
    /// component) is passed through trimmed and <c>v</c>-prefixed rather than
    /// guessed at, so the advisor can name the exact build it refuses.
    /// </summary>
    public static string? Normalize(string? raw)
    {
        if (string.IsNullOrWhiteSpace(raw))
        {
            return null;
        }
        string v = raw.Trim();
        if (v[0] == 'v' || v[0] == 'V')
        {
            v = v.Substring(1);
        }
        string[] parts = v.Split('.');
        if (parts.Length == 3)
        {
            var nums = new long[3];
            bool ok = true;
            for (int i = 0; i < 3 && ok; i++)
            {
                ok = parts[i].Length > 0
                    && parts[i].Length <= 9
                    && parts[i].All(char.IsAsciiDigit)
                    && long.TryParse(parts[i], out nums[i]);
            }
            if (ok)
            {
                return $"v{nums[0]}.{nums[1]}.{nums[2]}";
            }
        }
        return "v" + v;
    }

    /// <summary>
    /// The build of <paramref name="builds"/> that plays
    /// <paramref name="version"/>: the newest one that is not above it. That
    /// is the build itself, the base build of a hotfix (<c>"v0.113.1"</c>
    /// plays on <c>"v0.113.0"</c>), and for a line none of the builds is on
    /// (a new beta the advisor has not ported) the newest build below it, so
    /// a game update never switches the mod off. Null when every build is
    /// newer than the version, or the version is not three numbers. Both
    /// sides are compared in wire form (<see cref="Normalize"/>). Twins:
    /// <c>sts2_client.live_game_build</c>, Rust <c>GameVersion::for_live_game</c>.
    /// </summary>
    public static string? EngineBuild(string? version, IEnumerable<string> builds)
    {
        string? wire = Normalize(version);
        if (wire == null || !TryParts(wire, out long major, out long minor, out long patch))
        {
            return null;
        }
        string? best = null;
        (long, long, long) bestParts = (-1, -1, -1);
        foreach (string b in builds)
        {
            string? bw = Normalize(b);
            if (bw != null && TryParts(bw, out long bMajor, out long bMinor, out long bPatch) &&
                (bMajor, bMinor, bPatch).CompareTo((major, minor, patch)) <= 0 &&
                (bMajor, bMinor, bPatch).CompareTo(bestParts) > 0)
            {
                best = bw;
                bestParts = (bMajor, bMinor, bPatch);
            }
        }
        return best;
    }

    /// <summary>
    /// Whether <paramref name="version"/> is <paramref name="build"/> or a
    /// later build (<c>AtLeast("v0.115.0", "v0.114.0")</c>). False when
    /// either is not three numbers.
    /// </summary>
    public static bool AtLeast(string? version, string build)
    {
        return EngineBuild(version, new[] { build }) != null;
    }

    /// <summary>The three numbers of a wire-form build (<c>"v0.113.1"</c>).</summary>
    private static bool TryParts(string wire, out long major, out long minor, out long patch)
    {
        major = minor = patch = 0;
        string[] parts = wire.Length > 1 && wire[0] == 'v' ? wire.Substring(1).Split('.') : Array.Empty<string>();
        return parts.Length == 3
            && parts.All(p => p.Length > 0 && p.Length <= 9 && p.All(char.IsAsciiDigit))
            && long.TryParse(parts[0], out major)
            && long.TryParse(parts[1], out minor)
            && long.TryParse(parts[2], out patch);
    }
}
