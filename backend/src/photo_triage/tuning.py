"""The quality weights and thresholds in force (plan §6.8): those saved from the
Quality page's Tune panel, or else the environment's (`QUALITY_WEIGHTS`,
`QUALITY_THRESHOLD`, `JUNK_THRESHOLD`), which are the defaults.

Everything that flags items or scores them against each other reads them here, with
`rules_in_force`, so a save takes effect for the queue, the item API and the
duplicate ranking at once. One set for the household (plan §10).
"""

import datetime as dt
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from photo_triage.db.models import QualitySettings
from photo_triage.flagging import QualityRules, quality_rules
from photo_triage.settings import Settings, check_weights

ROW_ID = 1


@dataclass(frozen=True)
class Saved:
    rules: QualityRules
    actor: str
    changed_at: dt.datetime


def saved(session: Session) -> Saved | None:
    """The values saved from the page, or None if none are."""
    row = session.get(QualitySettings, ROW_ID)
    if row is None:
        return None
    rules = QualityRules(
        weights=dict(check_weights(row.weights)),
        quality_threshold=row.quality_threshold,
        junk_threshold=row.junk_threshold,
    )
    return Saved(rules, row.actor, row.changed_at)


def rules_in_force(session: Session, settings: Settings) -> QualityRules:
    """The saved values, or the environment's."""
    found = saved(session)
    return quality_rules(settings) if found is None else found.rules


def save(session: Session, rules: QualityRules, actor: str, now: dt.datetime) -> None:
    """Save `rules` for everyone, in place of any saved before. Call it with checked
    values: weights from `check_weights`, thresholds from 0 to 1."""
    session.merge(
        QualitySettings(
            id=ROW_ID,
            weights=dict(rules.weights),
            quality_threshold=rules.quality_threshold,
            junk_threshold=rules.junk_threshold,
            actor=actor,
            changed_at=now,
        )
    )


def reset(session: Session) -> None:
    """Go back to the environment's values."""
    session.execute(sa.delete(QualitySettings).where(QualitySettings.id == ROW_ID))
