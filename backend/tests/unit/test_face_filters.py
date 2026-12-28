"""The `faces` stage's filters and boxes (plan §6.9): which detected faces are kept,
and how a box becomes a share of the upright picture, EXIF orientation applied."""

from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from photo_triage.ml.faces import DetectedFace, FakeFaces, Picture
from photo_triage.pipeline.faces import kept, normalised, open_upright
from photo_triage.pipeline.regions import Box


def _face(width: float, height: float, score: float = 0.9) -> DetectedFace:
    return DetectedFace(
        left=10, top=10, right=10 + width, bottom=10 + height, score=score, landmarks=()
    )


def test_a_face_under_the_minimum_size_is_dropped() -> None:
    big, small = _face(40, 52), _face(39, 52)
    assert kept([big, small], scale=1.0, min_size_px=40, threshold=0.5) == [big]


def test_the_size_is_the_shorter_side() -> None:
    assert kept([_face(52, 39)], scale=1.0, min_size_px=40, threshold=0.5) == []


def test_the_size_is_in_the_original_pixels() -> None:
    # Decoded at half size, a 25 px face stands for 50 px of the original.
    face = _face(25, 30)
    assert kept([face], scale=2.0, min_size_px=40, threshold=0.5) == [face]
    assert kept([face], scale=1.0, min_size_px=40, threshold=0.5) == []


def test_a_face_under_the_score_threshold_is_dropped() -> None:
    sure, unsure = _face(60, 60, score=0.5), _face(60, 60, score=0.49)
    assert kept([sure, unsure], scale=1.0, min_size_px=40, threshold=0.5) == [sure]


def test_a_box_is_a_share_of_the_picture() -> None:
    face = DetectedFace(left=50, top=20, right=150, bottom=120, score=0.9, landmarks=())
    assert normalised(face, width_px=200, height_px=400) == Box(0.25, 0.05, 0.5, 0.25)


def test_a_box_past_the_edge_is_cut_to_the_picture() -> None:
    face = DetectedFace(left=-20, top=-10, right=120, bottom=90, score=0.9, landmarks=())
    assert normalised(face, width_px=100, height_px=100) == Box(0.0, 0.0, 1.0, 0.9)


def test_overlap() -> None:
    a = Box(0.0, 0.0, 0.2, 0.2)
    assert a.iou(a) == 1.0
    assert a.iou(Box(0.5, 0.5, 0.2, 0.2)) == 0.0
    assert a.iou(Box(0.1, 0.0, 0.2, 0.2)) == pytest.approx(1 / 3)


class BrightSquare:
    """Finds the bright square in a picture, where it is."""

    model = "bright"
    dim = 2

    def detect(self, picture: Picture) -> list[DetectedFace]:
        ys, xs = np.nonzero(picture[:, :, 0] > 200)
        return [
            DetectedFace(
                left=float(xs.min()),
                top=float(ys.min()),
                right=float(xs.max() + 1),
                bottom=float(ys.max() + 1),
                score=0.9,
                landmarks=(),
            )
        ]


def test_a_box_is_where_the_face_is_upright(tmp_path: Path) -> None:
    # Stored 300 x 200 with the square at its top left, and turned 90° clockwise to
    # show: upright it's 200 x 300, with the square at its top right.
    stored = np.zeros((200, 300, 3), np.uint8)
    stored[0:50, 0:50] = 255
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90° clockwise
    path = tmp_path / "turned.jpg"
    Image.fromarray(stored).save(path, exif=exif, quality=95)

    upright = open_upright(path)

    height, width = upright.picture.shape[:2]
    assert (width, height) == (200, 300)
    [face] = BrightSquare().detect(upright.picture)
    box = normalised(face, width, height)
    assert box.x == pytest.approx(0.75, abs=0.02)
    assert box.y == pytest.approx(0.0, abs=0.02)
    assert box.w == pytest.approx(0.25, abs=0.02)
    assert box.h == pytest.approx(50 / 300, abs=0.02)


def test_a_large_jpeg_is_decoded_smaller_and_scaled_back(tmp_path: Path) -> None:
    path = tmp_path / "large.jpg"
    Image.new("RGB", (4000, 3000), "grey").save(path)

    upright = open_upright(path)

    height, width = upright.picture.shape[:2]
    assert (width, height) == (2000, 1500)  # at least 1280 a side
    assert upright.scale == 2.0


def test_the_fake_finds_the_same_face_with_the_same_vector() -> None:
    picture = np.random.default_rng(0).integers(0, 255, (300, 400, 3), dtype=np.uint8)
    other = np.random.default_rng(1).integers(0, 255, (300, 400, 3), dtype=np.uint8)
    fake = FakeFaces()

    [face] = fake.detect(picture)
    vector = fake.embed(picture, [face])

    assert min(face.width, face.height) == pytest.approx(120)
    assert vector.shape == (1, 512)
    assert np.linalg.norm(vector[0]) == pytest.approx(1.0)
    assert np.array_equal(vector, fake.embed(picture, fake.detect(picture)))
    assert not np.array_equal(vector, fake.embed(other, fake.detect(other)))
    assert fake.embed(picture, []).shape == (0, 512)
