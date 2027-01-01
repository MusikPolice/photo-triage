"""The runner for each stage the worker can run, and the item stages that reconcile
keeps current (plan §6.11).

`walk`, `scan`, `metadata_read`, `frames`, `thumbnail`, `clip`, `quality`, `faces`,
`llm_tag`, `layout` and `atlases` always run. `noop`
exists only when `WORKER_NOOP_STAGE` is on.

Nothing here imports NumPy or ONNX Runtime until a job needs them, so the worker can
apply `WORKER_THREADS` first (`photo_triage.worker.__main__.limit_threads`).
"""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from photo_triage.db.models import Job, MediaType
from photo_triage.files import MetadataWriter
from photo_triage.pipeline import frames, metadata, purge, scan, thumbnails, writeback
from photo_triage.settings import Settings
from photo_triage.worker.clock import Clock
from photo_triage.worker.queue import JobQueue, Stage

if TYPE_CHECKING:
    from photo_triage.ml import ClipEmbedder
    from photo_triage.ml.aesthetic import AestheticHead
    from photo_triage.ml.faces import FaceModel
    from photo_triage.ml.tagger import Tagger
    from photo_triage.pipeline.junk import JunkDetector
    from photo_triage.pipeline.tagging import TaggingLog

logger = logging.getLogger(__name__)

Runner = Callable[[Job], bool | None]
"""Does one job's work, given the claimed job (detached from its session). Raises if
the work failed: the queue retries the job after a backoff, or parks it.

Returns False if the run left the item's output as the last run made it, so the
stages that read it needn't run again. True or None means it may have changed."""


@dataclass(frozen=True)
class ItemStage:
    """A stage that runs once per item, which `photo_triage.worker.reconcile` keeps
    current: it's due for every active item whose upstream stages are done, until it
    has a done job at `version` that's newer than its upstream stages' output.

    Bump `code_version` when a fix or improvement should re-run the stage on the
    whole library. `settings_fingerprint` holds the settings its output depends on
    (`CLIP_MODEL` for CLIP), so changing one re-runs it too.
    """

    code_version: int
    upstream: tuple[Stage, ...] = ()
    """Stages whose output this one reads. Each must be an item stage too. One that
    doesn't apply to an item (`media_types`) isn't waited for."""
    settings_fingerprint: str = ""
    media_types: frozenset[MediaType] | None = None
    """The kinds of item it runs for, if not every kind (`frames`: videos)."""

    @property
    def version(self) -> str:
        """As recorded on its jobs: `3`, or `3+ViT-B-32` with a fingerprint."""
        if not self.settings_fingerprint:
            return str(self.code_version)
        return f"{self.code_version}+{self.settings_fingerprint}"


def item_stages(settings: Settings) -> Mapping[str, ItemStage]:
    """The item stages, with their versions. Each later stage's issue adds its own."""
    return {
        # 2: scans damaged photos and records them (#95), so those parked at 1 run again.
        Stage.SCAN: ItemStage(code_version=2),
        # Separate from scan, so a new field to import re-reads every file without
        # hashing it again.
        # 2: records the orientation.
        # 3: dates undated files from their elodie filename or folder (#102).
        # 4: reads the reviewed marker (#156).
        # 5: imports people and named face regions (#202). Each file with any reports
        # a change, so its faces stage runs again and matches them.
        Stage.METADATA_READ: ItemStage(code_version=5, upstream=(Stage.SCAN,)),
        # 2: times end where the last frame starts, for clips under a second (#96).
        Stage.FRAMES: ItemStage(
            code_version=2,
            upstream=(Stage.SCAN,),
            settings_fingerprint=f"{settings.video_sample_frames}-frames",
            media_types=frozenset({MediaType.VIDEO}),
        ),
        # Metadata for the orientation; frames for a video's picture.
        Stage.THUMBNAIL: ItemStage(
            code_version=1,
            upstream=(Stage.SCAN, Stage.METADATA_READ, Stage.FRAMES),
            settings_fingerprint=f"{settings.thumbnail_size}px",
        ),
        # The photo, turned by its orientation, or a video's frames. After the
        # thumbnails, which the map needs first (plan §6.11).
        Stage.CLIP: ItemStage(
            code_version=1,
            upstream=(Stage.SCAN, Stage.METADATA_READ, Stage.FRAMES, Stage.THUMBNAIL),
            settings_fingerprint=settings.clip_model,
        ),
        # The photo or a video's frames, and its size from the metadata. After CLIP
        # (plan §6.11), whose embedding the aesthetic and junk signals read.
        Stage.QUALITY: ItemStage(
            # 2: junk detection (#172). 3: the aesthetic score (#171).
            code_version=3,
            upstream=(Stage.SCAN, Stage.METADATA_READ, Stage.FRAMES, Stage.CLIP),
            settings_fingerprint=_quality_fingerprint(settings),
        ),
        # The photo, turned by its orientation, or a video's frames. After CLIP, as
        # plan §6.11 orders them.
        Stage.FACES: ItemStage(
            code_version=1,
            upstream=(Stage.SCAN, Stage.METADATA_READ, Stage.FRAMES, Stage.CLIP),
            settings_fingerprint=_faces_fingerprint(settings),
        ),
        # After faces, so the people named in the item reach the prompt. Recognition,
        # a batch job, runs ahead of it by priority (plan §6.11).
        Stage.LLM_TAG: ItemStage(
            code_version=1,
            upstream=(Stage.SCAN, Stage.METADATA_READ, Stage.FRAMES, Stage.FACES),
            settings_fingerprint="fake" if settings.worker_fake_clip else settings.ollama_model,
        ),
    }


def _faces_fingerprint(settings: Settings) -> str:
    """The face models, `FACE_MIN_SIZE` and `FACE_DETECTION_THRESHOLD`."""
    # Here, not at the top: see the module docstring.
    from photo_triage.ml.faces import PACK

    model = "fake" if settings.worker_fake_clip else PACK
    return f"{model}, {settings.face_min_size}px, score {settings.face_detection_threshold:g}"


def _quality_fingerprint(settings: Settings) -> str:
    """`CLIP_MODEL`, the junk prompts' digest, and which aesthetic predictor rates
    its embeddings: the fake, the real one, or none if its weights are missing. So
    changing the prompts, or putting the weights in place, scores the library
    again."""
    # Here, not at the top: see the module docstring.
    from photo_triage.ml.aesthetic import weights_path
    from photo_triage.pipeline.junk import prompts_digest

    base = f"{settings.clip_model}, junk {prompts_digest()}"
    if settings.worker_fake_clip:
        return f"{base}, fake aesthetic"
    path = weights_path(settings.models_dir, settings.clip_model)
    if path is None or not path.is_file():
        return f"{base}, no aesthetic"
    return base


NOOP_RUN_S = 0.2
"""How long a `noop` job takes, so progress is visible when exercising by hand."""


def run_noop(job: Job) -> None:
    time.sleep(NOOP_RUN_S)


def build_runners(
    settings: Settings,
    engine: Engine,
    queue: JobQueue,
    clock: Clock,
    exiftool: MetadataWriter,
    *,
    clip: "ClipEmbedder | None" = None,
    aesthetic: "AestheticHead | None" = None,
    faces: "FaceModel | None" = None,
    tagger: "Tagger | None" = None,
    tagging_log: "TaggingLog | None" = None,
) -> Mapping[str, Runner]:
    """The stages this worker runs. Jobs for any other stage stay in the queue.
    The caller owns `exiftool`, which reads and writes metadata, and closes it once
    the worker stops.

    `clip` embeds for the `clip` stage. By default it's `CLIP_MODEL` from
    `MODELS_DIR`, loaded by the first `clip` job, so a worker with no models still
    runs the other stages; each `clip` job fails, saying where the models should be.

    The first `quality` job embeds the junk prompts with CLIP's text encoder. Without
    the export, the junk scores stay null, and that job logs where it should be.

    `aesthetic` rates embeddings for the `quality` stage. By default it's the LAION
    predictor from `MODELS_DIR`, or `FakeHead` under `WORKER_FAKE_CLIP`, loaded by the
    first `quality` job. Without its weights, the aesthetic scores stay null, and the
    first job logs where the weights should be.

    `faces` finds and embeds faces for the `faces` stage. By default it's InsightFace
    from `MODELS_DIR`, or `FakeFaces` under `WORKER_FAKE_CLIP`, loaded by the first
    `faces` job. Without the weights, each `faces` job fails, saying where they
    should be.

    `tagger` captions and tags for the `llm_tag` stage: by default `OLLAMA_MODEL` on
    the Ollama at `OLLAMA_URL`, or `FakeTagger` under `WORKER_FAKE_CLIP`. Each photo
    it tags is counted in `tagging_log`, for the worker's summary."""
    sessions = sessionmaker(engine)
    embedder = clip
    junk: JunkDetector | None = None
    junk_loaded = False
    head = aesthetic
    head_loaded = aesthetic is not None
    face_model = faces
    photo_tagger = tagger
    # Here, not at the top: see the module docstring.
    from photo_triage.pipeline.tagging import TaggingLog

    log = tagging_log or TaggingLog()

    def run_walk(job: Job) -> None:
        with sessions.begin() as session:
            result = scan.walk(session, queue, settings.photo_dir, settings.trash_dir, clock())
        logger.info(
            "Walked %s: %d supported files, %d new, %d changed, %d missing, %d found again",
            settings.photo_dir,
            result.found,
            result.new,
            result.changed,
            result.missing,
            result.returned,
        )

    def run_scan(job: Job) -> bool:
        return scan.scan(sessions, queue, job, settings.photo_dir, clock())

    def run_metadata_read(job: Job) -> bool:
        return metadata.record(sessions, job, exiftool, settings.photo_dir, settings.tz, clock())

    def run_metadata_write(job: Job) -> None:
        writeback.apply(
            sessions,
            job,
            exiftool,
            settings.photo_dir,
            enabled=settings.exif_writes_enabled,
            now=clock(),
            caption_writes=settings.caption_writes,
        )

    def run_frames(job: Job) -> bool | None:
        return frames.sample(
            sessions,
            job,
            settings.photo_dir,
            settings.derived_dir,
            settings.video_sample_frames,
        )

    def run_thumbnail(job: Job) -> bool:
        return thumbnails.make(
            sessions, job, settings.photo_dir, settings.derived_dir, settings.thumbnail_size
        )

    def run_clip(job: Job) -> bool:
        # Here, not at the top: see the module docstring.
        from photo_triage.ml import OnnxClip
        from photo_triage.pipeline import embed

        nonlocal embedder
        if embedder is None:
            embedder = OnnxClip(settings.models_dir, settings.clip_model, settings.worker_threads)
        return embed.embed(sessions, job, embedder, settings.photo_dir, settings.derived_dir)

    def run_quality(job: Job) -> bool:
        # Here, not at the top: see the module docstring.
        from photo_triage.ml import ModelMissingError, OnnxClip
        from photo_triage.ml.aesthetic import FakeHead, LinearHead
        from photo_triage.pipeline import quality
        from photo_triage.pipeline.junk import JunkDetector

        nonlocal junk, junk_loaded, head, head_loaded
        if not junk_loaded:
            junk_loaded = True
            try:
                # A text encoder of its own, dropped once the prompts are embedded,
                # unless the worker already has an embedder (the fake, in tests).
                texts = embedder or OnnxClip(
                    settings.models_dir, settings.clip_model, settings.worker_threads
                )
                junk = JunkDetector.embed(texts)
            except ModelMissingError as e:
                logger.warning("%s The junk scores stay empty.", e)
        if not head_loaded:
            head_loaded = True
            if settings.worker_fake_clip:
                head = FakeHead()
            else:
                try:
                    head = LinearHead.load(settings.models_dir, settings.clip_model)
                except ModelMissingError as e:
                    logger.warning("%s The aesthetic scores stay empty.", e)
        return quality.score(
            sessions,
            job,
            settings.photo_dir,
            settings.derived_dir,
            junk,
            head,
            settings.clip_model,
        )

    def run_faces(job: Job) -> bool:
        # Here, not at the top: see the module docstring.
        from photo_triage.ml.faces import FakeFaces, InsightFaces
        from photo_triage.pipeline import faces

        nonlocal face_model
        if face_model is None:
            face_model = (
                FakeFaces()
                if settings.worker_fake_clip
                else InsightFaces(
                    settings.models_dir, settings.worker_threads, settings.face_detection_threshold
                )
            )
        return faces.detect(
            sessions,
            job,
            face_model,
            settings.photo_dir,
            settings.derived_dir,
            settings.face_min_size,
            settings.face_detection_threshold,
        )

    def run_llm_tag(job: Job) -> bool:
        # Here, not at the top: see the module docstring.
        from photo_triage.ml.tagger import FakeTagger, OllamaTagger
        from photo_triage.pipeline import tagging

        nonlocal photo_tagger
        if photo_tagger is None:
            photo_tagger = (
                FakeTagger()
                if settings.worker_fake_clip
                else OllamaTagger(settings.ollama_url, settings.ollama_model)
            )
        return tagging.tag(
            sessions,
            job,
            photo_tagger,
            settings.photo_dir,
            settings.derived_dir,
            clock(),
            log,
            time.monotonic,
            queue,
            write_caption=settings.caption_writes != "off",
        )

    def run_layout(job: Job) -> None:
        # Here, not at the top: see the module docstring.
        from photo_triage.pipeline import layout

        layout.fit(sessions, settings.clip_model)

    def run_duplicates(job: Job) -> None:
        # Here, not at the top, like layout: it imports NumPy.
        from photo_triage.pipeline import duplicates
        from photo_triage.tuning import rules_in_force

        with sessions() as session:
            rules = rules_in_force(session, settings)
        duplicates.group(
            sessions, settings.clip_model, settings.duplicate_similarity_threshold, rules, clock()
        )

    def run_face_clusters(job: Job) -> bool:
        # Here, not at the top: it imports scikit-learn.
        from photo_triage.pipeline import face_clusters

        return face_clusters.cluster(sessions, settings.face_cluster_min_size, clock()).changed

    def run_recognize(job: Job) -> bool:
        # Here, not at the top: it imports NumPy.
        from photo_triage.pipeline import recognize

        return recognize.recognize(
            sessions,
            queue,
            settings.face_match_threshold,
            settings.face_match_borderline,
            clock(),
        ).changed

    def run_purge(job: Job) -> None:
        result = purge.purge(
            sessions,
            settings.trash_dir,
            settings.derived_dir,
            enabled=settings.exif_writes_enabled,
            now=clock(),
        )
        if result.purged or result.missing:
            logger.info(
                "Purged %d trashed items past retention (%d already gone from the trash)",
                result.purged + result.missing,
                result.missing,
            )

    def run_atlases(job: Job) -> None:
        # Here, not at the top, like layout: it imports NumPy.
        from photo_triage.pipeline import atlases

        atlases.build(sessions, settings.derived_dir)

    runners: dict[str, Runner] = {
        Stage.METADATA_WRITE: run_metadata_write,
        Stage.WALK: run_walk,
        Stage.SCAN: run_scan,
        Stage.METADATA_READ: run_metadata_read,
        Stage.FRAMES: run_frames,
        Stage.THUMBNAIL: run_thumbnail,
        Stage.CLIP: run_clip,
        Stage.QUALITY: run_quality,
        Stage.FACES: run_faces,
        Stage.LLM_TAG: run_llm_tag,
        Stage.LAYOUT: run_layout,
        Stage.ATLASES: run_atlases,
        Stage.DUPLICATES: run_duplicates,
        Stage.FACE_CLUSTERS: run_face_clusters,
        Stage.RECOGNIZE: run_recognize,
        Stage.PURGE: run_purge,
    }
    if settings.worker_noop_stage:
        runners[Stage.NOOP] = run_noop
    return runners
