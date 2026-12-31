"""Face detection and embedding (plan §5, §6.9), behind one interface:
`detect(picture)` finds each face's box, landmarks and score, and `embed(picture,
faces)` gives each a 512-d, L2-normalised vector, so a dot product is the cosine
similarity.

- `InsightFaces` runs InsightFace's `buffalo_l` pack with ONNX Runtime: SCRFD
  (`det_10g.onnx`) to detect, and ArcFace (`w600k_r50.onnx`) to embed each face
  after aligning it on its landmarks. `scripts/bootstrap.sh` puts the pack in
  `MODELS_DIR/insightface/buffalo_l`. Its models are built from the files with
  sessions of our own, not through `FaceAnalysis`, which expects its own directory
  layout (insightface 2.0).
- `FakeFaces` finds one face in the middle of every picture, with a vector derived
  from its pixels, for the default test suite (dev-environment §6).

A picture is an RGB array, `[height, width, 3]` of `uint8`, upright. Boxes and
landmarks are in its pixels.
"""

import hashlib
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import onnxruntime as ort  # pyright: ignore[reportMissingTypeStubs]
from numpy.typing import NDArray

from photo_triage.ml.clip import ModelMissingError

Picture = NDArray[np.uint8]
"""`[height, width, 3]`, RGB, upright."""

Vectors = NDArray[np.float32]
"""[n, dim], each row of length 1."""

PACK = "buffalo_l"
DETECTOR_FILE = "det_10g.onnx"
EMBEDDER_FILE = "w600k_r50.onnx"
DETECTION_INPUT_PX = 640
"""The square SCRFD sees each picture scaled into, as `FaceAnalysis` uses it. A face
much under 1% of a picture's long edge is too small for it to find."""
NMS_THRESHOLD = 0.4
"""SCRFD's overlap above which the weaker of two boxes is dropped, its default."""


@dataclass(frozen=True)
class DetectedFace:
    """A face found in a picture, in its pixels."""

    left: float
    top: float
    right: float
    bottom: float
    score: float
    """The detector's confidence, 0 to 1."""
    landmarks: tuple[tuple[float, float], ...]
    """Five points, `(x, y)`: the eyes, the nose and the corners of the mouth, from
    the face's own left to right. ArcFace aligns the face on them."""

    @property
    def width(self) -> float:
        return self.right - self.left

    @property
    def height(self) -> float:
        return self.bottom - self.top


class FaceModel(Protocol):
    @property
    def model(self) -> str:
        """The models' name, e.g. `buffalo_l`, which the stage's version records."""
        ...

    @property
    def dim(self) -> int: ...

    def detect(self, picture: Picture) -> list[DetectedFace]:
        """Every face the detector finds at or above its score floor, best first."""
        ...

    def embed(self, picture: Picture, faces: Sequence[DetectedFace]) -> Vectors:
        """One vector per face, in order."""
        ...


def pack_dir(models_dir: Path) -> Path:
    return models_dir / "insightface" / PACK


class InsightFaces:
    """SCRFD and ArcFace from `models_dir/insightface/buffalo_l`. It finds faces
    scoring `score_floor` or more. Each ONNX Runtime session uses `threads` threads
    (`WORKER_THREADS`, plan §6.11). The models load on first use."""

    def __init__(self, models_dir: Path, threads: int, score_floor: float) -> None:
        folder = pack_dir(models_dir)
        missing = [f for f in (DETECTOR_FILE, EMBEDDER_FILE) if not (folder / f).is_file()]
        if missing:
            raise ModelMissingError(
                f"No InsightFace {' or '.join(missing)} in {folder}. Run "
                "scripts/bootstrap.sh, or copy the models folder there (`just models`)."
            )
        self._folder = folder
        self._threads = threads
        self._score_floor = score_floor
        self._detector: Any = None
        self._embedder: Any = None

    @property
    def model(self) -> str:
        return PACK

    @property
    def dim(self) -> int:
        return 512

    def detect(self, picture: Picture) -> list[DetectedFace]:
        boxes, points = self._detector_model().detect(
            _bgr(picture), input_size=(DETECTION_INPUT_PX, DETECTION_INPUT_PX)
        )
        faces: list[DetectedFace] = []
        for box, landmarks in zip(boxes, points, strict=True):
            left, top, right, bottom, score = (float(v) for v in box)
            faces.append(
                DetectedFace(
                    left=left,
                    top=top,
                    right=right,
                    bottom=bottom,
                    score=score,
                    landmarks=tuple((float(x), float(y)) for x, y in landmarks),
                )
            )
        return sorted(faces, key=lambda f: -f.score)

    def embed(self, picture: Picture, faces: Sequence[DetectedFace]) -> Vectors:
        if not faces:
            return np.zeros((0, self.dim), np.float32)
        from insightface.utils import face_align  # pyright: ignore[reportMissingTypeStubs]

        embedder = self._embedder_model()
        bgr = _bgr(picture)
        side = int(embedder.input_size[0])
        rows: list[NDArray[Any]] = []
        for face in faces:
            landmarks = np.array(face.landmarks, np.float32)
            with warnings.catch_warnings():
                # scikit-image's, on the call InsightFace aligns with.
                warnings.simplefilter("ignore", FutureWarning)
                crop = face_align.norm_crop(bgr, landmark=landmarks, image_size=side)  # pyright: ignore[reportUnknownMemberType]
            # One at a time: the model declares a batch of one, and ONNX Runtime
            # warns about every larger batch.
            rows.append(np.asarray(embedder.get_feat(crop)))
        return _normalised(np.concatenate(rows))

    def _detector_model(self) -> Any:
        if self._detector is None:
            from insightface.model_zoo.scrfd import SCRFD  # pyright: ignore[reportMissingTypeStubs]

            path = self._folder / DETECTOR_FILE
            # Our session for every input size, not one built per size.
            detector: Any = SCRFD(
                model_file=str(path), session=self._session(path), static_shape_sessions=False
            )
            detector.prepare(
                -1,
                input_size=(DETECTION_INPUT_PX, DETECTION_INPUT_PX),
                det_thresh=self._score_floor,
                nms_thresh=NMS_THRESHOLD,
            )
            self._detector = detector
        return self._detector

    def _embedder_model(self) -> Any:
        if self._embedder is None:
            from insightface.model_zoo import (  # pyright: ignore[reportMissingTypeStubs]
                arcface_onnx,
            )

            path = self._folder / EMBEDDER_FILE
            self._embedder = arcface_onnx.ArcFaceONNX(
                model_file=str(path), session=self._session(path)
            )
        return self._embedder

    def _session(self, path: Path) -> ort.InferenceSession:
        options: Any = ort.SessionOptions()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        options.intra_op_num_threads = self._threads
        options.inter_op_num_threads = 1
        return ort.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )


def _bgr(picture: Picture) -> NDArray[np.uint8]:
    """OpenCV's channel order, which InsightFace expects."""
    return np.ascontiguousarray(picture[:, :, ::-1])


def _normalised(vectors: NDArray[Any]) -> Vectors:
    vectors = vectors.astype(np.float32).reshape(len(vectors), -1)
    return (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).astype(np.float32)


FAKE_FACE_SHARE = 0.4
"""The side of `FakeFaces' face, as a share of the picture's short side: 96 px in
the fixtures' 320 by 240 videos, over `FACE_MIN_SIZE` (80)."""
FAKE_SCORE = 0.9


class FakeFaces:
    """One square face in the middle of every picture, a little above centre, with
    a vector derived from a hash of its pixels: the same face always gives the same
    vector, and a different one a different vector (dev-environment §6)."""

    def __init__(self, model: str = "fake", dim: int = 512) -> None:
        self._model = model
        self._dim = dim

    @property
    def model(self) -> str:
        return self._model

    @property
    def dim(self) -> int:
        return self._dim

    def detect(self, picture: Picture) -> list[DetectedFace]:
        height, width = picture.shape[:2]
        side = FAKE_FACE_SHARE * min(width, height)
        left, top = (width - side) / 2, (height - side) / 2 - side / 4
        right, bottom = left + side, top + side
        eye_y, mouth_y = top + side * 0.4, top + side * 0.75
        return [
            DetectedFace(
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                score=FAKE_SCORE,
                landmarks=(
                    (left + side * 0.3, eye_y),
                    (left + side * 0.7, eye_y),
                    (left + side * 0.5, top + side * 0.55),
                    (left + side * 0.35, mouth_y),
                    (left + side * 0.65, mouth_y),
                ),
            )
        ]

    def embed(self, picture: Picture, faces: Sequence[DetectedFace]) -> Vectors:
        if not faces:
            return np.zeros((0, self._dim), np.float32)
        rows: list[NDArray[np.float64]] = []
        for face in faces:
            crop = picture[
                max(0, int(face.top)) : max(0, int(face.bottom)),
                max(0, int(face.left)) : max(0, int(face.right)),
            ]
            digest = hashlib.sha256(f"{crop.shape}".encode())
            digest.update(np.ascontiguousarray(crop).tobytes())
            seed = int.from_bytes(digest.digest()[:16])
            rows.append(np.random.default_rng(seed).standard_normal(self._dim))
        return _normalised(np.array(rows).reshape(len(faces), self._dim))
