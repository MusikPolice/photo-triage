"""Tables (plan §8). Each phase adds its own tables in its own migration.

After changing a model, add a migration (`alembic revision --autogenerate`) and
check it by hand: the tests fail if the models and migrations disagree.

Naming: every `*_at` column is a timezone-aware UTC datetime (`UTCDateTime`),
except `taken_at_local`, which says otherwise in its name. Sizes, durations and
raw timestamps carry their unit in the name (`file_size_bytes`, `duration_s`,
`file_mtime_ns`).
"""

import datetime as dt
from enum import StrEnum
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from photo_triage.db.columns import UTCDateTime


class Base(DeclarativeBase):
    metadata = sa.MetaData(
        # Stable constraint names, so later migrations can refer to them.
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


def _enum(cls: type[StrEnum], name: str) -> sa.Enum:
    """Stored as the enum's value, in a VARCHAR with a CHECK constraint."""
    return sa.Enum(
        cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=16,
        values_callable=_values,
    )


def _values(cls: type[StrEnum]) -> list[str]:
    return [member.value for member in cls]


class MediaType(StrEnum):
    PHOTO = "photo"
    VIDEO = "video"


class ItemStatus(StrEnum):
    ACTIVE = "active"
    TRASHED = "trashed"
    PURGED = "purged"
    MISSING = "missing"


class TagSource(StrEnum):
    LLM = "llm"
    USER = "user"
    IMPORTED = "imported"
    """Already in the file when it was scanned (plan §6.1)."""


class ReviewKind(StrEnum):
    QUALITY = "quality"
    DUPLICATE = "duplicate"


class Decision(StrEnum):
    KEEP = "keep"
    DELETE = "delete"
    """Moved to the trash."""
    SKIP = "skip"


class GroupStatus(StrEnum):
    PENDING = "pending"
    """Waiting for review."""
    RESOLVED = "resolved"
    SKIPPED = "skipped"
    """Looked at and left for later."""


class WriteStatus(StrEnum):
    QUEUED = "queued"
    APPLIED = "applied"
    DRY_RUN = "dry_run"
    """Logged with `EXIF_WRITES_ENABLED` off, and not made."""
    ERROR = "error"
    """Failed; queued again while its job retries."""


class FaceSource(StrEnum):
    DETECTED = "detected"
    """Found by the `faces` stage."""
    IMPORTED = "imported"
    """A face region read from the file, with its name if it had one (plan §6.9)."""


class ConfirmAnswer(StrEnum):
    """An answer in the confirmation queue to "Is this NAME?"."""

    YES = "yes"
    NO = "no"


class FaceAssignment(StrEnum):
    """How a face came to its person."""

    CLUSTER = "cluster"
    """Its cluster was named."""
    RECOGNITION = "recognition"
    """Matched to a labelled person's faces."""
    MANUAL = "manual"
    """Named on its own, or confirmed."""


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    PARKED = "parked"


class Item(Base):
    """A photo or video at one path, recognised by its content hash when it moves.

    `photo_triage.pipeline.scan` owns how items are found, hashed and moved.
    """

    __tablename__ = "items"
    __table_args__ = (
        # The active items' ids, for counting them (the Activity page's coverage). A
        # partial index on id rather than one on status: a lookup of one item by id
        # stays direct, where a status index had SQLite read every active item.
        sa.Index("ix_items_active", "id", sqlite_where=sa.text("status = 'active'")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    content_hash: Mapped[str | None] = mapped_column(sa.String(64), index=True)
    """`photo_triage.pipeline.identity.content_hash`. Null until the file's first scan
    job. Not unique: exact copies at two paths are two items."""
    path: Mapped[str]
    """Relative to `PHOTO_DIR`."""
    media_type: Mapped[MediaType] = mapped_column(_enum(MediaType, "media_type"))
    file_size_bytes: Mapped[int]
    file_mtime_ns: Mapped[int]
    """`st_mtime_ns` when last scanned: nanoseconds since the Unix epoch. An integer,
    so comparing it with a fresh `stat()` is exact."""
    width: Mapped[int | None]
    """Pixels."""
    height: Mapped[int | None]
    """Pixels."""
    duration_s: Mapped[float | None]
    """Videos only."""
    orientation: Mapped[int | None]
    """A photo's EXIF orientation, 1 to 8, if it has one. Its width and height are
    already turned by it; this is kept so a turn that doesn't swap them (180°, or a
    mirror) still counts as a change (`photo_triage.pipeline.metadata`)."""
    taken_at_local: Mapped[dt.datetime | None]
    """Capture time as the camera recorded it: local wall-clock time, no timezone."""
    reviewed: Mapped[list[str]] = mapped_column(
        sa.JSON, default=list, server_default=sa.text("'[]'")
    )
    """The review kinds the file is marked with (`XMP-phototriage:Reviewed`, plan
    §6.10), such as `duplicates`, as the last metadata read found them. They outlive
    the database, so a rebuilt one doesn't queue the item for that review again."""
    damaged: Mapped[bool] = mapped_column(default=False, server_default=sa.false())
    """A photo that decodes only partly, its file cut short: the rest of its
    picture is grey in its thumbnail (`photo_triage.pipeline.pictures`). Set by
    each scan."""
    first_seen_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    last_seen_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    missing_since: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    status: Mapped[ItemStatus] = mapped_column(
        _enum(ItemStatus, "item_status"), default=ItemStatus.ACTIVE
    )


class ItemFrame(Base):
    """A frame sampled from a video, which the stages after `frames` read instead of
    the video (plan §6.1). Its image is `photo_triage.pipeline.frames.frame_path`.

    `photo_triage.pipeline.frames` replaces an item's frames together with their files.
    """

    __tablename__ = "item_frames"
    # Also serves reading an item's frames in order.
    __table_args__ = (sa.UniqueConstraint("item_id", "frame_index"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(sa.ForeignKey("items.id", ondelete="CASCADE"))
    frame_index: Mapped[int]
    """0 for the first frame, in the order they appear."""
    timestamp_s: Mapped[float]
    """Seconds from the start of the video."""


class Person(Base):
    """Someone whose faces are named (plan §6.9), or an ignored one: a stranger whose
    faces are kept out of labelling, with no name, and never written to files."""

    __tablename__ = "people"
    __table_args__ = (sa.CheckConstraint("name IS NOT NULL OR ignored", name="named_or_ignored"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(sa.String(255), unique=True)
    """Null only for an ignored person."""
    ignored: Mapped[bool] = mapped_column(default=False, server_default=sa.false())
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    actor: Mapped[str] = mapped_column(sa.String(255))
    recognition_off_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """When someone turned "Don't recognise" on, or null: recognition never gives
    anyone's face to them, their faces don't vote, and they're never suggested or
    asked about. For a pet, whose faces the human face model can't tell apart from
    junk (#234). Their named faces keep them."""
    recognition_off_by: Mapped[str | None] = mapped_column(sa.String(255))


class FaceCluster(Base):
    """A group of faces that look like one person, from clustering (plan §6.9).
    Naming it sets its person."""

    __tablename__ = "face_clusters"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int | None] = mapped_column(sa.ForeignKey("people.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    actor: Mapped[str | None] = mapped_column(sa.String(255))
    """Who last merged into it or split it from another, or null if only clustering
    has. Clustering leaves a cluster someone has shaped as it is."""


class Face(Base):
    """A face in a photo, or in one of a video's sampled frames (plan §6.9).

    Its box is normalised: a share of the upright picture's width and height, from
    its top left, so it holds at any size. `photo_triage.pipeline.faces` replaces an
    item's detected faces each run, but keeps imported ones and any with a person.
    """

    __tablename__ = "faces"
    __table_args__ = (
        # An item's faces.
        sa.Index("ix_faces_item_id", "item_id"),
        # A person's faces, and the items they're in (the map's person chips); the
        # unassigned ones (null), which clustering reads; and the cluster cards,
        # each cluster's faces still to label (no person, not rejected), counted and
        # listed in cluster order.
        sa.Index(
            "ix_faces_person_id_rejected_at_cluster_id_item_id",
            "person_id",
            "rejected_at",
            "cluster_id",
            "item_id",
        ),
        # A candidate person's faces, for clearing them when the person goes.
        sa.Index("ix_faces_candidate_person_id", "candidate_person_id"),
        # A cluster's faces whatever their person, for the foreign key: deleting a
        # cluster sets its faces' `cluster_id` to null, and without this SQLite scans
        # every face for each cluster deleted (129 s for 6,000 clusters, #257).
        sa.Index("ix_faces_cluster_id", "cluster_id"),
        # The confirmation queue: the faces with a candidate, the most alike first.
        sa.Index(
            "ix_faces_person_id_rejected_at_candidate_similarity_candidate_person_id",
            "person_id",
            "rejected_at",
            "candidate_similarity",
            "candidate_person_id",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(sa.ForeignKey("items.id", ondelete="CASCADE"))
    frame_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("item_frames.id", ondelete="CASCADE")
    )
    """The video frame it's in; null in a photo. New frames replace a video's faces."""
    cluster_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("face_clusters.id", ondelete="SET NULL")
    )
    person_id: Mapped[int | None] = mapped_column(sa.ForeignKey("people.id", ondelete="SET NULL"))
    bbox_x: Mapped[float] = mapped_column(sa.Float)
    """The left edge, 0 to 1 of the width."""
    bbox_y: Mapped[float] = mapped_column(sa.Float)
    """The top edge, 0 to 1 of the height."""
    bbox_w: Mapped[float] = mapped_column(sa.Float)
    bbox_h: Mapped[float] = mapped_column(sa.Float)
    det_score: Mapped[float | None] = mapped_column(sa.Float)
    """The detector's confidence, 0 to 1. Null for an imported region."""
    embedding: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    """512 little-endian float32s, of length 1 (ArcFace). Null for an imported
    region no detected face matched."""
    source: Mapped[FaceSource] = mapped_column(_enum(FaceSource, "face_source"))
    assigned_by: Mapped[FaceAssignment | None] = mapped_column(
        _enum(FaceAssignment, "face_assignment")
    )
    """How it got its person; null without one."""
    actor: Mapped[str | None] = mapped_column(sa.String(255))
    """Who assigned its person, when a person did."""
    rejected_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """When someone said it isn't a face. It's then hidden, never clustered or
    recognised, and kept so the `faces` stage doesn't find it again."""
    rejected_by: Mapped[str | None] = mapped_column(sa.String(255))
    candidate_person_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("people.id", ondelete="SET NULL")
    )
    """Who recognition thinks an unassigned face may be, in the borderline band, for
    the confirmation queue (plan §6.9 step 4). Recomputed on each run."""
    candidate_similarity: Mapped[float | None] = mapped_column(sa.Float)
    """How alike it is to `candidate_person_id`'s nearest faces: cosine, 0 to 1."""


class FaceConfirmation(Base):
    """An answer in the confirmation queue (plan §6.9 step 4): whether a borderline
    face is the person recognition thought it might be. A yes gave it the person; a
    no means it isn't asked about, or given, that person again. An undone answer no
    longer counts."""

    __tablename__ = "face_confirmations"
    __table_args__ = (
        # A face's answers: its last, to undo, and its noes, which recognition and
        # the queue skip.
        sa.Index("ix_face_confirmations_face_id_person_id", "face_id", "person_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    face_id: Mapped[int] = mapped_column(sa.ForeignKey("faces.id", ondelete="CASCADE"))
    person_id: Mapped[int] = mapped_column(sa.ForeignKey("people.id", ondelete="CASCADE"))
    answer: Mapped[ConfirmAnswer] = mapped_column(_enum(ConfirmAnswer, "confirm_answer"))
    similarity: Mapped[float | None] = mapped_column(sa.Float)
    """The face's candidate similarity when asked, put back if the answer's undone."""
    actor: Mapped[str] = mapped_column(sa.String(255))
    decided_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    undone_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    named_person_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("people.id", ondelete="SET NULL")
    )
    """For "No, it's…" (#233): who the face was named instead, taken off again if
    the answer's undone."""


class FaceLease(Base):
    """A face in the confirmation queue held for the reviewer looking at it, so
    another doesn't get it too (plan §10). The reviewer is a token the page makes
    for itself, not the actor."""

    __tablename__ = "face_leases"

    face_id: Mapped[int] = mapped_column(
        sa.ForeignKey("faces.id", ondelete="CASCADE"), primary_key=True
    )
    reviewer: Mapped[str] = mapped_column(sa.String(64))
    expires_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class Embedding(Base):
    """An item's CLIP embedding (plan §6.3): a video's is the mean of its frames'.

    One per item, from the model it was made with. `photo_triage.pipeline.embed`
    replaces it when the item or `CLIP_MODEL` changes.
    """

    __tablename__ = "embeddings"

    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    model: Mapped[str] = mapped_column(sa.String(64))
    """`CLIP_MODEL` when it was made, e.g. `ViT-B-32`."""
    vector: Mapped[bytes] = mapped_column(sa.LargeBinary)
    """Little-endian float32, of unit length: 2048 bytes for a 512-d model."""


class Layout(Base):
    """An item's place on the map (plan §6.4): UMAP over the CLIP embeddings.

    Each fit is one `layout_version`, and replaces the last in one transaction
    (`photo_triage.pipeline.layout`), so there's only ever one version to read.
    Coordinates are in [0, 1] on the layout's longer axis.
    """

    __tablename__ = "layout"
    __table_args__ = (
        # Purging an item cascades here, by item.
        sa.Index("ix_layout_item_id", "item_id"),
    )

    # The map reads a whole version: its primary key covers that.
    layout_version: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    x: Mapped[float] = mapped_column(sa.Float)
    y: Mapped[float] = mapped_column(sa.Float)


class Quality(Base):
    """An item's quality signals (plan §6.8), each in [0, 1] with 1 the best, from
    `photo_triage.pipeline.quality`. A video's are the medians of its frames'.

    The composite score and flag reasons are worked out from these when read, so
    changing their weights or thresholds needs no re-run (`photo_triage.flagging`).
    The aesthetic score is null without its predictor's weights, and the junk
    columns without CLIP's text encoder.
    """

    __tablename__ = "quality"

    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    blur: Mapped[float] = mapped_column(sa.Float)
    """`tanh(variance / 200)` of the grayscale Laplacian: low is blurry."""
    exposure: Mapped[float] = mapped_column(sa.Float)
    """Low for pixels clipped beyond 2% at either end, or a picture too dark or too
    bright overall."""
    dark_clipped_fraction: Mapped[float] = mapped_column(sa.Float)
    """The fraction of pixels clipped to black, which says an exposure is under."""
    bright_clipped_fraction: Mapped[float] = mapped_column(sa.Float)
    """The fraction of pixels clipped to white, which says an exposure is over."""
    mean_brightness: Mapped[float] = mapped_column(sa.Float)
    """The picture's mean brightness, 0 for black to 1 for white."""
    resolution: Mapped[float] = mapped_column(sa.Float)
    """A logistic curve in megapixels, 0.5 at 2 MP."""
    aesthetic: Mapped[float | None] = mapped_column(sa.Float)
    junk_label: Mapped[str | None] = mapped_column(sa.String(32))
    junk_score: Mapped[float | None] = mapped_column(sa.Float)


class Tag(Base):
    """A keyword on an item, and where it came from (plan §8).

    `photo_triage.pipeline.metadata` keeps the imported ones in step with the file.
    """

    __tablename__ = "tags"
    __table_args__ = (
        # Listing and removing the model's tags (#273): one source's rows, by tag.
        sa.Index("ix_tags_source_tag", "source", "tag"),
    )

    # The key also serves reading or replacing an item's tags from one source.
    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    source: Mapped[TagSource] = mapped_column(_enum(TagSource, "tag_source"), primary_key=True)
    tag: Mapped[str] = mapped_column(sa.String(255), primary_key=True)
    model: Mapped[str | None] = mapped_column(sa.String(64))
    """The model that suggested it, for `llm` tags."""
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    actor: Mapped[str | None] = mapped_column(sa.String(255))
    """Who added it (plan §10), for `user` tags."""


class TagRemoval(Base):
    """A tag the model gave that someone removed from the library (plan §6.6, #273):
    the `llm` rows it took, in `rows` (`item_id`, `model`, `created_at` each), so an
    Undo can put exactly those back."""

    __tablename__ = "tag_removals"

    id: Mapped[int] = mapped_column(primary_key=True)
    tag: Mapped[str] = mapped_column(sa.String(255))
    rows: Mapped[list[dict[str, Any]]] = mapped_column(sa.JSON)
    actor: Mapped[str] = mapped_column(sa.String(255))
    removed_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    undone_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class Caption(Base):
    """A model's one-sentence description of an item (plan §6.6, §8), written by the
    `llm_tag` stage (`photo_triage.pipeline.tagging`). One per item and model: a
    second run by the same model replaces it, and another model's is kept beside it.
    The newest is the item's caption."""

    __tablename__ = "captions"

    # The key also serves reading an item's captions.
    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    model: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    text: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class StageWait(Base):
    """A stage the worker has stopped claiming jobs for until `until_at`, because
    something it needs isn't answering (`llm_tag`: Ollama), so its jobs don't use up
    their retries. The worker writes it, and the Activity page shows `reason`. No row
    means the stage isn't waiting."""

    __tablename__ = "stage_waits"

    stage: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    reason: Mapped[str] = mapped_column(sa.Text)
    since_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    """When it started waiting, kept while it keeps failing to reach what it needs."""
    until_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class DuplicateGroup(Base):
    """Items whose CLIP embeddings are near enough to be the same picture (plan §6.7).

    `photo_triage.pipeline.duplicates` finds them, and keeps a group's id and status
    while its members stay the same, so a decision outlives a regrouping.
    """

    __tablename__ = "duplicate_groups"
    __table_args__ = (
        # The review lists pending groups, oldest first.
        sa.Index("ix_duplicate_groups_status_id", "status", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[GroupStatus] = mapped_column(
        _enum(GroupStatus, "group_status"), default=GroupStatus.PENDING
    )
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    resolved_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    actor: Mapped[str | None] = mapped_column(sa.String(255))
    """Who resolved or skipped it (plan §10)."""
    leased_to: Mapped[str | None] = mapped_column(sa.String(64))
    """The reviewer looking at it now: a token each review page makes for itself,
    since with no sign-in every actor is the same (plan §10)."""
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """When another reviewer may have it, if this one hasn't decided."""


class Review(Base):
    """A person's decision on an item in a review queue (plan §8, §10): kept, moved
    to the trash or skipped."""

    __tablename__ = "reviews"
    __table_args__ = (
        # An item's decisions.
        sa.Index("ix_reviews_item_id", "item_id"),
        # The quality queue leaves out the items kept and not undone.
        sa.Index(
            "ix_reviews_kind_decision_undone_at_item_id", "kind", "decision", "undone_at", "item_id"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(sa.ForeignKey("items.id", ondelete="CASCADE"))
    kind: Mapped[ReviewKind] = mapped_column(_enum(ReviewKind, "review_kind"))
    decision: Mapped[Decision] = mapped_column(_enum(Decision, "decision"))
    actor: Mapped[str] = mapped_column(sa.String(255))
    decided_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    undone_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """When the decision was undone, so it no longer counts. The row stays, a record
    that it was made."""


class QualityLease(Base):
    """An item in the quality review queue held for the reviewer looking at it, so
    another doesn't get it too (plan §10). The reviewer is a token the page makes
    for itself, not the actor."""

    __tablename__ = "quality_leases"

    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    reviewer: Mapped[str] = mapped_column(sa.String(64))
    expires_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class QualitySettings(Base):
    """The quality weights and thresholds saved from the Quality page, in force in
    place of `QUALITY_WEIGHTS`, `QUALITY_THRESHOLD` and `JUNK_THRESHOLD` (plan §6.8).

    One row, id 1, or none: then the environment's values are in force.
    `photo_triage.tuning` reads and writes it.
    """

    __tablename__ = "quality_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    weights: Mapped[dict[str, float]] = mapped_column(sa.JSON)
    """Each signal's weight, as `QUALITY_WEIGHTS` gives them."""
    quality_threshold: Mapped[float] = mapped_column(sa.Float)
    junk_threshold: Mapped[float] = mapped_column(sa.Float)
    actor: Mapped[str] = mapped_column(sa.String(255))
    """Who saved them (plan §10)."""
    changed_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class DuplicateMember(Base):
    """An item in a duplicate group, and its rank: 0 is the recommended keeper."""

    __tablename__ = "duplicate_members"
    __table_args__ = (
        # An item's group, and removing an item's memberships.
        sa.Index("ix_duplicate_members_item_id", "item_id"),
    )

    group_id: Mapped[int] = mapped_column(
        sa.ForeignKey("duplicate_groups.id", ondelete="CASCADE"), primary_key=True
    )
    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    rank: Mapped[int]


class TrashEntry(Base):
    """An item in the trash (plan §6.8): where its file was, and where it is now.

    `photo_triage.api.trash` moves files in and out through `photo_triage.files`. A
    restore deletes the row, so there's one per trashed item.
    """

    __tablename__ = "trash"
    __table_args__ = (
        # The purge finds the entries past their date.
        sa.Index("ix_trash_purge_after", "purge_after"),
        # The trash page lists the newest first.
        sa.Index("ix_trash_trashed_at", "trashed_at"),
    )

    item_id: Mapped[int] = mapped_column(
        sa.ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    original_path: Mapped[str]
    """Relative to `PHOTO_DIR`, as `items.path` was."""
    trash_path: Mapped[str]
    """Relative to `TRASH_DIR`. The same as `original_path`."""
    trashed_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    actor: Mapped[str] = mapped_column(sa.String(255))
    """Who trashed it (plan §10)."""
    purge_after: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    """`trashed_at` plus `TRASH_RETENTION_DAYS`."""


class MetadataWrite(Base):
    """A change to an item's file metadata, queued and then applied or logged by the
    `metadata_write` stage (plan §6.10): the write queue and the write log in one.

    `fields` holds the values asked for, by field (`photo_triage.pipeline.writeback`
    names them: `tags`, `reviewed`). `before` and `after` hold the values of those
    that changed, read from the file before the write and as written.
    """

    __tablename__ = "metadata_writes"
    __table_args__ = (
        # The stage reads an item's writes still to make.
        sa.Index("ix_metadata_writes_item_id_status", "item_id", "status"),
        # The write log lists the newest first, by status or all.
        sa.Index("ix_metadata_writes_status_id", "status", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(sa.ForeignKey("items.id", ondelete="CASCADE"))
    fields: Mapped[dict[str, Any]] = mapped_column(sa.JSON)
    before: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    status: Mapped[WriteStatus] = mapped_column(
        _enum(WriteStatus, "write_status"), default=WriteStatus.QUEUED
    )
    actor: Mapped[str | None] = mapped_column(sa.String(255))
    """Who asked for it (plan §10). None when the pipeline did."""
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    applied_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """When it was written, or logged as a dry run."""


JOB_IS_OPEN = "status IN ('pending', 'error')"
"""SQL for a job that may still run: never tried, or failed and waiting to retry.

A literal, not bound parameters: SQLite uses a partial index only when the query
repeats the index's condition exactly, and the queue's claim query does.
"""


class Job(Base):
    """One unit of work for the worker (plan §6.11). `item_id` is null for batch jobs.

    `photo_triage.worker.queue` owns the status transitions.
    """

    __tablename__ = "jobs"
    __table_args__ = (
        # The worker claims the next open job by priority, oldest first.
        sa.Index(
            "ix_jobs_open_by_priority",
            "priority",
            "enqueued_at",
            "id",
            sqlite_where=sa.text(JOB_IS_OPEN),
        ),
        # At most one open job per stage and item. Batch jobs (null item) are
        # deduplicated by the queue, since SQLite treats every null as distinct.
        sa.Index(
            "uq_jobs_open_stage_item",
            "stage",
            "item_id",
            unique=True,
            sqlite_where=sa.text(JOB_IS_OPEN),
        ),
        # The Activity page counts jobs by stage and status, one range at a time.
        sa.Index("ix_jobs_stage_status", "stage", "status"),
        # Reconcile reads an item's jobs for a stage, and deleting an item finds its
        # jobs. Without it, SQLite reads all of a stage's done jobs for every item.
        sa.Index("ix_jobs_item_stage_status", "item_id", "stage", "status"),
        # Expiring leases (#277): running jobs held by another machine, by expiry.
        sa.Index("ix_jobs_lease_expires_at", "lease_expires_at"),
        # A machine's photos per minute: its finished jobs, by when.
        sa.Index("ix_jobs_machine_id_finished_at", "machine_id", "finished_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int | None] = mapped_column(sa.ForeignKey("items.id", ondelete="CASCADE"))
    stage: Mapped[str] = mapped_column(sa.String(32))
    priority: Mapped[int]
    status: Mapped[JobStatus] = mapped_column(
        _enum(JobStatus, "job_status"), default=JobStatus.PENDING
    )
    attempts: Mapped[int] = mapped_column(default=0)
    """Failed runs so far."""
    actor: Mapped[str | None] = mapped_column(sa.String(255))
    """Who queued it by hand, such as "Scan now" (plan §10). None when the schedule,
    the pipeline or reconciling queued it."""
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    enqueued_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    retry_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """Set while a failed job waits out its backoff; it isn't claimed before then."""
    started_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    stage_version: Mapped[str | None] = mapped_column(sa.String(64))
    """The item stage's version when the job last ran (`ItemStage.version`), set when
    it's done or fails. Null for batch stages, and for jobs done before versions."""
    output_changed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """Done jobs only: when this stage's output for the item last changed. A run that
    leaves it as it was keeps the previous done job's time, so later stages that read
    it aren't run again (`photo_triage.worker.reconcile`)."""
    machine_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("machines.id", ondelete="SET NULL")
    )
    """The other machine that claimed it (`photo_triage.api.machines`, #277), kept
    once it's done, for that machine's pace. None for the worker's own."""
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """While another machine holds it: when the lease runs out and the job goes back
    to the queue. None otherwise."""


class Machine(Base):
    """Another machine that takes tagging work from the NUC (plan §6.6, #277), with
    the key its agent authenticates with, stored only as a hash."""

    __tablename__ = "machines"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(100))
    key_hash: Mapped[str] = mapped_column(sa.String(64), unique=True)
    """SHA-256 of the key, hex. The key is random, 32 bytes, so no salt is needed."""
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    actor: Mapped[str] = mapped_column(sa.String(255))
    revoked_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    free: Mapped[bool | None] = mapped_column()
    """Whether it last said it's free to tag. None before its first heartbeat."""
    busy_reason: Mapped[str | None] = mapped_column(sa.Text)
    gpu: Mapped[str | None] = mapped_column(sa.String(255))
    agent_version: Mapped[str | None] = mapped_column(sa.String(32))


class JobStats(Base):
    """Work done per stage per hour, for throughput, ETA and history (plan §7).

    Hours are UTC. The browser groups them into the viewer's local days or nights.
    A run counts in the hour it finished.
    """

    __tablename__ = "job_stats"

    hour_start_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, primary_key=True)
    stage: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    processed: Mapped[int] = mapped_column(default=0)
    """Successful runs."""
    errors: Mapped[int] = mapped_column(default=0)
    """Failed runs, including those that will be retried."""
    busy_seconds: Mapped[float] = mapped_column(default=0.0)
    """Time spent running, successful or not, measured with a monotonic timer."""


class WorkerControl(Base):
    """A pause or resume of the worker, globally or for one stage (plan §6.11).

    One row per scope, holding the latest change. No row means not paused.
    `photo_triage.worker.controls` reads and writes it.
    """

    __tablename__ = "worker_controls"

    scope: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    """`global`, or a stage name."""
    paused: Mapped[bool]
    actor: Mapped[str] = mapped_column(sa.String(255))
    """Who paused or resumed it (plan §10)."""
    changed_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class WorkerHeartbeat(Base):
    """Whether the worker process is running, for the Activity page (plan §7).

    A single row (`id` 1), which the worker writes every few seconds while it runs.
    `photo_triage.worker.heartbeat` reads and writes it.
    """

    __tablename__ = "worker_heartbeat"

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    """When the worker process last started."""
    seen_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    """The latest heartbeat. Stale means the worker crashed or was killed."""
    stopped_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    """When it last stopped cleanly. None while it runs, or if it crashed."""
