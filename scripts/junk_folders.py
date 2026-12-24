"""Folders of thumbnails, one per kind of flag, for judging the quality and junk
prompts and thresholds at a glance (#179). Dev only: the thumbnails are the real
library's, and stay on the dev machine.

    uv run --no-sync --project backend python scripts/junk_folders.py [--tally] [DIR]

Reads the dry run's database and derived thumbnails read-only
(~/.cache/photo-triage/dry-run) and writes a new folder for each run, named by its
time, in DIR (default ~/photo-triage-review), which must be outside the repo. It
deletes nothing: remove old runs by hand. Each item's junk is scored afresh from its stored
CLIP embedding, with `PROMPTS` as the code has them now, so a change to the
prompts shows without a re-score; and with the first ordinary prompt alone, "before"
the decoys, for comparison. For each junk kind, and for a poor composite:

    <kind>/flagged   scoring above the cutoff, the highest first (up to `SHOWN`)
    <kind>/near      a seeded sample scoring just under it (`NEAR` below)
    <kind>/dropped   junk above the cutoff before the decoys, under `NEAR` now:
                     real junk the decoys hid would show here
    poor/above       a seeded sample of composites from 0.5 to `ABOVE`, to place
                     the threshold higher than the near band reaches

`--only poor` (or a junk kind) writes just that folder's kind.

Each file is `NNN_score_id.jpg`. Drag the ones that are wrong (not that kind, or
for `dropped`, really junk after all) into a `wrong` folder beside them; `--tally`
then prints, for each folder of the newest run, how many there are and how many
are wrong: numbers only, for the PR.
"""

from __future__ import annotations

import argparse
import datetime as dt
import shutil
import sqlite3
import sys
from pathlib import Path

import numpy as np

from photo_triage.flagging import (
    BLANK_FRAME,
    BLANK_FRAME_BLUR_BELOW,
    Columns,
    QualityRules,
    judge_columns,
)
from photo_triage.ml import OnnxClip
from photo_triage.pipeline.embed import from_blob
from photo_triage.pipeline.junk import ORDINARY, PROMPTS, JunkDetector
from photo_triage.settings import Settings

DRY_RUN = Path.home() / ".cache/photo-triage/dry-run/data"
MODELS = Path.home() / ".cache/photo-triage/models"
DEFAULT_DIR = Path.home() / "photo-triage-review"
REPO = Path(__file__).resolve().parents[1]
SHOWN = 120
NEAR = 0.6
"""The bottom of the `near` band, and what `dropped` fell below."""
ABOVE = 0.65
"""The top of the `poor/above` band."""
SEED = 179


def score(clip: OnnxClip, vectors: np.ndarray, prompts, blur: np.ndarray):
    """Each item's likeliest junk kind and its counted score (a blank frame with
    edges counts 0, as `flagging.junk_scores` does)."""
    detector = JunkDetector.embed(clip, prompts)
    logits = detector.logit_scale * (vectors @ detector.vectors.astype(np.float64).T)
    p = np.exp(logits - logits.max(1, keepdims=True))
    p /= p.sum(1, keepdims=True)
    junk = [i for i, label in enumerate(detector.labels) if label != ORDINARY]
    best = np.array(junk)[p[:, junk].argmax(1)]
    labels = np.array([detector.labels[i] for i in best])
    scores = p[np.arange(len(p)), best]
    blank = (labels == BLANK_FRAME) & (blur >= BLANK_FRAME_BLUR_BELOW)
    return labels, np.where(blank, 0.0, scores)


def write(base: Path, only: set[str] | None) -> None:
    if base.resolve().is_relative_to(REPO):
        sys.exit(f"{base} is in the repo: the thumbnails must stay out of it")
    out = base / dt.datetime.now().strftime("run-%Y%m%d-%H%M%S")
    out.mkdir(parents=True)

    db = sqlite3.connect(f"file:{DRY_RUN / 'photo-triage.db'}?mode=ro", uri=True)
    rows = db.execute(
        "SELECT e.item_id, e.vector, q.blur, q.exposure, q.resolution, q.mean_brightness, "
        "q.aesthetic, i.damaged FROM embeddings e JOIN quality q ON q.item_id = e.item_id "
        "JOIN items i ON i.id = e.item_id WHERE i.status = 'active' AND e.model = 'ViT-B-32'"
    ).fetchall()
    ids = np.array([r[0] for r in rows])
    vectors = np.stack([from_blob(r[1]) for r in rows]).astype(np.float64)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)

    def column(i: int) -> np.ndarray:
        return np.array([np.nan if r[i] is None else r[i] for r in rows], dtype=float)

    blur = column(2)
    clip = OnnxClip(MODELS, "ViT-B-32", 4)
    labels, scores = score(clip, vectors, PROMPTS, blur)
    before_prompts = tuple(p for i, p in enumerate(PROMPTS) if p[0] != ORDINARY or i == 0)
    before_labels, before = score(clip, vectors, before_prompts, blur)

    settings = Settings.model_construct()  # no .env: the defaults
    cutoff = settings.junk_threshold
    rng = np.random.default_rng(SEED)
    thumbs = DRY_RUN / "derived/thumbnails/large"

    def fill(folder: Path, chosen: np.ndarray, values: np.ndarray) -> int:
        folder.mkdir(parents=True)
        for n, row in enumerate(chosen, 1):
            source = thumbs / f"{ids[row]}.jpg"
            if source.exists():
                shutil.copyfile(source, folder / f"{n:03d}_{values[row]:.2f}_{ids[row]}.jpg")
        return len(chosen)

    def top(mask: np.ndarray, values: np.ndarray) -> np.ndarray:
        rows_ = np.flatnonzero(mask)
        return rows_[np.argsort(-values[rows_])][:SHOWN]

    def some(mask: np.ndarray, values: np.ndarray) -> np.ndarray:
        rows_ = np.flatnonzero(mask)
        if len(rows_) > SHOWN:
            rows_ = rng.choice(rows_, SHOWN, replace=False)
        return rows_[np.argsort(-values[rows_])]

    for kind in sorted({label for label, _ in PROMPTS} - {ORDINARY}):
        if only is not None and kind not in only:
            continue
        mine = labels == kind
        n_flagged = fill(out / kind / "flagged", top(mine & (scores > cutoff), scores), scores)
        n_near = fill(
            out / kind / "near", some(mine & (scores > NEAR) & (scores <= cutoff), scores), scores
        )
        dropped = (before_labels == kind) & (before > cutoff) & (scores <= NEAR)
        n_dropped = fill(out / kind / "dropped", some(dropped, before), before)
        print(
            f"{kind:<16} flagged {n_flagged:>4} (of {int((mine & (scores > cutoff)).sum()):,}),"
            f" near {n_near:>4}, dropped {n_dropped:>4} (of {int(dropped.sum()):,})"
        )

    if only is not None and "poor" not in only:
        print(f"\nWritten to {out}. Drag the wrong ones into a `wrong` folder in each.")
        return
    columns = Columns(
        blur=blur,
        exposure=column(3),
        resolution=column(4),
        mean_brightness=column(5),
        aesthetic=column(6),
        junk_score=np.zeros(len(rows)),
        junk_label=[None] * len(rows),
        damaged=np.array([bool(r[7]) for r in rows]),
    )
    rules = QualityRules(dict(settings.quality_weights), settings.quality_threshold, 1.0)
    composite = judge_columns(columns, rules).composite
    poor = composite < settings.quality_threshold
    n_poor = fill(out / "poor" / "flagged", top(poor, -composite), composite)
    n_near = fill(
        out / "poor" / "near",
        some(~poor & (composite < 0.5), -composite),
        composite,
    )
    above = (composite >= 0.5) & (composite < ABOVE)
    n_above = fill(out / "poor" / "above", some(above, -composite), composite)
    print(
        f"{'poor':<16} flagged {n_poor:>4} (of {int(poor.sum()):,}), near {n_near:>4},"
        f" above {n_above:>4} (of {int(above.sum()):,})"
    )
    print(f"\nWritten to {out}. Drag the wrong ones into a `wrong` folder in each.")


def tally(base: Path) -> None:
    runs = sorted(base.glob("run-*"))
    if not runs:
        sys.exit(f"No runs in {base}")
    out = runs[-1]
    print(f"{out.name}")
    print(f"{'folder':<30} {'items':>6} {'wrong':>6} {'right %':>8}")
    for folder in sorted(p for p in out.glob("*/*") if p.is_dir() and p.name != "wrong"):
        wrong = folder / "wrong"
        n_wrong = len(list(wrong.glob("*.jpg"))) if wrong.exists() else 0
        n = len(list(folder.glob("*.jpg"))) + n_wrong
        if n:
            name = f"{folder.parent.name}/{folder.name}"
            print(f"{name:<30} {n:>6} {n_wrong:>6} {100 * (n - n_wrong) / n:>7.0f}%")


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("dir", nargs="?", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--tally", action="store_true", help="count the wrong ones, don't write")
    parser.add_argument("--only", action="append", metavar="KIND", help="just this kind's folders")
    args = parser.parse_args()
    if args.tally:
        tally(args.dir)
    else:
        write(args.dir, None if args.only is None else set(args.only))


if __name__ == "__main__":
    main()
