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
| Vector storage | Embeddings in SQLite blobs + in-memory numpy matrix (chosen over `sqlite-vec`, §12) | 100k × 512 float32 ≈ 200 MB; brute-force cosine via matrix multiply is milliseconds–seconds. No ANN index needed at this scale. |
| Metadata I/O | `exiftool` (persistent `-stay_open` process) | Gold standard; handles JPEG, HEIC, and QuickTime/MP4 metadata. |
| Image loading | Pillow + `pillow-heif`, OpenCV | Pillow for I/O and thumbnails (HEIC via plugin); OpenCV for blur/exposure scoring. |
| Video | `ffmpeg` / `ffprobe` | Frame sampling, poster frames, metadata. |
| Image embeddings | CLIP ViT-B/32 (open_clip) via ONNX Runtime | ~5–20 img/s on CPU. Powers the map, text search, duplicates, aesthetic and junk scoring. |
| Layout | UMAP (`umap-learn`) | Projects CLIP embeddings to 2D for the map. |
| Face detection/embedding | InsightFace (SCRFD + ArcFace) via ONNX Runtime, behind a pluggable interface | Much better than dlib HOG on children, profiles, and small faces; CPU-viable. Model weights are non-commercial licensed — fine for personal use. |
| Face clustering | HDBSCAN (or DBSCAN) on ArcFace embeddings | Density-based, noise-tolerant; no need to pre-specify the number of people. |
| LLM tagging | Ollama + small vision model: Gemma 3 4B, chosen in a bake-off on real family photos (§12) | Local, no data leaves the network. See §6.6 for throughput implications. |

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

**Per item, the scanner records:** path, type, dimensions, duration (video), `taken_at_local` (`DateTimeOriginal` → `CreateDate` → `DateTime` → elodie filename prefix → `YYYY/Month/` folder → file mtime), existing keywords/people/regions/review markers already in the file. Videos take `taken_at_local` from `Keys:CreationDate`, which phones write in local time, then from `QuickTime:CreateDate`, which QuickTime stores in UTC and is converted to `TZ`, then the same fallbacks as photos. With no date tag, a file takes elodie's: its name's `YYYY-MM-DD_HH-MM-SS-` prefix as written (elodie's UTC, unconverted, so it stays in elodie's month), then the 1st of its `YYYY/Month/` folder's month. The folder wins over a prefix from another month, since moving a file between month folders is how its date gets corrected. An mtime is read in `TZ`.

**Damaged photos.** A photo whose file is cut short, so only the top of its picture decodes, is still scanned: its hash covers what decodes, its thumbnails and embedding come from that, with the missing part grey, and it's recorded as `damaged`. Phase 5's junk review and Phase 3's filters can list damaged photos for the user to replace from a backup. A file with no picture data at all can't be hashed, so its scan fails and is parked.

A scan is a batch `walk` job, which lists the library and compares it with `items`, plus one `scan` job per new or changed file, which hashes it, and then a `metadata_read` job, which reads what's recorded above from inside the file. So scanning shows progress, throughput and ETA like every other stage (§7). The scanner itself is cheap; heavy per-item work (thumbnails, CLIP, quality, faces, tagging) is enqueued as separate pipeline stages (§6.11).

**Discovery.** A scheduled nightly incremental scan (`SCAN_SCHEDULE`, cron syntax) plus a "Scan now" button. Files that have disappeared are marked missing (not deleted from the DB) until a later scan confirms they're gone or finds them at a new path.

**Videos.** Get full parity with photos: `ffmpeg` samples `VIDEO_SAMPLE_FRAMES` frames (default 5, evenly spaced, skipping first/last 5%) in a `frames` job after the scan, into the derived files (§4), and no closer than a frame apart, so a very short clip gives fewer. Each downstream stage runs over those frames. Aggregation rules: CLIP embedding = mean of frame embeddings; quality = median of frame scores; faces = union across frames (deduplicated per person); LLM tagging uses the middle sampled frame, the one the thumbnail shows; captioning a video from several frames, so it says what happens, is #281.

### 6.2 Thumbnails & Atlases

- Per-item thumbnails at `THUMBNAIL_SIZE` (default 400px long edge) plus a tiny map thumbnail (64px), stored in the derived-data volume.
- For the map, 64px thumbnails are packed into texture **atlases** (e.g. 4096×4096 sheets, 4,096 thumbs each) regenerated after layout changes, so the browser loads a few dozen images instead of 100k.

### 6.3 CLIP Embeddings

Every photo (and video, via frame mean) gets a 512-d L2-normalized CLIP embedding. Stored in SQLite; loaded into an in-memory numpy matrix by the API process for search and similarity. This single pass drives the map, text search, near-neighbor browsing, duplicate detection, aesthetic scoring, and junk detection.

### 6.4 Exploration Map (primary UI)

The app's home screen: every item as a point in a 2D layout produced by UMAP over CLIP embeddings, so similar images cluster together.

**Layout.** UMAP is **re-fit whenever the embedded items change**: once a scan's new items are all embedded (or ones have gone missing), when nothing that leads to an embedding is still queued. During the initial backfill it also re-fits each time the embedded items have grown by 25% and by at least 1,000 since the last fit, so the map shows whatever has been embedded so far and grows as processing continues, in about ten fits over 33k items. A fit takes about a minute on CPU for 33k points. Each re-fit is **warm-started from the current map**, so photos already on it stay roughly in place: they start where they are, each new photo starts beside its most similar ones, and the result is aligned to the old map's orientation. Small shifts between re-fits are accepted. Layout coordinates are stored per item; the frontend fetches them as a compact binary array.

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
4. Scores are blended: an item's CLIP score plus a keyword boost (0.1 until calibrated) times the share of the query's words in its tags or caption. Results above a similarity floor, and every item with a keyword hit, are "matches" for highlighting.

Search works from day one on CLIP alone and improves as LLM tagging and face labeling progress.

### 6.6 LLM Tagging

The lowest-priority pipeline stage. For each item, send an image (or representative video frame) to Ollama with a prompt requesting JSON:

- `description`: one plain-language sentence
- `tags`: flat list of lowercase keywords (setting, objects, activities, colors, weather, time of day; people by role/appearance)

If faces in the image are already labeled, names are included in the prompt context so the caption can use them.

Tags are written **flat, mixed with existing keywords** (§6.10), and accumulate across runs. Each tagging queues one write of the item's whole keyword list (the file's keywords, people's names and the model's tags) and its caption. The caption replaces a description already in the file by default, the old one kept in the write log: `CAPTION_WRITES` (§9) can instead write only where there's none, a camera placeholder or one the app wrote (`empty`), or keep captions in the database (`off`). SQLite records every tag the app has written (item, tag, source, model, timestamp) so that AI-added tags can be listed or removed later, even though the file doesn't distinguish them. The Tags page (linked from the tagging row on the Activity page) lists the model's tags, most used first; removing one takes it off every item the model gave it to, unless the file or a person has it there too, and Undo puts it back.

**Throughput reality check.** Gemma 3 4B tags about 1 item a minute on the NUC's CPU, so a first pass over 33,000 items takes about five weeks of the worker's hours. An 8 GB GPU does about 19 a minute. This is why search must not depend on tagging, why quiet hours are optional (§6.11), and why the progress UI (§7) must give an honest ETA.

**Other machines.** So a desktop's GPU can help, other machines take tagging work from the NUC. A person adds one on the Activity page, which gives a key, shown once and stored hashed. The machine's agent asks the NUC for a job, and gets it with a lease of a few minutes and the whole Ollama request (prompt, schema, model and picture), built by the same code as the NUC's own tagging. It sends Ollama's answer back, and the NUC stores it as the stage does. A lease that runs out, because a machine went away, puts the job back in the queue without using an attempt. The NUC's own Ollama keeps tagging too, as one of the machines.

### 6.7 Duplicate Detection

Uses CLIP embeddings only. Pairs with cosine similarity ≥ `DUPLICATE_SIMILARITY_THRESHOLD` (default 0.98, §12) are linked; connected components (union-find) of size ≥ 2 become duplicate groups. Computed blockwise via matrix multiply (100k² similarity in chunks) — seconds to minutes, no LSH needed.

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
| Junk | CLIP zero-shot vs. prompts: document, accidental/pocket shot, blank frame, and ordinary photos: "a photo" plus decoys for ordinary pictures CLIP otherwise takes for junk (bright sky, overexposed, black and white, snow, white wall, people, landscape, room). Screenshot, receipt and whiteboard prompts count as ordinary, since on the real library almost everything they matched was an ordinary photo, but they still draw those pictures away from the kinds that are flagged. A blank frame also has no edges: CLIP calls washed-out skies and greyscale photos blank frames too, so that kind counts only when the blur score is below 0.2 |

A composite score (weights configurable) plus junk probability decide entry into the queue (`QUALITY_THRESHOLD`, `JUNK_THRESHOLD`). Each flagged item displays **why** it was flagged ("blurry", "likely document", "overexposed"), which also helps calibrate thresholds.

**Tuning.** The Quality page's Tune panel has a slider for each weight and both thresholds. As they move, it previews how many items would be flagged, by reason, before anything is saved. Save stores the values for everyone, with the actor, in place of the environment's (§9), so the queue, the lightbox's reasons and the map's quality colouring all use them; the environment's values are the defaults, and Reset goes back to them.

**Review UI.** One item at a time, worst-first, phone-friendly. Keep / Delete, and Undo of the last decision; no Skip. Keep says the flag was a false positive: it writes a reviewed marker to the file (§6.10) so it's never re-queued, even after a DB rebuild. Delete moves it to the trash. Undoing a Keep takes its marker back out, and undoing a Delete restores the item; either way it returns to the queue.

**Deletion = move to trash.** All deletes (quality, duplicates, lasso, the lightbox's Move to trash) move the file to `TRASH_DIR`, preserving its relative path. The trash view lists trashed items with restore. Items are permanently purged after `TRASH_RETENTION_DAYS` (default 30), by a daily purge job. While `EXIF_WRITES_ENABLED` is off, the purge is a dry run too: it logs each file it would delete and deletes nothing, so nothing irreversible happens to a library file until writes are enabled. Moving to the trash isn't blocked, since a restore undoes it.

**Trash location.** `TRASH_DIR` defaults to `PHOTO_DIR/.photo-triage-trash`, a hidden folder on the same filesystem as the library, so moving a file to or from the trash is a rename. A move is always a rename: if the trash is on another filesystem, the move fails rather than falling back to copy and delete, which would be slow for large videos and could be left half-done. Startup warns when the trash is on another filesystem, and refuses a `TRASH_DIR` that is `PHOTO_DIR` or contains it. A trash inside the library is safe because the scanner skips it (§6.1) and elodie only imports new files, never walking the existing library.

### 6.9 Face Identification

Face detection and embedding are behind a **pluggable interface** (`detect(image) → [bbox, landmarks, score]`, `embed(face) → vector`); v1 implementation is InsightFace (SCRFD + ArcFace, 512-d).

1. **Detect & embed** — per item (per sampled frame for video). Faces below `FACE_MIN_SIZE` or detection score threshold are dropped. Existing face regions found in the file (e.g. from Apple Photos/digiKam exports) are imported as pre-labeled seeds.
2. **Cluster** — HDBSCAN over unassigned embeddings (cosine distance). Noise points become singletons.
3. **Label** (UI) — cluster cards sorted by size, each a grid of face crops. Actions: name the cluster (autocomplete existing people), merge clusters (drag or multi-select), split out selected faces, mark "not a face" / "ignore this person". After naming, the UI suggests other clusters likely to be the same person ("Is this also Tony?"). Cards of background faces (strangers in crowd shots) are hidden unless asked for: a card is shown only if its largest face is at least a share of its picture's shorter side that falls as the card holds more faces — 10% for one face, 7% for two, 5% for three or four, any size for five or more. Their faces are still detected, clustered and recognised.
4. **Recognize** — new/unassigned faces are matched to labeled people by nearest labeled faces (k-NN, more robust than centroids across age ranges). Matches within threshold are auto-assigned; borderline matches go to a confirmation queue. Runs automatically after each detection batch.

Naming writes to the file: `XMP-iptcExt:PersonInImage`, the person's name as a keyword, and the face bounding box as an MWG region (`XMP-mwg-rs:RegionInfo`, type `Face`).

**Limitations.** Very small background faces, heavy occlusion, and extreme angles will be missed. Age progression (a person photographed 20 years apart) may split into multiple clusters — the merge flow and k-NN recognition with labeled examples across ages mitigate this.

### 6.10 Metadata Write-back

All file metadata writes go through a **write queue** in SQLite, applied by the worker:

- `exiftool -overwrite_original_in_place` (no `_original` backup files littering the library; preserves inode/permissions), file mtime preserved. exiftool's `-P` keeps the mtime only to the whole second, so the worker restores the exact `file_mtime_ns` itself after each write.
- `EXIF_WRITES_ENABLED=false` dry-run mode: writes are queued and logged but not applied, and the trash isn't purged — for early testing against the real library.
- A **write log** records before/after values for every field changed, enabling audit and revert.
- Writes to the same file are coalesced.
- A caption's effect on a description already in the file is `CAPTION_WRITES`' choice, made when the write is applied (§6.6).

**Field mapping:**

| Data | JPEG | HEIC | MOV / MP4 |
|---|---|---|---|
| Tags | `IPTC:Keywords` + `XMP-dc:Subject` | `XMP-dc:Subject` | `XMP-dc:Subject` + `Keys:Keywords` (one comma-separated string) |
| Caption | `XMP-dc:Description` + `EXIF:ImageDescription` | same as JPEG | `XMP-dc:Description` |
| People | `XMP-iptcExt:PersonInImage` + keyword | same | same |
| Face regions | `XMP-mwg-rs:RegionInfo` | same | — (names only: a video's faces are on single frames) |
| Reviewed marker | `XMP-phototriage:Reviewed` (e.g. `quality,duplicates`) | same | same |

Every field round-trips on each container, leaving the pixels, media streams, inode and mtime unchanged (`test_metadata_writeback.py`). Two mappings differ from the JPEG one:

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

- **Priority order:** metadata writes > walk > metadata reads > scan > video frames, thumbnails, layout re-fit and atlases > CLIP > quality > faces > duplicate grouping > LLM tagging. So the map and search become usable first, and tagging trickles in behind. Metadata reads come before the remaining scans, so each item's capture date arrives soon after its scan, and layout and atlases run ahead of CLIP so the map grows during a backfill.
- **Resource limits:** CPU and memory caps via Compose (`cpus:`, `mem_limit:`). `WORKER_THREADS` sets the worker's ONNX/BLAS threads, and `APP_THREADS` the API's, which default to the container's CPU cap (read from its cgroup), or with no cap to every core but one, left for the media server. More threads than the cap make BLAS far slower, not faster. ONNX Runtime ignores the OpenMP and BLAS thread variables, so every session must be created with `intra_op_num_threads=WORKER_THREADS`.
- **Quiet hours:** optional `WORKER_QUIET_HOURS` lists the times when the household is using the host, in its local time (`TZ`), e.g. `Mon-Fri 17:00-02:00; Sat-Sun 07:00-02:00`. Each period names the days it starts on, and one whose end is at or before its start ends the next day. The whole worker stays idle during them, and a job already running finishes. Unset means it always runs. Other machines (§6.6) still get tagging work during quiet hours: quiet hours keep the NUC's own work down, and feeding another machine costs it little. Pausing the worker, or the tagging stage, stops them too.
- **Pause / resume** from the UI or the command line, globally or per stage. A pause is stored in `worker_controls`, so it survives a restart, and a job already running finishes.
- **Resumable:** job state is durable; the worker picks up where it left off after restart. Failed jobs retry with backoff, then park in an error list. A run cut short by the worker dying counts as a failed attempt, so a job that keeps killing the worker (e.g. running it out of memory) ends up parked rather than retried forever. A job that can't run because something it needs isn't answering (Ollama, for tagging) isn't a failure: it goes back in the queue, and its stage waits a while, from a minute up to 15, while the other stages run. The Activity page says why.
- **Reconciled from outputs:** each stage queues the next when it finishes, so new items flow straight through. Behind that, the worker reconciles every per-item stage with what it has produced, at startup, after each walk and on `just worker reconcile`. Each per-item stage has a version and a fingerprint of the settings its output depends on (e.g. `CLIP_MODEL`), and a done job records the version it ran at and when its output last changed. A stage is due for an active item when every stage it reads from is done, and it has no done job at its current version newer than their output, and no parked job at that version. So a new stage, or a fix that bumps a version, re-runs on the existing library with no user action, then the stages after it, and a job lost in a crash is queued again. A run that reproduces its output keeps the old time, so a moved file, or one whose metadata alone changed, doesn't re-run the stages that read it; every scan queues a metadata read, though. A stage that runs for only some kinds of item (`frames`, for videos) is due only for those. Metadata writes and batch jobs aren't reconciled.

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

**Machines.** The Activity page lists the other machines that tag (§6.6), each with what it's doing (tagging, free, busy and why, or not seen lately) and its photos per minute, and adds or revokes one.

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
machines                           -- other machines that tag (§6.6): key stored hashed;
  id, name, key_hash, created_at,   --   last heartbeat's state for the Activity page
  actor, revoked_at, last_seen_at,
  free, busy_reason, gpu, agent_version
tag_removals                       -- a model tag someone removed: the llm rows it took,
  id, tag, rows (json), actor,      --   for Undo (§6.6)
  removed_at, undone_at
item_text                          -- FTS5: each item's tags and newest caption, for
  rowid = item id, tags, caption    --   keyword search (§6.5); kept current by triggers
captions                           -- one per item and model; the newest is the item's
  item_id, text, model, created_at

jobs                               -- error: retries after retry_at; parked: gave up
  id, item_id (nullable), stage, priority, status (pending | running | done | error | parked),
  attempts, last_error, enqueued_at, retry_at, started_at, finished_at,
  stage_version, output_changed_at, -- per-item stages: the version it ran at; when its
                                    -- output last changed (§6.11, reconciling)
  actor,                            -- who queued it by hand ("Scan now"); null when the
                                    -- schedule or the pipeline did
  machine_id, lease_expires_at      -- another machine holding it, until its lease runs out

job_stats                          -- one row per stage per UTC hour; history, throughput, ETA
  hour_start_at, stage, processed, errors, busy_seconds

worker_controls                    -- latest pause/resume per scope; no row = not paused
  scope (global | <stage>), paused, actor, changed_at

stage_waits                        -- a stage not claimed until until_at, because what it
  stage, reason, since_at, until_at --   needs isn't answering (Ollama, for tagging; §6.11)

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
| `CAPTION_WRITES` | `overwrite` | What the model's caption does to a description already in a file: `overwrite`, `empty` (only where there's none, a camera placeholder, or one this app wrote) or `off` (captions stay in the database) (§6.10) |
| `AUTH_MODE` | `none` | `none` or `forward_auth` (§10) |
| `AUTH_USER_HEADER` | `X-Forwarded-Email` | Identity header when `AUTH_MODE=forward_auth` |
| `NOTIFY_WEBHOOK_URL` | *(unset)* | Optional milestone/error notifications |

---

## 10. Users & Future SSO

**v1:** no authentication; LAN-only; all users share the same state. Review queues lease items briefly so two people reviewing at once don't see the same item.

**Machines' keys.** Other machines' agents (§6.6) authenticate with their own key (`Authorization: Bearer`), never with a person's identity, so `AUTH_MODE` doesn't apply to `/api/agents/`: behind a proxy, let that path past its sign-in.

**Hooks for later SSO** (e.g. Google SSO via oauth2-proxy, Authelia, or Traefik/Caddy forward-auth — the pattern used across a home lab):

- The app never implements OAuth itself. With `AUTH_MODE=forward_auth`, it trusts an identity header set by the reverse proxy (`AUTH_USER_HEADER`) and rejects requests without it. With `AUTH_MODE=none`, the actor is `anonymous` (or an optional self-selected display name stored in a cookie).
- All identity resolution goes through one FastAPI dependency (`current_actor`), so switching modes is configuration only.
- Every human decision is recorded with an `actor` from day one, so per-user history and stats work retroactively once SSO is enabled.
- Only trust the header when requests come from the proxy (documented deployment: app port not exposed directly).

---

## 11. Phases of Work

Phases 1–6 are done; their issues and PRs are on GitHub, one milestone each.

### Phase 1 — Infrastructure & Scaffold
Compose stack, schema and migrations, FastAPI and Svelte skeletons, the job queue and worker, the Activity page.

### Phase 2 — Scanner, Thumbnails & CLIP
Walking, hashing and move detection, metadata, video frames, thumbnails, CLIP.

### Phase 3 — Exploration Map & Search (first usable milestone)
Layout, atlases, the map, text search, the lightbox, filters and overlays.

### Phase 4 — Trash, Write-back & Duplicates
The trash, the write queue and log, duplicate review, lasso and bulk actions.

### Phase 5 — Quality Review
The signals, flag reasons, the review queue and Tune panel, reviewed markers.

### Phase 6 — Faces
Detection, region import, clustering, labelling, recognition and confirmation, names and regions in files, people on the map.

### Phase 7 — LLM Tagging
Ollama service, model evaluation on real photos for quality and speed (§12), tagging stage with face-name context, tag/caption write-back, FTS5 keyword index, hybrid search blending. Honest long-horizon ETA on the Activity page.

### Phase 8 — Hardening, SSO Hooks & Polish
`forward_auth` mode and deployment docs for running behind a proxy. Corrupt-file handling, error list UX, resumability and concurrency review (multiple tabs, scan during tagging), history charts, optional notification webhook, empty/loading states, mobile layout pass, deployment documentation.

---

## 12. Open Questions

Open:

- **Threshold calibration:** UMAP parameters (`n_neighbors`, `min_dist`) and the search floor (0.24, CLIP text-to-picture) need tuning against the real library.
- **Video aggregation details:** whether 5 frames is enough, how long videos should be sampled, and whether per-frame quality should flag only the worst segment.
- **Layout churn:** "always re-fit" is the chosen behaviour; if reshuffling after each scan proves disorienting, fall back to fitting once and placing new items with `umap.transform()`.

Answered, with the evidence in the linked issue or PR:

- **Tagging model:** Gemma 3 4B (`gemma3:4b`), judged best in three blind rounds on 50 real items against moondream, Qwen2.5-VL 3B, Qwen3-VL 2B and 8B and Granite 3.2 Vision 2B. It takes about 52 s an item on 4 CPUs with a 3.8 GB runner, and 2.7 s on an 8 GB GPU. Gemma 3 12B doesn't fit 8 GB. (#267, #276)
- **exiftool coverage:** MWG regions and custom XMP write cleanly to HEIC and MP4/MOV, with the container differences in §6.10. (Phase 2)
- **Vector storage:** blobs + numpy, over `sqlite-vec`: 7 ms against 98 ms for a top-100 query on 100k vectors, and all-pairs grouping in seconds rather than hours, for 211 MB of memory. (#55)
- **Face thresholds:** detection score 0.6, `FACE_MIN_SIZE` 80, `FACE_CLUSTER_MIN_SIZE` 3, `FACE_MATCH_THRESHOLD` 0.4 and `FACE_MATCH_BORDERLINE` 0.3, from crops judged by eye on the real library. Pets are kept out of recognition (#234, #235). (#211)
- **Duplicate similarity:** 0.98. Pairs from 0.99 are copies, 0.97–0.99 mostly bursts, and lower thresholds chain unrelated shots into huge groups. (#157)
- **Junk threshold:** 0.6, with decoy prompts and the no-edges rule for blank frames. (#179)
- **Quality threshold:** 0.5. Below it most items are poor; above it few are. (#179)
- **Mobile map performance:** thumbnails stay on phones: 100k items pan and zoom smoothly on the household's phone. (#119)
