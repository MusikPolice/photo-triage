"""Folders of face crops, per band, for calibrating the face thresholds on the real
library (#211, plan §12 "Threshold calibration"). Dev only: the crops are the real
library's faces, and stay on the dev machine.

    uv run --no-sync --project backend python scripts/face_folders.py [options] [DIR]

Reads the dry run's database read-only (~/.cache/photo-triage/dry-run, run with a
loose detector so there's something either side of each cutoff), and cuts each crop
from the original under /mnt/pictures, or the video frame, with the app's own
`face_crops.cut`. It writes a new folder for each run, named by its time, in DIR
(default ~/photo-triage-review), which must be outside the repo. It deletes
nothing, and writes nothing to the dry run or the library: remove old runs by hand.

    score/<band>        a seeded sample of faces by detection score, in 0.1 bands
                        from the dry run's threshold: drag the ones that aren't
                        faces into a `wrong` folder beside them
    size/<band>         by size on the face's shorter side, in px of the original,
                        of faces scoring at least --min-score: drag those too small
                        to tell who it is into `wrong`
    clusters/min-<N>    clustered afresh at each candidate `min_cluster_size`, a
                        seeded sample of clusters, each a folder of some of its
                        faces: drag the mixed ones (two people or more) into `wrong`
    recognition/<band>  unlabelled faces matched afresh against the faces people
                        named (named on the People page, confirmed or from a file),
                        in 0.05 bands of similarity, each file named with the person
                        it'd go to: drag the ones that aren't them into `wrong`

    background/<size>   cards the People page hides as background faces (#238), by
                        how many faces each holds ("1" or "3-4": bigger cards are
                        never hidden), each its largest face, named with its share
                        of the picture's shorter side: drag the ones of someone
                        you'd want to name into `wrong`. The app's own cards, not
                        clustered afresh, and only `--only background` writes it.

Clusters and recognition use only faces passing --min-score and --min-size, so
judge `score` and `size` first, then run `--only clusters recognition` with the
values chosen. Each file is `NNN_<value>_<face id>.jpg` (and the person's name for
recognition).

`--tally` prints, for each folder of the newest run, how many there are and how many
are wrong, and `--report` the dry run's numbers as the app has them now (faces,
clusters, the share recognition assigned, the confirmation queue). Both print
numbers only, never a crop, a path or a name, so their output can go in a PR. The
report also checks recognition against the named faces themselves: each one,
left out, matched against the rest.
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from photo_triage.pipeline import face_clusters, face_crops
from photo_triage.pipeline.background_faces import needed_share
from photo_triage.pipeline.embed import from_blob
from photo_triage.pipeline.frames import frame_path
from photo_triage.pipeline.recognize import NEIGHBOURS, best_matches
from photo_triage.pipeline.regions import Box

DRY_RUN = Path.home() / ".cache/photo-triage/dry-run/data"
LIBRARY = Path("/mnt/pictures")
DEFAULT_DIR = Path.home() / "photo-triage-review"
REPO = Path(__file__).resolve().parents[1]
SEED = 211
SHOWN = 100
"""Faces in each score and size band."""
SCORE_BANDS = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8)
SIZE_BANDS = (20, 30, 40, 50, 60, 80)
MIN_CLUSTER_SIZES = (3, 5, 8)
CLUSTER_MIN = 3
"""`FACE_CLUSTER_MIN_SIZE` in the dry run, for the report."""
CLUSTERS_SHOWN = 25
FACES_PER_CLUSTER = 12
SIMILARITY_BANDS = (0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60)
MATCHES_SHOWN = 60
FOLDERS = ("score", "size", "clusters", "recognition")


@dataclass
class Faces:
    """The dry run's faces on active items, not marked "not a face"."""

    ids: NDArray[np.int64]
    item_ids: NDArray[np.int64]
    frame_index: NDArray[np.int64]
    """-1 for a photo's face (or a video face on no frame, which has no crop)."""
    paths: list[str]
    video: NDArray[np.bool_]
    boxes: NDArray[np.float64]
    score: NDArray[np.float64]
    size_px: NDArray[np.float64]
    vectors: NDArray[np.float32]
    """Unit embeddings; rows of zeros for a face with none (an imported region)."""
    person: NDArray[np.int64]
    """The person a human gave it (named, confirmed, from a file), or -1."""
    names: dict[int, str]


def connect() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DRY_RUN / 'photo-triage.db'}?mode=ro", uri=True)


def load(db: sqlite3.Connection) -> Faces:
    rows = db.execute(
        "SELECT f.id, f.item_id, coalesce(fr.frame_index, -1), i.path, i.media_type,"
        " f.bbox_x, f.bbox_y, f.bbox_w, f.bbox_h, f.det_score, f.embedding, i.width,"
        " i.height, CASE WHEN f.assigned_by IS NULL OR f.assigned_by != 'recognition'"
        " THEN coalesce(f.person_id, -1) ELSE -1 END"
        " FROM faces f JOIN items i ON i.id = f.item_id"
        " LEFT JOIN item_frames fr ON fr.id = f.frame_id"
        " WHERE i.status = 'active' AND f.rejected_at IS NULL"
    ).fetchall()
    boxes = np.array([r[5:9] for r in rows], dtype=np.float64).reshape(-1, 4)
    width = np.array([r[11] or 0 for r in rows], dtype=np.float64)
    height = np.array([r[12] or 0 for r in rows], dtype=np.float64)
    vectors = np.zeros((len(rows), 512), dtype=np.float32)
    for n, r in enumerate(rows):
        if r[10] is not None:
            v = from_blob(r[10])
            vectors[n] = v / np.linalg.norm(v)
    names = {
        pid: name if name is not None else "ignored"
        for pid, name in db.execute("SELECT id, name FROM people")
    }
    return Faces(
        ids=np.array([r[0] for r in rows], dtype=np.int64),
        item_ids=np.array([r[1] for r in rows], dtype=np.int64),
        frame_index=np.array([r[2] for r in rows], dtype=np.int64),
        paths=[r[3] for r in rows],
        video=np.array([r[4] == "video" for r in rows]),
        boxes=boxes,
        score=np.array([np.nan if r[9] is None else r[9] for r in rows], dtype=np.float64),
        size_px=np.minimum(boxes[:, 2] * width, boxes[:, 3] * height),
        vectors=vectors,
        person=np.array([r[13] for r in rows], dtype=np.int64),
        names=names,
    )


class Writer:
    def __init__(self, out: Path, faces: Faces) -> None:
        self.out = out
        self.faces = faces
        self.missing = 0

    def crop(self, row: int, folder: Path, name: str) -> None:
        f = self.faces
        if f.video[row]:
            if f.frame_index[row] < 0:
                self.missing += 1
                return
            source = frame_path(DRY_RUN / "derived", int(f.item_ids[row]), int(f.frame_index[row]))
        else:
            source = LIBRARY / f.paths[row]
        try:
            data = face_crops.cut(source, Box(*f.boxes[row].tolist()))
        except face_crops.CropError:
            self.missing += 1
            return
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)

    def band(
        self,
        folder: Path,
        rows: NDArray[np.int64],
        values: NDArray[np.float64],
        fmt: str,
    ):
        for n, row in enumerate(rows[np.argsort(-values[rows])], 1):
            self.crop(row, folder, f"{n:03d}_{values[row]:{fmt}}_{self.faces.ids[row]}.jpg")


def sample(rng: np.random.Generator, rows: NDArray[np.int64], count: int) -> NDArray[np.int64]:
    return rng.choice(rows, count, replace=False) if len(rows) > count else rows


def bands(edges: tuple[float, ...]) -> list[tuple[float, float]]:
    return [*itertools.pairwise(edges), (edges[-1], np.inf)]


def label(low: float, high: float, fmt: str) -> str:
    return f"{low:{fmt}}+" if high == np.inf else f"{low:{fmt}}-{high:{fmt}}"


def write(
    base: Path, only: set[str], min_score: float, min_size: int, size_bands: tuple[float, ...]
) -> None:
    if base.resolve().is_relative_to(REPO):
        sys.exit(f"{base} is in the repo: the crops must stay out of it")
    faces = load(connect())
    out = base / dt.datetime.now().astimezone().strftime("faces-%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    writer = Writer(out, faces)
    rng = np.random.default_rng(SEED)
    everyone = np.arange(len(faces.ids))
    scored = everyone[~np.isnan(faces.score)]
    print(f"{len(scored):,} detected faces")

    if "score" in only:
        for low, high in bands(SCORE_BANDS):
            rows = scored[(faces.score[scored] >= low) & (faces.score[scored] < high)]
            writer.band(
                out / "score" / label(low, high, ".1f"),
                sample(rng, rows, SHOWN),
                faces.score,
                ".2f",
            )
            print(f"score {label(low, high, '.1f'):<8} {len(rows):>7,} faces")
    if "size" in only:
        good = scored[faces.score[scored] >= min_score]
        for low, high in bands(size_bands):
            rows = good[(faces.size_px[good] >= low) & (faces.size_px[good] < high)]
            writer.band(
                out / "size" / label(low, high, ".0f"),
                sample(rng, rows, SHOWN),
                faces.size_px,
                "04.0f",
            )
            print(f"size {label(low, high, '.0f'):<8} {len(rows):>7,} faces")

    kept = scored[(faces.score[scored] >= min_score) & (faces.size_px[scored] >= min_size)]
    if "clusters" in only:
        for min_cluster in MIN_CLUSTER_SIZES:
            found = face_clusters.labels(faces.vectors[kept], min_cluster)
            members: defaultdict[int, list[int]] = defaultdict(list)
            for row, cluster in zip(kept.tolist(), found.tolist(), strict=True):
                members[cluster].append(row)
            real = [c for c, rows in members.items() if len(rows) >= min_cluster]
            clustered = sum(len(members[c]) for c in real)
            print(
                f"min_cluster_size {min_cluster}: {len(real):,} clusters,"
                f" {clustered / max(len(kept), 1):.0%} of {len(kept):,} faces in one"
            )
            chosen = sample(rng, np.array(real, dtype=np.int64), CLUSTERS_SHOWN)
            for n, cluster in enumerate(sorted(chosen.tolist(), key=lambda c: -len(members[c])), 1):
                rows = sample(rng, np.array(members[cluster]), FACES_PER_CLUSTER)
                folder = (
                    out / "clusters" / f"min-{min_cluster}" / f"{n:02d}_{len(members[cluster])}"
                )
                for m, row in enumerate(rows.tolist(), 1):
                    writer.crop(row, folder, f"{m:02d}_{faces.ids[row]}.jpg")
    if "recognition" in only:
        labelled = everyone[(faces.person >= 0) & faces.vectors.any(1)]
        unlabelled = kept[faces.person[kept] < 0]
        if len(labelled) == 0:
            print("recognition: no named faces yet; name some on the People page first")
        else:
            matches = best_matches(
                faces.vectors[unlabelled],
                faces.vectors[labelled],
                faces.person[labelled],
            )
            similarity = np.full(len(faces.ids), np.nan)
            who = np.full(len(faces.ids), -1, dtype=np.int64)
            for row, match in zip(unlabelled.tolist(), matches, strict=True):
                if match is not None:
                    similarity[row], who[row] = match.similarity, match.person_id
            for low, high in bands(SIMILARITY_BANDS):
                rows = unlabelled[(similarity[unlabelled] >= low) & (similarity[unlabelled] < high)]
                folder = out / "recognition" / label(low, high, ".2f")
                chosen = sample(rng, rows, MATCHES_SHOWN)
                for n, row in enumerate(chosen[np.argsort(-similarity[chosen])].tolist(), 1):
                    name = faces.names.get(int(who[row]), "?").replace("/", "-")
                    writer.crop(
                        row,
                        folder,
                        f"{n:03d}_{similarity[row]:.2f}_{name}_{faces.ids[row]}.jpg",
                    )
                print(f"recognition {label(low, high, '.2f'):<10} {len(rows):>7,} faces")
    if "background" in only:
        background(connect(), faces, writer, out, rng)
    if writer.missing:
        print(
            f"{writer.missing} crops couldn't be cut"
            " (gone, unreadable, or a video face on no frame)"
        )
    print(f"\nWritten to {out}. Drag the wrong ones into a `wrong` folder beside them.")


def background(
    db: sqlite3.Connection,
    faces: Faces,
    writer: Writer,
    out: Path,
    rng: np.random.Generator,
) -> None:
    """A sample of the cards the People page hides, each its largest face."""
    rows = db.execute(
        "SELECT f.cluster_id, f.id,"
        " min(f.bbox_w * i.width, f.bbox_h * i.height) * 1.0 / min(i.width, i.height)"
        " FROM faces f JOIN items i ON i.id = f.item_id"
        " JOIN face_clusters c ON c.id = f.cluster_id"
        " WHERE c.person_id IS NULL AND f.person_id IS NULL AND f.rejected_at IS NULL"
        " AND i.status = 'active' AND i.width > 0 AND i.height > 0"
    ).fetchall()
    cards: defaultdict[int, list[tuple[float, int]]] = defaultdict(list)
    for cluster_id, face_id, share in rows:
        cards[cluster_id].append((share, face_id))
    row_of = {int(face_id): n for n, face_id in enumerate(faces.ids.tolist())}
    by_size: defaultdict[str, list[tuple[float, int, int]]] = defaultdict(list)
    for found in cards.values():
        share, face_id = max(found)
        if share < needed_share(len(found)) and face_id in row_of:
            key = "1" if len(found) == 1 else "2" if len(found) == 2 else "3-4"
            by_size[key].append((share, len(found), row_of[face_id]))
    print(f"background: {sum(map(len, by_size.values())):,} of {len(cards):,} cards hidden")
    for key, hidden in sorted(by_size.items()):
        chosen = sample(rng, np.arange(len(hidden)), MATCHES_SHOWN).tolist()
        for n, index in enumerate(sorted(chosen, key=lambda i: -hidden[i][0]), 1):
            share, size, row = hidden[index]
            writer.crop(
                row, out / "background" / key, f"{n:03d}_{share:.3f}_{size}_{faces.ids[row]}.jpg"
            )
        print(f"background {key:<4} {len(hidden):>7,} cards hidden")


def tally(base: Path) -> None:
    runs = sorted(base.glob("faces-*"))
    if not runs:
        sys.exit(f"no runs in {base}")
    run = runs[-1]
    print(f"{run.name}:")
    for folder in sorted(p for p in run.glob("*/*") if p.is_dir()):
        wrong = folder / "wrong"
        if folder.parent.name == "clusters":
            shown = [p for p in folder.iterdir() if p.is_dir() and p.name != "wrong"]
            bad = [p for p in wrong.iterdir() if p.is_dir()] if wrong.is_dir() else []
            what = "clusters"
        else:
            shown = list(folder.glob("*.jpg"))
            bad = list(wrong.glob("*.jpg")) if wrong.is_dir() else []
            what = "faces"
        total = len(shown) + len(bad)
        share = f"{len(bad) / total:.0%}" if total else "-"
        print(
            f"  {folder.parent.name}/{folder.name:<12} {total:>4} {what},"
            f" {len(bad):>3} wrong ({share})"
        )


def leave_one_out(faces: Faces) -> None:
    """Each named face matched against the other named faces, by `best_matches`'s
    vote: how often the person is right in each similarity band."""
    rows = np.flatnonzero((faces.person >= 0) & faces.vectors.any(1))
    if len(rows) <= NEIGHBOURS:
        print("Leave-one-out: too few named faces yet")
        return
    right: defaultdict[str, list[bool]] = defaultdict(list)
    for n, row in enumerate(rows.tolist()):
        others = np.delete(rows, n)
        match = best_matches(faces.vectors[[row]], faces.vectors[others], faces.person[others])[0]
        assert match is not None
        band = (
            next(
                label(low, high, ".2f")
                for low, high in reversed(bands(SIMILARITY_BANDS))
                if match.similarity >= low
            )
            if match.similarity >= SIMILARITY_BANDS[0]
            else f"<{SIMILARITY_BANDS[0]:.2f}"
        )
        right[band].append(match.person_id == faces.person[row])
    print(f"Leave-one-out over {len(rows):,} named faces of {len(set(faces.person[rows]))} people:")
    for band in sorted(right):
        got = right[band]
        print(f"  similarity {band:<10} {len(got):>6,} faces, {sum(got) / len(got):.0%} right")


def report() -> None:
    db = connect()

    def one(sql: str) -> int:
        return db.execute(sql).fetchone()[0]

    active = "JOIN items i ON i.id = f.item_id WHERE i.status = 'active'"
    faces = one(f"SELECT count(*) FROM faces f {active} AND f.rejected_at IS NULL")
    detected = one(f"SELECT count(*) FROM faces f {active} AND f.source = 'detected'")
    with_faces = one(f"SELECT count(DISTINCT f.item_id) FROM faces f {active}")
    items = one("SELECT count(*) FROM items WHERE status = 'active'")
    rejected = one(f"SELECT count(*) FROM faces f {active} AND f.rejected_at IS NOT NULL")
    # Each face HDBSCAN left out is a cluster of one, so count the real ones.
    sizes = "SELECT count(*) AS n FROM faces WHERE cluster_id IS NOT NULL GROUP BY cluster_id"
    clusters = one(f"SELECT count(*) FROM ({sizes}) WHERE n >= {CLUSTER_MIN}")
    clustered = one(f"SELECT coalesce(sum(n), 0) FROM ({sizes}) WHERE n >= {CLUSTER_MIN}")
    named = one(f"SELECT count(*) FROM faces f {active} AND f.person_id IS NOT NULL")
    by_recognition = one(f"SELECT count(*) FROM faces f {active} AND f.assigned_by = 'recognition'")
    queue = one(
        f"SELECT count(*) FROM faces f {active} AND f.person_id IS NULL"
        " AND f.rejected_at IS NULL AND f.candidate_person_id IS NOT NULL"
    )
    people = one("SELECT count(*) FROM people WHERE name IS NOT NULL")
    print(
        f"Faces: {faces:,} ({detected:,} detected) in {with_faces:,} of {items:,} items;"
        f" {rejected:,} marked not a face"
    )
    print(
        f"Clusters of {CLUSTER_MIN} or more: {clusters:,}, holding {clustered:,} faces"
        f" ({clustered / max(faces, 1):.0%}); the rest stand alone"
    )
    print(
        f"People named: {people:,}. Faces with a person: {named:,}, {by_recognition:,} of them"
        f" by recognition ({by_recognition / max(named, 1):.0%};"
        f" {by_recognition / max(faces, 1):.0%} of all faces)"
    )
    print(f"Confirmation queue: {queue:,} faces")
    leave_one_out(load(db))


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("dir", nargs="?", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--only", nargs="+", choices=(*FOLDERS, "background"), default=FOLDERS)
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.5,
        help="detection score for size, clusters and recognition (0.5)",
    )
    parser.add_argument(
        "--min-size",
        type=int,
        default=40,
        help="px on the shorter side for clusters and recognition (40)",
    )
    parser.add_argument(
        "--size-bands",
        nargs="+",
        type=float,
        default=SIZE_BANDS,
        help="the size bands' edges, in px; the last band is open (20 30 40 50 60 80)",
    )
    parser.add_argument("--tally", action="store_true")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    if args.report:
        report()
    elif args.tally:
        tally(args.dir)
    else:
        write(args.dir, set(args.only), args.min_score, args.min_size, tuple(args.size_bands))


if __name__ == "__main__":
    main()
