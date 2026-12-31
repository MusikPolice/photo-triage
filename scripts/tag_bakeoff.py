"""Tagging model bake-off (#267, plan §12 "Tagging model"). Dev only: the photos
are the real library's, and stay on the dev machine.

    uv run --no-sync --project backend python scripts/tag_bakeoff.py [--models M,...]
        [--out DIR] [--library DIR] [--tally FILE]

Picks a seeded sample of about 50 items from the dry run (its database, read-only,
and the library at `--library`, default /mnt/pictures, read-only) to cover people,
pets, documents, videos, places and events. A sample is kept in `DIR/sample.json`,
so later runs use the same items. Each model in `--models` (default `MODELS`) then
captions every item with the app's tagger (`photo_triage.ml.tagger`: the same
prompt, picture size and schema), in a fresh Ollama container of the pinned image
capped at `CPUS` CPUs, as on the NUC (plan §6.11), with the dev Ollama's models
volume, so a model is pulled once. Its answers are saved as they come, in
`DIR/results/`, so an interrupted run picks up where it stopped. `--gpu` gives the
container the host's NVIDIA GPU (Docker Desktop's WSL passthrough), to see what a
desktop with a graphics card could take on; its answers go in `DIR/results-gpu/`.

It prints, per model, numbers only, for the PR: answers and failures, the time to
load the model, the median seconds per item, items per minute and the container's
peak memory. And it writes `DIR/index.html`, which shows each item with every
model's caption and tags, in a shuffled order and unnamed, to pick the best of;
it keeps the choices in the browser and shows the tally, which `--tally FILE` (the
tally copied from the page) prints again for the PR.

A later round, of other models against the same sample, keeps the first page with
`--page round2.html`; each set of models keeps its own choices.

DIR defaults to ~/.cache/photo-triage/dry-run/tag-bakeoff, outside the repo. It
writes only there, and removes only the bake-off container it starts.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import json
import re
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from photo_triage.ml.clip import OnnxClip
from photo_triage.ml.tagger import OllamaTagger, TaggerError, TaggerUnavailableError, encode
from photo_triage.pipeline.embed import from_blob
from photo_triage.pipeline.faces import open_upright
from photo_triage.pipeline.frames import frame_path
from photo_triage.settings import DEFAULT_MODELS_DIR, DERIVED_FOLDER

DRY_RUN = Path.home() / ".cache/photo-triage/dry-run"
DEFAULT_OUT = DRY_RUN / "tag-bakeoff"
DEFAULT_LIBRARY = Path("/mnt/pictures")
ROOT = Path(__file__).resolve().parents[1]

MODELS = ("moondream", "qwen2.5vl:3b", "gemma3:4b")
"""plan §5's candidates, as Ollama names them."""
CPUS = 4
"""The NUC's cap for Ollama (`docker/ollama.yaml`)."""
MEMORY_CAP = "8g"
"""The default for `--memory`: above the stack's cap, so a model that needs more is
measured, not killed. A larger model (gemma3:12b's weights alone are 8.2 GB) needs
more."""
CONTAINER = "photo-triage-bakeoff-ollama"
PORT = 11436
VOLUME = "photo-triage-dev_ollama"
"""`just dev`'s Ollama models (compose.dev.yaml)."""
TIMEOUT_S = 900.0

SEED = 267
KINDS: dict[str, tuple[int, tuple[str, ...]]] = {
    "people": (14, ()),
    "pets": (6, ("a photo of a dog", "a photo of a cat")),
    "documents": (5, ()),
    "videos": (5, ()),
    "places": (6, ("a scenic landscape photo", "a photo of a city street")),
    "events": (6, ("a birthday party", "a wedding", "a family holiday dinner")),
    "anything": (8, ()),
}
"""Each kind's share of the sample, and for some the CLIP queries that find it:
an item is drawn from the `POOL` nearest the best of them."""
POOL = 60
DOCUMENT_SCORE = 0.6
"""`JUNK_THRESHOLD`: a "document" junk score above it."""


@dataclass(frozen=True)
class Sampled:
    position: int
    item_id: int
    kind: str
    path: str
    """Relative to the library, or for a video the frame's, relative to `derived`."""
    video: bool
    people: tuple[str, ...]


def connect() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DRY_RUN / 'data/photo-triage.db'}?mode=ro", uri=True)


def draw(db: sqlite3.Connection) -> list[Sampled]:
    rng = np.random.default_rng(SEED)
    photos = [
        r[0]
        for r in db.execute(
            "SELECT id FROM items WHERE status = 'active' AND media_type = 'photo' "
            "AND NOT damaged ORDER BY id"
        )
    ]
    chosen: dict[int, str] = {}

    def take(kind: str, candidates: list[int], count: int) -> None:
        free = [c for c in candidates if c not in chosen]
        for item in rng.choice(free, size=min(count, len(free)), replace=False):
            chosen[int(item)] = kind

    named = [
        r[0]
        for r in db.execute(
            "SELECT DISTINCT f.item_id FROM faces f JOIN people p ON p.id = f.person_id "
            "JOIN items i ON i.id = f.item_id WHERE NOT p.ignored AND i.status = 'active' "
            "AND i.media_type = 'photo' ORDER BY f.item_id"
        )
    ]
    take("people", named, KINDS["people"][0])
    documents = [
        r[0]
        for r in db.execute(
            "SELECT q.item_id FROM quality q JOIN items i ON i.id = q.item_id "
            "WHERE q.junk_label = 'document' AND q.junk_score > ? AND i.status = 'active' "
            "AND i.media_type = 'photo' ORDER BY q.item_id",
            (DOCUMENT_SCORE,),
        )
    ]
    take("documents", documents, KINDS["documents"][0])
    videos = [
        r[0]
        for r in db.execute(
            "SELECT DISTINCT i.id FROM items i JOIN item_frames f ON f.item_id = i.id "
            "WHERE i.status = 'active' AND i.media_type = 'video' ORDER BY i.id"
        )
    ]
    take("videos", videos, KINDS["videos"][0])

    ids, vectors = embeddings(db, set(photos))
    clip = OnnxClip(DEFAULT_MODELS_DIR, "ViT-B-32", threads=CPUS)
    for kind, (count, queries) in KINDS.items():
        if queries:
            best = (vectors @ clip.embed_texts(list(queries)).T).max(axis=1)
            take(kind, [int(i) for i in ids[np.argsort(-best)[:POOL]]], count)
    take("anything", photos, KINDS["anything"][0])

    sampled: list[Sampled] = []
    order = list(chosen)
    rng.shuffle(order)
    for position, item_id in enumerate(order, 1):
        sampled.append(describe(db, position, item_id, chosen[item_id]))
    return sampled


def embeddings(db: sqlite3.Connection, keep: set[int]) -> tuple[np.ndarray, np.ndarray]:
    ids: list[int] = []
    rows: list[np.ndarray] = []
    for item_id, blob in db.execute("SELECT item_id, vector FROM embeddings ORDER BY item_id"):
        if item_id in keep:
            ids.append(item_id)
            rows.append(from_blob(blob))
    return np.array(ids), np.stack(rows)


def describe(db: sqlite3.Connection, position: int, item_id: int, kind: str) -> Sampled:
    path, media_type = db.execute(
        "SELECT path, media_type FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    people = tuple(
        r[0]
        for r in db.execute(
            "SELECT DISTINCT p.name FROM faces f JOIN people p ON p.id = f.person_id "
            "WHERE f.item_id = ? AND NOT p.ignored ORDER BY p.name",
            (item_id,),
        )
    )
    if media_type == "video":
        indices = [
            r[0]
            for r in db.execute(
                "SELECT frame_index FROM item_frames WHERE item_id = ? ORDER BY frame_index",
                (item_id,),
            )
        ]
        frame = frame_path(Path(), item_id, indices[len(indices) // 2])
        return Sampled(position, item_id, kind, str(frame), True, people)
    return Sampled(position, item_id, kind, path, False, people)


def load_sample(out: Path) -> list[Sampled]:
    file = out / "sample.json"
    if file.exists():
        return [
            Sampled(**{**s, "people": tuple(s["people"])}) for s in json.loads(file.read_text())
        ]
    db = connect()
    try:
        sampled = draw(db)
    finally:
        db.close()
    out.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps([asdict(s) for s in sampled], indent=1))
    return sampled


def pictures(sampled: list[Sampled], library: Path, out: Path) -> dict[int, np.ndarray]:
    """Each item's upright picture, and its JPEG as sent, in `out/photos`."""
    folder = out / "photos"
    folder.mkdir(parents=True, exist_ok=True)
    found: dict[int, np.ndarray] = {}
    for s in sampled:
        source = DRY_RUN / "data" / DERIVED_FOLDER / s.path if s.video else library / s.path
        picture = open_upright(source).picture
        found[s.position] = picture
        jpeg = folder / f"{s.position:02d}.jpg"
        if not jpeg.exists():
            jpeg.write_bytes(encode(picture))
    return found


def ollama_image() -> str:
    match = re.search(r"image:\s*(\S+)", (ROOT / "docker/ollama.yaml").read_text())
    assert match, "no image in docker/ollama.yaml"
    return match.group(1)


def docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def fresh_container(memory: str, gpu: bool) -> OllamaTagger | None:
    """A new bake-off container (so its peak memory is this model's), once it answers.
    Without llama-server's prompt cache, as `docker/ollama.yaml` runs it."""
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
    docker(
        "run", "-d", "--name", CONTAINER, "--cpus", str(CPUS), "--memory", memory,
        "-e", "LLAMA_ARG_CACHE_RAM=0", "-p", f"127.0.0.1:{PORT}:11434",
        "-v", f"{VOLUME}:/root/.ollama", *(["--gpus", "all"] if gpu else []), ollama_image(),
    )  # fmt: skip
    probe = OllamaTagger(f"http://127.0.0.1:{PORT}", "probe")
    for _ in range(60):
        try:
            probe.has_model()
            return probe
        except TaggerUnavailableError:
            time.sleep(1)
    return None


def peak_memory_bytes() -> int:
    """The container's peak, counting the model file in the page cache, which the
    kernel can drop under a cap."""
    return int(docker("exec", CONTAINER, "cat", "/sys/fs/cgroup/memory.peak"))


def runner_peak_bytes() -> int:
    """The model runner's peak resident memory (`VmHWM`): what a cap must leave room
    for."""
    out = docker("exec", CONTAINER, "sh", "-c", "grep -h VmHWM /proc/[0-9]*/status")
    return max(int(line.split()[1]) for line in out.splitlines()) * 1024


def run_model(
    model: str,
    sampled: list[Sampled],
    found: dict[int, np.ndarray],
    out: Path,
    memory: str,
    gpu: bool,
) -> dict:
    file = out / ("results-gpu" if gpu else "results") / f"{model.replace(':', '_')}.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    result: dict = json.loads(file.read_text()) if file.exists() else {"model": model, "items": {}}
    left = [s for s in sampled if str(s.position) not in result["items"]]
    if left:
        if fresh_container(memory, gpu) is None:
            sys.exit(f"The bake-off Ollama didn't answer on port {PORT}")
        tagger = OllamaTagger(f"http://127.0.0.1:{PORT}", model, generate_timeout_s=TIMEOUT_S)
        print(f"{model}: pulling if needed, then {len(left)} items", flush=True)
        tagger.ensure_model()
        # The first call loads the model into memory: timed apart, not as an item.
        started = time.monotonic()
        with contextlib.suppress(TaggerError):
            tagger.tag(found[left[0].position][:64, :64])
        result["load_s"] = round(time.monotonic() - started, 1)
        if gpu:
            result["on_gpu"] = on_gpu(model)
        for n, s in enumerate(left, 1):
            started = time.monotonic()
            try:
                tagging = tagger.tag(found[s.position], s.people)
                entry: dict[str, object] = {
                    "description": tagging.description,
                    "tags": list(tagging.tags),
                }
            except TaggerError as e:
                entry = {"error": f"{type(e).__name__}: {e}"}
            entry["seconds"] = round(time.monotonic() - started, 2)
            result["items"][str(s.position)] = entry
            file.write_text(json.dumps(result, indent=1))
            print(f"  {model} {n}/{len(left)} {entry['seconds']:.0f} s", flush=True)
        result["peak_memory_bytes"] = max(result.get("peak_memory_bytes", 0), peak_memory_bytes())
        result["runner_peak_bytes"] = max(result.get("runner_peak_bytes", 0), runner_peak_bytes())
        file.write_text(json.dumps(result, indent=1))
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
    return result


def on_gpu(model: str) -> float:
    """How much of the loaded model is in the GPU's memory, from Ollama's `/api/ps`: 1.0
    when it all fits, less when the rest runs on the CPU."""
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/ps", timeout=10) as reply:
        loaded = json.load(reply)["models"]
    for m in loaded:
        if m["name"] == model or m["name"] == f"{model}:latest":
            return round(m["size_vram"] / m["size"], 2)
    return 0.0


def summary(results: list[dict], gpu: bool) -> str:
    hardware = f"{CPUS} CPUs and the GPU" if gpu else f"{CPUS} CPUs"
    lines = [
        f"{len(results[0]['items'])} items, {hardware}, Ollama {ollama_image().split(':')[-1]}",
        "",
        "| Model | Answers | Failures | Load (s) | Median s/item | Items/min | Runner peak "
        "| Container peak | On GPU |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        items = r["items"].values()
        failures = sum("error" in i for i in items)
        seconds = [i["seconds"] for i in items]
        median = statistics.median(seconds)
        per_min = 60 * len(seconds) / sum(seconds)
        peak = r.get("peak_memory_bytes", 0) / 2**30
        runner = r.get("runner_peak_bytes", 0) / 2**30
        lines.append(
            f"| {r['model']} | {len(seconds) - failures} | {failures} | {r.get('load_s', '?')} "
            f"| {median:.1f} | {per_min:.1f} | {runner:.1f} GB | {peak:.1f} GB "
            f"| {r['on_gpu']:.0%} |"
            if "on_gpu" in r
            else f"| {median:.1f} | {per_min:.1f} | {runner:.1f} GB | {peak:.1f} GB | - |"
        )
    return "\n".join(lines)


def write_page(sampled: list[Sampled], results: list[dict], out: Path, name: str) -> Path:
    rng = np.random.default_rng(SEED)
    rows: list[str] = []
    for s in sampled:
        order = list(range(len(results)))
        rng.shuffle(order)
        cells: list[str] = []
        for letter, index in zip("ABCDEFG", order, strict=False):
            r = results[index]
            entry = r["items"].get(str(s.position), {"error": "not run"})
            if "error" in entry:
                body = f'<p class="error">{html.escape(entry["error"][:300])}</p>'
            else:
                tags = ", ".join(html.escape(t) for t in entry["tags"])
                body = f"<p>{html.escape(entry['description'])}</p><p class=tags>{tags}</p>"
            cells.append(
                f'<label class=answer data-model="{html.escape(r["model"])}">'
                f'<input type=radio name="p{s.position}" value="{html.escape(r["model"])}">'
                f"<b>{letter}</b> <span class=name>{html.escape(r['model'])}</span>"
                f" <span class=time>{entry.get('seconds', '')} s</span>"
                f"{body}</label>"
            )
        cells.append(
            f'<label class="answer none"><input type=radio name="p{s.position}" value="none">'
            "<b>None</b> is good</label>"
        )
        who = f" · {html.escape(', '.join(s.people))}" if s.people else ""
        rows.append(
            f'<section><img src="photos/{s.position:02d}.jpg" loading=lazy alt="">'
            f"<div><h2>{s.position}. {html.escape(s.kind)}{who}</h2>"
            f"{''.join(cells)}</div></section>"
        )
    models = json.dumps([r["model"] for r in results])
    page = out / name
    page.write_text(PAGE.replace("ROWS", "\n".join(rows)).replace("MODELS", models))
    return page


PAGE = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Tagging bake-off</title>
<style>
body{font:15px/1.4 system-ui,sans-serif;margin:16px;background:#fafafa;color:#222}
section{display:flex;gap:16px;margin:0 0 24px;padding:12px;background:#fff;border-radius:8px}
img{width:360px;max-width:40vw;object-fit:contain;align-self:flex-start}
h2{font-size:15px;margin:0 0 8px}.answer{display:block;padding:6px 8px;margin:0 0 6px;
border:1px solid #ddd;border-radius:6px;cursor:pointer}.answer:has(input:checked){border-color:#2a6;
background:#efe}.answer p{margin:4px 0}.tags{color:#666}.error{color:#b33}.time{color:#999}
.name{display:none}body.revealed .name{display:inline;color:#36c}
#bar{position:sticky;top:0;background:#fafafa;padding:8px 0;z-index:1}
@media(max-width:700px){section{flex-direction:column}img{max-width:100%;width:100%}}
</style>
<div id=bar>Pick the best answer for each photo. <span id=done></span>
<button id=reveal>Reveal models</button> <button id=copy>Copy tally</button>
<pre id=tally></pre></div>
ROWS
<script>
const models = MODELS, key = "tag-bakeoff:" + models.join(",");
let saved = {};
try { saved = JSON.parse(localStorage.getItem(key) || "{}"); } catch {}
for (const [name, value] of Object.entries(saved)) {
  const input = document.querySelector(`input[name="${name}"][value="${value}"]`);
  if (input) input.checked = true;
}
function tally() {
  const counts = Object.fromEntries([...models, "none"].map(m => [m, 0]));
  const picked = document.querySelectorAll("input:checked");
  for (const input of picked) counts[input.value]++;
  const total = document.querySelectorAll("section").length;
  document.getElementById("done").textContent = `${picked.length} of ${total} judged.`;
  const text = Object.entries(counts).map(([m, n]) => `${m}: ${n}`).join("\\n");
  const shown = document.body.classList.contains("revealed");
  document.getElementById("tally").textContent = shown ? text : "";
  return `${picked.length} of ${total} judged\\n${text}`;
}
document.addEventListener("change", e => {
  saved[e.target.name] = e.target.value;
  try { localStorage.setItem(key, JSON.stringify(saved)); } catch {}
  tally();
});
document.getElementById("reveal").onclick = () => {
  document.body.classList.toggle("revealed");
  tally();
};
document.getElementById("copy").onclick = () => navigator.clipboard.writeText(tally());
tally();
</script>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--models", default=",".join(MODELS))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--library", type=Path, default=DEFAULT_LIBRARY)
    parser.add_argument(
        "--page", default="index.html", help="the page's file name in DIR, for another round"
    )
    parser.add_argument(
        "--memory", default=MEMORY_CAP, help="the container's memory cap, as docker takes it"
    )
    parser.add_argument("--gpu", action="store_true", help="give the container the NVIDIA GPU")
    parser.add_argument("--tally", type=Path, help="print a tally copied from the page")
    args = parser.parse_args()
    if args.tally:
        print(args.tally.read_text().strip())
        return
    out = args.out.expanduser().resolve()
    if out.is_relative_to(ROOT):
        sys.exit(f"--out must be outside the repo: {out}")
    sampled = load_sample(out)
    print(f"{len(sampled)} items: " + ", ".join(
        f"{kind} {sum(s.kind == kind for s in sampled)}" for kind in KINDS
    ), flush=True)  # fmt: skip
    found = pictures(sampled, args.library, out)
    results = [
        run_model(m.strip(), sampled, found, out, args.memory, args.gpu)
        for m in args.models.split(",")
    ]
    page = write_page(sampled, results, out, args.page)
    print()
    print(summary(results, args.gpu))
    print(f"\nThe page: {page}")


if __name__ == "__main__":
    main()
