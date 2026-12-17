//! The C# card pools in `GenerateAllCards()` order (GH #991), and the combat
//! generation pools a CO-OP fight draws from.
//!
//! C# builds every generation pool the same way: the pool's
//! `GenerateAllCards()` list, through `CardFactory.FilterForCombat` (no
//! Basic / Ancient / Event rarity, `CanBeGeneratedInCombat`) and
//! `FilterForPlayerCount` (`MultiplayerOnly` cards only when
//! `Players.Count > 1`). The single-player pools are hand-validated
//! elsewhere ([`crate::cards::colorless::helpers`]); a co-op fight needs the
//! same lists with the multiplayer-only cards in their places, because
//! `TakeRandom` / `NextItem` read a pool by position. [`combat_pool`] derives
//! both from the C# order, and its tests hold the single-player derivation
//! to the hand-validated pools.

use sts2_core::cards::CardId;
use sts2_core::potions::CharacterId;
use sts2_core::GameVersion;

use super::types::{CardRarity, CardSpec};

#[path = "pool_order_generated.rs"]
mod generated;

/// A C# card pool a combat generation draws from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Pool {
    Character(CharacterId),
    Colorless,
}

/// One decomp build's generated card pools (`pool_order_generated.rs`).
struct BuildPools {
    /// The decomp tree the lists come from (`sts2-wiki/decompiled/<tag>/`),
    /// read by the test that holds them to it.
    #[cfg_attr(not(test), allow(dead_code))]
    tag: &'static str,
    ironclad: &'static [CardId],
    silent: &'static [CardId],
    defect: &'static [CardId],
    necrobinder: &'static [CardId],
    regent: &'static [CardId],
    colorless: &'static [CardId],
    event: &'static [CardId],
    token: &'static [CardId],
    character_visual: &'static [CardId],
}

/// Every generated build, oldest first. `V0_113_0` plays v0.113.1.
const BUILDS: [BuildPools; 4] = {
    use generated as g;
    [
        BuildPools {
            tag: "v0.107.1",
            ironclad: g::IRONCLAD_V0107,
            silent: g::SILENT_V0107,
            defect: g::DEFECT_V0107,
            necrobinder: g::NECROBINDER_V0107,
            regent: g::REGENT_V0107,
            colorless: g::COLORLESS_V0107,
            event: g::EVENT_V0107,
            token: g::TOKEN_V0107,
            character_visual: g::CHARACTER_VISUAL_POOL_V0107,
        },
        BuildPools {
            tag: "v0.111.0",
            ironclad: g::IRONCLAD_V0111,
            silent: g::SILENT_V0111,
            defect: g::DEFECT_V0111,
            necrobinder: g::NECROBINDER_V0111,
            regent: g::REGENT_V0111,
            colorless: g::COLORLESS_V0111,
            event: g::EVENT_V0111,
            token: g::TOKEN_V0111,
            character_visual: g::CHARACTER_VISUAL_POOL_V0111,
        },
        BuildPools {
            tag: "v0.113.1",
            ironclad: g::IRONCLAD_V0113,
            silent: g::SILENT_V0113,
            defect: g::DEFECT_V0113,
            necrobinder: g::NECROBINDER_V0113,
            regent: g::REGENT_V0113,
            colorless: g::COLORLESS_V0113,
            event: g::EVENT_V0113,
            token: g::TOKEN_V0113,
            character_visual: g::CHARACTER_VISUAL_POOL_V0113,
        },
        BuildPools {
            tag: "v0.114.0",
            ironclad: g::IRONCLAD_V0114,
            silent: g::SILENT_V0114,
            defect: g::DEFECT_V0114,
            necrobinder: g::NECROBINDER_V0114,
            regent: g::REGENT_V0114,
            colorless: g::COLORLESS_V0114,
            event: g::EVENT_V0114,
            token: g::TOKEN_V0114,
            character_visual: g::CHARACTER_VISUAL_POOL_V0114,
        },
    ]
};

/// The generated pools game build `version` plays.
fn build_pools(version: GameVersion) -> &'static BuildPools {
    &BUILDS[match version {
        GameVersion::V0_107_1 => 0,
        GameVersion::V0_111_0 => 1,
        GameVersion::V0_113_0 => 2,
        // v0.115.0 changed no pool's cards (only the Fool pool's deck-entry colour).
        GameVersion::V0_114_0 | GameVersion::V0_115_0 => 3,
    }]
}

/// `pool`'s `GenerateAllCards()` list in game build `version`.
#[must_use]
pub fn generate_all_cards(pool: Pool, version: GameVersion) -> &'static [CardId] {
    let b = build_pools(version);
    match pool {
        Pool::Character(CharacterId::Ironclad) => b.ironclad,
        Pool::Character(CharacterId::Silent) => b.silent,
        Pool::Character(CharacterId::Defect) => b.defect,
        Pool::Character(CharacterId::Necrobinder) => b.necrobinder,
        Pool::Character(CharacterId::Regent) => b.regent,
        // The Fool exists only from v0.113.0 (`FoolCardPool.cs`); its lists
        // live with its cards and are pinned to the decomp there.
        Pool::Character(CharacterId::Fool) => super::fool_pool::generate_all_cards(version),
        Pool::Colorless => b.colorless,
    }
}

/// Whether `id` is in a C# card pool whose `IsColorless` is true: the
/// Colorless, Event and Token pools (`ColorlessCardPool.cs`,
/// `EventCardPool.cs`, `TokenCardPool.cs`). The fourth such pool,
/// `DeprecatedCardPool`, holds only `DeprecatedCard`, which has no
/// `CardId`. The character, Status, Curse and Quest pools are not
/// colorless.
///
/// One answer serves every build: each build only adds cards to these pools
/// (v0.111.0 Abundance and TheBall; v0.113.0 MyShinies, four event cards,
/// Amnesia, Joy and the tarot cards), which no older build's state
/// contains, and no card has moved between pools.
#[must_use]
pub fn in_colorless_pool(id: CardId) -> bool {
    BUILDS
        .iter()
        .any(|b| b.colorless.contains(&id) || b.event.contains(&id) || b.token.contains(&id))
}

/// Whether `id` overrides C# `VisualCardPool` with a pool whose
/// `IsColorless` is false (#1181): an Event card that wears a character's
/// color (`Caltrops.cs:17`, `HelloWorld.cs:12`, …). Generated from the
/// decomp with the pool lists; the same ten cards in every build.
#[must_use]
pub fn has_character_visual_pool(id: CardId) -> bool {
    BUILDS.iter().any(|b| b.character_visual.contains(&id))
}

/// `pool`'s combat generation list in game build `version`, for a fight of
/// one player (`multiplayer == false`) or more: `GenerateAllCards()` order
/// through `FilterForCombat` and `FilterForPlayerCount`, minus the cards an
/// unrevealed epoch locks (`GetUnlockedCards`). Built on every call — the
/// cached entry points are [`crate::cards::colorless::helpers`]'.
#[must_use]
pub fn combat_pool(pool: Pool, version: GameVersion, multiplayer: bool) -> Vec<CardSpec> {
    use crate::cards::colorless::helpers::{
        card_can_be_generated_in_combat_in, card_is_multiplayer_only,
    };
    generate_all_cards(pool, version)
        .iter()
        .filter_map(|&id| super::spec_index::spec_for_card_id(id))
        .map(|s| super::v0111::spec_for(s, version))
        .filter(|s| {
            !matches!(
                s.rarity,
                CardRarity::Basic | CardRarity::Ancient | CardRarity::Event
            ) && card_can_be_generated_in_combat_in(s.id, version)
                && super::v0111::can_be_generated_in_combat(s.id, version)
                && (multiplayer || !card_is_multiplayer_only(s.id))
                && !crate::unlocks::is_card_locked(s.id)
        })
        .collect()
}

/// Whether `state`'s fight has more than one player (C# `Players.Count > 1`,
/// `CardFactory.FilterForPlayerCount`): a dead teammate still counts.
#[must_use]
pub fn is_multiplayer(state: &sts2_core::CombatState) -> bool {
    !state.allies.is_empty()
}

/// [`combat_pool`] for a fight with teammates, cached per pool, build and
/// unlock set (a co-op fight generates cards as often as a solo one; the
/// single-player pools are cached the same way).
#[must_use]
pub fn coop_combat_pool(pool: Pool, version: GameVersion) -> &'static [CardSpec] {
    use std::collections::BTreeMap;
    use std::sync::RwLock;

    type Cache = RwLock<Option<(u64, BTreeMap<(u8, u8), &'static [CardSpec]>)>>;
    static CACHE: Cache = RwLock::new(None);

    let generation = crate::unlocks::locked_generation();
    let key = (
        match pool {
            Pool::Character(c) => c as u8,
            Pool::Colorless => u8::MAX,
        },
        // Keyed on the build itself: v0.113.0 and v0.114.0 pools differ.
        version as u8,
    );
    if let Some((gen, map)) = CACHE.read().expect("pool cache poisoned").as_ref() {
        if *gen == generation {
            if let Some(slice) = map.get(&key) {
                return slice;
            }
        }
    }
    let leaked: &'static [CardSpec] =
        Box::leak(combat_pool(pool, version, true).into_boxed_slice());
    let mut guard = CACHE.write().expect("pool cache poisoned");
    match guard.as_mut() {
        Some((gen, map)) if *gen == generation => {
            map.insert(key, leaked);
        }
        _ => *guard = Some((generation, BTreeMap::from([(key, leaked)]))),
    }
    leaked
}

#[cfg(test)]
mod tests {
    use super::*;

    const CHARACTERS: [CharacterId; 5] = [
        CharacterId::Ironclad,
        CharacterId::Silent,
        CharacterId::Defect,
        CharacterId::Necrobinder,
        CharacterId::Regent,
    ];
    const VERSIONS: [GameVersion; 4] = [
        GameVersion::V0_107_1,
        GameVersion::V0_111_0,
        GameVersion::V0_113_0,
        GameVersion::V0_114_0,
    ];

    fn ids(pool: &[CardSpec]) -> Vec<CardId> {
        pool.iter().map(|s| s.id).collect()
    }

    /// The single-player derivation IS the hand-validated pool, card for
    /// card and in order, for every character and build — so the co-op one,
    /// the same derivation with the multiplayer-only cards kept, is C#'s.
    #[test]
    fn the_single_player_derivation_is_the_validated_pool() {
        use crate::cards::colorless::helpers::combat_generatable_pool_in;
        for version in VERSIONS {
            for character in CHARACTERS {
                assert_eq!(
                    ids(&combat_pool(Pool::Character(character), version, false)),
                    ids(combat_generatable_pool_in(character, version)),
                    "{character:?} {version:?}"
                );
            }
        }
    }

    #[test]
    fn the_single_player_colorless_derivation_is_the_validated_pool() {
        for version in VERSIONS {
            let validated =
                crate::cards::colorless::helpers::colorless_combat_generatable_ids_in(version);
            assert_eq!(
                ids(&combat_pool(Pool::Colorless, version, false)),
                validated.as_slice(),
                "{version:?}"
            );
        }
    }

    /// Every generated list is its decomp's `GenerateAllCards()`, in order:
    /// fails when a decomp tree changes and `scripts/gen_card_pool_order.py`
    /// has not been rerun. A `CardId` is the C# class name, or that name +
    /// `Card` / `Status`.
    #[test]
    fn generated_pools_match_the_decomp() {
        for b in &BUILDS {
            for (name, ours) in [
                ("Ironclad", b.ironclad),
                ("Silent", b.silent),
                ("Defect", b.defect),
                ("Necrobinder", b.necrobinder),
                ("Regent", b.regent),
                ("Colorless", b.colorless),
                ("Event", b.event),
                ("Token", b.token),
            ] {
                let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(format!(
                    "../../../sts2-wiki/decompiled/{}/MegaCrit.Sts2.Core.Models.CardPools/{name}CardPool.cs",
                    b.tag
                ));
                // The public snapshot ships no decomp; nothing to compare there.
                let Ok(src) = std::fs::read_to_string(&path) else {
                    continue;
                };
                let body = &src[src.find("GenerateAllCards").expect("list")..];
                let body = &body[..body.find("};").expect("end")];
                let names: Vec<&str> = body
                    .split("ModelDb.Card<")
                    .skip(1)
                    .map(|c| &c[..c.find('>').expect("close")])
                    .collect();
                let ours: Vec<String> = ours
                    .iter()
                    .map(|id| {
                        let n = format!("{id:?}");
                        let class = [
                            n.as_str(),
                            n.trim_end_matches("Card"),
                            n.trim_end_matches("Status"),
                        ]
                        .into_iter()
                        .find(|c| names.contains(c))
                        .map(str::to_string);
                        class.unwrap_or(n)
                    })
                    .collect();
                assert_eq!(ours, names, "{} {name}CardPool", b.tag);
            }
        }
    }

    /// v0.113.0 put MyShinies right after MindBlast in the Colorless pool
    /// (`ColorlessCardPool.cs:62-63`); the generated list carries it.
    #[test]
    fn colorless_v0113_has_my_shinies_after_mind_blast() {
        for version in [GameVersion::V0_113_0, GameVersion::V0_114_0] {
            let pool = generate_all_cards(Pool::Colorless, version);
            let at = pool
                .iter()
                .position(|&id| id == CardId::MindBlast)
                .expect("in pool");
            assert_eq!(pool[at + 1], CardId::MyShinies, "{version:?}");
        }
        assert!(!generate_all_cards(Pool::Colorless, GameVersion::V0_111_0)
            .contains(&CardId::MyShinies));
    }

    /// [`combat_pool`] skips an id without a spec, which would silently
    /// shorten a pool: every card of every C# pool has one.
    #[test]
    fn every_pool_card_has_a_spec() {
        let pools = CHARACTERS
            .map(Pool::Character)
            .into_iter()
            .chain([Pool::Colorless]);
        for pool in pools {
            for version in VERSIONS {
                for &id in generate_all_cards(pool, version) {
                    assert!(
                        crate::cards::spec_index::spec_for_card_id(id).is_some(),
                        "{id:?} ({pool:?} {version:?}) has no spec"
                    );
                }
            }
        }
    }

    /// Co-op adds the multiplayer-only cards in their C# places: the
    /// colorless pool gains Believe in You between Beat Down and Bolas.
    #[test]
    fn a_coop_pool_keeps_the_multiplayer_only_cards_in_place() {
        let coop = ids(&combat_pool(Pool::Colorless, GameVersion::V0_111_0, true));
        let at = coop
            .iter()
            .position(|&c| c == CardId::BelieveInYou)
            .expect("in co-op");
        assert_eq!(coop[at - 1], CardId::BeatDown);
        assert_eq!(coop[at + 1], CardId::Bolas);
        let ironclad = ids(&combat_pool(
            Pool::Character(CharacterId::Ironclad),
            GameVersion::V0_111_0,
            true,
        ));
        assert!(ironclad.contains(&CardId::Blaze));
        assert!(ironclad.contains(&CardId::DemonicShield));
    }
}
