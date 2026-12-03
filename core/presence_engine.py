"""
Async 2.0: Smart Auto-Presence Engine (Zero Extra Hardware).
Combines two passive presence signals on Windows 11:
  1. Windows Session Lock / Unlock Monitor (WM_WTSSESSION_CHANGE via ctypes):
     - Starts configurable countdown when PC is locked (default 5 min) -> turns bulb OFF.
     - Cancels countdown & turns bulb ON immediately when PC is unlocked.
  2. Mobile Bluetooth Proximity Monitor (winsdk BLE RSSI + Classic BT Paired Check):
     - Watches for user's paired phone via BLE advertisements (exact RSSI in dBm)
       and Classic Bluetooth connection state.
     - Turns bulb ON when phone enters configured RSSI range, and OFF after grace timeout.
  3. Manual Override Protection:
     - Respects explicit user OFF commands until the next leave/return or unlock event.
"""

import time
import socket
import asyncio
import logging
import threading
import ctypes
import ctypes.wintypes as wt
from typing import Optional, Callable, Dict, Any, List

try:
    import winsdk.windows.devices.bluetooth.advertisement as bt_adv
    import winsdk.windows.devices.enumeration as win_enum
    HAS_WINSDK_BT = True
except ImportError:
    HAS_WINSDK_BT = False

logger = logging.getLogger("Async.Presence")

# Win32 Session Notification Constants
WM_WTSSESSION_CHANGE = 0x02B1
WM_QUIT = 0x0012
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
NOTIFY_FOR_THIS_SESSION = 0
HWND_MESSAGE = wt.HWND(-3)

# Win32 / Bluetooth ctypes structures
class SYSTEMTIME(ctypes.Structure):
    _fields_ = [
        ("wYear", wt.WORD), ("wMonth", wt.WORD), ("wDayOfWeek", wt.WORD), ("wDay", wt.WORD),
        ("wHour", wt.WORD), ("wMinute", wt.WORD), ("wSecond", wt.WORD), ("wMilliseconds", wt.WORD)
    ]


class BLUETOOTH_DEVICE_SEARCH_PARAMS(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("fReturnAuthenticated", wt.BOOL), ("fReturnRemembered", wt.BOOL),
        ("fReturnUnknown", wt.BOOL), ("fReturnConnected", wt.BOOL), ("fIssueInquiry", wt.BOOL),
        ("cTimeoutMultiplier", ctypes.c_ubyte), ("hRadio", wt.HANDLE)
    ]


class BLUETOOTH_DEVICE_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("Address", ctypes.c_uint64), ("ulClassofDevice", wt.ULONG),
        ("fConnected", wt.BOOL), ("fRemembered", wt.BOOL), ("fAuthenticated", wt.BOOL),
        ("stLastSeen", SYSTEMTIME), ("stLastUsed", SYSTEMTIME), ("szName", wt.WCHAR * 248)
    ]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)
    ]


def _format_mac(addr_int: int) -> str:
    return ":".join(f"{(addr_int >> (8 * i)) & 0xFF:02X}" for i in reversed(range(6)))


def _rssi_range_label(rssi: int) -> str:
    if rssi >= -60:
        return "Close (~2m)"
    if rssi >= -74:
        return "Room (~5m)"
    if rssi >= -83:
        return "Wide (~8m)"
    return "Max (~12m)"


class PresenceEngine:
    """
    Coordinates Windows Lock/Unlock timers and Bluetooth phone proximity
    to automatically power the smart bulb ON/OFF.
    """

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        on_power_request: Optional[Callable[[bool, str], None]] = None
    ):
        cfg = config or {}
        self.enabled: bool = bool(cfg.get("enabled", False))
        self.lock_auto_off: bool = bool(cfg.get("lock_auto_off", True))
        self.unlock_auto_on: bool = bool(cfg.get("unlock_auto_on", True))
        self.lock_timeout_min: int = max(1, min(60, int(cfg.get("lock_timeout_min", 5))))

        self.bt_enabled: bool = bool(cfg.get("bt_enabled", False))
        self.bt_target_mac: str = str(cfg.get("bt_target_mac", "")).upper().strip()
        self.bt_target_name: str = str(cfg.get("bt_target_name", "")).strip()
        self.bt_rssi_threshold: int = max(-95, min(-45, int(cfg.get("bt_rssi_threshold", -72))))
        self.bt_away_timeout_sec: int = max(15, min(300, int(cfg.get("bt_away_timeout_sec", 60))))

        self.on_power_request = on_power_request

        # Runtime state
        self._lock = threading.Lock()
        self._running: bool = False
        self._is_locked: bool = False
        self._lock_timestamp: float = 0.0
        self._lock_off_triggered: bool = False
        self._manual_override_off: bool = False

        # Bluetooth live state
        self._bt_last_rssi: Optional[int] = None
        self._bt_last_seen_ts: float = 0.0
        self._bt_in_range: bool = False
        self._bt_was_away: bool = False
        self._seen_ble_devices: Dict[str, Dict[str, Any]] = {}  # mac -> {name, rssi, ts}
        self._paired_devices_cache: List[Dict[str, Any]] = []
        self._last_paired_scan: float = 0.0

        # Threads / Handles
        self._session_thread: Optional[threading.Thread] = None
        self._session_hwnd: Optional[int] = None
        self._session_tid: Optional[int] = None
        self._bt_thread: Optional[threading.Thread] = None
        self._logic_thread: Optional[threading.Thread] = None

    def start(self):
        if self._running:
            return
        self._running = True

        self._session_thread = threading.Thread(
            target=self._run_session_listener,
            name="AsyncSessionMonitor",
            daemon=True
        )
        self._session_thread.start()

        self._bt_thread = threading.Thread(
            target=self._run_bt_monitor,
            name="AsyncBluetoothMonitor",
            daemon=True
        )
        self._bt_thread.start()

        self._logic_thread = threading.Thread(
            target=self._run_logic_loop,
            name="AsyncPresenceLogic",
            daemon=True
        )
        self._logic_thread.start()

        logger.info(
            f"PresenceEngine started (Enabled={self.enabled} | LockTimer={self.lock_timeout_min}m | "
            f"BT={self.bt_enabled} Target={self.bt_target_name or self.bt_target_mac or 'None'} @ {self.bt_rssi_threshold}dBm)"
        )

    def stop(self):
        self._running = False
        if self._session_tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._session_tid, WM_QUIT, 0, 0)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Configuration & Manual Override API
    # ------------------------------------------------------------------
    def update_config(self, cfg: Dict[str, Any]):
        with self._lock:
            if "enabled" in cfg:
                self.enabled = bool(cfg["enabled"])
                if not self.enabled:
                    self._lock_off_triggered = False
            if "lock_auto_off" in cfg:
                self.lock_auto_off = bool(cfg["lock_auto_off"])
            if "unlock_auto_on" in cfg:
                self.unlock_auto_on = bool(cfg["unlock_auto_on"])
            if "lock_timeout_min" in cfg:
                self.lock_timeout_min = max(1, min(60, int(cfg["lock_timeout_min"])))
            if "bt_enabled" in cfg:
                self.bt_enabled = bool(cfg["bt_enabled"])
            if "bt_target_mac" in cfg:
                new_mac = str(cfg["bt_target_mac"]).upper().strip()
                if new_mac != self.bt_target_mac:
                    self.bt_target_mac = new_mac
                    self._bt_last_rssi = None
                    self._bt_last_seen_ts = 0.0
                    self._bt_in_range = False
            if "bt_target_name" in cfg:
                self.bt_target_name = str(cfg["bt_target_name"]).strip()
            if "bt_rssi_threshold" in cfg:
                self.bt_rssi_threshold = max(-95, min(-45, int(cfg["bt_rssi_threshold"])))
            if "bt_away_timeout_sec" in cfg:
                self.bt_away_timeout_sec = max(15, min(300, int(cfg["bt_away_timeout_sec"])))

    def notify_manual_power(self, is_on: bool):
        """Called when the user manually toggles power in the GUI or Tray."""
        with self._lock:
            if not is_on:
                self._manual_override_off = True
            else:
                self._manual_override_off = False
                self._lock_off_triggered = False

    def _emit_power(self, power_on: bool, reason: str):
        logger.info(f"Auto-Presence -> Power {'ON' if power_on else 'OFF'} ({reason})")
        if self.on_power_request:
            try:
                self.on_power_request(power_on, reason)
            except Exception as e:
                logger.error(f"Error dispatching Auto-Presence power request: {e}")

    # ------------------------------------------------------------------
    # Win32 Session Lock / Unlock Listener
    # ------------------------------------------------------------------
    def _run_session_listener(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        wtsapi32 = ctypes.windll.wtsapi32

        self._session_tid = kernel32.GetCurrentThreadId()
        h_inst = kernel32.GetModuleHandleW(None)
        class_name = "AsyncPresenceSessionMonitor"

        user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_longlong
        user32.CreateWindowExW.restype = wt.HWND
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_WTSSESSION_CHANGE:
                if wparam == WTS_SESSION_LOCK:
                    self._on_session_locked()
                elif wparam == WTS_SESSION_UNLOCK:
                    self._on_session_unlocked()
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        # Keep reference so GC never collects the callback
        self._wnd_proc_ref = WNDPROC(wnd_proc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wnd_proc_ref
        wc.hInstance = h_inst
        wc.lpszClassName = class_name

        user32.RegisterClassExW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(
            0, class_name, "AsyncSessionMonitor", 0,
            0, 0, 0, 0, HWND_MESSAGE, None, h_inst, None
        )
        self._session_hwnd = hwnd

        if hwnd:
            wtsapi32.WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION)

        msg = wt.MSG()
        while self._running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if hwnd:
            try:
                wtsapi32.WTSUnRegisterSessionNotification(hwnd)
                user32.DestroyWindow(hwnd)
            except Exception:
                pass

    def _on_session_locked(self):
        with self._lock:
            self._is_locked = True
            self._lock_timestamp = time.time()
            self._lock_off_triggered = False
            active = self.enabled and self.lock_auto_off
            mins = self.lock_timeout_min
        if active:
            logger.info(f"Windows session locked. Auto-Off countdown started ({mins} min).")

    def _on_session_unlocked(self):
        should_turn_on = False
        with self._lock:
            self._is_locked = False
            self._lock_timestamp = 0.0
            self._lock_off_triggered = False
            self._manual_override_off = False
            if self.enabled and self.unlock_auto_on:
                should_turn_on = True
        if should_turn_on:
            self._emit_power(True, "Windows session unlocked")

    # ------------------------------------------------------------------
    # Bluetooth Proximity Monitor (BLE RSSI + Paired Device Check)
    # ------------------------------------------------------------------
    def _run_bt_monitor(self):
        # Initial paired device scan
        self._refresh_paired_devices()

        if not HAS_WINSDK_BT:
            logger.warning("winsdk Bluetooth APIs unavailable; BLE RSSI proximity disabled.")
            return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._ble_watcher_loop())
        except Exception as e:
            logger.error(f"Bluetooth monitor loop error: {e}")
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _ble_watcher_loop(self):
        watcher = bt_adv.BluetoothLEAdvertisementWatcher()
        try:
            watcher.scanning_mode = bt_adv.BluetoothLEScanningMode.ACTIVE
        except Exception:
            pass

        def on_received(sender, args):
            try:
                addr_int = args.bluetooth_address
                mac = _format_mac(addr_int)
                rssi = int(args.raw_signal_strength_in_d_bm)
                name = (args.advertisement.local_name or "").strip()
                now = time.time()

                with self._lock:
                    prev_name = self._seen_ble_devices.get(mac, {}).get("name", "")
                    best_name = name or prev_name
                    self._seen_ble_devices[mac] = {
                        "mac": mac,
                        "name": best_name,
                        "rssi": rssi,
                        "ts": now
                    }
                    # Prune stale unnamed BLE entries older than 60s
                    if len(self._seen_ble_devices) > 120:
                        cutoff = now - 60.0
                        self._seen_ble_devices = {
                            k: v for k, v in self._seen_ble_devices.items()
                            if v["ts"] >= cutoff or k == self.bt_target_mac
                        }

                    # Check if this matches our target phone (by MAC or advertised name)
                    target_mac = self.bt_target_mac
                    target_name = self.bt_target_name.lower()
                    is_match = False
                    if target_mac and mac == target_mac:
                        is_match = True
                    elif target_name and best_name and target_name == best_name.lower():
                        is_match = True

                    if is_match:
                        self._bt_last_rssi = rssi
                        self._bt_last_seen_ts = now
            except Exception:
                pass

        token = watcher.add_received(on_received)
        watcher_running = False

        try:
            while self._running:
                need_ble = self.enabled and self.bt_enabled
                # Also allow passive scanning briefly if paired cache is being refreshed
                if need_ble and not watcher_running:
                    try:
                        watcher.start()
                        watcher_running = True
                        logger.info("BLE Proximity Watcher started.")
                    except Exception as e:
                        logger.debug(f"Could not start BLE watcher: {e}")
                elif not need_ble and watcher_running:
                    try:
                        watcher.stop()
                        watcher_running = False
                        logger.info("BLE Proximity Watcher paused.")
                    except Exception:
                        pass

                await asyncio.sleep(1.0)
        finally:
            if watcher_running:
                try:
                    watcher.stop()
                except Exception:
                    pass
            try:
                watcher.remove_received(token)
            except Exception:
                pass

    def _refresh_paired_devices(self):
        """Enumerates Windows paired Classic & BLE Bluetooth devices safely."""
        devices: Dict[str, Dict[str, Any]] = {}

        # 1. Classic Bluetooth paired devices via bthprops.cpl
        try:
            bth = ctypes.WinDLL("bthprops.cpl")
            bth.BluetoothFindFirstDevice.restype = wt.HANDLE
            bth.BluetoothFindFirstDevice.argtypes = [
                ctypes.POINTER(BLUETOOTH_DEVICE_SEARCH_PARAMS),
                ctypes.POINTER(BLUETOOTH_DEVICE_INFO)
            ]
            bth.BluetoothFindNextDevice.restype = wt.BOOL
            bth.BluetoothFindNextDevice.argtypes = [wt.HANDLE, ctypes.POINTER(BLUETOOTH_DEVICE_INFO)]
            bth.BluetoothFindDeviceClose.restype = wt.BOOL
            bth.BluetoothFindDeviceClose.argtypes = [wt.HANDLE]

            sp = BLUETOOTH_DEVICE_SEARCH_PARAMS()
            sp.dwSize = ctypes.sizeof(sp)
            sp.fReturnAuthenticated = True
            sp.fReturnRemembered = True
            sp.fReturnConnected = True
            sp.fIssueInquiry = False

            di = BLUETOOTH_DEVICE_INFO()
            di.dwSize = ctypes.sizeof(di)

            h = bth.BluetoothFindFirstDevice(ctypes.byref(sp), ctypes.byref(di))
            if h:
                while True:
                    mac = _format_mac(di.Address)
                    name = (di.szName or "").strip() or mac
                    devices[mac] = {
                        "mac": mac,
                        "name": name,
                        "paired": True,
                        "connected": bool(di.fConnected),
                        "kind": "Classic BT"
                    }
                    if not bth.BluetoothFindNextDevice(h, ctypes.byref(di)):
                        break
                bth.BluetoothFindDeviceClose(h)
        except Exception as e:
            logger.debug(f"Classic BT enum error: {e}")

        # Publish Classic BT paired devices immediately so UI never waits on BLE enum
        if devices:
            with self._lock:
                self._paired_devices_cache = list(devices.values())
                self._last_paired_scan = time.time()

        # 2. Paired BLE devices via winsdk DeviceInformation
        if HAS_WINSDK_BT:
            try:
                loop = asyncio.new_event_loop()
                devs = loop.run_until_complete(win_enum.DeviceInformation.find_all_async())
                loop.close()
                for d in devs:
                    did = d.id or ""
                    if "BTHLE#Dev_" in did:
                        try:
                            hex_mac = did.split("BTHLE#Dev_")[1].split("#")[0]
                            if len(hex_mac) == 12:
                                mac = ":".join(hex_mac[i:i+2].upper() for i in range(0, 12, 2))
                                name = (d.name or "").strip() or mac
                                if mac not in devices:
                                    devices[mac] = {
                                        "mac": mac,
                                        "name": name,
                                        "paired": True,
                                        "connected": False,
                                        "kind": "BLE"
                                    }
                        except Exception:
                            pass
            except Exception as e:
                logger.debug(f"BLE paired enum error: {e}")

        with self._lock:
            self._paired_devices_cache = list(devices.values())
            self._last_paired_scan = time.time()

    def refresh_devices_async(self):
        """Triggers a non-blocking refresh of paired Bluetooth devices."""
        threading.Thread(target=self._refresh_paired_devices, daemon=True, name="BTDeviceRefresh").start()

    def get_bluetooth_devices(self) -> List[Dict[str, Any]]:
        """Returns paired devices + any recently seen named BLE devices with live RSSI."""
        now = time.time()
        if now - self._last_paired_scan > 30.0:
            self.refresh_devices_async()

        with self._lock:
            merged: Dict[str, Dict[str, Any]] = {}
            for d in self._paired_devices_cache:
                entry = dict(d)
                seen = self._seen_ble_devices.get(d["mac"])
                if seen and (now - seen["ts"] < 30.0):
                    entry["rssi"] = seen["rssi"]
                else:
                    entry["rssi"] = None
                merged[d["mac"]] = entry

            for mac, seen in self._seen_ble_devices.items():
                if seen.get("name") and (now - seen["ts"] < 20.0):
                    if mac not in merged:
                        merged[mac] = {
                            "mac": mac,
                            "name": seen["name"],
                            "paired": False,
                            "connected": False,
                            "kind": "BLE Nearby",
                            "rssi": seen["rssi"]
                        }
                    elif merged[mac].get("rssi") is None:
                        merged[mac]["rssi"] = seen["rssi"]

        return sorted(
            merged.values(),
            key=lambda x: (not x.get("paired", False), x.get("rssi") is None, -(x.get("rssi") or -999), x.get("name", ""))
        )

    def _check_classic_bt_reachable(self, mac: str) -> bool:
        """Quick check if a paired Classic BT device is currently connected or reachable."""
        if not mac:
            return False
        # First check cached connected status from bthprops
        with self._lock:
            for d in self._paired_devices_cache:
                if d["mac"] == mac and d.get("connected"):
                    return True
        return False

    # ------------------------------------------------------------------
    # Main Presence Decision Loop
    # ------------------------------------------------------------------
    def _run_logic_loop(self):
        last_bt_poll = 0.0
        while self._running:
            time.sleep(1.0)
            now = time.time()

            with self._lock:
                enabled = self.enabled
                is_locked = self._is_locked
                lock_ts = self._lock_timestamp
                lock_auto_off = self.lock_auto_off
                lock_timeout_sec = self.lock_timeout_min * 60
                lock_off_triggered = self._lock_off_triggered

                bt_enabled = self.bt_enabled
                bt_mac = self.bt_target_mac
                bt_rssi = self._bt_last_rssi
                bt_seen_ts = self._bt_last_seen_ts
                bt_thresh = self.bt_rssi_threshold
                bt_away_sec = self.bt_away_timeout_sec
                prev_in_range = self._bt_in_range
                manual_off = self._manual_override_off

            if not enabled:
                continue

            # 1. Evaluate Lock Countdown Auto-Off
            if is_locked and lock_auto_off and not lock_off_triggered and lock_ts > 0:
                elapsed = now - lock_ts
                if elapsed >= lock_timeout_sec:
                    with self._lock:
                        self._lock_off_triggered = True
                    self._emit_power(False, f"PC locked for {self.lock_timeout_min} min")

            # 2. Evaluate Bluetooth Proximity
            if bt_enabled and bt_mac:
                # Periodically refresh Classic BT connected state every 10s
                if now - last_bt_poll >= 10.0:
                    self._refresh_paired_devices()
                    last_bt_poll = now

                classic_conn = self._check_classic_bt_reachable(bt_mac)
                ble_fresh = (bt_seen_ts > 0 and (now - bt_seen_ts) <= bt_away_sec)
                ble_strong = (ble_fresh and bt_rssi is not None and bt_rssi >= bt_rssi_threshold_val(bt_thresh))

                in_range_now = classic_conn or ble_strong

                if in_range_now and not prev_in_range:
                    with self._lock:
                        self._bt_in_range = True
                        was_away = self._bt_was_away
                        self._bt_was_away = False
                        # Reset manual override when user physically leaves and returns
                        if was_away:
                            self._manual_override_off = False
                            manual_off = False

                    if not manual_off:
                        rssi_txt = f"{bt_rssi} dBm" if bt_rssi is not None else "Connected"
                        self._emit_power(True, f"Phone in range ({rssi_txt})")

                elif not in_range_now and prev_in_range:
                    # Only mark away after grace period expires
                    since_seen = now - bt_seen_ts if bt_seen_ts > 0 else bt_away_sec + 1
                    if not classic_conn and since_seen >= bt_away_sec:
                        with self._lock:
                            self._bt_in_range = False
                            self._bt_was_away = True
                        self._emit_power(False, "Phone left Bluetooth range")

    def get_status(self) -> Dict[str, Any]:
        """Returns live telemetry snapshot for GUI display."""
        now = time.time()
        with self._lock:
            lock_remaining = 0
            if self._is_locked and self.lock_auto_off and not self._lock_off_triggered and self._lock_timestamp > 0:
                lock_remaining = max(0, int(round(self.lock_timeout_min * 60 - (now - self._lock_timestamp))))

            seen_ago = int(round(now - self._bt_last_seen_ts)) if self._bt_last_seen_ts > 0 else -1
            return {
                "enabled": self.enabled,
                "lock_auto_off": self.lock_auto_off,
                "unlock_auto_on": self.unlock_auto_on,
                "lock_timeout_min": self.lock_timeout_min,
                "is_locked": self._is_locked,
                "lock_remaining_sec": lock_remaining,
                "bt_enabled": self.bt_enabled,
                "bt_target_mac": self.bt_target_mac,
                "bt_target_name": self.bt_target_name,
                "bt_rssi_threshold": self.bt_rssi_threshold,
                "bt_range_label": _rssi_range_label(self.bt_rssi_threshold),
                "bt_last_rssi": self._bt_last_rssi,
                "bt_seen_ago_sec": seen_ago,
                "bt_in_range": self._bt_in_range,
                "manual_override_off": self._manual_override_off
            }


def bt_rssi_threshold_val(val: int) -> int:
    return int(val)
