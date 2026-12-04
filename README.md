# ADB File Explorer (adb-fx)

A local-first desktop web app for managing files on Android devices via ADB.
Up to 28x faster than Windows' MTP file transfer protocol (your storage's write speed is the limit).

<img width="1422" height="992" alt="image" src="https://github.com/user-attachments/assets/9d75b27e-93b2-4515-9e4f-d6e12d6e3ea4" />

## Architecture

- **Backend**: Python 3.14, FastAPI, uvicorn
- **Frontend**: React + TypeScript + Vite, CSS Modules, lucide-react icons
- **ADB**: v36.0.2, bundled in `platform-tools/` for zero-setup

Both run on the same machine. The frontend is a thin UI shell — all file operations happen directly on the backend via `adb push`/`adb pull` with local filesystem paths. **No files ever transfer over HTTP.**

## Zero-Setup Experience

```
git clone → start.bat → done
```

`start.bat` creates a Python venv, installs deps, starts both servers. ADB is bundled — no Android SDK required.

The only prerequisites are:

- **Python 3.12+**
- **Node.js 18+**
- **USB Debugging** enabled on your Android device

## Features

- **Device sidebar**: Auto-discovers connected USB devices (polls every few seconds)
- **USB link speed**: Each USB device shows its negotiated speed (e.g. `USB 2.0 · 480 Mbps`), highlighted in amber when the phone supports a faster link than it got — a hint to switch to a USB 3 data cable/port
- **File browser**: Navigate device filesystem, path bar with manual entry, back/up/home buttons
- **Virtualized file list**: Uses `react-window` to render only visible rows — handles directories with 20,000+ files without freezing or excessive memory usage
- **Sortable columns**: Click column headers (Name, Size, Modified, Type) to sort; directories always sorted first. Type column shows file extension (e.g. PNG, TXT) for quick filtering
- **Multi-select**: Click to select, Shift+click range select, Ctrl/Cmd+click toggle, header checkbox for select-all/deselect-all
- **Upload files**: Native OS file picker (multi-select) → backend pushes directly to device
- **Upload folder**: Native OS folder picker → backend pushes entire folder to device
- **Upload folder (skip unchanged)**: Same, but uses `adb push --sync` so only new or changed files (by timestamp) are copied
- **Download**: Select device files → native OS folder picker (with Quick Access/pinned folders) → backend pulls directly to that folder
- **New folder**, **Delete** (with confirmation), **Rename**
- **Paginated file listing**: Backend returns files in 1,000-entry pages to keep individual HTTP responses small; frontend auto-fetches all pages
- **Cancellable transfers**: Push/pull operations can be cancelled mid-transfer via a stop button in the transfer queue
- **Reliable large transfers**: Automatic retry (3 attempts) with resume from where the transfer stopped, size verification of every file, pre-checks for free space and FAT32's 4 GB limit, and plain-language error hints (see *Transfer Reliability* below)
- **Transfer queue panel**: A persistent, collapsible panel pinned to the bottom of the viewport (like a browser download manager). Active transfers show real-time progress bars, transfer speed (KB/s or MB/s), and cancel buttons; completed/failed/cancelled transfers remain visible until explicitly dismissed or cleared.
- **Serial transfer queue**: Transfers are processed one at a time. If additional files or folders are added while a transfer is in progress, they are queued (shown as "Queued" in the transfer panel) and executed sequentially — never in parallel. This prevents ADB contention and ensures predictable behaviour.
- **Transfer progress bar**: Real-time progress tracked by monitoring destination file size growth during transfers (ADB suppresses progress output in non-TTY pipes). Polled every 500ms for pulls, 1s for pushes. Progress endpoint also returns transfer speed (bytes/sec), not just percentage
- **Transfer speed**: Displayed in the transfer queue as an exponentially-weighted moving average (smoothed), updated on each progress poll. Speed is computed on the backend from byte-count deltas between poll intervals.
- **Current file display**: The transfer queue shows which file is being copied right now, including inside a folder upload/download or a bulk download, plus bytes copied of the total. For folders, the in-flight file is the most recently modified file in the destination tree (adb writes one file at a time).
- **Connection panel**: A sidebar card showing how the selected device is connected — negotiated USB link speed (e.g. SuperSpeed+ 10 Gbps vs High-Speed 480 Mbps), the device's maximum supported speed, active USB functions (`mtp,adb`), USB controller, VBUS voltage/current, battery level/status/temperature, Android version and host ADB version. While a transfer runs it also shows how much of the USB link bandwidth is being used, and warns when the link is slower than the device supports (usually a USB 2.0 cable or port). Values come from `/sys/class/udc`, `getprop` and `dumpsys battery` in one `adb shell` call; anything the device's SELinux policy hides is just left out.
- **URL hash persistence**: Current path stored in `#/storage/...` — survives page refresh, supports back/forward. Path segments are properly percent-encoded so folders with spaces or special characters (e.g. `F1 (2025)`) work correctly.

## Design

- Dark theme (deep navy/indigo palette: `#1a1a2e`, `#16213e`, `#0f3460`)
- Android green accent (`#3DDC84`)
- Sidebar (300px) + main content layout
- Toasts for simple operation feedback (success/error with auto-dismiss)
- Transfer queue panel (bottom of content area) for persistent progress tracking
- Native OS dialogs for file/folder picking (upload and download)
- Responsive breakpoints at 900px, 800px, 600px

## Key Design Decision

The backend has full access to both the local filesystem and ADB, so file transfers are **single-hop**: local disk ↔ device. The frontend never touches file bytes — it only sends paths as strings in API calls.

## Technical Notes

### Transfer Progress

ADB **suppresses progress output** when stdout/stderr are pipes (only writes progress to a real TTY). Attempts to read progress incrementally from pipes — including unbuffered raw reads — yield nothing until the transfer completes.

**Workaround**: Progress is tracked by monitoring destination file size growth:
- **Pull** (device → local): A daemon thread polls `os.path.getsize(local_path)` every **500ms** against the remote file size (obtained upfront via `adb shell stat`)
- **Push** (local → device): A daemon thread polls `adb shell stat -c %s '<remote_path>'` every **2s** (longer interval due to ADB shell round-trip cost, and it shares the USB link with the transfer) against `os.path.getsize(local_path)`

Progress is capped at 99% until the ADB process actually exits successfully.

**Transfer speed** is calculated in the same monitor thread using an exponential moving average (EMA, α=0.3) of byte-count deltas between poll intervals. This smooths out jitter from filesystem caching and ADB shell round-trip variance. The speed (bytes/sec) is returned alongside progress in the `/progress` endpoint and displayed in the transfer queue UI as KB/s or MB/s.

### Transfer Reliability

Measured on a USB 2.0 link (300 MB file): `adb pull` ≈ 40 MB/s and `adb push` ≈ 32 MB/s, while streaming through `adb exec-out` / `exec-in` ≈ 28–29 MB/s. So the sync protocol stays the primary path and streaming is only used to resume:

1. **Attempt 1** — plain `adb pull -Z` / `adb push -Z` (`-Z` disables ADB's on-the-fly compression, which costs CPU and gains nothing on photos/videos/archives).
2. **On failure** — wait 2s, `adb wait-for-device` (up to 30s, so a briefly re-enumerated cable can come back), then retry in *streamed* mode into a `.adbfx-part` file:
   - Pull: `adb exec-out "tail -c +N 'file'"` appended to `local.adbfx-part`, resuming at the part's current size.
   - Push: `adb exec-in "cat >> 'remote.adbfx-part'"`, fed in **32 MB chunks**, each confirmed with `stat` before the next. (`exec-in` hands stdin to the ADB server immediately, so feeding a whole large file at once would buffer it in the server's RAM.)
   - Folder pushes are retried with `adb push --sync`, which skips files that already arrived completely; folder pulls are retried whole.
3. **Attempt 3** — same as 2, continuing from the part file. After success the part file is renamed into place.
4. **Verification** — every single-file transfer is checked by comparing the final size with the source.

The transfer queue shows "retrying (attempt N of 3)" while this happens.

### Resume After a Restart

Single-file transfers always write to `<name>.adbfx-part` (on the PC for downloads, on the phone for uploads) and are renamed into place only after the size check. Alongside, a small **resume ticket** is saved in `%LOCALAPPDATA%\adb-fx\resume\` with the source's size and modification time.

If a transfer is cut off — all retries failed, the backend was closed or crashed, or the PC restarted — the part file and ticket are kept. The next time the same file is transferred to the same place, the backend checks the ticket: if the source is unchanged it **continues from the part file**; if the source changed it deletes the part and starts fresh, so data is never spliced onto a different file. Before appending, it waits until the part file has stopped growing, in case an orphaned `adb` process from the old backend is still writing it.

Cancelling deletes the part file and ticket. Folder transfers are not resumable this way (folder pushes still skip already-copied files on retry via `--sync`).

### Page Refresh

The transfer queue lives in the browser tab, so the backend keeps a registry of the transfers it runs. `GET /api/devices/{id}/files/transfers` returns:
- `transfers`: run by this backend since it started, with live progress for active ones
- `interrupted`: resumable single-file transfers (from resume tickets), including ones from before a restart

On load, the page re-attaches to running transfers (the progress bar and cancel button come back) and lists interrupted ones with **Resume** and **Discard** (deletes the partial file, `POST .../files/transfers/discard`). Failed and cancelled items also get a **Retry** button.

**Pre-checks** (fail fast with a clear message): free space on the destination (local drive via `shutil.disk_usage`, device via `df -k`), and FAT/FAT32 local drives (detected with `GetVolumeInformationW`) receiving a file over 4 GB.

**Keep awake**: if the phone's "Stay awake while charging" setting is off, it is switched on (`svc power stayon true`) for the duration of transfers and restored afterwards (ref-counted per device).

### USB Speed Detection

ADB on Windows does not report the USB link speed, so the backend reads it from the phone's USB device controller: `/sys/class/udc/*/current_speed` and `maximum_speed` (readable without root). Values map to `low-speed` = USB 1.0, `full-speed` = USB 1.1, `high-speed` = USB 2.0 (480 Mbps), `super-speed` = USB 3.2 Gen 1 (5 Gbps), `super-speed-plus` = USB 3.2 Gen 2 (10 Gbps). The result is cached per `transport_id`, which changes whenever the device reconnects (e.g. after a cable swap).

**Path quoting**: Remote paths passed to `adb shell stat` must be wrapped in single quotes with internal single quotes escaped (`'` → `'\''`), since `adb shell` concatenates all args into a single shell command string. Without this, paths containing spaces or parentheses (e.g. `F1 (2025)`) cause `stat` to fail silently.

## Project Structure

```
adb-fx/
├── platform-tools/        # Bundled ADB (adb.exe + DLLs)
├── backend/               # Python FastAPI backend
│   ├── app/
│   │   ├── main.py        # FastAPI application entry point
│   │   ├── adb.py         # ADB wrapper (async subprocess)
│   │   ├── models.py      # Pydantic models
│   │   └── routes/
│   │       ├── devices.py # Device discovery endpoints
│   │       ├── files.py   # File operations (push/pull/mkdir/delete)
│   │       └── local.py   # Local filesystem browsing
│   └── requirements.txt
├── frontend/              # React + Vite frontend
│   ├── src/
│   │   ├── App.tsx        # Main application component
│   │   ├── types.ts       # TypeScript type definitions
│   │   ├── components/    # UI components (Toolbar, FileList, TransferQueue, etc.)
│   │   ├── hooks/         # React hooks (useDevices, useFileBrowser)
│   │   └── services/
│   │       └── api.ts     # Backend API client
│   └── package.json
├── start.bat              # One-click launcher (backend + frontend)
├── start-backend.bat      # Backend-only launcher
├── start-frontend.bat     # Frontend-only launcher
└── README.md
```

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/devices` | List connected devices |
| GET | `/api/devices/{id}/connection` | USB link speed, USB functions, power, battery and version info |
| GET | `/api/devices/{id}/files` | List files in directory (paginated: `offset`, `limit`) |
| POST | `/api/devices/{id}/files/push` | Push local file/folder to device |
| POST | `/api/devices/{id}/files/pull` | Pull device file to local directory |
| POST | `/api/devices/{id}/files/mkdir` | Create directory on device |
| DELETE | `/api/devices/{id}/files` | Delete file or folder |
| POST | `/api/devices/{id}/files/rename` | Rename/move file or folder |
| POST | `/api/devices/{id}/files/cancel` | Cancel an in-progress transfer |
| GET | `/api/devices/{id}/files/progress` | Get transfer progress (0-100%), speed (bytes/s), bytes copied, current file |
| GET | `/api/local/drives` | List Windows drive letters |
| GET | `/api/local/list` | Browse local directory contents |
| GET | `/api/local/pick-folder` | Open native OS folder picker dialog |
| GET | `/api/local/pick-files` | Open native OS file picker dialog (multi-select) |

## License

GPL v3
