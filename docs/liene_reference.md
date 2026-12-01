# Liene Photo — Reverse-Engineering Reference

Everything decoded about how the Liene Photo macOS app (`com.hannto.photomacos`)
drives the Liene PixCut S1 printer. Sources: disassembly of
`libdevice_sdk.dylib` (v1.0.11) and Liene's own plaintext runtime log.

Printer: Liene PixCut S1 (model DHP700/DHP510, `hannto.printer.perilla`),
USB VID `0x302c` (12332), PID `0x3101` (12545), serial `1121LW62102WQ`,
fw `1.0.31_0070`, paper `3x3`.

---

## 1. The single most important log file

```
~/Library/Containers/com.hannto.photomacos/Data/Library/Logs/com.hannto.photomacos/liene_photo_pc_<DATE>.log
```

This is a live, plaintext narration of Liene's entire queue engine
(`ht_device_kit`). While Liene is running it logs every job state change,
device status poll, and failure with a human-readable reason. Tail it to
observe everything Liene knows. No injection or USB access required.

Key logger components seen in it:
- `HtJobManager` — inserts jobs, creates them to the device, updates states.
- `HtJobStatusManager` — unified job-status poller (every **2s**).
- `HtDeviceStatusManager` — device-status poller (every **1s**).
- `HtPrintQueuePage` — the queue UI (`_getJobs` logs processing/pending/failed counts).
- `HtDeviceManager` — device connect + error-code → title mapping.

---

## 2. Job state enum (`jobState` in the DB `jobs` table + logs)

| value | name       | notes |
|-------|------------|-------|
| 1     | pending    | inserted, not yet sent to device |
| 2     | processing | sent to device, printing |
| 3     | **completed** | terminal success (observed 2026-07-08). Transient: on reaching it Liene immediately deletes the row from memory + DB and removes the `printJob/<id>/` resource dir. So you'll rarely catch a `3` at rest in the DB — watch the log instead. |
| 5     | **failed** | terminal failure |

4 unobserved (likely another reserved/terminal state).

---

## 3. Device error codes (device → `HtDeviceManager` → title)

| code | title                | meaning |
|------|----------------------|---------|
| 5401 | `paper_empty_txt`    | **out of paper** |
| 5306 | `error_no_tray_title`| paper tray not inserted |
| 8101 | `error_ribbon_empty_title` | **out of ribbon** |
| 8006 | (no title — SDK logs "Unknown error") | **job-creation rejected by device**. Seen 2026-07-08 as `[DEVICE] Job creation failed with error-code: 8006` / `Create print+cut job failed`. Not in the app's title map; nearby SDK strings are `out of resources` / `LIBUSB_ERROR_BUSY`. Empirically a device-side "can't accept this job right now" — appeared once the printer went bad mid-session and blocked `create_print_cut_job` from returning a jobId. |

**Important:** the `成功获取错误处理参数 {errorCode…}` alert lines (5401/8101/5306)
are only emitted when the app's UI/status flow fetches error-page params. A
DB-inject job that fails at the job level (`newState: failed(5)`) does **not**
trigger that fetch. So the *absence* of a fresh 5401/8101 line does NOT mean
media is present — you must check the device physically or via
`device_sdk_get_device_status`.

Two distinct device-side failure signatures observed 2026-07-08 once the
printer went bad (both AFTER a normal success at 02:19):
- **Create rejected:** `create_print_cut_job` returns error `8006`, no jobId.
- **Print killed:** create succeeds (jobId assigned) → `processing(2)` → the
  device's per-job status poll flips it to `failed(5)` seconds later (far too
  fast to be a real ~2.5-min print). Even a genuine Liene-captured jpg+plt
  pair failed this way, proving it is NOT a file-generation problem.

Each comes with `needShowErrorPage` / `needShowWarnAlert` flags. These are
reported by the device and readable via the SDK's status query, so we can
detect the same conditions ourselves using this table.

---

## 4. Exact sequence when you hit "Print" in Liene (the kick-off)

From the log, in order (timestamps ~ms apart — this is one Dart handler):

1. `convertPngToJpg` — `print.png` → `<epoch_ms>.jpg`
2. `HtJobManager`: **插入任务到数据库** (insert row) → `jobState: pending(1)`
3. `HtJobManager`: **更新设备任务创建开关 | {did, enabled: true}**
   ← the "device task-creation switch" flips **true**
4. `HtJobManager`: **开始创建任务到设备** (start creating task to device)
5. `HtJobManager`: **调用创建任务函数** → calls native `device_sdk_create_print_cut_job`
6. ~4s later: **任务创建成功，jobId已更新 | {dbId, jobId}** ← device job id (e.g. 1024)
7. state `pending(1)` → `processing(2)`, starts `HtJobStatusManager` polling.

### THE KICK-OFF FINDING (critical) — CORRECTED 2026-07-08

The gate that lets a queued `pending(1)` row get sent to the device is the
**in-memory "device task-creation switch"** (`设备任务创建开关`), keyed per
`did`, logged as `更新设备任务创建开关 | {did, enabled: true/false}`. It is:

- **NOT** a column in the `jobs` or `devices` DB tables (verified — see §6).
- **NOT** persisted anywhere; it lives only in `HtJobManager` memory.

**What it actually does (the correction):** while the switch is
`enabled:true`, `HtJobManager` **continuously scans the DB and auto-creates
any `pending(1)` row to the device on its own** — no UI click required.

**PROVEN 2026-07-08:** with the switch already `enabled:true` (set by the last
UI print at `00:15:30`), we externally flipped a DB row (`dbId 330`) from
`processing(2)` back to `pending(1)`. Within ~40s Liene picked it up entirely
on its own:
```
开始创建任务到设备 {jobId: null, dbId: 330}     # sees the pending row
调用创建任务函数 → device_sdk_create_print_cut_job
任务创建成功，jobId已更新 {dbId: 330, jobId: 1025}  # got device job id
→ processing(2) → completed(3) → row+dir deleted
```
No switch toggle from us, no UI action. **So DB injection CAN start a print —
provided the switch is enabled.**

Why the earlier "pending sat for 19 min, never started" observation happened:
during that window the switch was `enabled:false` (it had been set false at
`23:14:32`). A pending row with the switch off is inert; flip the switch on
(or it already is) and Liene drains all pending rows.

**Insert vs. inert — the `jobState=2` gotcha:** a row inserted directly as
`processing(2)` is **useless**. Liene polls it but skips forever with
`任务没有 jobId，跳过检查` ("no jobId, skip") because it never went through
`create_print_cut_job` to get a device `jobId`. Always insert as `pending(1)`
and let Liene assign the jobId.

Startup / reconnect behavior (also confirmed):
- On launch, `HtJobManager` **loads** existing jobs. Whether pending ones
  auto-run depends on the switch state for that did at that moment.
- On device connect, Liene marks all `processing(2)` jobs → `failed(5)`
  ("设备连接成功后，更新所有 processing 状态的任务为 failed"). So an
  interrupted job is failed on reconnect, never resumed mid-transfer.

**Bottom line:** DB injection of a `pending(1)` row DOES drive a real print
through Liene's full queue (tracking, progress, failure handling, cleanup) as
long as the task-creation switch for that did is `enabled:true`. The open
question is what reliably sets the switch true without a UI Print click — so
far the only observed enabler is the UI Print handler; it then stays true
until something sets it false (e.g. `23:14:32`; trigger for false not yet
pinned down).

---

## 5. Native SDK (`libdevice_sdk.dylib`) — the layer under Liene

Liene reaches the device purely through these C functions via `dart:ffi`
(symbol names found in `App.framework/App`). i.e. "the functions called when
you hit Print" ARE these — there is no native queue manager; queueing lives
in Dart.

Exported C API (callable from Python via ctypes — see `auto_api/`):
```
device_sdk_get_instance / create_instance / destroy_instance   # app uses create_instance (NOT the singleton)
device_sdk_connect_by_serial / is_connected / disconnect
device_sdk_get_device_status(DeviceStateInfo*)                 # string state: IDLE/PRINTING/ERROR/DISCONNECTED
device_sdk_create_print_cut_job(...) -> out job_id             # the actual print+cut submit
device_sdk_get_job_info(job_id, JobInfo*)                      # live per-job status from the device
device_sdk_cancel_job(job_id)
device_sdk_resume_printer()                                    # == the "Continue printing" UI button
```

**USB exclusivity:** whichever process holds the USB interface locks it.
While Liene runs, our own `create_print_cut_job` fails with
`LIBUSB_ERROR_ACCESS`. So native submission requires quitting Liene first;
in-process (inside Liene) would share Liene's connection.

**dlopen note:** must preload `@rpath/liblogger.dylib` with `RTLD_GLOBAL`
before loading `libdevice_sdk.dylib`. Use the stable
`/Applications/Liene Photo.app` bundle path, not the ephemeral translocation path.

### `JobInfo` struct layout (from `RawProtocolManager::parseGetJobInfoResponse`)

Offsets are bytes into the struct written by `device_sdk_get_job_info`.
Mirrored in `auto_api/device_sdk_native.py::JobInfo`.

| offset | field | JSON key |
|--------|-------|----------|
| 0x000 | job_id | job-id |
| 0x004 | job_type | job-type |
| 0x110 | job_state | job-state |
| 0x114 | job_sub_state | job-sub-state |
| 0x118 | job_state_reason | job-state-reason |
| 0x11c | printing_page_number | printing-page-number (progress proxy) |
| 0x128 | copies | copies |
| 0x12c | channel | channel |
| 0x130 | media_size | media-size |
| 0x134 | media_type | media-type |
| 0x138 | document_format | document-format |
| 0x13c | file_size | file-size |
| 0x140 | transfer_status | transfer-status |
| 0x144 | transfer_size | transfer-size |
| 0x148 | job_send_time | job-send-time |
| 0x14c | job_recv_time | job-recv-time |
| 0x150 | transfer_time | transfer-time |
| 0x154 | print_time | print-time |
| 0x158 | cut_time | cut-time |

(0x008–0x10c is an internal string/reserved region, left as opaque padding.)
Numeric meanings of job_state/transfer_status codes are still un-decoded at
the native level — but Liene's log already prints the decoded job states
(§2), so we don't strictly need them.

---

## 6. Databases (`.../Application Support/com.hannto.photomacos/`)

`ht_device_kit.db`:
- `jobs(db_id PK, job_id, user_id, create_time, update_time, jobInfo TEXT)`
  — a **live queue**, not history. Rows deleted on completion. `jobInfo` is
  JSON (filePath, pltPath, mediaSize, mediaType, jobType, copies, jobState…).
  Jobs are scoped by `user_id`.
- `devices(db_id PK, user_id, deviceModel TEXT(json), add_flag, communication_flag)`
  — **no task-creation-switch column.** Confirms the switch is in-memory.

Other DBs are unrelated to printing: `HtDatabase.db` (projects/canvas),
`Analytics/analytics_events.db` (encrypted payloads).

---

## 6b. CONFIRMED WORKING end-to-end recipe (2026-07-08) ✅

Fully self-generated content printed through Liene's queue with a correct
cut. This is the proven happy path:

1. **Assemble a project** (a folder holding `canvas.json` + a background PNG +
   a foreground sticker PNG). `canvas.json` schema that works:
   - `canvasInfo`: `backgroundColor` (ARGB hex), `width`/`height` in mm,
     `cropLeft/cropTop/cropWidth/cropHeight` (px; **set cropWidth=1200,
     cropHeight=2100** to hit the device's expected sheet size), `bgImageName`.
   - one `elements[]` entry placed full-sheet: `image`, `centerX/centerY` =
     sheet mm center, `width/height` = sheet mm, `cropImageW/H` = source px,
     `rotation`, `opacity`.
2. **Render the sheet JPG** with `render_sheet.render_sheet(canvas_json, out)`.
   Output MUST be **1200×2100** (bg + foreground composited, flattened on
   white). 1024×1806 is what the sample project emits and should be avoided.
3. **Generate the cut** with the **native** generator
   `plt_native.generate_from_file(image_path=<foreground png>, media_type=2030,
   dilation=-1.0, angle=<rotation>, kp=42.0)` → `cut.plt`. The native dylib
   (`libplt_generator.dylib`) traces the foreground PNG's alpha; the foreground
   needs real transparency (alpha extrema spanning 0–255) for a real outline.
   Cut coordinate bounds land around x[~100..6800] y[0..~3800] for a full sheet.
   **`dilation` is the cut-tightness knob** — our code default is `-1.0`; the
   app was traced using ~`1.5` / `-0.7`. Tune here if the outline is off.
4. **Stage** into `<container>/<userId>/printJob/<jobId>/` as `<jobId>.jpg` +
   `cut.plt`, then **insert a `jobs` row as `pending(1)`** (job_id NULL,
   user_id = ACTIVE_USER_ID, jobInfo per §6). With the task-creation switch
   enabled (§4), Liene auto-creates it to the device within ~30–50s, prints,
   and on success deletes the row + resource dir (`completed(3)`).

Key gotchas that cost us time (all now understood):
- The JPG and PLT are generated **independently** — JPG from full-sheet
  composition, PLT from the individual foreground PNG. They must describe the
  **same artwork/placement** or the result is wrong.
- A wrong sheet size (1024×1806) and/or the **Python** plt generator were both
  suspects, but the real blocker during testing was simply the **printer being
  out of media** (§3: 8006 / silent failed(5)). Once media was restored, the
  native-generated 1200×2100 job printed perfectly.

---

## 7. App signing / injection feasibility

| copy | signing | hardened runtime | injectable / lldb-attach? |
|------|---------|------------------|---------------------------|
| `/Applications/Liene Photo.app` | Developer ID (Hannto) | ON (`flags=0x10000`) | **No** — LV + no dyld-env + no get-task-allow |
| `~/Applications/Liene Photo Debug.app` | ad-hoc (`flags=0x2`) | **OFF** | **Yes** — ad-hoc, no hardened runtime |

So option-3 (in-process injection to flip the switch / share Liene's USB
connection) is only viable against the ad-hoc debug copy.

---

## 8. Practical options to actually START a print

1. **Native, our process** — quit Liene, call `create_print_cut_job` via
   ctypes (already works). Add our own status via `get_device_status` +
   `get_job_info` using the §3/§2 decode tables. No Liene at runtime.
2. **UI automation** — drive Liene's Print button (computer-use). Liene does
   the full correct flow; we watch via the log (§1). No RE of the switch.
3. **Inject into the ad-hoc debug copy** — flip the in-memory switch /
   call the create path directly, sharing Liene's live USB connection.
   Most work, most fragile, but "let Liene handle everything" while running.

`device_sdk_resume_printer()` remains the reliable un-stick for a paused
printer regardless of path.
