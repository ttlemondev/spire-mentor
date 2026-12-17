//! Every card's `CardType`, rarity and energy cost, in every game build the
//! engine plays, are the decomp's: what its C# constructor passes to
//! `CardModel` (`base(cost, CardType.X, CardRarity.Y, target)`).
//!
//! The type gates more than the card's own pile routing: an affliction's
//! `CanAfflictCardType` (Tainted is Skill-only), `Hook`s that filter on
//! Attacks / Skills / Powers, and the legality of a Power play. A card whose
//! type changed in a build (v0.111.0 Outbreak: Power -> Skill) has to read
//! the build's type through [`sts2_content::cards::v0111::spec_for`]. The
//! rarity decides which reward, shop and combat-generation pools a card can
//! be drawn into, so a missed per-build rarity change moves RNG draws.
//!
//! Reads the sibling `sts2-wiki` checkout's per-build decomp (or
//! `STS2_DECOMP_ROOT`, the directory holding `v0.107.1/`, `v0.111.0/`, …) and
//! skips a build whose tree is absent.

use std::path::{Path, PathBuf};

use sts2_content::cards::spec_index::spec_for_card_id;
use sts2_content::cards::types::CardRarity;
use sts2_content::cards::v0111::spec_for;
use sts2_content::names::card_id_from_str;
use sts2_core::cards::{CardId, CardType};
use sts2_core::GameVersion;

fn decomp_root() -> PathBuf {
    std::env::var_os("STS2_DECOMP_ROOT").map_or_else(
        || PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../sts2-wiki/decompiled"),
        PathBuf::from,
    )
}

/// A card class's constructor arguments: `base(cost, CardType.X,
/// CardRarity.Y, ...)`. `cost` is `None` when it is not an integer literal,
/// and -1 for an X-cost card.
struct DecompCard {
    class: String,
    cost: Option<i8>,
    card_type: CardType,
    rarity: CardRarity,
}

/// Every card class in `dir` whose constructor names its type and rarity.
fn decomp_cards(dir: &Path) -> Vec<DecompCard> {
    let mut out = Vec::new();
    for entry in std::fs::read_dir(dir).expect("decomp dir").flatten() {
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("cs") {
            continue;
        }
        let class = path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or_default()
            .to_owned();
        let src = std::fs::read_to_string(&path).expect("read .cs");
        let Some(at) = src.find(": base(") else {
            continue;
        };
        let args = &src[at + 7..];
        let args = &args[..args.find(')').unwrap_or(args.len())];
        let ident = |prefix: &str| -> Option<String> {
            let i = args.find(prefix)?;
            Some(
                args[i + prefix.len()..]
                    .chars()
                    .take_while(char::is_ascii_alphabetic)
                    .collect(),
            )
        };
        let (Some(ty), Some(rarity)) = (ident("CardType."), ident("CardRarity.")) else {
            continue;
        };
        let card_type = match ty.as_str() {
            "Attack" => CardType::Attack,
            "Skill" => CardType::Skill,
            "Power" => CardType::Power,
            "Curse" => CardType::Curse,
            "Status" => CardType::Status,
            "Quest" => CardType::Quest,
            other => panic!("{class}: unknown CardType.{other}"),
        };
        let rarity = match rarity.as_str() {
            "Basic" => CardRarity::Basic,
            "Common" => CardRarity::Common,
            "Uncommon" => CardRarity::Uncommon,
            "Rare" => CardRarity::Rare,
            "Ancient" => CardRarity::Ancient,
            "Status" => CardRarity::Status,
            "Curse" => CardRarity::Curse,
            "Event" => CardRarity::Event,
            "Token" => CardRarity::Token,
            "Quest" => CardRarity::Quest,
            other => panic!("{class}: unknown CardRarity.{other}"),
        };
        // An X-cost card passes 0 and overrides `HasEnergyCostX`; the spec
        // spells X as -1.
        let cost = if src.contains("HasEnergyCostX => true") {
            Some(-1)
        } else {
            args.split(',').next().and_then(|c| c.trim().parse().ok())
        };
        out.push(DecompCard {
            class,
            cost,
            card_type,
            rarity,
        });
    }
    out.sort_by(|a, b| a.class.cmp(&b.class));
    out
}

#[test]
fn card_types_rarities_and_costs_match_the_decomp_in_every_build() {
    let builds = [
        ("v0.107.1", GameVersion::V0_107_1),
        ("v0.111.0", GameVersion::V0_111_0),
        // `V0_113_0` plays v0.113.1, which replaced v0.113.0 on Steam.
        ("v0.113.1", GameVersion::V0_113_0),
        ("v0.114.0", GameVersion::V0_114_0),
        ("v0.115.0", GameVersion::V0_115_0),
    ];
    let mut checked_any = false;
    let mut mismatches = Vec::new();
    for (dir, version) in builds {
        let cards = decomp_root()
            .join(dir)
            .join("MegaCrit.Sts2.Core.Models.Cards");
        if !cards.is_dir() {
            eprintln!("skipping {dir}: no decompiled cards at {}", cards.display());
            continue;
        }
        let cards = decomp_cards(&cards);
        assert!(cards.len() > 400, "{dir}: only {} cards", cards.len());
        checked_any = true;
        let mut matched = 0;
        for decomp in &cards {
            let class = &decomp.class;
            let Some(id) = card_id_from_str(class) else {
                continue;
            };
            // MadScience's type is per instance (`TinkerTimeType`); the spec
            // holds its default-constructed Attack build.
            if id == CardId::MadScience {
                continue;
            }
            let Some(spec) = spec_for_card_id(id) else {
                continue;
            };
            matched += 1;
            let ours = spec_for(spec, version);
            if ours.card_type != decomp.card_type {
                mismatches.push(format!(
                    "{dir} {class}: type ours {:?}, decomp {:?}",
                    ours.card_type, decomp.card_type
                ));
            }
            if ours.rarity != decomp.rarity {
                mismatches.push(format!(
                    "{dir} {class}: rarity ours {:?}, decomp {:?}",
                    ours.rarity, decomp.rarity
                ));
            }
            if decomp.cost.is_some_and(|c| c != ours.cost) {
                mismatches.push(format!(
                    "{dir} {class}: cost ours {}, decomp {:?}",
                    ours.cost, decomp.cost
                ));
            }
        }
        assert!(matched > 400, "{dir}: only {matched} cards resolved");
    }
    if !checked_any {
        eprintln!("skipping: no decompiled cards (set STS2_DECOMP_ROOT)");
        return;
    }
    assert!(
        mismatches.is_empty(),
        "card types drifted:\n{}",
        mismatches.join("\n")
    );
}
