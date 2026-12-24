#!/usr/bin/env python3
"""Generate the tier-1 synthetic fixtures (dev-environment §4), as `just fixtures` does.

    make_synthetic_fixtures.py [--out DIR]

Writes about 30 small photos and videos, drawn from fixed seeds, into DIR
(default backend/tests/fixtures/synthetic/), where they're committed. Pillow and
pillow-heif draw and encode the images, ffmpeg the videos, and exiftool adds the
metadata. The `faces/` set is cropped from public-domain NASA photos instead
(faces/SOURCES.md), downloaded once into FACE_SOURCES_DIR and checked against
their SHA-256. The output is byte-identical from run to run, as long as the tools are
the versions pinned in versions.env and backend/uv.lock, so the script refuses to
run with any other exiftool or ffmpeg.

Every file is built in a temporary folder and then copied into DIR. Files in DIR
that aren't part of the set are reported, and the script exits 1 without
deleting them: remove them with `git rm`.

Run it from the backend's environment (`uv run --project backend`), which has
Pillow and pillow-heif.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pillow_heif
from PIL import ExifTags, Image, ImageDraw, ImageEnhance, ImageFilter

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "backend" / "tests" / "fixtures" / "synthetic"
VERSIONS_ENV = REPO_ROOT / "versions.env"

PHOTO_SIZE = (640, 480)
VIDEO_SIZE = (320, 240)
JPEG_QUALITY = 80
HEIC_QUALITY = 50
CAMERA = ["-Make=Synthetic", "-Model=Fixture Cam 1"]
FACE_SOURCES_DIR = Path(
    os.environ.get("FACE_SOURCES_DIR", Path.home() / ".cache" / "photo-triage" / "fixture-sources")
)
# The face photos' long edge: large enough that every face to be kept is well over
# FACE_MIN_SIZE (40 px), small enough to keep the set under a megabyte.
FACE_PHOTO_EDGE = 512


# --- Tools ------------------------------------------------------------------------


def pinned_versions() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in VERSIONS_ENV.read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and not line.startswith("#"):
            pins[name.strip()] = value.strip()
    return pins


def tool_versions() -> dict[str, str]:
    """The versions of the exiftool and ffmpeg on PATH, as versions.env writes them."""
    exiftool = subprocess.run(["exiftool", "-ver"], capture_output=True, text=True, check=True)
    ffmpeg = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, check=True)
    # "ffmpeg version 7.0.2-static https://johnvansickle.com/ffmpeg/ ..."
    ffmpeg_version = ffmpeg.stdout.split()[2].removesuffix("-static")
    return {"EXIFTOOL_VERSION": exiftool.stdout.strip(), "FFMPEG_VERSION": ffmpeg_version}


def version_problems() -> list[str]:
    pins = pinned_versions()
    try:
        have = tool_versions()
    except (OSError, subprocess.CalledProcessError) as e:
        return [f"exiftool and ffmpeg must be on PATH ({e}); run scripts/bootstrap.sh"]
    return [
        f"{name.removesuffix('_VERSION').lower()} is {have[name]}, but versions.env pins "
        f"{pins[name]}; run scripts/bootstrap.sh"
        for name in have
        if have[name] != pins[name]
    ]


def exiftool(path: Path, *args: str) -> None:
    subprocess.run(
        ["exiftool", "-q", "-overwrite_original", *args, str(path)],
        check=True,
    )


def ffmpeg(path: Path, *args: str) -> None:
    # One thread and bitexact flags, so the encoders and muxers write the same bytes
    # every time, with no encoder name or creation time. No SIMD (`-cpuflags 0`,
    # x264's `asm=0`): the AAC and H.264 encoders pick code paths by CPU, and those
    # give different bytes on different machines.
    subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-y", "-cpuflags", "0",
            *args,
            "-threads", "1", "-x264-params", "threads=1:asm=0",
            "-map_metadata", "-1",
            "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
            str(path),
        ],
        check=True,
    )  # fmt: skip


# --- Drawing ----------------------------------------------------------------------


def scene(seed: int, size: tuple[int, int] = PHOTO_SIZE) -> Image.Image:
    """A landscape of sky, sun, hills and blocks, different for every seed."""
    rng = random.Random(seed)
    width, height = size
    image = Image.new("RGB", size)
    draw = ImageDraw.Draw(image)
    top = (rng.randrange(40, 120), rng.randrange(100, 180), rng.randrange(180, 255))
    bottom = (rng.randrange(180, 255), rng.randrange(150, 230), rng.randrange(100, 200))
    for y in range(height):
        t = y / height
        colour = tuple(round(a + (b - a) * t) for a, b in zip(top, bottom, strict=True))
        draw.line([(0, y), (width, y)], fill=colour)
    sun = (rng.randrange(width // 8, width * 7 // 8), rng.randrange(height // 10, height // 3))
    radius = rng.randrange(height // 16, height // 8)
    draw.ellipse(
        [sun[0] - radius, sun[1] - radius, sun[0] + radius, sun[1] + radius],
        fill=(255, rng.randrange(200, 250), rng.randrange(80, 160)),
    )
    for layer in range(3):
        base = height * (5 + layer) // 9
        points = [(0, height)]
        for x in range(0, width + 1, width // 8):
            points.append((x, base + rng.randrange(-height // 10, height // 10)))
        points.append((width, height))
        shade = 60 + 40 * layer
        draw.polygon(points, fill=(shade // 3, shade, shade // 2))
    for _ in range(rng.randrange(4, 9)):
        x, y = rng.randrange(width), rng.randrange(height // 2, height)
        w, h = rng.randrange(width // 30, width // 10), rng.randrange(height // 20, height // 6)
        colour = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
        draw.rectangle([x, y - h, x + w, y], fill=colour, outline=(20, 20, 20), width=2)
    # Fine grain, like a camera sensor's, so the photo has detail for blur to remove.
    grain = np.random.default_rng(seed).normal(0, 6, (height, width, 1))
    pixels = np.asarray(image, dtype=np.float64) + grain
    return Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8))


def portrait(seed: int) -> Image.Image:
    """A scene with a face-like oval in it, for the face region."""
    image = scene(seed)
    draw = ImageDraw.Draw(image)
    draw.ellipse(FACE_BOX, fill=(224, 182, 150), outline=(90, 60, 40), width=3)
    left, top, right, bottom = FACE_BOX
    eye_y = top + (bottom - top) * 2 // 5
    for eye_x in (left + (right - left) // 3, left + (right - left) * 2 // 3):
        draw.ellipse([eye_x - 6, eye_y - 4, eye_x + 6, eye_y + 4], fill=(40, 30, 30))
    mouth_y = top + (bottom - top) * 3 // 4
    draw.arc(
        [left + 30, mouth_y - 12, right - 30, mouth_y + 8], 20, 160, fill=(120, 40, 40), width=3
    )
    return image


# The face's box in pixels, and as the MWG region writes it: normalised centre and size.
FACE_BOX = (320, 120, 448, 288)
FACE_AREA = {"X": 0.6, "Y": 0.425, "W": 0.2, "H": 0.35}


def screenshot() -> Image.Image:
    """Flat colours, a status bar and lines of text, like a phone screenshot."""
    rng = random.Random(7)
    width, height = 390 * 2, 844 * 2
    image = Image.new("RGB", (width, height), (250, 250, 250))
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, width, 90], fill=(30, 30, 30))
    draw.text((40, 30), "9:41", fill=(255, 255, 255), font_size=36)
    draw.rectangle([0, 90, width, 220], fill=(0, 122, 255))
    draw.text((40, 130), "Messages", fill=(255, 255, 255), font_size=48)
    y = 260
    while y < height - 160:
        mine = rng.random() < 0.5
        w = rng.randrange(width // 3, width * 3 // 4)
        x = width - w - 40 if mine else 40
        h = 70 + 40 * rng.randrange(3)
        fill = (0, 122, 255) if mine else (229, 229, 234)
        draw.rounded_rectangle([x, y, x + w, y + h], radius=30, fill=fill)
        text = " ".join("word"[: rng.randrange(2, 5)] * rng.randrange(1, 3) for _ in range(5))
        draw.text((x + 24, y + 20), text, fill=(255, 255, 255) if mine else (0, 0, 0), font_size=30)
        y += h + 30
    draw.rectangle([0, height - 120, width, height], fill=(240, 240, 240))
    return image


def burst_frame(index: int) -> Image.Image:
    """One frame of a burst: a window onto one larger scene, a few pixels further on."""
    wide = scene(100, (PHOTO_SIZE[0] + 40, PHOTO_SIZE[1] + 20))
    x, y = 6 * index, 3 * index
    return wide.crop((x, y, x + PHOTO_SIZE[0], y + PHOTO_SIZE[1]))


# --- Writers ----------------------------------------------------------------------


def jpeg(image: Image.Image) -> Callable[[Path], None]:
    return lambda path: image.save(path, "JPEG", quality=JPEG_QUALITY)


def heic(image: Image.Image) -> Callable[[Path], None]:
    # x265 gives the same bytes with or without SIMD, but say so rather than rely on it.
    return lambda path: image.save(path, "HEIF", quality=HEIC_QUALITY, enc_params={"x265:asm": "0"})


def png(image: Image.Image) -> Callable[[Path], None]:
    return lambda path: image.save(path, "PNG")


def truncated_jpeg(image: Image.Image) -> Callable[[Path], None]:
    """A JPEG cut off before its picture data starts: the header reads, the pixels
    don't, so it can't be scanned at all."""

    def write(path: Path) -> None:
        image.save(path, "JPEG", quality=JPEG_QUALITY)
        data = path.read_bytes()
        path.write_bytes(data[: data.index(b"\xff\xda")])  # up to Start Of Scan

    return write


def damaged_jpeg(image: Image.Image, taken_at: str) -> Callable[[Path], None]:
    """A JPEG cut off halfway through its picture data, as an interrupted copy leaves
    it: the top of the picture decodes, the rest doesn't (#95)."""

    def write(path: Path) -> None:
        # The date goes in before the cut: exiftool won't write to a broken file.
        exif = Image.Exif()
        exif.get_ifd(ExifTags.IFD.Exif)[ExifTags.Base.DateTimeOriginal] = taken_at
        image.save(path, "JPEG", quality=JPEG_QUALITY, exif=exif)
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])

    return write


def video(seconds: int, pattern: str, tone_hz: int) -> Callable[[Path], None]:
    """A test pattern with a tone: H.264 and AAC, at low resolution."""
    width, height = VIDEO_SIZE
    return lambda path: ffmpeg(
        path,
        "-f", "lavfi", "-i", f"{pattern}=size={width}x{height}:rate=10:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency={tone_hz}:duration={seconds}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "32k", "-shortest",
    )  # fmt: skip


# --- Face photos ----------------------------------------------------------------


@dataclass(frozen=True)
class FaceSource:
    """A public-domain NASA photo, from images.nasa.gov, at its `~large` size."""

    nasa_id: str
    sha256: str

    @property
    def url(self) -> str:
        return f"https://images-assets.nasa.gov/image/{self.nasa_id}/{self.nasa_id}~large.jpg"

    def path(self) -> Path:
        """The downloaded photo, fetched once and checked against its checksum."""
        path = FACE_SOURCES_DIR / f"{self.nasa_id}.jpg"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            request = urllib.request.Request(self.url, headers={"User-Agent": "photo-triage"})
            with urllib.request.urlopen(request, timeout=60) as response:
                data = response.read()
            if hashlib.sha256(data).hexdigest() != self.sha256:
                raise SystemExit(f"{self.url} doesn't match its pinned checksum")
            path.write_bytes(data)
        elif hashlib.sha256(path.read_bytes()).hexdigest() != self.sha256:
            raise SystemExit(f"{path} doesn't match its pinned checksum; delete it")
        return path


FACE_SOURCES = {
    s.nasa_id: s
    for s in [
        FaceSource(
            "jsc2005e02663", "44118c2eb9e4a46edbb424a3bd33c5f377cb7b378b9b12c59a974ceb3fdbce93"
        ),
        FaceSource(
            "iss014e16250", "1df5cf225711b94cb0b972db1f3044903179f1b2d7ae1f5f81df625535e59a90"
        ),
        FaceSource(
            "jsc2012e096604", "a6f51bae47e346c99e6f4170dd7fe30e6d4c7bfd9a11e359510ea75adb09144b"
        ),
        FaceSource(
            "KSC-20240404-PH-NAS01_0001",
            "7fca09bbb14eae39dd1a0094964a57855c4a13648cb6d9e34f9ea37552783b76",
        ),
        FaceSource(
            "JSC2001-03044", "bfa54a65fab60f098e513096fdb491b0ea570cf19597a10bb477d055853adb97"
        ),
        FaceSource(
            "iss016-s-002a", "0b9bf2ee94700b165d1d8c181ab6b4bfcbafd19b84527ee2280914bd4215170c"
        ),
        FaceSource(
            "nhq201610250015", "94e9dbd566ed1d03043dcc10b35f199dd546d67f5eadda5c4bf05e9ba1edc9bc"
        ),
        FaceSource(
            "iss052e031832", "ea44d16b6a9338afd5299916f8f5c07b249352954f67b08739e07ca917eac25e"
        ),
        FaceSource(
            "jsc2009e107049", "40f8be887dc2259352a1a56a532da9896b09fdbf32d086675655f2aa41bf4ed0"
        ),
        FaceSource(
            "iss041-s-002", "ad3e9475b3e26e3caefb12b81f8b039c2b380b6afe3fc9b0d956a00addbd6a09"
        ),
        FaceSource(
            "KSC-2009-5110", "a96a2118adb54f1d2145635ed794811ceea2759215ec9ce3a0f13e3df1c64f74"
        ),
        FaceSource(
            "iss071e183650", "59d34125e7c461d9f545e07f4cca1a61e81bb98e7165471e7a99e2bd7b8b839c"
        ),
    ]
}


def face_photo(
    nasa_id: str, crop: tuple[int, int, int, int] | None, edge: int = FACE_PHOTO_EDGE
) -> Callable[[Path], None]:
    """A JPEG cut from a NASA photo (left, top, right, bottom, in its pixels) and
    shrunk so its long edge is at most `edge`."""

    def write(path: Path) -> None:
        with Image.open(FACE_SOURCES[nasa_id].path()) as source:
            image = source.convert("RGB")
        if crop:
            image = image.crop(crop)
        scale = min(1.0, edge / max(image.size))
        if scale < 1:
            size = (round(image.width * scale), round(image.height * scale))
            image = image.resize(size, Image.Resampling.LANCZOS)
        image.save(path, "JPEG", quality=JPEG_QUALITY, optimize=True)

    return write


# Who each face photo shows, and when (from NASA's captions).
FACES = [
    # (path, NASA id, crop, taken); the person is the file name's first word
    ("faces/williams-2004.jpg", "jsc2005e02663", (145, 0, 1283, 1813), "2004:09:22 12:00:00"),
    ("faces/williams-2007.jpg", "iss014e16250", (233, 6, 903, 1111), "2007:03:08 12:00:00"),
    ("faces/williams-2012.jpg", "jsc2012e096604", None, "2012:02:22 12:00:00"),
    (
        "faces/williams-2024.jpg",
        "KSC-20240404-PH-NAS01_0001",
        (433, 0, 919, 750),
        "2024:04:04 12:00:00",
    ),
    ("faces/whitson-2001.jpg", "JSC2001-03044", None, "2001:11:28 12:00:00"),
    ("faces/whitson-2007.jpg", "iss016-s-002a", (164, 0, 1034, 1369), "2007:06:01 12:00:00"),
    ("faces/whitson-2016.jpg", "nhq201610250015", (221, 214, 701, 997), "2016:10:25 12:00:00"),
    ("faces/whitson-2017.jpg", "iss052e031832", (561, 6, 942, 614), "2017:08:05 12:00:00"),
    ("faces/wilmore-2009.jpg", "jsc2009e107049", (0, 0, 930, 1277), "2009:05:04 12:00:00"),
    ("faces/wilmore-2014.jpg", "iss041-s-002", (1083, 379, 1335, 788), "2014:01:21 12:00:00"),
    (
        "faces/wilmore-2024.jpg",
        "KSC-20240404-PH-NAS01_0001",
        (970, 0, 1588, 807),
        "2024:04:04 12:00:01",
    ),
    # Wilmore in profile.
    (
        "faces/wilmore-2009-profile.jpg",
        "KSC-2009-5110",
        (1250, 0, 1648, 962),
        "2009:09:11 12:00:00",
    ),
]


# The other face photos: who is in them, left to right, and the faces a detector
# should keep.
FACE_GROUPS = {
    "faces/wilmore-williams-2024.jpg": (
        "iss071e183650",
        "Butch Wilmore (top) and Suni Williams",
        "2024-06-13",
    ),
    "faces/background-face.jpg": (
        "KSC-2009-5110",
        "A man in front, and one behind him about 31 px tall: under FACE_MIN_SIZE (40)",
        "2009-09-11",
    ),
}
PEOPLE = {"williams": "Suni Williams", "whitson": "Peggy Whitson", "wilmore": "Butch Wilmore"}


def face_sources_md() -> str:
    lines = [
        "# Face fixtures",
        "",
        "Generated by `scripts/make_synthetic_fixtures.py` (`just fixtures`), which",
        "downloads each NASA photo below, checks its SHA-256, crops and shrinks it.",
        "",
        "Every source is a NASA photo from https://images.nasa.gov, taken by NASA",
        "employees as part of their duties: a work of the US federal government, so",
        "in the public domain (17 U.S.C. § 105). NASA's media guidelines ask that it",
        'be credited ("NASA") and not used to imply endorsement; they\'re used here',
        "only as test fixtures. Credit: NASA.",
        "",
        "| File | Shows | NASA ID | Taken |",
        "|---|---|---|---|",
    ]
    for path, nasa_id, _, when in FACES:
        who = PEOPLE[Path(path).stem.split("-")[0]]
        if path.endswith("-profile.jpg"):
            who += ", in profile"
        lines.append(f"| `{Path(path).name}` | {who} | {nasa_id} | {when[:10].replace(':', '-')} |")
    for path, (nasa_id, who, day) in FACE_GROUPS.items():
        lines.append(f"| `{Path(path).name}` | {who} | {nasa_id} | {day} |")
    lines += ["", "Source URLs are `https://images-assets.nasa.gov/image/ID/ID~large.jpg`.", ""]
    return "\n".join(lines)


def text(content: str) -> Callable[[Path], None]:
    def write(path: Path) -> None:
        path.write_text(content, encoding="utf-8")

    return write


# --- The set ----------------------------------------------------------------------


@dataclass(frozen=True)
class Fixture:
    path: str
    write: Callable[[Path], None]
    exiftool_args: list[str] = field(default_factory=list[str])


def taken(when: str) -> list[str]:
    return [f"-DateTimeOriginal={when}", f"-CreateDate={when}"]


def fixtures() -> list[Fixture]:
    width, height = PHOTO_SIZE
    area = ",".join(f"{k}={FACE_AREA[k]}" for k in "XYWH")
    region = (
        f"-XMP-mwg-rs:RegionInfo={{AppliedToDimensions={{W={width},H={height},Unit=pixel}},"
        f"RegionList=[{{Area={{{area},Unit=normalized}},Name=Alex Example,Type=Face}}]}}"
    )
    keywords = ["beach", "sunset", "café"]
    iptc_utf8 = ["-charset", "iptc=UTF8", "-IPTC:CodedCharacterSet=UTF8"]
    return [
        # Six distinct scenes, with ordinary camera metadata.
        *(
            Fixture(
                f"scenes/scene-{n:02}.jpg",
                jpeg(scene(n)),
                [*CAMERA, *taken(f"2024:0{n}:1{n} 1{n}:00:00")],
            )
            for n in range(1, 7)
        ),
        # A burst: five frames a second apart, each shifted a few pixels.
        *(
            Fixture(
                f"burst/burst-{n + 1:02}.jpg",
                jpeg(burst_frame(n)),
                [*CAMERA, *taken(f"2024:07:04 18:30:0{n}")],
            )
            for n in range(5)
        ),
        # Poor quality versions of scene 1, and a screenshot.
        Fixture(
            "quality/blurred.jpg",
            jpeg(scene(1).filter(ImageFilter.GaussianBlur(6))),
            [*CAMERA, *taken("2024:08:01 10:00:00")],
        ),
        Fixture(
            "quality/overexposed.jpg",
            jpeg(ImageEnhance.Brightness(scene(1)).enhance(2.6)),
            [*CAMERA, *taken("2024:08:01 10:00:01")],
        ),
        Fixture(
            "quality/underexposed.jpg",
            jpeg(ImageEnhance.Brightness(scene(1)).enhance(0.2)),
            [*CAMERA, *taken("2024:08:01 10:00:02")],
        ),
        Fixture(
            "quality/screenshot.jpg",
            jpeg(screenshot()),
            ["-Software=Synthetic OS 1", "-DateTimeOriginal=2024:08:02 09:41:00"],
        ),
        # Metadata a person or another tool already wrote, for the scanner to import.
        Fixture(
            "metadata/keywords.jpg",
            jpeg(scene(11)),
            [
                *CAMERA,
                *taken("2024:09:01 12:00:00"),
                *iptc_utf8,
                *(f"-IPTC:Keywords={k}" for k in keywords),
                *(f"-XMP-dc:Subject={k}" for k in keywords),
            ],
        ),
        Fixture(
            "metadata/keywords.heic",
            heic(scene(12)),
            [*CAMERA, *taken("2024:09:02 12:00:00"), *(f"-XMP-dc:Subject={k}" for k in keywords)],
        ),
        Fixture(
            "metadata/face-region.jpg",
            jpeg(portrait(13)),
            [
                *CAMERA,
                *taken("2024:09:03 12:00:00"),
                region,
                "-XMP-iptcExt:PersonInImage=Alex Example",
            ],
        ),
        # Each step of the capture-time fallback (plan §6.1), and orientations.
        # No date tag, at a path as elodie files it: in its `YYYY/Month/` folder,
        # named with a UTC time.
        Fixture("dates/2019/April/2019-04-15_10-20-30-no-dates.jpg", jpeg(scene(21)), CAMERA),
        Fixture(
            "dates/create-date-only.jpg",
            jpeg(scene(22)),
            [*CAMERA, "-EXIF:CreateDate=2023:05:06 07:08:09"],
        ),
        Fixture(
            "dates/modify-date-only.jpg",
            jpeg(scene(23)),
            [*CAMERA, "-EXIF:ModifyDate=2022:03:04 05:06:07"],
        ),
        Fixture(
            "orientation/rotated-90.jpg",
            jpeg(scene(24).rotate(90, expand=True)),
            [*CAMERA, *taken("2024:10:01 12:00:00"), "-Orientation#=6"],
        ),
        Fixture(
            "orientation/bad-orientation.jpg",
            jpeg(scene(25)),
            [*CAMERA, *taken("2024:10:02 12:00:00"), "-Orientation#=9"],
        ),
        # HEIC, as an iPhone writes it.
        Fixture(
            "heic/scene.heic",
            heic(scene(31)),
            ["-Make=Apple", "-Model=iPhone 15", *taken("2024:11:01 08:00:00")],
        ),
        Fixture(
            "heic/no-dates.heic",
            heic(scene(32)),
            ["-Make=Apple", "-Model=iPhone 15"],
        ),
        # Videos: a few seconds of test pattern and tone.
        Fixture(
            "video/clip.mov",
            video(3, "testsrc2", 440),
            ["-QuickTime:CreateDate=2024:12:01 15:00:00"],
        ),
        Fixture(
            "video/clip.mp4",
            video(2, "smptebars", 660),
            ["-QuickTime:CreateDate=2024:12:02 16:00:00"],
        ),
        Fixture(
            "video/keywords.mp4",
            video(2, "rgbtestsrc", 880),
            [
                "-QuickTime:CreateDate=2024:12:03 17:00:00",
                *(f"-XMP-dc:Subject={k}" for k in keywords),
            ],
        ),
        # Files the scanner must cope with: one cut short with part of its picture,
        # one with none of it, and an unsupported type.
        Fixture("broken/damaged.jpg", damaged_jpeg(scene(43), "2012:07:27 02:24:36")),
        Fixture("broken/truncated.jpg", truncated_jpeg(scene(41))),
        Fixture("broken/unsupported.png", png(scene(42))),
        # Real faces (faces/SOURCES.md): three people across the years, two of them
        # together, and a face too small to keep (under FACE_MIN_SIZE) behind a
        # larger one.
        *(
            Fixture(path, face_photo(nasa_id, crop), taken(when))
            for path, nasa_id, crop, when in FACES
        ),
        Fixture("faces/SOURCES.md", text(face_sources_md())),
        Fixture(
            "faces/wilmore-williams-2024.jpg",
            face_photo("iss071e183650", None, edge=640),
            taken("2024:06:13 12:00:00"),
        ),
        Fixture(
            "faces/background-face.jpg",
            face_photo("KSC-2009-5110", (0, 150, 500, 1000), edge=638),
            taken("2009:09:11 12:00:01"),
        ),
    ]


# --- Main -------------------------------------------------------------------------


def generate(out: Path, items: list[Fixture]) -> list[str]:
    """Write `items` into `out` and return the paths of files there that aren't among them."""
    with tempfile.TemporaryDirectory(prefix="synthetic-fixtures-") as tmp:
        staging = Path(tmp)
        for item in items:
            path = staging / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            item.write(path)
            if item.exiftool_args:
                exiftool(path, *item.exiftool_args)
        for item in items:
            target = out / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            data = (staging / item.path).read_bytes()
            if not target.exists() or target.read_bytes() != data:
                target.write_bytes(data)
    wanted = {item.path for item in items}
    return sorted(
        str(p.relative_to(out))
        for p in out.rglob("*")
        if p.is_file() and str(p.relative_to(out)) not in wanted
    )


def face_sources_cached() -> bool:
    return all((FACE_SOURCES_DIR / f"{s}.jpg").exists() for s in FACE_SOURCES)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the tier-1 synthetic fixtures.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="default: %(default)s")
    parser.add_argument(
        "--skip-faces",
        action="store_true",
        help="leave out faces/, whose sources are downloaded (for a check without the network)",
    )
    args = parser.parse_args(argv)

    problems = version_problems()
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    pillow_heif.register_heif_opener()
    items = fixtures()
    if args.skip_faces:
        items = [item for item in items if not item.path.startswith("faces/")]
    strays = generate(args.out, items)
    print(f"Wrote {len(items)} fixtures to {args.out}")
    if strays:
        print(
            "These files aren't part of the set; remove them with `git rm`:\n  "
            + "\n  ".join(strays),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
