//! v0.115.0, MegaCrit.Sts2.Core.Models.Cards/<card>.cs, constructors,
//! CanonicalVars and OnUpgrade. Values here are absolute, including upgrades.
//! Power amounts and calculated damage live in the respective play handlers.
use super::types::{CardKeywords as K, CardSpec, CardUpgradeDelta};
use sts2_core::cards::{CardId as C, CardType, TargetType};

fn damage(id: C) -> Option<(i32, i32)> {
    Some(match id {
        C::DeathMarch => (4, 6),
        C::BlightStrike => (9, 11),
        C::Sow => (12, 16),
        C::ArrowStab => (14, 17),
        C::EpicRetrieval => (16, 21),
        C::Timber => (22, 27),
        C::Coda => (45, 60),
        C::TwinShot => (8, 11),
        C::BlossomShot => (14, 18),
        C::TrickShot => (13, 15),
        C::Nail => (25, 30),
        C::HobblingShot => (12, 14),
        _ => return None,
    })
}

fn block(id: C) -> Option<(i32, i32)> {
    Some(match id {
        C::Growth => (9, 12),
        C::ChoChorus => (10, 14),
        C::HarmonicShield => (5, 7),
        _ => return None,
    })
}

pub(super) fn changed(id: C) -> bool {
    matches!(
        id,
        C::Fear
            | C::SteadyCadence
            | C::LockedIn
            | C::TuneCard
            | C::ViolentChordCard
            | C::YahCard
            | C::Optimism
            | C::SimpletonCard
    ) || damage(id).is_some()
        || block(id).is_some()
}

pub(super) fn spec(mut s: CardSpec) -> CardSpec {
    if let Some((base, _)) = damage(s.id) {
        s.base_damage = base;
    }
    if let Some((base, _)) = block(s.id) {
        s.base_block = base;
    }
    match s.id {
        C::Fear => {
            s.card_type = CardType::Skill;
            s.base_damage = 0;
        }
        C::SteadyCadence | C::LockedIn => {
            s.cost = 0;
            s.keywords = K::EXHAUST;
            if s.id == C::SteadyCadence {
                s.card_type = CardType::Skill;
                s.target_type = TargetType::Self_;
                s.base_damage = 0;
            }
        }
        C::Sow | C::TuneCard | C::ChoChorus => s.cost = 2,
        C::DeathMarch | C::ViolentChordCard => s.cost = 0,
        C::SimpletonCard => s.cost = 1,
        C::Optimism => s.keywords = K::NONE,
        _ => {}
    }
    s
}

/// Outer None inherits the older upgrade. Inner None clears it.
pub(super) fn upgrade(id: C) -> Option<Option<CardUpgradeDelta>> {
    if !changed(id) {
        return None;
    }
    let delta = CardUpgradeDelta {
        cost: (id == C::YahCard).then_some(0),
        base_damage: damage(id).map(|(_, up)| up),
        base_block: block(id).map(|(_, up)| up),
        keywords: matches!(id, C::LockedIn | C::SteadyCadence).then_some(K::NONE),
    };
    Some(
        (delta.cost.is_some()
            || delta.base_damage.is_some()
            || delta.base_block.is_some()
            || delta.keywords.is_some())
        .then_some(delta),
    )
}
