## 1. Problem Statement

A family photo and video library of 10,000–100,000 items has accumulated several classes of problems that make it hard to use:

- **Low-quality photos**: bad lighting, soft focus, poor framing, very low resolution, or "technically fine but pointless" shots (screenshots, receipts, pocket shots). These are genuine candidates for deletion but require human judgment before acting.
- **Near-duplicates**: groups of 3–20 photos that are visually near-identical, typically the result of burst-shooting. These are not bitwise copies, so hash deduplication won't catch them.
- **No way to explore or search**: the library is organized chronologically by elodie, but there is no way to query it by content ("photos of Tony at the beach") or to browse it by what's *in* it. iPhones do this natively via on-device ML; the goal is to replicate — and go beyond — that capability against the full archival library.
- **Unidentified faces**: the library contains many people who have never been systematically tagged, so person-based search is impossible.

The library is managed using [elodie](https://github.com/jmathai/elodie), which organizes files by year/month based solely on EXIF data and maintains no external database. Any tooling built on top of it must respect this constraint: **permanent metadata must live in the files (EXIF/IPTC/XMP), not in a proprietary sidecar or database.**

---

## 2. Goals

1. **Explore the library visually**: a zoomable 2D similarity map of every photo and video, where visually/semantically similar items sit near each other, with search, filters, and overlays layered on top. This is the app's front door.
2. **Search by content** with free text, combining image embeddings (CLIP), LLM-generated tags, and face names.
3. Produce a human-reviewable **quality queue** of low-quality or junk photos, with a simple Keep / Skip / Delete flow and a stated reason for each flag.
4. Detect and surface **near-duplicate groups** with a side-by-side picker to choose which to keep.
5. **Identify faces** across the library: detect, cluster, label clusters by name, and write names and face regions to the files.
6. Use a **local vision LLM** to generate descriptive tags and captions and commit them to file metadata, so they outlive the app.
7. Make the (weeks-long) initial processing of the library **observable**: clear progress, throughput, and ETA for every pipeline.

### Non-goals

- Cloud sync or upload
- Replacing elodie's import/organization workflow
- A general-purpose photo editor
- Automatic deletion without human confirmation
- Authentication in v1 (but see §10 for the hooks that enable it later)

---

## 3. Deployment Environment

| Property | Value |
|---|---|
| Host OS | Ubuntu Linux |
| Hardware | Intel NUC-class machine, Intel Comet Lake UHD integrated graphics |
| GPU | None — CPU-only inference |
| Deployment | Docker Compose on the home media server (shared with other services) |
| Library size | 10,000–100,000 items (JPEG, HEIC, MOV/MP4) |
| Existing tooling | elodie (EXIF-based, no database) |
| Access pattern | Web UI from phone and desktop browsers, LAN only in v1 |

The absence of a GPU is the most significant constraint. All ML workloads must be CPU-viable, and all long-running work is done by a resumable background worker — never in a blocking API call. Because the host also serves media, background work must be throttled and schedulable (§6.11).

---

## 4. Architecture Overview

Two Docker Compose services:

**`app`** — Python/FastAPI application serving the REST API and the built frontend bundle, plus the background worker (same image, separate process or container via a `command:` override). Mounts the photo library read/write. The trash is a hidden folder inside the library by default (§6.8). Persists SQLite state and derived artifacts (thumbnails, atlases, embeddings, layout) to `DATA_DIR`, a bind-mounted host folder, so the database and config sit in one folder that can be backed up. Regenerable files go in their own subdirectory of it, so a backup can skip them.

**`ollama`** — Ollama model server for LLM tagging. Persists models to a named volume. No GPU flags.

The app writes metadata directly into files using `exiftool`. Files are never copied; the only file moves are to/from the trash directory (§6.8), and they're renames on the same filesystem.

### State storage philosophy

SQLite is **workflow scaffolding and index storage** — scan progress, job queues, embeddings, clusters, layout coordinates, write queue. It is not the source of truth for permanent metadata. Everything that should outlive the app is written into the files:

| Data | Lives in |
|---|---|
| Tags, captions | File metadata (§6.10) |
| Person names, face regions | File metadata (§6.10) |
| "Reviewed / keep" decisions | File metadata (custom XMP field) |
| Embeddings, layout, clusters, queues | SQLite / derived-data volume (regenerable) |

A complete database loss should cost only compute time, never human decisions.

---

## 5. Technology Choices

### Backend

| Concern | Choice | Rationale |
|---|---|---|
| Language | Python | Best ecosystem for image processing and local ML; consistent with elodie. |
| Web framework | FastAPI | Async, dependency injection, OpenAPI docs, SSE support for live progress. |
| Database | SQLite via SQLAlchemy (WAL mode) | Zero-config, file-based, sufficient for a household tool. |
| Vector storage | Embeddings in SQLite blobs + in-memory numpy matrix (§12: measured against `sqlite-vec`) | 100k × 512 float32 ≈ 200 MB; brute-force cosine via matrix multiply is milliseconds–seconds. No ANN index needed at this scale. |
| Metadata I/O | `exiftool` (persistent `-stay_open` process) | Gold standard; handles JPEG, HEIC, and QuickTime/MP4 metadata. |
| Image loading | Pillow + `pillow-heif`, OpenCV | Pillow for I/O and thumbnails (HEIC via plugin); OpenCV for blur/exposure scoring. |
| Video | `ffmpeg` / `ffprobe` | Frame sampling, poster frames, metadata. |
| Image embeddings | CLIP ViT-B/32 (open_clip) via ONNX Runtime | ~5–20 img/s on CPU. Powers the map, text search, duplicates, aesthetic and junk scoring. |
| Layout | UMAP (`umap-learn`) | Projects CLIP embeddings to 2D for the map. |
| Face detection/embedding | InsightFace (SCRFD + ArcFace) via ONNX Runtime, behind a pluggable interface | Much better than dlib HOG on children, profiles, and small faces; CPU-viable. Model weights are non-commercial licensed — fine for personal use. |
| Face clustering | HDBSCAN (or DBSCAN) on ArcFace embeddings | Density-based, noise-tolerant; no need to pre-specify the number of people. |
| LLM tagging | Ollama + small vision model: Gemma 3 4B, chosen over moondream and Qwen2.5-VL 3B on real family photos (§12) | Local, no data leaves the network. See §6.6 for throughput implications. |

### Frontend

| Concern | Choice |
|---|---|
| Build | Vite + TypeScript |
| UI framework | Svelte |
| Map rendering | deck.gl (WebGL) |

Built assets are produced in a multi-stage Docker build and served by FastAPI as static files. Responsive: the map supports exploration on phones; triage queues are fully phone-friendly (a second household member doing review is a goal).

### Why CLIP *and* an LLM?

They play different roles:

- **CLIP is an index.** Fast (whole library in hours), deterministic, and great at visual/semantic similarity and free-text queries ("sunset", "snowy", "birthday cake"). Its vectors are not human-readable and are regenerable, so they live in SQLite.
- **LLM tags are metadata.** Slow (weeks for the full library), sometimes wrong, but human-readable and portable. They're written into the files so other tools (digiKam, Lightroom, Immich) and future-you can use them.
- **Face names are hard filters.** "Tony" is an exact constraint that neither CLIP nor the LLM can supply.

Search blends all three (§6.5).

---

## 6. Feature Modules

### 6.1 Library Scanner

Walks `PHOTO_DIR` recursively and registers every supported file (JPEG, HEIC, MOV, MP4). It never walks `TRASH_DIR`, which may be inside `PHOTO_DIR` (§6.8), so a trashed file isn't seen as moved. It also skips, at any depth, Synology's system folders (names starting with `@`, such as `@eaDir`, which holds a thumbnail of every photo, plus `#recycle` and `#snapshot`) and hidden folders (names starting with `.`), so a NAS setting change can't register thousands of NAS thumbnails as photos.

**Identity.** Each item is identified by a **content hash** of its decoded pixel data (for video: hash of the media stream, excluding metadata atoms). This is stable across metadata writes (ours and others') and across elodie moving/renaming files. `(path, mtime, size)` is used as a cheap "maybe changed?" pre-check; only when it changes is the content hash recomputed. A known content hash at a new path is treated as a move, not a new item — all history is preserved — when the item that had it is no longer at its old path. If it still is, the new file is an exact copy and becomes an item of its own, so duplicate grouping (§6.7) can offer to remove one. A file changed in place keeps its item and takes the new hash.

**Per item, the scanner records:** path, type, dimensions, duration (video), `taken_at_local` (`DateTimeOriginal` → `CreateDate` → `DateTime` → elodie filename prefix → `YYYY/Month/` folder → file mtime), existing keywords/people/regions/review markers already in the file. Videos take `taken_at_local` from `Keys:CreationDate`, which phones write in local time, then from `QuickTime:CreateDate`, which QuickTime stores in UTC and is converted to `TZ`, then the same fallbacks as photos. A file with no date tag takes the dates elodie filed it by, since the user sets dates as files are imported: the `YYYY-MM-DD_HH-MM-SS-` prefix of its name, as written (elodie's UTC, not converted, so it stays in elodie's month), then the 1st of its `YYYY/Month/` folder's month (English month names, as elodie writes them). The folder wins over a prefix from another month, since moving a file to another month's folder is how its date gets corrected. A file's mtime is read in `TZ`.

**Damaged photos.** A photo whose file is cut short, so only the top of its picture decodes, is still scanned: its hash covers what decodes, its thumbnails and embedding come from that, with the missing part grey, and it's recorded as `damaged`. Phase 5's junk review and Phase 3's filters can list damaged photos for the user to replace from a backup. A file with no picture data at all can't be hashed, so its scan fails and is parked.

A scan is a batch `walk` job, which lists the library and compares it with `items`, plus one `scan` job per new or changed file, which hashes it, and then a `metadata_read` job, which reads what's recorded above from inside the file. So scanning shows progress, throughput and ETA like every other stage (§7). The scanner itself is cheap; heavy per-item work (thumbnails, CLIP, quality, faces, tagging) is enqueued as separate pipeline stages (§6.11).

**Discovery.** A scheduled nightly incremental scan (`SCAN_SCHEDULE`, cron syntax) plus a "Scan now" button. Files that have disappeared are marked missing (not deleted from the DB) until a later scan confirms they're gone or finds them at a new path.

**Videos.** Get full parity with photos: `ffmpeg` samples `VIDEO_SAMPLE_FRAMES` frames (default 5, evenly spaced, skipping first/last 5%) in a `frames` job after the scan, into the derived files (§4), and no closer than a frame apart, so a very short clip gives fewer. Each downstream stage runs over those frames. Aggregation rules: CLIP embedding = mean of frame embeddings; quality = median of frame scores; faces = union across frames (deduplicated per person); LLM tagging uses the most representative frame (closest to mean embedding).

### 6.2 Thumbnails & Atlases

- Per-item thumbnails at `THUMBNAIL_SIZE` (default 400px long edge) plus a tiny map thumbnail (64px), stored in the derived-data volume.
- For the map, 64px thumbnails are packed into texture **atlases** (e.g. 4096×4096 sheets, 4,096 thumbs each) regenerated after layout changes, so the browser loads a few dozen images instead of 100k.

### 6.3 CLIP Embeddings

Every photo (and video, via frame mean) gets a 512-d L2-normalized CLIP embedding. Stored in SQLite; loaded into an in-memory numpy matrix by the API process for search and similarity. This single pass drives the map, text search, near-neighbor browsing, duplicate detection, aesthetic scoring, and junk detection.

### 6.4 Exploration Map (primary UI)

The app's home screen: every item as a point in a 2D layout produced by UMAP over CLIP embeddings, so similar images cluster together.

**Layout.** UMAP is **re-fit whenever the embedded items change**: once a scan's new items are all embedded (or ones have gone missing), when nothing that leads to an embedding is still queued. During the initial backfill it also re-fits each time the embedded items have grown by 25% and by at least 1,000 since the last fit, so the map shows whatever has been embedded so far and grows as processing continues, in about ten fits over 33k items. A fit takes about a minute on CPU for 33k points. Each re-fit is **warm-started from the current map**, so photos already on it stay roughly in place: they start where they are, each new photo starts beside its most similar ones, and the result is aligned to the old map's orientation. Measured on the real library, adding 30 photos moves the median photo 3% of the map's width, against 18% for a fit from scratch. Small shifts between re-fits are accepted. Layout coordinates are stored per item; the frontend fetches them as a compact binary array.

**Rendering (level of detail).** Zoomed out: colored dots. Zoomed in past a threshold: dots are replaced by thumbnails from the atlases. Tapping/clicking opens the lightbox.

**Search.** A search bar on the map. Results **highlight in place** — matches glow, everything else dims — so the layout (and your spatial memory of it) stays fixed. A result count and "fly to best match" affordance are shown.

**Filters.** Date-range slider and person chips; these stack with text search (dim non-matching items).

**Color-by overlays.** Year, person, quality score, duplicate group, pipeline status (e.g. "not yet tagged"), media type.

**Lightbox & similarity walk.** Opening an item shows it full-size with metadata, tags, people, and a strip of its nearest CLIP neighbors. Clicking a neighbor opens it and re-centers the map on it — a way to wander through the library. A **Move to trash** button trashes the open item (§6.8), closing the lightbox with an undo, so a phone can trash one item at a time.

**Lasso select → bulk actions** (desktop only). Draw around a region to select items, then: move to trash, add/remove a tag, or assign to a person. (No "send to the quality review queue": items bad enough to lasso are trashed from the lasso.)

**Device split.** Phones: pan, pinch-zoom, search, filters, lightbox. Desktop: all of the above plus lasso and bulk actions. Performance target: smooth pan/zoom with 100k points on a mid-range phone.

### 6.5 Search

Hybrid query pipeline:

1. **Person filter** — names that match labeled people become hard filters (`PersonInImage`).
2. **Keyword match** — terms matched against LLM tags, captions, and existing keywords (SQLite FTS5).
3. **CLIP similarity** — the full query text is embedded with CLIP's text encoder and scored against all image embeddings.
4. Scores are blended (keyword hits boost CLIP rank); results above a similarity floor are "matches" for highlighting.

Search works from day one on CLIP alone and improves as LLM tagging and face labeling progress.

### 6.6 LLM Tagging

The lowest-priority pipeline stage. For each item, send an image (or representative video frame) to Ollama with a prompt requesting JSON:

- `description`: one plain-language sentence
- `tags`: flat list of lowercase keywords (setting, objects, activities, colors, weather, time of day; people by role/appearance)

If faces in the image are already labeled, names are included in the prompt context so the caption can use them.

Tags are written **flat, mixed with existing keywords** (§6.10), and accumulate across runs. SQLite records every tag the app has written (item, tag, source, model, timestamp) so that AI-added tags can be listed or removed later, even though the file doesn't distinguish them.

**Throughput reality check.** At 1–4 items/min on CPU, 100k items is **~17–70 days of continuous running**; restricted to an 8-hour overnight window it's **~2–6 months**. This is why search must not depend on tagging, why quiet hours are optional (§6.11), and why the progress UI (§7) must give an honest ETA. Model choice should be re-evaluated on real photos against speed.

### 6.7 Duplicate Detection

Uses CLIP embeddings only. Pairs with cosine similarity ≥ `DUPLICATE_SIMILARITY_THRESHOLD` (default 0.98, calibrated on the real library in Phase 4, #157) are linked; connected components (union-find) of size ≥ 2 become duplicate groups. Computed blockwise via matrix multiply (100k² similarity in chunks) — seconds to minutes, no LSH needed.

Within a group, items are ranked by quality score to recommend the best keeper.

**Review UI.** Side-by-side grid (swipeable on phone), recommended pick highlighted, actions: keep selected / trash the rest, keep all (marks group reviewed), skip.

### 6.8 Quality Review

**Signals** (each normalized 0–1):

| Signal | Method |
|---|---|
| Blur | Laplacian variance on grayscale, `tanh(variance / 200)` |
| Exposure | Fraction of pixels clipped at 0 or 255; penalty beyond 2% either end. Also a penalty for a mean brightness that is very low or very high, since a dark photo often isn't clipped: sensor noise keeps its shadows off black |
| Resolution | Megapixels, logistic curve centered at 2 MP |
| Aesthetic | LAION aesthetic predictor (small MLP on CLIP embeddings) |
| Junk | CLIP zero-shot vs. prompts: document, accidental/pocket shot, blank frame, and ordinary photos: "a photo" plus decoys for ordinary pictures CLIP otherwise takes for junk (bright sky, overexposed, black and white, snow, white wall, people, landscape, room). Screenshot, receipt and whiteboard prompts count as ordinary: on the real library almost everything they matched was an ordinary photo (#179), but their prompts still take those pictures from the kinds that are flagged. A blank frame also has no edges: CLIP calls washed-out skies and greyscale photos blank frames too, so that kind counts only when the blur score is below 0.2 |

A composite score (weights configurable) plus junk probability decide entry into the queue (`QUALITY_THRESHOLD`, `JUNK_THRESHOLD`). Each flagged item displays **why** it was flagged ("blurry", "likely document", "overexposed"), which also helps calibrate thresholds.

**Tuning.** The Quality page's Tune panel has a slider for each weight and both thresholds. As they move, it previews how many items would be flagged, by reason, before anything is saved. Save stores the values for everyone, with the actor, in place of the environment's (§9), so the queue, the lightbox's reasons and the map's quality colouring all use them; the environment's values are the defaults, and Reset goes back to them.

**Review UI.** One item at a time, worst-first, phone-friendly. Keep / Delete, and Undo of the last decision; no Skip. Keep says the flag was a false positive: it writes a reviewed marker to the file (§6.10) so it's never re-queued, even after a DB rebuild. Delete moves it to the trash. Undoing a Keep takes its marker back out, and undoing a Delete restores the item; either way it returns to the queue.

**Deletion = move to trash.** All deletes (quality, duplicates, lasso, the lightbox's Move to trash) move the file to `TRASH_DIR`, preserving its relative path. The trash view lists trashed items with restore. Items are permanently purged after `TRASH_RETENTION_DAYS` (default 30), by a daily purge job. While `EXIF_WRITES_ENABLED` is off, the purge is a dry run too: it logs each file it would delete and deletes nothing, so nothing irreversible happens to a library file until writes are enabled. Moving to the trash isn't blocked, since a restore undoes it.

**Trash location.** `TRASH_DIR` defaults to `PHOTO_DIR/.photo-triage-trash`, a hidden folder on the same filesystem as the library, so moving a file to or from the trash is a rename. A move is always a rename: if the trash is on another filesystem, the move fails rather than falling back to copy and delete, which would be slow for large videos and could be left half-done. Startup warns when the trash is on another filesystem, and refuses a `TRASH_DIR` that is `PHOTO_DIR` or contains it. A trash inside the library is safe because the scanner skips it (§6.1) and elodie only imports new files, never walking the existing library.

### 6.9 Face Identification

Face detection and embedding are behind a **pluggable interface** (`detect(image) → [bbox, landmarks, score]`, `embed(face) → vector`); v1 implementation is InsightFace (SCRFD + ArcFace, 512-d).

1. **Detect & embed** — per item (per sampled frame for video). Faces below `FACE_MIN_SIZE` or detection score threshold are dropped. Existing face regions found in the file (e.g. from Apple Photos/digiKam exports) are imported as pre-labeled seeds.
2. **Cluster** — HDBSCAN over unassigned embeddings (cosine distance). Noise points become singletons.
3. **Label** (UI) — cluster cards sorted by size, each a grid of face crops. Actions: name the cluster (autocomplete existing people), merge clusters (drag or multi-select), split out selected faces, mark "not a face" / "ignore this person". After naming, the UI suggests other clusters likely to be the same person ("Is this also Tony?"). Cards of background faces (strangers in crowd shots) are hidden unless asked for: a card is shown only if its largest face is at least a share of its picture's shorter side that falls as the card holds more faces — 10% for one face, 7% for two, 5% for three or four, any size for five or more (#238; on the real library's dry run this hid 2,762 of 3,314 cards to name). Their faces are still detected, clustered and recognised.
4. **Recognize** — new/unassigned faces are matched to labeled people by nearest labeled faces (k-NN, more robust than centroids across age ranges). Matches within threshold are auto-assigned; borderline matches go to a confirmation queue. Runs automatically after each detection batch.

Naming writes to the file: `XMP-iptcExt:PersonInImage`, the person's name as a keyword, and the face bounding box as an MWG region (`XMP-mwg-rs:RegionInfo`, type `Face`).

**Limitations.** Very small background faces, heavy occlusion, and extreme angles will be missed. Age progression (a person photographed 20 years apart) may split into multiple clusters — the merge flow and k-NN recognition with labeled examples across ages mitigate this.

### 6.10 Metadata Write-back

All file metadata writes go through a **write queue** in SQLite, applied by the worker:

- `exiftool -overwrite_original_in_place` (no `_original` backup files littering the library; preserves inode/permissions), file mtime preserved. exiftool's `-P` keeps the mtime only to the whole second, so the worker restores the exact `file_mtime_ns` itself after each write.
- `EXIF_WRITES_ENABLED=false` dry-run mode: writes are queued and logged but not applied, and the trash isn't purged — for early testing against the real library.
- A **write log** records before/after values for every field changed, enabling audit and revert.
- Writes to the same file are coalesced.

**Field mapping:**

| Data | JPEG | HEIC | MOV / MP4 |
|---|---|---|---|
| Tags | `IPTC:Keywords` + `XMP-dc:Subject` | `XMP-dc:Subject` | `XMP-dc:Subject` + `Keys:Keywords` (one comma-separated string) |
| Caption | `XMP-dc:Description` + `EXIF:ImageDescription` | same as JPEG | `XMP-dc:Description` |
| People | `XMP-iptcExt:PersonInImage` + keyword | same | same |
| Face regions | `XMP-mwg-rs:RegionInfo` | same | — (names only: a video's faces are on single frames) |
| Reviewed marker | `XMP-phototriage:Reviewed` (e.g. `quality,duplicates`) | same | same |

Verified with exiftool 13.59 in Phase 2 (`tests/integration/test_metadata_writeback.py`): every field above round-trips on each container, and the pixels, media streams, inode and mtime are unchanged. Two mappings differ from the JPEG one:

- **HEIC has no IPTC.** exiftool writes nothing for `IPTC:Keywords` there, without a warning, so HEIC tags are XMP only.
- **QuickTime keywords are a single string.** `Keys:Keywords` (what `QuickTime:Keywords` writes) and `ItemList:Keyword` each hold one value, so the tags are joined with `, ` for QuickTime-only readers, and `XMP-dc:Subject` is the list that's read back.

`XMP-phototriage` is defined in `photo_triage/files/exiftool.config`, passed to every exiftool call with `-config`. Its namespace URI is `https://github.com/MusikPolice/photo-triage/xmp/1.0/`, and it never changes once files carry it.

### 6.11 Background Worker & Scheduling

A **single worker** processes a persistent, priority-ordered job queue in SQLite. Pipeline stages per item form a dependency chain:

```
walk ─► scan ─┬─► metadata_read
              ├─► frames (videos) ─┐
              └────────────────────┴─► thumbnail ─► clip ─┬─► quality/junk
                                                          ├─► faces ─► recognize
                                                          └─► (layout re-fit, duplicate grouping, atlases — batch jobs)
                                                    llm_tag (lowest priority; waits for faces when available)
metadata writes (high priority, small)
```

- **Priority order:** metadata writes > walk > metadata reads > scan > video frames, thumbnails, layout re-fit and atlases > CLIP > quality > faces > duplicate grouping > LLM tagging. So the map and search become usable first, and tagging trickles in behind. Metadata reads come before the scans still to do, so on a first pass each item's capture date is read soon after its scan, not after the last one. Layout and atlases run ahead of CLIP so the map grows during a backfill; they're queued only when due (§6.4), so they take little from it.
- **Resource limits:** CPU/memory caps via Compose (`cpus:`, `mem_limit:`); `WORKER_THREADS` for ONNX/BLAS. The app has no CPU cap unless `APP_CPUS` sets one, and its threads (`APP_THREADS`) default to what the cap allows, read from the container's cgroup, or with no cap to every core but one, left for the media server (#249). A thread count above the container's cap makes BLAS far slower, not faster: the kernel keeps pausing the extra threads. The worker sets the OpenMP, BLAS and numba thread variables from it at startup, but ONNX Runtime ignores those: every ONNX Runtime session must be created with `intra_op_num_threads=WORKER_THREADS`.
- **Quiet hours:** optional `WORKER_QUIET_HOURS` lists the times when the household is using the host, in its local time (`TZ`), e.g. `Mon-Fri 17:00-02:00; Sat-Sun 07:00-02:00`. Each period names the days it starts on, and one whose end is at or before its start ends the next day. The whole worker stays idle during them, and a job already running finishes. Unset means it always runs.
- **Pause / resume** from the UI or the command line, globally or per stage. A pause is stored in `worker_controls`, so it survives a restart, and a job already running finishes.
- **Resumable:** job state is durable; the worker picks up where it left off after restart. Failed jobs retry with backoff, then park in an error list. A run cut short by the worker dying counts as a failed attempt, so a job that keeps killing the worker (e.g. running it out of memory) ends up parked rather than retried forever.
- **Reconciled from outputs:** each stage queues the next when it finishes, so new items flow straight through. Behind that, the worker reconciles every per-item stage with what it has already produced, at startup, after each library walk, and on `just worker reconcile`. Each per-item stage has a version, plus a fingerprint of any setting its output depends on (e.g. `CLIP_MODEL`), and its done job records the version it ran at and when its output for the item last changed. A stage is due for an active item when every stage it reads from is done, and it has no done job at its current version that's newer than their output, and no parked job at that version. So deploying a new stage, or a fix that bumps a stage's version, re-runs it on the existing library with no user action, then the stages after it; a job lost between stages, e.g. in a crash, is queued again. A run that reproduces its output keeps the old time: a moved file, or one whose metadata alone changed, keeps its content hash, so the stages that read it don't run again. Reading the metadata does: every scan queues it, since a scan runs only for a file that's new or changed. A stage that runs for only some kinds of item (`frames`, for videos) is due only for those, and the stages after it don't wait for it on the others. Metadata writes and batch jobs aren't reconciled.

---

## 7. Progress & Monitoring

The initial processing of a large library will take **weeks** (LLM tagging possibly months). Progress must be visible at a glance and in detail.

**Global status indicator.** A compact indicator in the app header, visible from every view: overall "library readiness" and whether the worker is running, paused, waiting for quiet hours to end ("Quiet until 02:00"), or stopped (the worker process isn't running, from a heartbeat it writes every few seconds). Tapping it opens the Activity page.

**Activity page.** One row per pipeline stage (scan, thumbnails, CLIP, quality, faces, recognition, LLM tagging, metadata writes, and each batch job: the library walk, layout re-fit, duplicate grouping, atlases):

- done / total, with a progress bar, and counts of pending, in-progress, errored, skipped
- **throughput** (rolling average, items/min) and **ETA** — computed against the hours outside quiet hours, not wall-clock (e.g. "~23 nights remaining" rather than a misleading "~8 days")
- currently processing item (thumbnail + path)
- last run / next scheduled run for batch jobs (layout re-fit, duplicate grouping, nightly scan)
- per-stage pause/resume

Above the rows, one estimate of when the worker will be through **all the work queued now**, across every stage, counted the same way against quiet hours. The stages share one worker, so each stage's own ETA counts the work queued ahead of it, and this one sums every stage's remaining items at its throughput. A stage with no throughput yet isn't counted, and the estimate says it's a minimum.

**Library coverage summary.** "What can I do yet?" in plain terms: e.g. "Map & search: 100% · Faces detected: 64% · Tagged: 8% · Duplicates reviewed: 12 of 140 groups".

**History.** A daily chart of items processed per stage (so you can see whether overnight runs happened and how fast they went), stored in a small `job_stats` table. It holds one row per stage per UTC hour, and the browser groups the hours into the viewer's local days, so an overnight run isn't split at UTC midnight and the server needs no timezone setting.

**Errors.** A browsable list of failed items with the error, retry button, and "ignore" option (e.g. corrupt files).

**Live updates.** The frontend receives progress via Server-Sent Events (`/api/events`); no polling storm from multiple open tabs.

**Map integration.** The "pipeline status" color-by overlay (§6.4) shows spatially which items are still unprocessed.

**Optional notifications (later).** A webhook hook (`NOTIFY_WEBHOOK_URL`, e.g. ntfy/Gotify/Home Assistant) for milestones ("CLIP pass complete — map is ready") and error spikes.

---

## 8. Data Model

```
items
  id, content_hash, path, media_type (photo | video)  -- content_hash: null until the
                                                      -- scan hashes the file; not unique,
                                                      -- since exact copies are items too
  file_size_bytes, file_mtime_ns, width, height, duration_s, orientation  -- orientation: EXIF 1-8, photos
  taken_at_local, first_seen_at, last_seen_at, missing_since
  damaged                     -- a photo that decodes only partly (file cut short)
  status (active | trashed | purged | missing)
  reviewed (json)             -- review kinds the file is marked with (§6.10), as read

item_frames                       -- videos only
  id, item_id, frame_index, timestamp_s

embeddings
  item_id, model, vector (blob)   -- CLIP; video = frame mean

layout
  item_id, x, y, layout_version

quality                            -- signals only; the composite, whether it's
  item_id, blur, exposure,         --   flagged and why are computed when read,
  dark_clipped_fraction,           --   from QUALITY_WEIGHTS and the thresholds
  bright_clipped_fraction,
  mean_brightness, resolution,
  aesthetic, junk_label, junk_score

reviews                            -- quality + duplicate decisions
  id, item_id, kind (quality | duplicate), decision (keep | delete | skip),
  actor, decided_at, undone_at     -- an undone decision no longer counts
quality_leases                     -- a queued item a reviewer is looking at (§10)
  item_id, reviewer, expires_at
quality_settings                   -- weights and thresholds saved from the Quality
  id, weights (json),              --   page (§6.8); one row, or none: then the
  quality_threshold, junk_threshold, --  environment's are in force (§9)
  actor, changed_at

duplicate_groups
  id, status (pending | resolved | skipped), created_at, resolved_at, actor,
  leased_to, lease_expires_at     -- the reviewer looking at it (§10)
duplicate_members
  group_id, item_id, rank

people                             -- ignored: "ignore this person", a stranger with
  id, name, ignored,               --   no name, kept out of labelling and files (§6.9)
  created_at, actor,               -- recognition_off_*: "Don't recognise", for a pet:
  recognition_off_at,              --   recognition gives them no faces and their
  recognition_off_by               --   faces don't vote (§6.9)

face_clusters                      -- actor: who merged or split it; clustering then
  id, person_id, created_at, actor --   leaves it as it is

faces
  id, item_id, frame_id (nullable), cluster_id, person_id,
  bbox_x, bbox_y, bbox_w, bbox_h (normalized), det_score,
  embedding (blob), source (detected | imported), assigned_by (cluster | recognition | manual), actor,
  rejected_at, rejected_by,        -- "not a face": hidden, and not found again
  candidate_person_id,             -- recognition's borderline match, for the
  candidate_similarity             --   confirmation queue (§6.9 step 4)

face_confirmations                 -- answers in the confirmation queue: a no means
  id, face_id, person_id,          --   the face isn't asked about, or given, that
  answer (yes | no), similarity,   --   person again; an undone answer doesn't count
  actor, decided_at, undone_at
face_leases                        -- a face in the queue a reviewer is looking at (§10)
  face_id, reviewer, expires_at

tags
  item_id, tag, source (llm | user | imported), model, created_at, actor
captions
  item_id, text, model, created_at

jobs                               -- error: retries after retry_at; parked: gave up
  id, item_id (nullable), stage, priority, status (pending | running | done | error | parked),
  attempts, last_error, enqueued_at, retry_at, started_at, finished_at,
  stage_version, output_changed_at, -- per-item stages: the version it ran at; when its
                                    -- output last changed (§6.11, reconciling)
  actor                             -- who queued it by hand ("Scan now"); null when the
                                    -- schedule or the pipeline did

job_stats                          -- one row per stage per UTC hour; history, throughput, ETA
  hour_start_at, stage, processed, errors, busy_seconds

worker_controls                    -- latest pause/resume per scope; no row = not paused
  scope (global | <stage>), paused, actor, changed_at

worker_heartbeat                   -- single row; stale seen_at = worker not running
  id, started_at, seen_at, stopped_at

metadata_writes                    -- write queue + log
  id, item_id, fields (json), before (json), after (json),
  status (queued | applied | dry_run | error), actor, created_at, applied_at

trash
  item_id, original_path, trash_path, trashed_at, actor, purge_after
```

Every human decision records an `actor` (see §10).

Column names say what their values mean. Every `*_at` column is a UTC timestamp, except `taken_at_local`, which is the capture time as the camera recorded it, with no timezone. Sizes, durations and raw timestamps carry their unit in the name (`file_size_bytes`, `duration_s`, `file_mtime_ns`). Image dimensions are in pixels.

---

## 9. Configuration

Environment variables, documented in `.env.example`:

| Variable | Default | Description |
|---|---|---|
| `PHOTO_DIR` | *(required)* | Photo library path (dev machine: `P:\`; NUC host: `/mnt/pictures`; in Docker: bind-mounted to `/photos`) |
| `TRASH_DIR` | `PHOTO_DIR/.photo-triage-trash` | Trash location (§6.8). Must be on the same filesystem as `PHOTO_DIR`, and may be inside it |
| `DATA_DIR` | `./data` | SQLite database and derived files (in Docker: `/data`, bind-mounted from a host folder) |
| `APP_PORT` | `8000` | Host port for the web UI |
| `LOG_LEVEL` | `INFO` | Lowest level logged by every process (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`); logs go to stderr and `DATA_DIR/logs` |
| `SCAN_SCHEDULE` | `0 2 * * *` | Cron schedule for incremental scans |
| `WORKER_QUIET_HOURS` | *(unset = always run)* | When the whole worker stays idle, in `TZ`, e.g. `Mon-Fri 17:00-02:00; Sat-Sun 07:00-02:00` (§6.11) |
| `TZ` | `UTC` | The household's timezone (IANA name, e.g. `America/Toronto`), for quiet hours, and for capture times taken from an mtime or a video's UTC `CreateDate` (§6.1). Timestamps and logs stay UTC |
| `WORKER_THREADS` | `4` | Threads for ONNX/BLAS inference |
| `APP_THREADS` | *(unset = the CPU cap, or every core but one)* | Threads for ONNX/BLAS in the API, as for a face search or a text query (§6.11) |
| `APP_CPUS` | `0` *(no cap)* | The app container's CPU cap, in Compose (§6.11) |
| `OLLAMA_MODEL` | `gemma3:4b` | Vision model for tagging, pulled on first use |
| `OLLAMA_URL` | `http://ollama:11434` | The Ollama server (Compose's `ollama` service; `just dev` uses `http://localhost:11434`) |
| `CLIP_MODEL` | `ViT-B-32` | CLIP model |
| `MODELS_DIR` | `~/.cache/photo-triage/models` | Model weights: CLIP's ONNX export, InsightFace's and the aesthetic predictor's (in Docker: `/models`, bind-mounted read-only from a host folder) |
| `QUALITY_WEIGHTS` | `blur=0.35,exposure=0.2,resolution=0.15,aesthetic=0.3` | Each signal's weight in the composite quality score, a weighted mean; an item with no aesthetic score is scored on the others. A default: the Quality page can override it (§6.8) |
| `QUALITY_THRESHOLD` | `0.5` | Composite quality score below which items are flagged. A default: the Quality page can override it (§6.8) |
| `JUNK_THRESHOLD` | `0.6` | Junk probability above which items are flagged. A default: the Quality page can override it (§6.8) |
| `DUPLICATE_SIMILARITY_THRESHOLD` | `0.98` | CLIP cosine similarity for duplicate linking |
| `FACE_MIN_SIZE` | `80` | Minimum face size in pixels |
| `FACE_DETECTION_THRESHOLD` | `0.6` | Detection score below which a face is dropped (§6.9) |
| `FACE_CLUSTER_MIN_SIZE` | `3` | Fewest faces that make a cluster; fewer are clusters of one (§6.9) |
| `FACE_MATCH_THRESHOLD` | `0.4` | Cosine similarity to a labelled person's faces at which recognition assigns a face (§6.9) |
| `FACE_MATCH_BORDERLINE` | `0.3` | Bottom of the band below the threshold whose faces go to the confirmation queue (§6.9) |
| `VIDEO_SAMPLE_FRAMES` | `5` | Frames sampled per video |
| `THUMBNAIL_SIZE` | `400` | Long-edge thumbnail size |
| `TRASH_RETENTION_DAYS` | `30` | Days before trashed files are purged |
| `EXIF_WRITES_ENABLED` | `false` | Apply queued metadata writes and purge the trash (off = dry run: both are logged, not done) |
| `AUTH_MODE` | `none` | `none` or `forward_auth` (§10) |
| `AUTH_USER_HEADER` | `X-Forwarded-Email` | Identity header when `AUTH_MODE=forward_auth` |
| `NOTIFY_WEBHOOK_URL` | *(unset)* | Optional milestone/error notifications |

---

## 10. Users & Future SSO

**v1:** no authentication; LAN-only; all users share the same state. Review queues lease items briefly so two people reviewing at once don't see the same item.

**Hooks for later SSO** (e.g. Google SSO via oauth2-proxy, Authelia, or Traefik/Caddy forward-auth — the pattern used across a home lab):

- The app never implements OAuth itself. With `AUTH_MODE=forward_auth`, it trusts an identity header set by the reverse proxy (`AUTH_USER_HEADER`) and rejects requests without it. With `AUTH_MODE=none`, the actor is `anonymous` (or an optional self-selected display name stored in a cookie).
- All identity resolution goes through one FastAPI dependency (`current_actor`), so switching modes is configuration only.
- Every human decision is recorded with an `actor` from day one, so per-user history and stats work retroactively once SSO is enabled.
- Only trust the header when requests come from the proxy (documented deployment: app port not exposed directly).

---

## 11. Phases of Work

### Phase 1 — Infrastructure & Scaffold
Compose stack (app, worker, ollama), SQLite schema and migrations (Alembic), FastAPI skeleton, `current_actor` dependency, Vite + Svelte frontend built into the image. Job queue and worker loop with priorities, pause/resume, and quiet hours. Activity page skeleton with SSE. Confirm it runs against a test directory.

### Phase 2 — Scanner, Thumbnails & CLIP
Directory walker, content hashing, move detection, EXIF/video metadata extraction (JPEG, HEIC, MOV/MP4), video frame sampling, thumbnails, CLIP embeddings. Stage progress, throughput, and ETA on the Activity page. Verify exiftool field support per container. Add the "No escape" safety test (dev-environment §7) here: it needs stages that touch files, so Phase 1 has nothing for it to check.

### Phase 3 — Exploration Map & Search (first usable milestone)
UMAP layout job, atlas generation, deck.gl map with LOD, CLIP text search with highlight-in-place, lightbox with nearest-neighbor walk, date filter, color-by overlays. Read-only. Mobile performance testing with 100k points.

### Phase 4 — Trash, Write-back & Duplicates
Trash directory moves, restore, auto-purge. Metadata write queue with dry-run and write log. CLIP duplicate grouping and review UI. Lasso select and bulk actions on desktop. Calibrate duplicate threshold.

### Phase 5 — Quality Review
Heuristic scores, aesthetic predictor, zero-shot junk detection, flag reasons, review queue, reviewed markers in files. Calibrate the thresholds on the real library by looking through folders of its thumbnails for each kind: the flagged, those just under the cutoff, and those a prompt change dropped (#179).

### Phase 6 — Faces
Pluggable detector/embedder with InsightFace, region import, HDBSCAN clustering, cluster-card labeling UI with merge/split/suggestions, k-NN recognition with confirmation queue, names + MWG regions written to files, person filter and overlay on the map.

### Phase 7 — LLM Tagging
Ollama service, model evaluation (moondream vs. alternatives) on real photos for quality and speed, tagging stage with face-name context, tag/caption write-back, FTS5 keyword index, hybrid search blending. Honest long-horizon ETA on the Activity page.

### Phase 8 — Hardening, SSO Hooks & Polish
`forward_auth` mode and deployment docs for running behind a proxy. Corrupt-file handling, error list UX, resumability and concurrency review (multiple tabs, scan during tagging), history charts, optional notification webhook, empty/loading states, mobile layout pass, deployment documentation.

---

## 12. Open Questions

- ~~**Tagging model:** moondream vs. Qwen2.5-VL 3B vs. Gemma 3 4B — needs an empirical bake-off on real family photos for caption quality vs. items/min.~~ Answered in Phase 7 (#267): Gemma 3 4B (`gemma3:4b`). Each model captioned the same 50 items from the real library's dry run (people, pets, places, events, documents, videos and random photos, half with named people) with the app's prompt, on 4 CPUs of a laptop i7-11370H in Ollama 0.40.2 (`just tag-bakeoff`). Judged blind, side by side, the best answer was Gemma's for 32, Qwen's for 15, moondream's for 2, and none for 1. Gemma took a median 52.5 s an item (1.1 items/min: about three weeks of continuous running for the library's 33,000 items), Qwen 83.8 s (0.7/min) and moondream 20.8 s (2.6/min). The model runner peaked at 3.8 GB for Gemma, 3.9 GB for Qwen and 2.2 GB for moondream, with llama-server's prompt cache off (`LLAMA_ARG_CACHE_RAM=0`); on, it held about 178 MB a photo, up to 8 GB. Loading Gemma takes about 3 minutes. Its 3.8 GB is tight on the NUC (7.5 GB, about 4.7 GB of it free beside the media server), so a second round judged Gemma against two 2B models on the same 50 items. Gemma was best for 31, Qwen3-VL 2B Instruct (`qwen3-vl:2b-instruct`) for 18 and none for 1. Often both answers were fine and the faster was picked, and Gemma was faster on 38 items. Qwen took a median 58.6 s an item (1.0/min) with a 2.9 GB runner. Granite 3.2 Vision 2B was stopped after 2 items, at about 250 s an item and 3.9 GB. Qwen3-VL's default tag (`qwen3-vl:2b`) is a thinking model that spent every token thinking and answered nothing. Gemma stays, with Ollama capped at 4.2 GB. A third round ran on an 8 GB NVIDIA GPU (a laptop RTX 3070), with the RAM upgrade and other machines in mind: Gemma 3 4B took a median 2.7 s an item (19/min, all of it in GPU memory), against 11.4 s for Qwen3-VL 8B Instruct (89% in GPU memory). Judged on quality, Gemma was best for 35, Qwen for 14 and none for 1. Gemma 3 12B doesn't fit 8 GB: with a third of it on the CPU, its first item took over 15 minutes. So Gemma 3 4B is the model on the NUC's CPU and on GPU machines alike, and a GPU tags the library in about 29 hours where the NUC's CPU takes about five weeks of its hours.
- **Threshold calibration:** UMAP parameters (`n_neighbors`, `min_dist`), the search floor (0.24, CLIP text-to-picture; #116) — all need tuning against the real library. Duplicate similarity, the quality and junk thresholds and the face thresholds are answered below.
- **Video aggregation details:** whether 5 frames is enough, how long videos should be sampled, and whether per-frame quality should flag only the worst segment.
- **Layout churn:** "always re-fit" is the chosen behavior; if reshuffling after each scan proves disorienting, fall back to fitting once and placing new items with `umap.transform()`.
- ~~**exiftool coverage:** confirm MWG regions and custom XMP namespaces write cleanly to HEIC and MP4/MOV.~~ Answered in Phase 2: they do. HEIC takes no IPTC and QuickTime keywords are one string, so the mapping in §6.10 differs by container.
- ~~**Vector storage:** plain SQLite blobs + numpy vs. `sqlite-vec` — decide during Phase 2 based on memory footprint and query latency.~~ Answered in Phase 2 (#55): blobs + numpy. On 100k vectors it holds 211 MB in the API against sqlite-vec's 6 MB, but answers a top-100 query in 7 ms (sqlite-vec: 98 ms) and finds every pair at ≥ 0.95 in 45 s (sqlite-vec, one k-nearest query per vector: about 2.4 h). No native extension to ship. `tests/bench/test_vector_storage_bench.py` reproduces it.
- ~~**Face thresholds:** face match distance, and the detection score, size and cluster size, were guesses.~~ Answered in Phase 6 (#211), on the real library's dry run with a loosened detector (score 0.3, 20 px): 43,133 faces in 18,106 of 32,983 items, and 9 people named by hand on 1,502 of them. In folders of crops judged by eye (`just face-folders`):
  - **Detection score 0.6** (was 0.5): faces scoring 0.3–0.4 were 67% not faces, 0.4–0.5 52%, 0.5–0.6 38%, 0.6–0.7 19%, 0.7–0.8 7%, 0.8+ 3%. 0.6 keeps about 7% non-faces against 11% at 0.5, losing about 2,100 real faces; 0.7 would lose 3,600 more.
  - **`FACE_MIN_SIZE` 80 px** (was 40): of faces scoring 0.6 or more, a first round found about 45% unclear (too unclear to tell who it was) at every size from 20 to 80 px. A second round, with finer bands around the cutoff, found no step at 80: 72% unclear at 60–80 px, 42% at 80–100, 49% at 100–120, 27% at 120–160 and 11% at 160 and up (judged more strictly than the first round, which found 47% at 60–80 and 3% at 80 and up). So a cutoff only trades clear faces against unclear ones: 120 would drop about 1,370 clear and 1,120 unclear faces more than 80. In the first round, faces under 80 px rarely reached recognition's threshold, but 64% of those in the confirmation band were the wrong person (22% above 80 px). A second recognition round settled it at 80: of faces matched at 0.4 or more, those of 80–120 px got the wrong person 2 of 14 times against 4 of 209 at 120 px and up, and in the confirmation band 8 of 13 against 12 of 67. But faces of 80–120 px are only 10% of the faces kept (2,487 of 24,405), and most of their wrong names fall in the band people confirm anyway. Measuring a face against the photo's short edge instead, to keep out strangers in crowd shots, separated the people named from those ignored no better than pixels did.
  - **`FACE_CLUSTER_MIN_SIZE` 3** (unchanged): 4 of 25 sampled clusters mixed people, and each of the 11 clusters holding named faces held one person; at 5, HDBSCAN made 4 clusters, one of 25,311 faces holding all nine named people.
  - **`FACE_MATCH_THRESHOLD` 0.4 and `FACE_MATCH_BORDERLINE` 0.3** (unchanged): in 60 faces per 0.05 band, the share given the wrong person was 90% at 0.20–0.25, 62% at 0.25–0.30, 35% at 0.30–0.35, 17% at 0.35–0.40, and 3 of 300 from 0.40 up (0.5% weighted by the bands' sizes). A second round, re-detected at score 0.6 and 80 px with 57 people named, agreed: leaving out the family cat, the share was 91% at 0.20–0.25, 75% at 0.25–0.30, 35% at 0.30–0.35, 16% at 0.35–0.40, 6 of 104 at 0.40–0.50 and none of 179 from 0.50 up, and leaving each named face out, every one from 0.40 up matched its own person. 40 of the cat's 41 matches were wrong, in every band, since the detector finds human faces: pets are kept out of recognition by #234's switch and Phase 7's pet work (#235). At these defaults recognition gives 66% of faces a person, and the confirmation queue holds 835 faces (5,399 in the first round).
- ~~**Duplicate similarity:** the 0.95 default was a guess.~~ Answered in Phase 4 (#157): 0.98. Over the real library's 32,983 CLIP vectors, pairs at 0.99 and above are identical or near-identical copies, 0.97 to 0.99 are mostly burst shots of one moment, and 0.95 to 0.97 mostly the same subject in different shots. At 0.98, 2,317 groups cover 5,450 items, the largest 42; at 0.95 it was 3,897 groups covering 13,709 items (41% of the library), the largest 692, since groups chain through similar pairs.
- ~~**Junk threshold:** the 0.7 default was a guess.~~ Answered in Phase 5 (#179): 0.6, flagging documents, accidental shots and blank frames only. On the real library's 32,983 items, CLIP took bright, washed-out and greyscale photos for junk; decoy prompts for ordinary photos and a no-edges rule for blank frames removed most of those. In a review of about 1,100 thumbnails, almost nothing taken for a screenshot (3 of 73), whiteboard (2 of 106) or receipt (0 of 236) was one, so those prompts count as ordinary. At 0.6 the rest flag about 630 items, 83% of them junk, and find 85% of the junk the review saw; 0.7 flagged as many, under half of them junk.
- ~~**Quality threshold:** the 0.35 default was a guess.~~ Answered in Phase 5 (#179): 0.5. At 0.35 only 60 of the 32,983 items fell below it, and 92% of those were poor photos, but so were 91% of a sample of 120 from 0.35 to 0.5. Above 0.5 the share falls away: 10% of a sample of 120 from 0.5 to 0.65 were poor. 0.5 flags 423 items on the composite.
- ~~**Mobile map performance:** whether 100k points + atlases are smooth on the household's actual phones; fallback is dots-only on mobile.~~ Answered in Phase 3 (#119): thumbnails stay on phones. With 100k synthetic items and 24 atlas sheets (`just map-stack`), desktop Chrome holds 60 fps and the household's phone pans and zooms smoothly. The points download is 1.7 MB and each sheet about 5 MB.
