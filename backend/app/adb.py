"""
ADB (Android Debug Bridge) wrapper module.
Provides a Python interface for common ADB operations.
"""
import asyncio
import subprocess
import re
import os
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple, Dict
from datetime import datetime

logger = logging.getLogger("adb")
from .models import (
    Device, DeviceState, FileEntry, FileType, 
    FileListResponse, DeviceStorageInfo, ConnectionInfo
)


class ADBError(Exception):
    """Exception raised for ADB errors."""
    def __init__(self, message: str, command: Optional[str] = None):
        self.message = message
        self.command = command
        super().__init__(self.message)


class ADBWrapper:
    """
    Wrapper class for ADB (Android Debug Bridge) operations.
    """
    
    def __init__(self, adb_path: Optional[str] = None):
        """
        Initialize the ADB wrapper.
        
        Args:
            adb_path: Path to ADB executable. If None, uses 'adb' from PATH.
        """
        self.adb_path = adb_path or self._find_adb()
        self._active_transfers: Dict[str, subprocess.Popen] = {}
        self._cancelled_transfers: set = set()
        self._transfer_progress: Dict[str, dict] = {}  # {progress, bytes_transferred, speed_bps, total_size}
        self._transfers_lock = threading.Lock()
        # Keep-screen-on bookkeeping during transfers (per device, ref-counted)
        self._awake_refs: Dict[str, int] = {}
        self._awake_prev: Dict[str, str] = {}
        self._awake_lock = asyncio.Lock()
        # USB link speed cache, keyed by (serial, transport_id)
        self._usb_speed_cache: Dict[Tuple[str, Optional[str]], Tuple[Optional[str], Optional[str]]] = {}
    
    @staticmethod
    def _shell_escape(path: str) -> str:
        """Escape a path for safe use inside a single-quoted shell argument.

        This handles characters like ' ( ) by ending the current
        single-quoted segment, inserting an escaped character, and
        re-opening single quotes.  e.g.  it's -> 'it'\''s'
        """
        return path.replace("'", "'\\''")

    @staticmethod
    def _decode_ls_b(name: str) -> str:
        """Decode escape sequences produced by ls -b.

        ls -b escapes spaces as ``\\ `` (backslash-space), backslashes
        as ``\\\\``, and non-printable bytes as ``\\NNN`` (3-digit octal).
        We convert each escape back to the original byte, then decode
        the result as UTF-8 (with replace for truly broken sequences).
        """
        # Fast path: no escapes
        if "\\" not in name:
            return name

        _SIMPLE = {
            ord(" "): b" ",
            ord("\\"): b"\\",
            ord("n"): b"\n",
            ord("t"): b"\t",
            ord("r"): b"\r",
        }

        _OCTAL = set(b'01234567')

        result = bytearray()
        i = 0
        encoded = name.encode("utf-8")  # preserve raw byte values
        while i < len(encoded):
            if encoded[i:i+1] == b"\\" and i + 1 < len(encoded):
                nxt = encoded[i + 1]
                # Try 3-digit octal first (all 3 must be octal digits 0-7)
                if i + 3 < len(encoded):
                    octal = encoded[i+1:i+4]
                    if all(b in _OCTAL for b in octal):
                        result.append(int(octal, 8))
                        i += 4
                        continue
                # Simple single-char escapes (\ , \\, \n, \t, \r)
                if nxt in _SIMPLE:
                    result.extend(_SIMPLE[nxt])
                    i += 2
                    continue
            result.append(encoded[i])
            i += 1
        return result.decode("utf-8", errors="replace")

    def _find_adb(self) -> str:
        """Find ADB executable in system PATH."""
        # Check for bundled ADB in repo's platform-tools directory first
        repo_root = Path(__file__).resolve().parent.parent.parent
        bundled_adb = repo_root / "platform-tools" / "adb.exe"
        if bundled_adb.exists():
            return str(bundled_adb)
        
        adb_exe = shutil.which("adb")
        if adb_exe:
            return adb_exe
        
        # Check common installation paths on Windows
        common_paths = [
            os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
            os.path.expandvars(r"%USERPROFILE%\AppData\Local\Android\Sdk\platform-tools\adb.exe"),
            r"C:\Program Files (x86)\Android\android-sdk\platform-tools\adb.exe",
            r"C:\Android\platform-tools\adb.exe",
        ]
        
        for path in common_paths:
            if os.path.exists(path):
                return path
        
        return "adb"  # Fallback to PATH
    
    async def _run_command(
        self, 
        *args: str, 
        device_id: Optional[str] = None,
        timeout: int = 30
    ) -> Tuple[str, str, int]:
        """
        Run an ADB command asynchronously.
        
        Args:
            *args: Command arguments
            device_id: Target device ID
            timeout: Command timeout in seconds
            
        Returns:
            Tuple of (stdout, stderr, return_code)
        """
        cmd = [self.adb_path]
        
        if device_id:
            cmd.extend(["-s", device_id])
        
        cmd.extend(args)
        
        # Suppress noisy device-polling commands
        quiet = args[:2] == ("devices", "-l")
        
        if not quiet:
            logger.debug("CMD: %s", " ".join(cmd))
        
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                timeout=timeout,
            )
            
            stdout = result.stdout.decode("utf-8", errors="replace")
            stderr = result.stderr.decode("utf-8", errors="replace")
            
            if not quiet:
                logger.debug("EXIT: %d", result.returncode)
                if stdout.strip():
                    logger.debug("STDOUT: %s", stdout.strip())
                if stderr.strip():
                    logger.debug("STDERR: %s", stderr.strip())
            
            return (stdout, stderr, result.returncode)
        except subprocess.TimeoutExpired:
            logger.error("TIMEOUT: %s (after %ds)", " ".join(cmd), timeout)
            raise ADBError(f"Command timed out after {timeout}s", " ".join(cmd))
        except FileNotFoundError:
            raise ADBError(
                "ADB executable not found. Please install Android SDK Platform Tools.",
                " ".join(cmd)
            )
    
    async def _run_cancellable(
        self,
        *args: str,
        device_id: Optional[str] = None,
        transfer_id: Optional[str] = None,
    ) -> Tuple[str, str, int]:
        """
        Run an ADB command that can be cancelled via transfer_id.
        Uses Popen so the process handle can be killed on cancel.
        Note: ADB does NOT output progress to piped stderr (only to TTY),
        so progress is tracked separately via file-size monitoring.
        """
        cmd = [self.adb_path]
        if device_id:
            cmd.extend(["-s", device_id])
        cmd.extend(args)

        logger.debug("CMD: %s", " ".join(cmd))

        def _run() -> Tuple[str, str, int]:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if transfer_id:
                with self._transfers_lock:
                    self._active_transfers[transfer_id] = proc
            try:
                stdout_bytes, stderr_bytes = proc.communicate()
            finally:
                if transfer_id:
                    with self._transfers_lock:
                        self._active_transfers.pop(transfer_id, None)
            return (
                stdout_bytes.decode("utf-8", errors="replace"),
                stderr_bytes.decode("utf-8", errors="replace"),
                proc.returncode,
            )

        try:
            stdout, stderr, code = await asyncio.to_thread(_run)
            logger.debug("EXIT: %d", code)
            if stdout.strip():
                logger.debug("STDOUT: %s", stdout.strip())
            if stderr.strip():
                logger.debug("STDERR: %s", stderr.strip())
            return (stdout, stderr, code)
        except FileNotFoundError:
            raise ADBError(
                "ADB executable not found. Please install Android SDK Platform Tools.",
                " ".join(cmd)
            )

    def _get_remote_file_size_sync(self, device_id: str, remote_path: str) -> Optional[int]:
        """Get file size on device via sync subprocess. Returns None on failure."""
        escaped = self._shell_escape(remote_path)
        shell_cmd = f"stat -c %s '{escaped}'"
        try:
            result = subprocess.run(
                [self.adb_path, "-s", device_id, "shell", shell_cmd],
                capture_output=True, timeout=5,
            )
            if result.returncode == 0:
                size_str = result.stdout.decode().strip()
                if size_str.isdigit():
                    return int(size_str)
                logger.debug("STAT unexpected output: %r", size_str)
            else:
                logger.debug("STAT failed (rc=%d): %s", result.returncode, result.stderr.decode().strip())
        except Exception as e:
            logger.debug("STAT exception: %s", e)
        return None

    def _get_remote_dir_size_sync(self, device_id: str, remote_path: str) -> Optional[int]:
        """Get total size of a directory tree on device via 'du -sb'. Returns None on failure."""
        escaped = self._shell_escape(remote_path)
        shell_cmd = f"du -sb '{escaped}'"
        try:
            result = subprocess.run(
                [self.adb_path, "-s", device_id, "shell", shell_cmd],
                capture_output=True, timeout=10,
            )
            if result.returncode == 0:
                # du -sb outputs: <size>\t<path>
                size_str = result.stdout.decode().strip().split()[0]
                if size_str.isdigit():
                    return int(size_str)
        except Exception as e:
            logger.debug("DU exception: %s", e)
        return None

    @staticmethod
    def _get_local_total_size(path: str) -> int:
        """Get total size of a file or directory tree in bytes."""
        if os.path.isfile(path):
            return os.path.getsize(path)
        total = 0
        for dirpath, _dirnames, filenames in os.walk(path):
            for f in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, f))
                except OSError:
                    pass
        return total

    @staticmethod
    def _scan_local_tree(path: str) -> Tuple[int, Optional[str]]:
        """Walk a local directory being written by `adb pull`.

        Returns (total_bytes, current_file). The current file is the one
        with the newest modification time — adb writes files one at a
        time, so the newest one is the file in flight. It is returned
        relative to the parent of `path`, e.g. "Camera/IMG_0001.jpg".
        """
        total = 0
        newest_mtime = -1.0
        newest_path: Optional[str] = None
        for dirpath, _dirnames, filenames in os.walk(path):
            for f in filenames:
                full = os.path.join(dirpath, f)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                total += st.st_size
                if st.st_mtime >= newest_mtime:
                    newest_mtime = st.st_mtime
                    newest_path = full
        rel = None
        if newest_path:
            base = os.path.dirname(os.path.normpath(path))
            rel = os.path.relpath(newest_path, base).replace("\\", "/")
        return total, rel

    def _get_remote_dir_progress_sync(
        self, device_id: str, remote_path: str
    ) -> Tuple[Optional[int], Optional[str]]:
        """Bytes written so far + the file in flight for a folder `adb push`.

        One `adb shell` round trip runs both:
          - `du -sb` for the bytes written so far
          - `find -mmin -1` for files touched in the last minute; the one
            with the newest mtime is the file adb is writing right now
            (finished files get the source file's older mtime restored).
        """
        escaped = self._shell_escape(remote_path)
        shell_cmd = (
            f"du -sb '{escaped}' 2>/dev/null | cut -f1; "
            f"find '{escaped}' -type f -mmin -1 -exec stat -c '%Y %n' {{}} + 2>/dev/null "
            f"| sort -n | tail -n 1"
        )
        try:
            result = subprocess.run(
                [self.adb_path, "-s", device_id, "shell", shell_cmd],
                capture_output=True, timeout=10,
            )
        except Exception as e:
            logger.debug("DIR PROGRESS exception: %s", e)
            return None, None
        lines = result.stdout.decode("utf-8", errors="replace").strip().splitlines()
        size: Optional[int] = None
        current: Optional[str] = None
        if lines and lines[0].strip().isdigit():
            size = int(lines[0].strip())
        if len(lines) > 1:
            parts = lines[-1].strip().split(" ", 1)
            if len(parts) == 2:
                full = parts[1]
                parent = remote_path.rstrip("/").rsplit("/", 1)[0]
                current = full[len(parent) + 1:] if full.startswith(parent + "/") else full
        return size, current

    def _start_progress_monitor(
        self,
        transfer_id: str,
        total_size: int,
        size_fn,
        interval: float = 0.5,
    ) -> None:
        """
        Start a daemon thread that polls size_fn() and updates _transfer_progress.
        Runs until transfer_id is removed from _transfer_progress.

        size_fn may return either a byte count, or a tuple of
        (byte_count, current_file) where current_file is the file being
        copied right now (or None if unknown).
        """
        if total_size <= 0:
            return

        def _monitor():
            last_logged_pct = -10
            prev_bytes = 0
            prev_time = time.monotonic()
            # Exponential moving average factor for smoothing speed
            ema_speed = 0.0
            alpha = 0.3
            logger.info("MONITOR started [%s]: total_size=%d, interval=%.1fs", transfer_id, total_size, interval)
            while transfer_id in self._transfer_progress:
                try:
                    result = size_fn()
                    current_file = None
                    if isinstance(result, tuple):
                        current, current_file = result
                    else:
                        current = result
                    if current_file is None:
                        prev_info = self._transfer_progress.get(transfer_id) or {}
                        current_file = prev_info.get("current_file")
                    if current is not None:
                        now = time.monotonic()
                        dt = now - prev_time
                        pct = min(int(current / total_size * 100), 99)
                        # Calculate instantaneous speed
                        if dt > 0:
                            instant_speed = (current - prev_bytes) / dt
                            ema_speed = alpha * instant_speed + (1 - alpha) * ema_speed
                        prev_bytes = current
                        prev_time = now
                        prev_info = self._transfer_progress.get(transfer_id)
                        if prev_info is None:
                            break  # transfer finished/cancelled while we were polling
                        self._transfer_progress[transfer_id] = {
                            **prev_info,
                            "progress": pct,
                            "bytes_transferred": current,
                            "speed_bps": max(0, int(ema_speed)),
                            "total_size": total_size,
                            "current_file": current_file,
                        }
                        if pct - last_logged_pct >= 10:
                            last_logged_pct = pct
                            logger.info("PROGRESS [%s]: %d%% (%d / %d bytes, %.1f KB/s)", transfer_id, pct, current, total_size, ema_speed / 1024)
                    else:
                        logger.debug("MONITOR [%s]: size_fn returned None", transfer_id)
                except Exception as e:
                    logger.debug("MONITOR [%s] error: %s", transfer_id, e)
                time.sleep(interval)
            logger.info("MONITOR stopped [%s]", transfer_id)

        t = threading.Thread(target=_monitor, daemon=True)
        t.start()

    def get_progress(self, transfer_id: str) -> Optional[dict]:
        """Get the current progress info for a transfer, or None."""
        return self._transfer_progress.get(transfer_id)

    def cancel_transfer(self, transfer_id: str) -> bool:
        """Cancel a running transfer by killing its subprocess."""
        flagged = False
        with self._transfers_lock:
            proc = self._active_transfers.pop(transfer_id, None)
            # Only mark as cancelled if there's an active bulk operation
            # that will check and clean up the flag. Without this guard,
            # stale IDs or single-file transfers would leak entries.
            if proc or transfer_id in self._transfer_progress:
                self._cancelled_transfers.add(transfer_id)
                flagged = True
        self._transfer_progress.pop(transfer_id, None)
        if proc:
            try:
                proc.kill()
                logger.info("Cancelled transfer: %s", transfer_id)
            except OSError:
                pass
        return flagged
    def _run_command_sync(
        self, 
        *args: str, 
        device_id: Optional[str] = None,
        timeout: int = 30
    ) -> Tuple[str, str, int]:
        """Run an ADB command synchronously."""
        cmd = [self.adb_path]
        
        if device_id:
            cmd.extend(["-s", device_id])
        
        cmd.extend(args)
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                text=True
            )
            return result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired:
            raise ADBError(f"Command timed out after {timeout}s", " ".join(cmd))
        except FileNotFoundError:
            raise ADBError(
                "ADB executable not found. Please install Android SDK Platform Tools.",
                " ".join(cmd)
            )
    
    async def get_devices(self) -> List[Device]:
        """
        Get list of connected Android devices.
        
        Returns:
            List of Device objects
        """
        stdout, stderr, code = await self._run_command("devices", "-l")
        
        if code != 0:
            raise ADBError(f"Failed to list devices: {stderr}")
        
        devices = []
        lines = stdout.strip().split("\n")[1:]  # Skip header line
        
        for line in lines:
            if not line.strip():
                continue
            
            parts = line.split()
            if len(parts) < 2:
                continue
            
            device_id = parts[0]
            state_str = parts[1]
            
            # Parse state
            state_map = {
                "device": DeviceState.DEVICE,
                "offline": DeviceState.OFFLINE,
                "unauthorized": DeviceState.UNAUTHORIZED,
                "no": DeviceState.NO_PERMISSIONS,
            }
            state = state_map.get(state_str, DeviceState.UNKNOWN)
            
            # Parse additional properties
            props = {}
            for part in parts[2:]:
                if ":" in part:
                    key, value = part.split(":", 1)
                    props[key] = value
            
            devices.append(Device(
                id=device_id,
                state=state,
                model=props.get("model"),
                product=props.get("product"),
                transport_id=props.get("transport_id"),
                usb=props.get("usb"),
                connection="wifi" if self._is_wireless_id(device_id) else "usb",
            ))

        # USB link speed: read once per connection (cached by transport_id,
        # which changes whenever the device reconnects, e.g. after a cable swap).
        usb_ready = [d for d in devices if d.connection == "usb" and d.state == DeviceState.DEVICE]
        speeds = await asyncio.gather(*(self._get_usb_speed(d.id, d.transport_id) for d in usb_ready))
        for d, (cur, mx) in zip(usb_ready, speeds):
            d.usb_speed, d.usb_max_speed = cur, mx

        return devices

    @staticmethod
    def _is_wireless_id(device_id: str) -> bool:
        return bool(re.match(r"^\d{1,3}(\.\d{1,3}){3}:\d+$", device_id)) or "_adb-tls-connect" in device_id

    async def _get_usb_speed(
        self, device_id: str, transport_id: Optional[str]
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Read the negotiated and maximum USB speed from the phone's USB device
        controller (/sys/class/udc/*/current_speed, maximum_speed). ADB itself
        doesn't report link speed on Windows. Returns (current, maximum), e.g.
        ('high-speed', 'super-speed-plus'); None where unavailable.
        """
        key = (device_id, transport_id)
        if key in self._usb_speed_cache:
            return self._usb_speed_cache[key]
        result: Tuple[Optional[str], Optional[str]] = (None, None)
        try:
            out, _, code = await self._run_command(
                "shell",
                "for d in /sys/class/udc/*; do "
                "c=$(cat $d/current_speed 2>/dev/null); m=$(cat $d/maximum_speed 2>/dev/null); "
                "echo \"$c|$m\"; done",
                device_id=device_id, timeout=5,
            )
            if code == 0:
                for line in out.splitlines():
                    cur, _, mx = line.strip().partition("|")
                    cur = cur.strip().lower() or None
                    mx = mx.strip().lower() or None
                    if cur and cur != "unknown":
                        result = (cur, mx if mx != "unknown" else None)
                        break
                    if mx and mx != "unknown" and result[1] is None:
                        result = (None, mx)
        except ADBError:
            pass
        self._usb_speed_cache[key] = result
        return result
    
    async def list_files(
        self, 
        device_id: str, 
        path: str = "/storage",
        offset: int = 0,
        limit: int = 1000,
    ) -> FileListResponse:
        """
        List files and directories at the given path.
        
        Args:
            device_id: Target device ID
            path: Directory path on device
            offset: Pagination offset (0-based)
            limit: Maximum number of entries to return
            
        Returns:
            FileListResponse with list of entries
        """
        # Normalize path
        path = path.rstrip("/") or "/"
        
        # Use ls -lab for detailed listing (-b escapes non-printable chars)
        escaped = self._shell_escape(path)
        stdout, stderr, code = await self._run_command(
            "shell", f"ls -lab '{escaped}'",
            device_id=device_id,
            timeout=60
        )
        
        if code != 0 or "No such file or directory" in stderr or "No such file or directory" in stdout:
            raise ADBError(f"Directory not found: {path}")
        
        if "Permission denied" in stdout or "Permission denied" in stderr:
            raise ADBError(f"Permission denied: {path}")
        
        entries = []
        lines = stdout.strip().split("\n")
        
        for line in lines:
            entry = self._parse_ls_line(line, path)
            if entry and entry.name not in (".", ".."):
                entries.append(entry)
        
        # Sort: directories first, then files, alphabetically
        entries.sort(key=lambda e: (e.type != FileType.DIRECTORY, e.name.lower()))
        
        total = len(entries)
        page = entries[offset:offset + limit]
        
        # Determine parent directory
        parent = None
        if path != "/":
            parent = str(Path(path).parent).replace("\\", "/")
        
        return FileListResponse(
            path=path,
            entries=page,
            parent=parent,
            total=total,
            offset=offset,
            has_more=(offset + limit) < total,
        )
    
    def _parse_ls_line(self, line: str, base_path: str) -> Optional[FileEntry]:
        """Parse a single line from ls -la output."""
        # Skip empty lines and total line
        line = line.strip()
        if not line or line.startswith("total"):
            return None
        
        # Pattern for ls -la output
        # Example: drwxrwx--x  4 root sdcard_rw 4096 2024-01-15 10:30 Download
        # Or: -rw-rw----  1 root sdcard_rw 12345 2024-01-15 10:30 file.txt
        # Or: lrwxrwxrwx  1 root root 21 2024-01-15 10:30 link -> target
        
        pattern = r'^([dlcbsp-])([rwxsStT-]{9})\s+(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(.+)$'
        match = re.match(pattern, line)
        
        if not match:
            # Try simpler pattern (some devices have different output)
            parts = line.split()
            if len(parts) >= 8:
                perms = parts[0]
                name = " ".join(parts[7:])
                
                file_type = FileType.UNKNOWN
                if perms.startswith("d"):
                    file_type = FileType.DIRECTORY
                elif perms.startswith("l"):
                    file_type = FileType.LINK
                elif perms.startswith("-"):
                    file_type = FileType.FILE
                
                # Handle symlinks
                link_target = None
                if " -> " in name:
                    name, link_target = name.split(" -> ", 1)
                    link_target = self._decode_ls_b(link_target)
                
                name = self._decode_ls_b(name)
                full_path = f"{base_path}/{name}".replace("//", "/")
                
                return FileEntry(
                    name=name,
                    path=full_path,
                    type=file_type,
                    permissions=perms,
                    link_target=link_target
                )
            return None
        
        type_char = match.group(1)
        perms = match.group(1) + match.group(2)
        owner = match.group(4)
        group = match.group(5)
        size = int(match.group(6))
        date_str = match.group(7)
        time_str = match.group(8)
        name = match.group(9)
        
        # Determine file type
        type_map = {
            'd': FileType.DIRECTORY,
            'l': FileType.LINK,
            '-': FileType.FILE,
            'c': FileType.FILE,  # Character device
            'b': FileType.FILE,  # Block device
            's': FileType.FILE,  # Socket
            'p': FileType.FILE,  # Pipe
        }
        file_type = type_map.get(type_char, FileType.UNKNOWN)
        
        # Handle symlinks
        link_target = None
        if " -> " in name:
            name, link_target = name.split(" -> ", 1)
            link_target = self._decode_ls_b(link_target)
        
        name = self._decode_ls_b(name)

        # Parse datetime
        try:
            modified = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
        except ValueError:
            modified = None
        
        full_path = f"{base_path}/{name}".replace("//", "/")
        
        return FileEntry(
            name=name,
            path=full_path,
            type=file_type,
            size=size if file_type == FileType.FILE else None,
            permissions=perms,
            owner=owner,
            group=group,
            modified=modified,
            link_target=link_target
        )
    
    # ------------------------------------------------------------------
    # Transfers (push / pull) with retry, resume and verification
    # ------------------------------------------------------------------
    #
    # Attempt 1 always uses plain `adb pull` / `adb push` (the sync protocol
    # is the fastest path). If that fails, later attempts for single files
    # switch to a *streamed* mode that writes to a ".adbfx-part" file and
    # can resume from wherever the previous streamed attempt stopped:
    #   pull: adb exec-out "tail -c +N file"  >> local.part
    #   push: adb exec-in  "cat >> remote.part" (fed in STREAM_CHUNK pieces)
    # Folder pushes are retried with `--sync`, which skips files that were
    # already copied completely. Every single-file transfer is verified by
    # comparing sizes at the end.

    MAX_ATTEMPTS = 3
    RETRY_DELAY = 2.0
    PART_SUFFIX = ".adbfx-part"
    # exec-in hands stdin to the ADB server immediately, which would buffer
    # the whole file in RAM, so resumed pushes are fed in bounded chunks.
    STREAM_CHUNK = 32 * 1024 * 1024
    FAT32_MAX_FILE = 4 * 1024 * 1024 * 1024 - 1

    def _is_cancelled(self, transfer_id: Optional[str]) -> bool:
        if not transfer_id:
            return False
        with self._transfers_lock:
            return transfer_id in self._cancelled_transfers

    def _register_proc(self, transfer_id: Optional[str], proc: Optional[subprocess.Popen]) -> None:
        if not transfer_id:
            return
        with self._transfers_lock:
            if proc is None:
                self._active_transfers.pop(transfer_id, None)
            else:
                self._active_transfers[transfer_id] = proc

    def _set_attempt(self, transfer_id: Optional[str], attempt: int) -> None:
        """Expose the current attempt number through the progress endpoint."""
        if transfer_id and transfer_id in self._transfer_progress:
            info = dict(self._transfer_progress[transfer_id])
            info["attempt"] = attempt
            info["max_attempts"] = self.MAX_ATTEMPTS
            self._transfer_progress[transfer_id] = info

    def _probe_remote_sync(self, device_id: str, remote_path: str) -> Tuple[Optional[str], Optional[int]]:
        """Return (kind, size) for a remote path; kind is 'file', 'dir' or None.

        For directories, size is the recursive total from `du -sb`.
        """
        escaped = self._shell_escape(remote_path)
        try:
            result = subprocess.run(
                [self.adb_path, "-s", device_id, "shell", f"stat -L -c '%F|%s' '{escaped}'"],
                capture_output=True, timeout=10,
            )
            out = result.stdout.decode("utf-8", errors="replace").strip()
            if result.returncode != 0 or "|" not in out:
                return None, None
            kind_str, size_str = out.rsplit("|", 1)
            if kind_str == "directory":
                return "dir", self._get_remote_dir_size_sync(device_id, remote_path)
            return "file", int(size_str) if size_str.isdigit() else None
        except Exception as e:
            logger.debug("PROBE exception for %s: %s", remote_path, e)
            return None, None

    def _get_remote_free_bytes_sync(self, device_id: str, remote_dir: str) -> Optional[int]:
        """Free bytes on the device filesystem holding remote_dir (via df -k)."""
        escaped = self._shell_escape(remote_dir)
        try:
            result = subprocess.run(
                [self.adb_path, "-s", device_id, "shell", f"df -k '{escaped}' | tail -1"],
                capture_output=True, timeout=10,
            )
            parts = result.stdout.decode("utf-8", errors="replace").split()
            if result.returncode == 0 and len(parts) >= 6 and parts[-3].isdigit():
                return int(parts[-3]) * 1024
        except Exception as e:
            logger.debug("DF exception: %s", e)
        return None

    def _remote_has_file_over_sync(self, device_id: str, remote_dir: str, limit: int) -> Optional[str]:
        """Return the first file under remote_dir larger than `limit` bytes, if any."""
        escaped = self._shell_escape(remote_dir)
        kib = limit // 1024
        try:
            result = subprocess.run(
                [self.adb_path, "-s", device_id, "shell",
                 f"find '{escaped}' -type f -size +{kib}k 2>/dev/null | head -1"],
                capture_output=True, timeout=30,
            )
            found = result.stdout.decode("utf-8", errors="replace").strip()
            return found or None
        except Exception:
            return None

    @staticmethod
    def _local_fs_type(path: str) -> Optional[str]:
        """File system name (e.g. 'NTFS', 'FAT32', 'exFAT') of a local path. Windows only."""
        if os.name != "nt":
            return None
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            vol = ctypes.create_unicode_buffer(261)
            if not k32.GetVolumePathNameW(wintypes.LPCWSTR(os.path.abspath(path)), vol, 261):
                return None
            fs = ctypes.create_unicode_buffer(261)
            ok = k32.GetVolumeInformationW(
                wintypes.LPCWSTR(vol.value), None, 0, None, None, None, fs, 261
            )
            return fs.value if ok else None
        except Exception:
            return None

    @staticmethod
    def _fmt_bytes(n: int) -> str:
        size = float(n)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024
        return f"{n} B"

    def _check_pull_target(
        self, device_id: str, remote_path: str, local_dir: str,
        kind: Optional[str], size: Optional[int],
    ) -> None:
        """Fail fast if the local drive is full or can't hold the file (FAT32)."""
        if size:
            try:
                free = shutil.disk_usage(local_dir).free
                if free < size:
                    raise ADBError(
                        f"Not enough space on the destination drive: need {self._fmt_bytes(size)}, "
                        f"only {self._fmt_bytes(free)} free."
                    )
            except OSError:
                pass
        fs = (self._local_fs_type(local_dir) or "").upper()
        if fs.startswith("FAT"):  # FAT, FAT32 (not exFAT)
            too_big: Optional[str] = None
            if kind == "file" and size and size > self.FAT32_MAX_FILE:
                too_big = remote_path
            elif kind == "dir":
                too_big = self._remote_has_file_over_sync(device_id, remote_path, self.FAT32_MAX_FILE)
            if too_big:
                raise ADBError(
                    f"The destination drive is {fs}, which cannot store files larger than 4 GB "
                    f"('{os.path.basename(too_big)}'). Choose a drive formatted as NTFS or exFAT."
                )

    def _check_push_target(self, device_id: str, remote_dir: str, size: int) -> None:
        """Fail fast if the device doesn't have enough free space."""
        free = self._get_remote_free_bytes_sync(device_id, remote_dir)
        if free is not None and size > free:
            raise ADBError(
                f"Not enough space on the device: need {self._fmt_bytes(size)}, "
                f"only {self._fmt_bytes(free)} free."
            )

    @staticmethod
    def _explain_error(err: str) -> str:
        """Add a plain-language hint to common ADB transfer errors."""
        e = err.lower()
        if "file too large" in e or "efbig" in e:
            return " — the destination file system can't hold files this large (FAT32 is limited to 4 GB)."
        if "no space left" in e:
            return " — the destination is out of storage space."
        if any(s in e for s in (
            "connection reset", "protocol fault", "device offline", "not found",
            "no devices", "failed to read", "closed", "transport", "disconnected",
            "broken pipe", "stalled",
        )):
            return " — the connection to the device dropped. Try a different USB cable or port (avoid hubs)."
        return ""

    async def _wait_for_device(self, device_id: str, timeout: int = 30) -> None:
        """Before a retry, give a briefly disconnected device time to come back."""
        try:
            await self._run_command("wait-for-device", device_id=device_id, timeout=timeout)
        except ADBError:
            pass

    # --- keep the screen on while plugged in during transfers ---

    async def _acquire_awake(self, device_id: str) -> None:
        async with self._awake_lock:
            count = self._awake_refs.get(device_id, 0)
            self._awake_refs[device_id] = count + 1
            if count:
                return
            try:
                out, _, code = await self._run_command(
                    "shell", "settings get global stay_on_while_plugged_in",
                    device_id=device_id, timeout=5,
                )
                prev = out.strip()
                if code == 0 and prev.isdigit():
                    self._awake_prev[device_id] = prev
                    if prev == "0":
                        await self._run_command("shell", "svc power stayon true", device_id=device_id, timeout=5)
            except ADBError:
                pass

    async def _release_awake(self, device_id: str) -> None:
        async with self._awake_lock:
            count = self._awake_refs.get(device_id, 0) - 1
            if count > 0:
                self._awake_refs[device_id] = count
                return
            self._awake_refs.pop(device_id, None)
            prev = self._awake_prev.pop(device_id, None)
            if prev == "0":
                try:
                    await self._run_command(
                        "shell", "settings put global stay_on_while_plugged_in 0",
                        device_id=device_id, timeout=5,
                    )
                except ADBError:
                    pass

    # --- streamed (resumable) single-file transfers ---

    def _stream_pull_sync(
        self, device_id: str, remote_path: str, part_path: str,
        total: int, transfer_id: Optional[str],
    ) -> Tuple[bool, str]:
        """Append the rest of remote_path to part_path, starting at its current size."""
        offset = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        if offset > total:
            os.remove(part_path)
            offset = 0
        if offset == total:
            return True, ""
        logger.info("RESUME PULL %s from byte %d of %d", remote_path, offset, total)
        escaped = self._shell_escape(remote_path)
        cmd = [self.adb_path, "-s", device_id, "exec-out", f"tail -c +{offset + 1} '{escaped}'"]
        with open(part_path, "ab") as f:
            proc = subprocess.Popen(cmd, stdout=f, stderr=subprocess.PIPE)
            self._register_proc(transfer_id, proc)
            try:
                _, err = proc.communicate()
            finally:
                self._register_proc(transfer_id, None)
        got = os.path.getsize(part_path)
        if got == total:
            return True, ""
        msg = err.decode("utf-8", errors="replace").strip()
        return False, msg or f"stream stopped at {got} of {total} bytes (connection closed)"

    def _wait_remote_size_sync(
        self, device_id: str, remote_path: str, target: int, transfer_id: Optional[str],
        stall_timeout: float = 20.0,
    ) -> Optional[int]:
        """Poll a remote file until it reaches `target` bytes or stops growing."""
        last = -1
        last_change = time.monotonic()
        while True:
            if self._is_cancelled(transfer_id):
                return None
            size = self._get_remote_file_size_sync(device_id, remote_path) or 0
            if size >= target:
                return size
            if size != last:
                last, last_change = size, time.monotonic()
            elif time.monotonic() - last_change > stall_timeout:
                return size
            time.sleep(0.25)

    def _stream_push_sync(
        self, device_id: str, local_path: str, part_remote: str,
        total: int, transfer_id: Optional[str],
    ) -> Tuple[bool, str]:
        """Append the rest of local_path to part_remote on the device, in chunks."""
        escaped = self._shell_escape(part_remote)
        # Let any data still in flight from a killed attempt land first.
        offset = self._wait_remote_size_sync(device_id, part_remote, total + 1, transfer_id, stall_timeout=1.5) or 0
        if offset > total:
            subprocess.run([self.adb_path, "-s", device_id, "shell", f"rm -f '{escaped}'"],
                           capture_output=True, timeout=10)
            offset = 0
        logger.info("RESUME PUSH %s from byte %d of %d", part_remote, offset, total)
        with open(local_path, "rb") as f:
            while offset < total:
                if self._is_cancelled(transfer_id):
                    return False, "Transfer cancelled"
                n = min(self.STREAM_CHUNK, total - offset)
                f.seek(offset)
                proc = subprocess.Popen(
                    [self.adb_path, "-s", device_id, "exec-in", f"cat >> '{escaped}'"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )
                self._register_proc(transfer_id, proc)
                try:
                    remaining = n
                    try:
                        while remaining:
                            buf = f.read(min(1024 * 1024, remaining))
                            if not buf:
                                break
                            proc.stdin.write(buf)
                            remaining -= len(buf)
                        proc.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                    _, err = proc.communicate()
                finally:
                    self._register_proc(transfer_id, None)
                if self._is_cancelled(transfer_id):
                    return False, "Transfer cancelled"
                if proc.returncode != 0:
                    return False, err.decode("utf-8", errors="replace").strip() or "exec-in failed"
                got = self._wait_remote_size_sync(device_id, part_remote, offset + n, transfer_id)
                if got != offset + n:
                    return False, f"device stopped receiving at {got} of {offset + n} bytes (stalled)"
                offset += n
        return True, ""

    # --- public transfer API ---

    async def pull_file(
        self,
        device_id: str,
        remote_path: str,
        local_path: str,
        transfer_id: Optional[str] = None,
        show_progress: bool = True,
    ) -> bool:
        """
        Download a file or folder from the device, with retry/resume and size check.

        Raises ADBError on failure (message includes a plain-language hint).
        """
        local_dir = os.path.dirname(local_path) or "."
        os.makedirs(local_dir, exist_ok=True)

        kind, remote_size = await asyncio.to_thread(self._probe_remote_sync, device_id, remote_path)
        if kind is None:
            raise ADBError(f"Remote path not found: {remote_path}")
        is_dir = kind == "dir"
        self._check_pull_target(device_id, remote_path, local_dir, kind, remote_size)
        logger.debug("PULL [%s]: kind=%s size=%s dest=%s", transfer_id, kind, remote_size, local_path)

        part_path = local_path + self.PART_SUFFIX
        if not is_dir and os.path.exists(part_path):
            os.remove(part_path)  # never resume onto a stale part from an older session

        if transfer_id and show_progress:
            self._transfer_progress[transfer_id] = {
                "progress": 0, "bytes_transferred": 0, "speed_bps": 0, "total_size": 0,
                "current_file": os.path.basename(remote_path.rstrip("/")) or remote_path,
            }
            if remote_size and remote_size > 0:
                if is_dir:
                    # Total bytes so far + the most recently written file,
                    # which is the one adb is copying right now.
                    size_fn = lambda: self._scan_local_tree(local_path)
                else:
                    def size_fn():
                        # Streamed retries write to the .part file; prefer it when present.
                        # open+seek instead of os.path.getsize: on Windows os.stat may
                        # return a stale size while adb is still writing.
                        for p in (part_path, local_path):
                            try:
                                with open(p, "rb") as fh:
                                    fh.seek(0, 2)
                                    return fh.tell()
                            except OSError:
                                continue
                        return 0
                self._start_progress_monitor(transfer_id, remote_size, size_fn)

        await self._acquire_awake(device_id)
        last_err = ""
        try:
            for attempt in range(1, self.MAX_ATTEMPTS + 1):
                if self._is_cancelled(transfer_id):
                    raise ADBError("Transfer cancelled")
                self._set_attempt(transfer_id, attempt)
                if attempt > 1:
                    logger.warning("PULL retry %d/%d for %s: %s", attempt, self.MAX_ATTEMPTS, remote_path, last_err)
                    await asyncio.sleep(self.RETRY_DELAY)
                    await self._wait_for_device(device_id)
                    if self._is_cancelled(transfer_id):
                        raise ADBError("Transfer cancelled")

                if attempt == 1 or is_dir or not remote_size:
                    stdout, stderr, code = await self._run_cancellable(
                        "pull", "-Z", remote_path, local_path,
                        device_id=device_id, transfer_id=transfer_id,
                    )
                    if self._is_cancelled(transfer_id):
                        raise ADBError("Transfer cancelled")
                    if code != 0:
                        last_err = (stderr or stdout).strip() or f"adb exited with code {code}"
                        continue
                    if not is_dir and remote_size is not None:
                        got = os.path.getsize(local_path) if os.path.exists(local_path) else -1
                        if got != remote_size:
                            last_err = f"size check failed: got {got} of {remote_size} bytes"
                            continue
                    return True

                ok, err = await asyncio.to_thread(
                    self._stream_pull_sync, device_id, remote_path, part_path, remote_size, transfer_id,
                )
                if self._is_cancelled(transfer_id):
                    raise ADBError("Transfer cancelled")
                if ok:
                    os.replace(part_path, local_path)
                    logger.info("PULL resumed and verified: %s", local_path)
                    return True
                last_err = err

            raise ADBError(
                f"Failed to pull after {self.MAX_ATTEMPTS} attempts: {last_err}{self._explain_error(last_err)}"
            )
        except ADBError as e:
            if not is_dir and os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass
            raise
        finally:
            await self._release_awake(device_id)
            if transfer_id and show_progress:
                self._transfer_progress.pop(transfer_id, None)
                with self._transfers_lock:
                    self._cancelled_transfers.discard(transfer_id)

    async def push_file(
        self,
        device_id: str,
        local_path: str,
        remote_path: str,
        transfer_id: Optional[str] = None,
        sync: bool = False,
    ) -> bool:
        """
        Upload a file or folder to the device, with retry/resume and size check.

        Args:
            remote_path: For a file, the full destination file path; for a
                folder, the remote directory it is copied into.
            sync: Only copy files whose timestamp differs from the device copy
                (`adb push --sync`).
        """
        if not os.path.exists(local_path):
            raise ADBError(f"Local file not found: {local_path}")

        is_dir = os.path.isdir(local_path)
        local_size = self._get_local_total_size(local_path)
        remote_dir = remote_path if is_dir else (os.path.dirname(remote_path.rstrip("/")) or "/")
        if not sync:  # with --sync most of a folder may already be there
            await asyncio.to_thread(self._check_push_target, device_id, remote_dir, local_size)

        part_remote = remote_path + self.PART_SUFFIX
        logger.debug("PUSH [%s]: local_size=%s, is_dir=%s, dest=%s, sync=%s",
                     transfer_id, local_size, is_dir, remote_path, sync)

        if transfer_id:
            self._transfer_progress[transfer_id] = {
                "progress": 0, "bytes_transferred": 0, "speed_bps": 0, "total_size": 0,
                "current_file": os.path.basename(os.path.normpath(local_path)),
            }
            if local_size > 0:
                if is_dir:
                    # adb push creates remote_path/basename(local_path)/
                    monitor_path = f"{remote_path.rstrip('/')}/{os.path.basename(local_path)}"
                    logger.debug("PUSH [%s]: monitoring remote subfolder %s", transfer_id, monitor_path)
                    size_fn = lambda _mp=monitor_path: self._get_remote_dir_progress_sync(device_id, _mp)
                else:
                    esc_part = self._shell_escape(part_remote)
                    esc_final = self._shell_escape(remote_path)

                    def size_fn():
                        # Prefer the .part file (streamed retry) when it exists.
                        try:
                            r = subprocess.run(
                                [self.adb_path, "-s", device_id, "shell",
                                 f"stat -c %s '{esc_part}' 2>/dev/null || stat -c %s '{esc_final}'"],
                                capture_output=True, timeout=5,
                            )
                            s = r.stdout.decode().strip()
                            return int(s) if s.isdigit() else None
                        except Exception:
                            return None
                # 2s: each poll is an `adb shell` round trip over the same link.
                self._start_progress_monitor(transfer_id, local_size, size_fn, interval=2.0)

        await self._acquire_awake(device_id)
        last_err = ""
        try:
            for attempt in range(1, self.MAX_ATTEMPTS + 1):
                if self._is_cancelled(transfer_id):
                    raise ADBError("Transfer cancelled")
                self._set_attempt(transfer_id, attempt)
                if attempt > 1:
                    logger.warning("PUSH retry %d/%d for %s: %s", attempt, self.MAX_ATTEMPTS, local_path, last_err)
                    await asyncio.sleep(self.RETRY_DELAY)
                    await self._wait_for_device(device_id)
                    if self._is_cancelled(transfer_id):
                        raise ADBError("Transfer cancelled")

                if attempt == 1 or is_dir:
                    # On a folder retry, --sync skips files that already made it.
                    args = ["push", "-Z"]
                    if sync or (is_dir and attempt > 1):
                        args.append("--sync")
                    stdout, stderr, code = await self._run_cancellable(
                        *args, local_path, remote_path,
                        device_id=device_id, transfer_id=transfer_id,
                    )
                    if self._is_cancelled(transfer_id):
                        raise ADBError("Transfer cancelled")
                    if code != 0:
                        last_err = (stderr or stdout).strip() or f"adb exited with code {code}"
                        continue
                    if not is_dir:
                        got = await asyncio.to_thread(self._get_remote_file_size_sync, device_id, remote_path)
                        if got != local_size:
                            last_err = f"size check failed: device has {got} of {local_size} bytes"
                            continue
                    return True

                ok, err = await asyncio.to_thread(
                    self._stream_push_sync, device_id, local_path, part_remote, local_size, transfer_id,
                )
                if self._is_cancelled(transfer_id):
                    raise ADBError("Transfer cancelled")
                if ok:
                    esc_part = self._shell_escape(part_remote)
                    esc_final = self._shell_escape(remote_path)
                    _, stderr, code = await self._run_command(
                        "shell", f"mv -f '{esc_part}' '{esc_final}'", device_id=device_id,
                    )
                    got = await asyncio.to_thread(self._get_remote_file_size_sync, device_id, remote_path)
                    if code == 0 and got == local_size:
                        logger.info("PUSH resumed and verified: %s", remote_path)
                        return True
                    last_err = stderr.strip() or f"size check failed after resume: {got} of {local_size} bytes"
                    continue
                last_err = err

            raise ADBError(
                f"Failed to push after {self.MAX_ATTEMPTS} attempts: {last_err}{self._explain_error(last_err)}"
            )
        except ADBError as e:
            if not is_dir:  # partial uploads are never resumed across requests
                try:
                    await self._run_command(
                        "shell", f"rm -f '{self._shell_escape(part_remote)}'", device_id=device_id, timeout=10,
                    )
                except ADBError:
                    pass
            raise
        finally:
            await self._release_awake(device_id)
            if transfer_id:
                self._transfer_progress.pop(transfer_id, None)
                with self._transfers_lock:
                    self._cancelled_transfers.discard(transfer_id)

    async def delete(
        self, 
        device_id: str, 
        path: str, 
        recursive: bool = False
    ) -> bool:
        """
        Delete a file or directory on the device.
        
        Args:
            device_id: Target device ID
            path: Path to delete
            recursive: If True, delete directories recursively
            
        Returns:
            True if successful
        """
        escaped = self._shell_escape(path)
        if recursive:
            cmd = f"rm -rf '{escaped}'"
        else:
            cmd = f"rm -f '{escaped}'"
        
        stdout, stderr, code = await self._run_command(
            "shell", cmd,
            device_id=device_id
        )
        
        if code != 0 or "Permission denied" in stderr:
            raise ADBError(f"Failed to delete: {stderr or stdout}")
        
        # Verify item was actually deleted (rm -f silently succeeds for
        # non-existent paths, which can hide encoding mismatches)
        check_stdout, _, _ = await self._run_command(
            "shell", f"[ -e '{escaped}' ] && echo EXISTS",
            device_id=device_id
        )
        if "EXISTS" in check_stdout:
            raise ADBError(f"Failed to delete (file still exists): {path}")
        
        return True
    
    async def bulk_delete(
        self,
        device_id: str,
        paths: list[str],
        transfer_id: Optional[str] = None,
    ) -> bool:
        """
        Delete multiple files/directories in batched shell commands.

        Paths are grouped into batches to stay within safe command-line
        length limits.  Progress (0-100) is tracked via transfer_id.
        """
        MAX_CMD_LEN = 4096  # conservative limit for adb shell
        total = len(paths)
        deleted = 0

        if transfer_id:
            self._transfer_progress[transfer_id] = {
                "progress": 0, "bytes_transferred": 0,
                "speed_bps": 0, "total_size": total,
            }

        batch: list[str] = []
        current_len = len("rm -rf")

        async def flush(batch: list[str]) -> None:
            nonlocal deleted
            if not batch:
                return
            args = " ".join(f"'{self._shell_escape(p)}'" for p in batch)
            cmd = f"rm -rf {args}"
            stdout, stderr, code = await self._run_command(
                "shell", cmd, device_id=device_id
            )
            if code != 0 or "Permission denied" in stderr:
                raise ADBError(f"Bulk delete failed: {stderr or stdout}")
            # Verify items were actually deleted
            still_exist = []
            for p in batch:
                esc = self._shell_escape(p)
                chk, _, _ = await self._run_command(
                    "shell", f"[ -e '{esc}' ] && echo EXISTS",
                    device_id=device_id
                )
                if "EXISTS" in chk:
                    still_exist.append(p)
            if still_exist:
                raise ADBError(
                    f"Bulk delete failed: {len(still_exist)} item(s) still exist"
                )
            deleted += len(batch)
            if transfer_id and transfer_id in self._transfer_progress:
                pct = int(deleted / total * 100) if total else 100
                self._transfer_progress[transfer_id] = {
                    "progress": pct, "bytes_transferred": deleted,
                    "speed_bps": 0, "total_size": total,
                }

        try:
            for path in paths:
                escaped = f"'{self._shell_escape(path)}'"
                entry_len = len(escaped) + 1  # +1 for space
                if current_len + entry_len > MAX_CMD_LEN and batch:
                    await flush(batch)
                    batch = []
                    current_len = len("rm -rf")
                batch.append(path)
                current_len += entry_len

            await flush(batch)
        finally:
            if transfer_id:
                self._transfer_progress.pop(transfer_id, None)

        return True

    async def bulk_pull(
        self,
        device_id: str,
        remote_paths: list[str],
        local_dir: str,
        transfer_id: Optional[str] = None,
    ) -> tuple[int, int]:
        """
        Pull multiple files from device with count-based progress.

        Returns (completed_count, failed_count).
        """
        os.makedirs(local_dir, exist_ok=True)
        total = len(remote_paths)
        completed = 0
        failed = 0

        if transfer_id:
            self._transfer_progress[transfer_id] = {
                "progress": 0, "bytes_transferred": 0,
                "speed_bps": 0, "total_size": 0,
                "files_completed": 0, "files_total": total,
            }

        await self._acquire_awake(device_id)
        try:
            for remote_path in remote_paths:
                # Check for cancellation
                if transfer_id:
                    with self._transfers_lock:
                        if transfer_id in self._cancelled_transfers:
                            raise ADBError("Transfer cancelled")

                filename = os.path.basename(remote_path)
                if transfer_id and transfer_id in self._transfer_progress:
                    self._transfer_progress[transfer_id]["current_file"] = remote_path
                local_dest = os.path.join(local_dir, filename)
                # Avoid overwriting if multiple remote files share the same name
                if os.path.exists(local_dest):
                    base, ext = os.path.splitext(filename)
                    counter = 1
                    while os.path.exists(local_dest):
                        local_dest = os.path.join(local_dir, f"{base} ({counter}){ext}")
                        counter += 1
                try:
                    # Same retry/resume/verify path as single pulls; progress
                    # stays count-based, so the per-file monitor is off.
                    await self.pull_file(
                        device_id, remote_path, local_dest,
                        transfer_id=transfer_id, show_progress=False,
                    )
                    completed += 1
                except ADBError as e:
                    if self._is_cancelled(transfer_id) or "cancelled" in e.message.lower():
                        raise ADBError("Transfer cancelled")
                    logger.warning("Failed to pull %s: %s", remote_path, e.message)
                    failed += 1
                except Exception as e:
                    logger.warning("Failed to pull %s: %s", remote_path, e)
                    failed += 1

                if transfer_id:
                    done = completed + failed
                    self._transfer_progress[transfer_id] = {
                        "progress": int(done / total * 100),
                        "bytes_transferred": 0,
                        "speed_bps": 0,
                        "total_size": 0,
                        "files_completed": done,
                        "files_total": total,
                        "current_file": remote_path,
                    }

        finally:
            await self._release_awake(device_id)
            if transfer_id:
                self._transfer_progress.pop(transfer_id, None)
                with self._transfers_lock:
                    self._cancelled_transfers.discard(transfer_id)

        return completed, failed

    async def mkdir(self, device_id: str, path: str) -> bool:
        """
        Create a directory on the device.
        
        Args:
            device_id: Target device ID
            path: Directory path to create
            
        Returns:
            True if successful
        """
        escaped = self._shell_escape(path)
        stdout, stderr, code = await self._run_command(
            "shell", f"mkdir -p '{escaped}'",
            device_id=device_id
        )
        
        if code != 0 or "Permission denied" in stderr:
            raise ADBError(f"Failed to create directory: {stderr or stdout}")
        
        return True
    
    async def rename(
        self, 
        device_id: str, 
        old_path: str, 
        new_path: str
    ) -> bool:
        """
        Rename/move a file or directory on the device.
        
        Args:
            device_id: Target device ID
            old_path: Current path
            new_path: New path
            
        Returns:
            True if successful
        """
        escaped_old = self._shell_escape(old_path)
        escaped_new = self._shell_escape(new_path)
        stdout, stderr, code = await self._run_command(
            "shell", f"mv '{escaped_old}' '{escaped_new}'",
            device_id=device_id
        )
        
        if code != 0:
            raise ADBError(f"Failed to rename: {stderr or stdout}")
        
        return True
    
    async def get_storage_info(self, device_id: str) -> List[DeviceStorageInfo]:
        """
        Get storage information for the device.
        
        Args:
            device_id: Target device ID
            
        Returns:
            List of storage info for each mount point
        """
        stdout, stderr, code = await self._run_command(
            "shell", "df -h",
            device_id=device_id
        )
        
        if code != 0:
            raise ADBError(f"Failed to get storage info: {stderr}")
        
        storage_list = []
        lines = stdout.strip().split("\n")[1:]  # Skip header
        
        for line in lines:
            parts = line.split()
            if len(parts) >= 6 and parts[5].startswith("/"):
                mount_point = parts[5]
                
                # Only include relevant mount points
                if any(mp in mount_point for mp in ["/sdcard", "/storage", "/data"]):
                    try:
                        # Parse size values (convert from human-readable)
                        total = self._parse_size(parts[1])
                        used = self._parse_size(parts[2])
                        available = self._parse_size(parts[3])
                        
                        storage_list.append(DeviceStorageInfo(
                            total=total,
                            used=used,
                            available=available,
                            mount_point=mount_point
                        ))
                    except (ValueError, IndexError):
                        continue
        
        return storage_list
    
    # Linux USB gadget speed names -> (label, nominal bits per second)
    _USB_SPEEDS = {
        "super-speed-plus": ("SuperSpeed+ · USB 3.2 Gen 2 · 10 Gbps", 10_000_000_000),
        "super-speed": ("SuperSpeed · USB 3.2 Gen 1 · 5 Gbps", 5_000_000_000),
        "high-speed": ("High-Speed · USB 2.0 · 480 Mbps", 480_000_000),
        "full-speed": ("Full-Speed · USB 1.1 · 12 Mbps", 12_000_000),
        "low-speed": ("Low-Speed · USB 1.0 · 1.5 Mbps", 1_500_000),
    }

    _BATTERY_STATUS = {
        "1": "Unknown", "2": "Charging", "3": "Discharging",
        "4": "Not charging", "5": "Full",
    }

    async def _get_adb_version(self) -> Optional[str]:
        if getattr(self, "_adb_version", None) is None:
            try:
                stdout, _, code = await self._run_command("version", timeout=10)
                m = re.search(r"Version\s+(\S+)", stdout) or re.search(r"version\s+(\S+)", stdout)
                self._adb_version = m.group(1) if (code == 0 and m) else ""
            except ADBError:
                self._adb_version = ""
        return self._adb_version or None

    async def get_connection_info(self, device_id: str) -> ConnectionInfo:
        """
        Describe how the device is connected.

        Everything comes from one `adb shell` call that reads:
          - /sys/class/udc/*        the device's USB controller: negotiated
                                    link speed, max speed, state
          - getprop sys.usb.config  active USB functions (mtp, adb, ...)
          - /sys/class/power_supply/usb  VBUS voltage/current (if readable)
          - dumpsys battery         power source, level, temperature
        Any of these can be hidden by SELinux on some devices; missing
        values are simply returned as null.
        """
        is_wifi = ":" in device_id or "_adb-tls-connect" in device_id
        script = (
            'for d in /sys/class/udc/*; do '
            '[ -e "$d/current_speed" ] && echo "udc=${d##*/}|$(cat "$d/current_speed" 2>/dev/null)'
            '|$(cat "$d/maximum_speed" 2>/dev/null)|$(cat "$d/state" 2>/dev/null)"; '
            'done; '
            'echo "usb_config=$(getprop sys.usb.config)"; '
            'echo "android=$(getprop ro.build.version.release)"; '
            'echo "sdk=$(getprop ro.build.version.sdk)"; '
            'echo "manufacturer=$(getprop ro.product.manufacturer)"; '
            'echo "model=$(getprop ro.product.model)"; '
            'echo "vbus_uv=$(cat /sys/class/power_supply/usb/voltage_now 2>/dev/null)"; '
            'echo "vbus_ua=$(cat /sys/class/power_supply/usb/current_now 2>/dev/null)"; '
            'dumpsys battery 2>/dev/null'
        )
        stdout, stderr, code = await self._run_command(
            "shell", script, device_id=device_id, timeout=15
        )
        if code != 0 and not stdout.strip():
            raise ADBError(f"Failed to read connection info: {stderr or stdout}")

        kv: Dict[str, str] = {}
        udcs: List[List[str]] = []
        battery: Dict[str, str] = {}
        for raw in stdout.splitlines():
            line = raw.strip()
            if line.startswith("udc="):
                udcs.append(line[4:].split("|"))
            elif "=" in line and not raw.startswith(" "):
                k, v = line.split("=", 1)
                kv[k] = v.strip()
            elif ":" in line:
                k, v = line.split(":", 1)
                battery[k.strip().lower()] = v.strip()

        # Prefer the controller that is actually configured (connected to a host)
        udc = None
        for u in udcs:
            if len(u) >= 2 and u[1] and u[1].lower() not in ("unknown", ""):
                udc = u
                if len(u) >= 4 and u[3] == "configured":
                    break
        speed = udc[1].strip().lower() if udc else None
        max_speed = udc[2].strip().lower() if udc and len(udc) > 2 and udc[2] else None

        def to_int(v: Optional[str]) -> Optional[int]:
            try:
                return int(v) if v not in (None, "") else None
            except ValueError:
                return None

        vbus_uv = to_int(kv.get("vbus_uv"))
        vbus_ua = to_int(kv.get("vbus_ua"))

        if battery.get("usb powered") == "true":
            power = "USB"
        elif battery.get("ac powered") == "true":
            power = "AC"
        elif battery.get("wireless powered") == "true":
            power = "Wireless"
        elif battery:
            power = "Battery"
        else:
            power = None

        temp = to_int(battery.get("temperature"))

        # Find this device's USB path from `adb devices -l`
        usb_path = None
        try:
            for d in await self.get_devices():
                if d.id == device_id:
                    usb_path = d.usb
                    break
        except ADBError:
            pass

        return ConnectionInfo(
            transport="wifi" if is_wifi else "usb",
            usb_path=usb_path,
            usb_speed=None if is_wifi else speed,
            usb_speed_label=None if is_wifi else (self._USB_SPEEDS.get(speed, (speed, None))[0] if speed else None),
            usb_speed_bps=None if is_wifi else (self._USB_SPEEDS.get(speed, (None, None))[1] if speed else None),
            usb_max_speed=max_speed,
            usb_max_speed_label=self._USB_SPEEDS.get(max_speed, (max_speed, None))[0] if max_speed else None,
            usb_controller=udc[0] if udc else None,
            usb_functions=kv.get("usb_config") or None,
            usb_voltage_mv=vbus_uv // 1000 if vbus_uv else None,
            usb_current_ma=abs(vbus_ua) // 1000 if vbus_ua else None,
            power_source=power,
            battery_level=to_int(battery.get("level")),
            battery_status=self._BATTERY_STATUS.get(battery.get("status", ""), None),
            battery_temp_c=temp / 10 if temp is not None else None,
            manufacturer=kv.get("manufacturer") or None,
            model=kv.get("model") or None,
            android_version=kv.get("android") or None,
            sdk=to_int(kv.get("sdk")),
            adb_version=await self._get_adb_version(),
        )

    def _parse_size(self, size_str: str) -> int:
        """Parse human-readable size string to bytes."""
        size_str = size_str.upper().strip()
        
        multipliers = {
            'B': 1,
            'K': 1024,
            'M': 1024 ** 2,
            'G': 1024 ** 3,
            'T': 1024 ** 4,
        }
        
        for suffix, mult in multipliers.items():
            if size_str.endswith(suffix):
                return int(float(size_str[:-1]) * mult)
        
        return int(float(size_str))
    
    async def file_exists(self, device_id: str, path: str) -> bool:
        """Check if a file or directory exists on the device."""
        escaped = self._shell_escape(path)
        stdout, stderr, code = await self._run_command(
            "shell", f"test -e '{escaped}' && echo 'exists'",
            device_id=device_id
        )
        return "exists" in stdout
    
    async def is_directory(self, device_id: str, path: str) -> bool:
        """Check if path is a directory on the device."""
        escaped = self._shell_escape(path)
        stdout, stderr, code = await self._run_command(
            "shell", f"test -d '{escaped}' && echo 'yes'",
            device_id=device_id
        )
        return "yes" in stdout

    async def connect_wireless(self, address: str, port: int = 5555) -> str:
        """
        Connect to a device over Wi-Fi / TCP.

        Args:
            address: IP address (or host) of the device.
            port: TCP port (default 5555).

        Returns:
            Status message from adb.
        """
        target = f"{address}:{port}"
        stdout, stderr, code = await self._run_command("connect", target, timeout=15)
        output = (stdout + stderr).strip()
        # ADB returns 0 even on failure; inspect the text
        if "connected" in output.lower():
            return output
        raise ADBError(output or "Failed to connect")

    async def disconnect_wireless(self, address: str, port: int = 5555) -> str:
        """
        Disconnect a wireless device.

        Args:
            address: IP address (or host) of the device, or a full device
                     identifier (e.g. mDNS name) to pass directly to
                     ``adb disconnect``.
            port: TCP port (default 5555). Only used when *address* looks
                  like an IP address.

        Returns:
            Status message from adb.
        """
        # Only append port for plain IP addresses
        if re.match(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$', address):
            target = f"{address}:{port}"
        else:
            target = address
        stdout, stderr, code = await self._run_command("disconnect", target, timeout=10)
        return (stdout + stderr).strip()

    async def pair_wireless(self, address: str, port: int, code_str: str) -> str:
        """
        Pair with a device using the Android 11+ wireless debugging pairing code.

        Args:
            address: IP address of the device.
            port: Pairing port shown on device.
            code_str: Pairing code shown on device.

        Returns:
            Status message from adb.
        """
        target = f"{address}:{port}"
        # adb pair <host:port> <code>
        stdout, stderr, code = await self._run_command("pair", target, code_str, timeout=15)
        output = (stdout + stderr).strip()
        if "successfully" in output.lower() or "paired" in output.lower():
            return output
        raise ADBError(output or "Pairing failed")

    async def tcpip_mode(self, device_id: str, port: int = 5555) -> str:
        """
        Switch a USB-connected device to TCP/IP mode so it can accept
        wireless connections.

        Args:
            device_id: Serial of the USB-connected device.
            port: TCP port to listen on (default 5555).

        Returns:
            Status message from adb.
        """
        stdout, stderr, code = await self._run_command(
            "tcpip", str(port), device_id=device_id, timeout=10
        )
        output = (stdout + stderr).strip()
        if code != 0 and output:
            raise ADBError(output)
        return output or f"Device listening on port {port}"


# Global ADB instance
adb = ADBWrapper()
