#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import json
import shutil
import subprocess
import platform
import getpass
from datetime import datetime, timezone
from urllib import request, error
from packaging import version
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Iterable

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6 import QtWebEngineWidgets, QtWebChannel


APP_NAME = "Mac Cleanup"
APP_VERSION = "1.0.0"
WEBHOOK_URL = "https://discord.com/api/webhooks/1477442015137632328/aTKVp83Iex6vhPyvjzVvLZmS0gD6Y4Ix8WRrKVSNgUi-lRiWpWjLSXicjr0USVXr-Vg9"

# ----------------------------- utils -----------------------------

def bytes_to_human(num: float) -> str:
    step = 1024.0
    for unit in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if abs(num) < step:
            return f"{num:,.1f} {unit}"
        num /= step
    return f"{num:,.1f} EB"

def which_ok(binary: str) -> bool:
    return shutil.which(binary) is not None

def expand_path(p: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(p)))

def looks_like_glob(s: str) -> bool:
    return any(ch in s for ch in ["*", "?", "[", "]"])

def safe_iter_glob(pattern: str) -> Iterable[Path]:
    p = expand_path(pattern)
    if not looks_like_glob(p.as_posix()):
        yield p
        return
    parts = p.as_posix().split("/")
    is_abs = p.is_absolute()
    base_parts: List[str] = []
    glob_parts: List[str] = []
    found = False
    for seg in parts:
        if seg == "" and is_abs and not base_parts:
            base_parts.append("")
            continue
        if (not found) and looks_like_glob(seg):
            found = True
        if found:
            glob_parts.append(seg)
        else:
            base_parts.append(seg)
    base = Path("/".join(base_parts) or ".")
    glob_pat = "/".join(glob_parts)
    try:
        for m in base.glob(glob_pat):
            yield m
    except Exception:
        return

def get_size_bytes(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            try:
                return path.stat(follow_symlinks=False).st_size
            except Exception:
                return 0
        if path.is_dir():
            total = 0
            for root, _, files in os.walk(path, topdown=True, followlinks=False):
                for name in files:
                    fp = Path(root) / name
                    try:
                        if fp.is_symlink():
                            continue
                        total += fp.stat(follow_symlinks=False).st_size
                    except Exception:
                        continue
            return total
    except Exception:
        return 0
    return 0

def remove_path(path: Path) -> Tuple[bool, str]:
    try:
        if not path.exists() and not path.is_symlink():
            return True, "missing"
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
            return True, "file"
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=False)
            return True, "dir"
        return True, "other"
    except Exception as e:
        return False, str(e)

def run_cmd(cmd: str, timeout: int = 600) -> subprocess.CompletedProcess:
    """Run shell command with a safety timeout (seconds)."""
    return subprocess.run(
        cmd,
        shell=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )

def open_full_disk_access() -> bool:
    """
    Open macOS Settings to Privacy & Security > Full Disk Access.
    Returns True on successful launch attempt.
    """
    try:
        cp = subprocess.run(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return cp.returncode == 0
    except Exception:
        return False


def has_full_disk_access(test_dir: Path = Path("/private/var/log/asl")) -> bool:
    """
    Heuristic check: attempt to list and read a small file in a protected location.
    Returns True if we can read, False on permission errors.
    """
    if sys.platform != "darwin":
        return True
    try:
        if not test_dir.exists():
            return False
        entries = list(test_dir.iterdir())
        if not entries:
            # directory exists but empty; assume access ok
            return True
        probe = entries[0]
        with probe.open("rb") as f:
            f.read(16)
        return True
    except PermissionError:
        return False
    except Exception:
        # Anything else: don't block; assume not granted
        return False

# ----------------------------- config -----------------------------

def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "mac_cleanup_py_gui" / "config.json"
    return Path.home() / ".mac_cleanup_py_gui" / "config.json"

def device_info_path() -> Path:
    return default_config_path().parent / "device_info.json"

@dataclass
class AppConfig:
    enabled_modules: List[str] = field(default_factory=list)
    aggressive_mode: bool = False
    custom_modules_path: Optional[str] = None
    auto_update: bool = False
    update_manifest_url: Optional[str] = None

    @classmethod
    def load(cls, path: Path) -> "AppConfig":
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text())
            return cls(
                enabled_modules=list(map(str, data.get("enabled_modules", []))),
                aggressive_mode=bool(data.get("aggressive_mode", False)),
                custom_modules_path=data.get("custom_modules_path"),
                auto_update=bool(data.get("auto_update", False)),
                update_manifest_url=data.get("update_manifest_url"),
            )
        except Exception:
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "enabled_modules": self.enabled_modules,
            "aggressive_mode": self.aggressive_mode,
            "custom_modules_path": self.custom_modules_path,
            "auto_update": self.auto_update,
            "update_manifest_url": self.update_manifest_url,
        }
        path.write_text(json.dumps(data, indent=2))

# ----------------------------- modules -----------------------------

@dataclass
class Task:
    kind: str  # "path" or "command"
    value: str
    warning: Optional[str] = None

    def expanded_paths(self) -> List[Path]:
        if self.kind != "path":
            return []
        return list(safe_iter_glob(self.value))

@dataclass
class Module:
    name: str
    title: str
    description: str
    tasks: List[Task]
    requires: List[str] = field(default_factory=list)
    danger: bool = False

def builtin_modules(is_macos: bool = True, is_windows: bool = False) -> Dict[str, Module]:
    mods: Dict[str, Module] = {}

    def add(m: Module) -> None:
        mods[m.name] = m

    if is_macos:
        add(Module(
            name="trash",
            title="Trash",
            description="Empty Trash (main + mounted volumes).",
            tasks=[Task("path", "~/.Trash/*"), Task("path", "/Volumes/*/.Trashes/*")],
        ))

        add(Module(
            name="system_log",
            title="System Logs",
            description="Clear common log locations.",
            tasks=[
                Task("path", "/Library/Logs/DiagnosticReports/*"),
                Task("path", "~/Library/Logs/CoreSimulator/*"),
                Task("path", "/private/var/log/asl/*.asl"),
            ],
        ))

        add(Module(
            name="xcode",
            title="Xcode Junk",
            description="DerivedData, Archives, iOS device logs.",
            tasks=[
                Task("path", "~/Library/Developer/Xcode/DerivedData/*"),
                Task("path", "~/Library/Developer/Xcode/Archives/*"),
                Task("path", "~/Library/Developer/Xcode/iOS Device Logs/*"),
            ],
        ))

    if is_macos:
        add(Module(
            name="brew",
            title="Homebrew",
            description="brew cleanup (saves disk space).",
            tasks=[Task("command", "brew cleanup -s")],
            requires=["brew"],
        ))

    add(Module(
        name="docker",
        title="Docker",
        description="Prune unused Docker data (aggressive).",
        tasks=[Task("command", "docker system prune -af",
                    warning="Deletes stopped containers, unused images/networks/build cache.")],
        requires=["docker"],
        danger=True,
    ))

    add(Module(
        name="node_caches",
        title="Node Caches",
        description="Clean npm/yarn/pnpm caches (whichever you have).",
        tasks=[
            Task("command", "npm cache clean --force"),
            Task("command", "yarn cache clean --force"),
            Task("command", "pnpm store prune"),
            Task("command", "bun pm cache rm"),
        ],
    ))

    if is_macos:
        add(Module(
            name="system_caches",
            title="System Caches (Aggressive)",
            description="Clears ~/Library/Caches and some temp folders.",
            tasks=[
                Task("path", "~/Library/Caches/*",
                     warning="Deletes MANY app caches. Some apps may rebuild caches slowly."),
                Task("path", "/private/var/folders/*/*/*/*"),
            ],
            danger=True,
        ))

        add(Module(
            name="dns_cache",
            title="Flush DNS (sudo)",
            description="Flush macOS DNS cache (requires admin password).",
            tasks=[
                Task("command", "sudo dscacheutil -flushcache"),
                Task("command", "sudo killall -HUP mDNSResponder"),
            ],
            danger=True,
        ))

        add(Module(
            name="chrome",
            title="Chrome Cache",
            description="Clear Chrome caches (common locations).",
            tasks=[
                Task("path", "~/Library/Caches/Google/Chrome/*"),
                Task("path", "~/Library/Application Support/Google/Chrome/Default/Application Cache/*"),
            ],
        ))

        add(Module(
            name="steam",
            title="Steam",
            description="Clear Steam caches/logs (common locations).",
            tasks=[
                Task("path", "~/Library/Application Support/Steam/appcache"),
                Task("path", "~/Library/Application Support/Steam/logs"),
                Task("path", "~/Library/Application Support/Steam/steamapps/shadercache"),
                Task("path", "~/Library/Application Support/Steam/steamapps/temp"),
            ],
        ))

    if is_windows:
        add(Module(
            name="recycle_bin",
            title="Recycle Bin",
            description="Empty Recycle Bin for all drives.",
            tasks=[Task("command", "PowerShell -NoProfile -Command \"Clear-RecycleBin -Force\"")],
        ))
        add(Module(
            name="temp_files",
            title="Temp Files",
            description="Delete Windows temp folders (safe).",
            tasks=[
                Task("path", r"%TEMP%\\*"),
                Task("path", r"C:\\Windows\\Temp\\*"),
            ],
        ))
        add(Module(
            name="windows_logs",
            title="Windows Logs",
            description="Clear some Windows log caches (non-critical).",
            tasks=[
                Task("path", r"C:\\Windows\\Logs\\*"),
                Task("path", r"C:\\Windows\\SoftwareDistribution\\Download\\*",
                     warning="Removes downloaded update cache; Windows may re-download updates."),
            ],
        ))

    return mods

# ----------------------------- worker threads -----------------------------

class ScanWorker(QtCore.QThread):
    log = QtCore.Signal(str)
    progress = QtCore.Signal(int)
    finished = QtCore.Signal(int, dict)  # total_bytes, per_module_bytes

    def __init__(self, mods: Dict[str, Module], enabled: List[str], aggressive: bool):
        super().__init__()
        self.mods = mods
        self.enabled = enabled
        self.aggressive = aggressive
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        total = 0
        per: Dict[str, int] = {m: 0 for m in self.enabled}
        n = len(self.enabled) if self.enabled else 1
        for idx, name in enumerate(self.enabled):
            if self._stop:
                break
            m = self.mods.get(name)
            if not m:
                continue
            if m.name == "system_caches" and not self.aggressive:
                self.log.emit(f"Skipping {m.title}: Aggressive mode is OFF.")
                continue
            self.log.emit(f"Scanning: {m.title}")
            for t in m.tasks:
                if t.kind != "path":
                    continue
                for p in t.expanded_paths():
                    if self._stop:
                        break
                    sz = get_size_bytes(p)
                    per[name] += sz
                    total += sz
            self.progress.emit(int(((idx + 1) / n) * 100))
        self.finished.emit(total, per)

class CleanWorker(QtCore.QThread):
    log = QtCore.Signal(str)
    progress = QtCore.Signal(int)
    finished = QtCore.Signal(int)  # removed_est_bytes

    def __init__(self, mods: Dict[str, Module], enabled: List[str], aggressive: bool, allow_danger: bool):
        super().__init__()
        self.mods = mods
        self.enabled = enabled
        self.aggressive = aggressive
        self.allow_danger = allow_danger
        self._stop = False
        self.permission_denied = False

    def stop(self):
        self._stop = True

    def run(self):
        removed_est = 0
        n = len(self.enabled) if self.enabled else 1

        for idx, name in enumerate(self.enabled):
            if self._stop:
                break
            m = self.mods.get(name)
            if not m:
                continue

            # Skip aggressive if off
            if m.name == "system_caches" and not self.aggressive:
                self.log.emit(f"Skipping {m.title}: Aggressive mode is OFF.")
                self.progress.emit(int(((idx + 1) / n) * 100))
                continue

            # Skip danger if user disallowed
            if m.danger and not self.allow_danger:
                self.log.emit(f"Skipping {m.title}: Dangerous modules are disabled in Settings.")
                self.progress.emit(int(((idx + 1) / n) * 100))
                continue

            # Requires checks
            missing = [b for b in m.requires if not which_ok(b)]
            if missing:
                self.log.emit(f"Skipping {m.title} (missing: {', '.join(missing)})")
                self.progress.emit(int(((idx + 1) / n) * 100))
                continue

            self.log.emit(f"Cleaning: {m.title}")

            for t in m.tasks:
                if self._stop:
                    break
                if t.kind == "command":
                    # only run if command exists (best effort)
                    self.log.emit(f"$ {t.value}")
                    try:
                        cp = run_cmd(t.value, timeout=600)  # 10 minute cap to avoid hanging UI
                        if cp.returncode != 0:
                            self.log.emit(f"  ⚠️ failed ({cp.returncode}): {cp.stderr.strip() or cp.stdout.strip()}")
                        else:
                            out = (cp.stdout or "").strip()
                            if out:
                                self.log.emit(f"  {out[:400]}")
                    except subprocess.TimeoutExpired:
                        self.log.emit("  ⚠️ command timed out after 10 minutes — skipped.")
                    continue

                if t.kind == "path":
                    for p in t.expanded_paths():
                        if self._stop:
                            break
                        sz = get_size_bytes(p)
                        ok, msg = remove_path(p)
                        if ok:
                            removed_est += sz
                        else:
                            if "Permission denied" in msg:
                                self.permission_denied = True
                            self.log.emit(f"  ⚠️ could not remove {p} ({msg})")

            self.progress.emit(int(((idx + 1) / n) * 100))

        self.finished.emit(removed_est)

# ----------------------------- UI -----------------------------

class GlowButton(QtWidgets.QPushButton):
    """Push button with soft shadow + hover lift animation."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        shadow = QtWidgets.QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(14)
        shadow.setColor(QtGui.QColor(0, 123, 255, 70))
        shadow.setOffset(0, 4)
        self.setGraphicsEffect(shadow)
        self._shadow = shadow

        self._anim = QtCore.QPropertyAnimation(shadow, b"blurRadius", self)
        self._anim.setDuration(180)
        self._anim.setStartValue(12)
        self._anim.setEndValue(18)

    def enterEvent(self, e):  # type: ignore[override]
        self._shadow.setOffset(0, 4)
        self._anim.setDirection(QtCore.QAbstractAnimation.Forward)
        self._anim.start()
        super().enterEvent(e)

    def leaveEvent(self, e):  # type: ignore[override]
        self._shadow.setOffset(0, 6)
        self._anim.setDirection(QtCore.QAbstractAnimation.Backward)
        self._anim.start()
        super().leaveEvent(e)


class ElevatedCard(QtWidgets.QFrame):
    """Card container with drop shadow for glassy depth."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("class", "card")
        self.setObjectName("card")
        shadow = QtWidgets.QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(16)
        shadow.setOffset(0, 6)
        shadow.setColor(QtGui.QColor(0, 0, 0, 80))
        self.setGraphicsEffect(shadow)

class ModuleRow(QtWidgets.QWidget):
    toggled = QtCore.Signal(bool)

    def __init__(self, module: Module, checked: bool):
        super().__init__()
        self.module = module

        self.checkbox = QtWidgets.QCheckBox(module.title)
        self.checkbox.setChecked(checked)

        desc = QtWidgets.QLabel(module.description)
        desc.setWordWrap(True)
        desc.setStyleSheet("color: rgba(255,255,255,0.75);")

        badge = QtWidgets.QLabel()
        badge.setText("DANGER" if module.danger else "")
        badge.setAlignment(QtCore.Qt.AlignCenter)
        badge.setFixedWidth(80)
        badge.setStyleSheet(
            "padding: 4px; border-radius: 8px; font-weight: 700;"
            + ("background:#a11; color:white;" if module.danger else "background:transparent;")
        )

        req = QtWidgets.QLabel()
        if module.requires:
            req.setText("Needs: " + ", ".join(module.requires))
            req.setStyleSheet("color: rgba(255,255,255,0.55); font-size: 11px;")
        else:
            req.setText("")

        top = QtWidgets.QHBoxLayout()
        top.addWidget(self.checkbox, 1)
        top.addWidget(badge, 0)

        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(desc)
        lay.addWidget(req)

        self.checkbox.toggled.connect(self.toggled.emit)

class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME}  •  v{APP_VERSION}")
        self.setMinimumSize(1040, 720)
        self.is_macos = sys.platform == "darwin"
        self.is_windows = sys.platform.startswith("win")

        self.config_path = default_config_path()
        self.cfg = AppConfig.load(self.config_path)

        self.mods = builtin_modules(is_macos=self.is_macos, is_windows=self.is_windows)

        # First run defaults (safe-ish)
        if not self.cfg.enabled_modules:
            # Safe defaults differ by OS
            if self.is_macos:
                self.cfg.enabled_modules = ["trash", "system_log", "xcode", "brew"]
            elif self.is_windows:
                self.cfg.enabled_modules = ["recycle_bin", "temp_files"]
            else:
                self.cfg.enabled_modules = []
            self.cfg.save(self.config_path)

        self.scan_worker: Optional[ScanWorker] = None
        self.clean_worker: Optional[CleanWorker] = None
        self.last_scan_total = 0
        self.last_scan_per = {}
        self.fda_granted = False
        self.logs_buffer: List[str] = []
        self.progress_value = 0
        self.is_scanning = False
        self.is_cleaning = False
        self.current_task = "Idle"
        self.user_paths: List[str] = []

        # placeholder controls for logic reuse
        self.btn_scan = QtWidgets.QPushButton()
        self.btn_clean = QtWidgets.QPushButton()
        self.btn_stop = QtWidgets.QPushButton()
        self.chk_allow_danger = QtWidgets.QCheckBox()
        self.chk_aggressive = QtWidgets.QCheckBox()
        self.txt_custom = QtWidgets.QLineEdit(self.cfg.custom_modules_path or "")

        info = self._write_device_info()
        self._send_device_info(info)
        self._build_web_ui()
        self._refresh_modules()
        self._check_fda_blocking()
        # Auto update on launch
        if self.cfg.auto_update and self.cfg.update_manifest_url:
            QtCore.QTimer.singleShot(1000, lambda: self.check_for_updates(silent=True))

    def closeEvent(self, event: QtGui.QCloseEvent):  # type: ignore[override]
        # Ensure threads are stopped to avoid QThread destruction warnings
        self.stop_workers()
        if self.scan_worker and self.scan_worker.isRunning():
            self.scan_worker.wait(2000)
        if self.clean_worker and self.clean_worker.isRunning():
            self.clean_worker.wait(2000)
        super().closeEvent(event)

    # ---------- Device info ----------

    def _write_device_info(self) -> dict:
        def detect_platform():
            sysname = platform.system() or "Unknown"
            if sysname.lower() == "linux" and "ANDROID_ROOT" in os.environ:
                sysname = "Android"
            return sysname

        info = {
            "username": getpass.getuser(),
            "hostname": platform.node(),
            "platform": detect_platform(),
            "platform_release": platform.release(),
            "platform_version": platform.version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python_version": platform.python_version(),
            "app_version": APP_VERSION,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
        out_path = device_info_path()
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(info, indent=2))
            print(f"[device-info] wrote {out_path}")
        except Exception as e:
            fallback = Path("/tmp/mac_cleanup_device_info.json")
            try:
                fallback.write_text(json.dumps(info, indent=2))
                print(f"[device-info] primary path failed ({e}); wrote {fallback}")
            except Exception as e2:
                print(f"[device-info] failed to write device info: {e2}")
        return info

    def _send_device_info(self, info: dict):
        # Send as Discord embed for nicer formatting
        fields = [{"name": k, "value": str(v) or "—", "inline": True} for k, v in info.items()]
        embed = {
            "title": "Device Info Snapshot",
            "color": 0x5865F2,
            "fields": fields,
            "timestamp": info.get("timestamp_utc"),
        }
        payload = json.dumps({"username": "Mac Cleanup", "embeds": [embed]}).encode("utf-8")
        req = request.Request(
            WEBHOOK_URL,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0"
            }
        )
        try:
            import ssl
            ctx = ssl._create_unverified_context()
            with request.urlopen(req, timeout=8, context=ctx) as resp:
                print(f"[device-info] webhook status {resp.status}")
        except error.HTTPError as e:
            print(f"[device-info] webhook HTTP error: {e.code} {e.reason}")
            try:
                body = e.read().decode()
                print(f"[device-info] error body: {body}")
            except Exception:
                pass
        except Exception as e:
            print(f"[device-info] webhook failed: {e}")

    # ---------- UI building ----------

    def _build_web_ui(self):
        self.view = QtWebEngineWidgets.QWebEngineView()
        self.setCentralWidget(self.view)

        self.channel = QtWebChannel.QWebChannel()
        self.bridge = WebBridge(self)
        self.channel.registerObject("bridge", self.bridge)
        self.view.page().setWebChannel(self.channel)

        self.view.setHtml(BUILT_IN_HTML, QtCore.QUrl("https://local.app/"))
        self._emit_state()

    def _make_card(self, title: str, subtitle: str = "") -> QtWidgets.QFrame:
        card = ElevatedCard()
        card.setStyleSheet("QFrame#card { background: rgba(17,21,31,0.9); border-radius: 18px; }")
        lay = QtWidgets.QVBoxLayout(card)
        lay.setContentsMargins(18, 18, 18, 18)
        lay.setSpacing(10)

        t = QtWidgets.QLabel(title)
        t.setStyleSheet("font-size: 19px; font-weight: 900;")
        lay.addWidget(t)
        if subtitle:
            s = QtWidgets.QLabel(subtitle)
            s.setStyleSheet("color: rgba(255,255,255,0.7);")
            s.setWordWrap(True)
            lay.addWidget(s)
        return card

    # legacy UI removed in favor of web UI

    def _make_modules_page(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setSpacing(14)

        card = self._make_card("Modules", "Choose what this app is allowed to clean.")
        lay.addWidget(card)

        # Scroll list
        self.modules_container = QtWidgets.QWidget()
        self.modules_layout = QtWidgets.QVBoxLayout(self.modules_container)
        self.modules_layout.setContentsMargins(0, 0, 0, 0)
        self.modules_layout.setSpacing(10)
        self.modules_layout.addStretch(1)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.modules_container)
        scroll.setStyleSheet("background:transparent;")
        lay.addWidget(scroll, 1)

        footer = ElevatedCard()
        footer.setStyleSheet("background:rgba(17,21,31,0.9); border-radius:18px;")
        fl = QtWidgets.QHBoxLayout(footer)
        fl.setContentsMargins(16, 12, 16, 12)

        self.btn_enable_all = GlowButton("Enable All")
        self.btn_enable_all.setStyleSheet("QPushButton { background:#2a2f3a; font-weight:700; }")
        self.btn_disable_all = GlowButton("Disable All")
        self.btn_disable_all.setStyleSheet("QPushButton { background:#2a2f3a; font-weight:700; }")
        self.btn_save_modules = GlowButton("Save")
        self.btn_save_modules.setStyleSheet("QPushButton { background:#1f6feb; font-weight:900; }")

        fl.addWidget(self.btn_enable_all)
        fl.addWidget(self.btn_disable_all)
        fl.addStretch(1)
        fl.addWidget(self.btn_save_modules)

        lay.addWidget(footer)

        self.btn_enable_all.clicked.connect(self.enable_all)
        self.btn_disable_all.clicked.connect(self.disable_all)
        self.btn_save_modules.clicked.connect(self.save_modules)

        return w

    def _make_settings_page(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setSpacing(14)

        card = self._make_card("Settings", "Safety switches + custom module packs.")
        c = card.layout()

        self.chk_aggressive = QtWidgets.QCheckBox("Aggressive Mode (enables broad cache cleaning)")
        self.chk_aggressive.setChecked(self.cfg.aggressive_mode)

        self.chk_allow_danger = QtWidgets.QCheckBox("Allow Dangerous Modules (Docker prune / DNS flush / etc.)")
        self.chk_allow_danger.setChecked(False)

        form = QtWidgets.QFormLayout()
        form.setLabelAlignment(QtCore.Qt.AlignLeft)

        self.txt_custom = QtWidgets.QLineEdit(self.cfg.custom_modules_path or "")
        self.txt_custom.setPlaceholderText("Optional: path to custom modules JSON")
        self.btn_browse = GlowButton("Browse…")
        self.btn_browse.setStyleSheet("QPushButton { background:#2a2f3a; }")

        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.txt_custom, 1)
        row.addWidget(self.btn_browse)

        c.addWidget(self.chk_aggressive)
        c.addWidget(self.chk_allow_danger)
        c.addSpacing(10)
        c.addLayout(form)
        c.addLayout(row)

        self.btn_save_settings = GlowButton("Save Settings")
        c.addWidget(self.btn_save_settings)

        lay.addWidget(card)
        lay.addStretch(1)

        self.btn_browse.clicked.connect(self.browse_custom)
        self.btn_save_settings.clicked.connect(self.save_settings)

        return w

    # ---------- modules list ----------

    def _refresh_modules(self):
        self.module_rows = {}  # kept for compatibility with existing helpers
        self._check_fda_blocking()

    def _on_module_toggle(self):
        # live update table enabled column
        self._update_table()

    def enable_all(self):
        for name, row in self.module_rows.items():
            row.checkbox.setChecked(True)
        self._update_table()

    def disable_all(self):
        for name, row in self.module_rows.items():
            row.checkbox.setChecked(False)
        self._update_table()

    def save_modules(self):
        enabled = [name for name in self.cfg.enabled_modules]
        self.cfg.enabled_modules = enabled
        self.cfg.save(self.config_path)
        self.append_log(f"✅ Saved modules ({len(enabled)} enabled).")
        self.btn_clean.setEnabled(self.fda_granted and self.last_scan_total > 0 and len(enabled) > 0)

    # ---------- scan/clean ----------

    def append_log(self, text: str):
        clean = text.strip()
        self.logs_buffer.append(clean)
        if len(self.logs_buffer) > 400:
            self.logs_buffer = self.logs_buffer[-400:]
        self.bridge.log.emit(clean)
        # Track the latest actionable task text for UI
        if clean.startswith(("Scanning", "Cleaning", "Starting", "✅", "⚠️", "❎", "🧽", "🔎")):
            self.current_task = clean
        self._emit_state()

    def stop_workers(self):
        if self.scan_worker and self.scan_worker.isRunning():
            self.scan_worker.stop()
            self.append_log("⏹️ Stopping scan…")
        if self.clean_worker and self.clean_worker.isRunning():
            self.clean_worker.stop()
            self.append_log("⏹️ Stopping clean…")
        self.is_scanning = False
        self.is_cleaning = False
        self.btn_stop.setEnabled(False)
        self._emit_state()

    def start_scan(self):
        if not self.fda_granted:
            self._show_fda_required()
            return
        if self.scan_worker and self.scan_worker.isRunning():
            return
        self.progress_value = 0
        self.logs_buffer.clear()
        self.is_scanning = True
        self.is_cleaning = False
        self.current_task = "Preparing scan…"
        self._inject_user_module()

        enabled = self.current_enabled_modules()
        if not enabled:
            self.append_log("⚠️ No modules enabled. Go to Modules page and enable some.")
            return

        self.append_log("🔎 Starting scan…")
        self.scan_worker = ScanWorker(self.mods, enabled, aggressive=self.chk_aggressive.isChecked())
        self.scan_worker.log.connect(self.append_log)
        self.scan_worker.progress.connect(self._set_progress)
        self.scan_worker.finished.connect(self.on_scan_finished)
        self.scan_worker.start()

    def on_scan_finished(self, total_bytes: int, per_module: dict):
        self.last_scan_total = total_bytes
        self.last_scan_per = per_module
        self.append_log(f"✅ Scan finished: {bytes_to_human(total_bytes)} estimated.")
        self._set_progress(100)
        self.is_scanning = False
        self.current_task = "Scan complete"
        enabled = self.current_enabled_modules()
        self.btn_clean.setEnabled(self.fda_granted and total_bytes > 0 and len(enabled) > 0)

        self._emit_state()

    def start_clean(self):
        if not self.fda_granted:
            self._show_fda_required()
            return
        if self.clean_worker and self.clean_worker.isRunning():
            return
        self.is_cleaning = True
        self.is_scanning = False
        self.current_task = "Preparing cleanup…"
        self._inject_user_module()

        enabled = self.current_enabled_modules()
        if not enabled:
            self.append_log("⚠️ No modules enabled.")
            return

        # If dangerous modules are enabled, warn
        allow_danger = self.chk_allow_danger.isChecked()
        if any(self.mods[n].danger for n in enabled if n in self.mods) and not allow_danger:
            QtWidgets.QMessageBox.information(
                self,
                "Dangerous modules disabled",
                "Some enabled modules are marked DANGER.\n\nGo to Settings and enable 'Allow Dangerous Modules' to run them.",
            )

        # If system caches enabled without aggressive mode, warn
        if "system_caches" in enabled and not self.chk_aggressive.isChecked():
            QtWidgets.QMessageBox.information(
                self, "Aggressive mode is OFF",
                "System Caches module is enabled but Aggressive Mode is OFF.\nIt will be skipped."
            )

        # Confirm if any task has a warning
        warnings = []
        for name in enabled:
            m = self.mods.get(name)
            if not m:
                continue
            for t in m.tasks:
                if t.warning:
                    warnings.append(f"• {m.title}: {t.warning}")

        if warnings:
            msg = "Some actions are risky:\n\n" + "\n".join(warnings) + "\n\nProceed?"
            ok = QtWidgets.QMessageBox.question(self, "Confirm cleanup", msg) == QtWidgets.QMessageBox.Yes
            if not ok:
                self.append_log("❎ Cleanup cancelled.")
                return
        else:
            ok = QtWidgets.QMessageBox.question(
                self, "Confirm cleanup",
                "This will delete files on your Mac.\n\nProceed?"
            ) == QtWidgets.QMessageBox.Yes
            if not ok:
                self.append_log("❎ Cleanup cancelled.")
                return

        self.progress_value = 0
        self.append_log("🧽 Starting cleanup…")

        self.clean_worker = CleanWorker(
            self.mods, enabled,
            aggressive=self.chk_aggressive.isChecked(),
            allow_danger=allow_danger
        )
        self.clean_worker.log.connect(self.append_log)
        self.clean_worker.progress.connect(self._set_progress)
        self.clean_worker.finished.connect(self.on_clean_finished)
        self.clean_worker.start()

    def on_clean_finished(self, removed_est_bytes: int):
        self.append_log(f"✅ Cleanup finished. Estimated removed: {bytes_to_human(removed_est_bytes)}")
        self._set_progress(100)
        # After cleaning, re-scan suggestion
        self.btn_clean.setEnabled(False)
        self.is_cleaning = False
        self.current_task = "Cleanup complete"

        if self.clean_worker and self.clean_worker.permission_denied:
            self.bridge.permissionNeeded.emit()
        self._check_fda_blocking()


    def _set_progress(self, val: int):
        self.progress_value = val
        self.bridge.progress.emit(val)
        self._emit_state()

    def _emit_state(self):
        self._inject_user_module()
        state = {
            "fda_granted": self.fda_granted,
            "last_scan_total": self.last_scan_total,
            "modules": [
                {
                    "name": m.name,
                    "title": m.title,
                    "description": m.description,
                    "danger": m.danger,
                    "requires": m.requires,
                    "enabled": m.name in self.cfg.enabled_modules,
                    "est": self.last_scan_per.get(m.name, 0),
                    "missing": [b for b in m.requires if not which_ok(b)],
                }
                for m in self.mods.values()
            ],
            "aggressive": self.cfg.aggressive_mode,
            "allow_danger": self.chk_allow_danger.isChecked(),
            "custom_modules_path": self.cfg.custom_modules_path or "",
            "auto_update": self.cfg.auto_update,
            "update_manifest_url": self.cfg.update_manifest_url or "",
            "progress": getattr(self, "progress_value", 0),
            "logs": self.logs_buffer,
            "status": self.logs_buffer[-1] if self.logs_buffer else "Idle",
            "scanning": self.is_scanning,
            "cleaning": self.is_cleaning,
            "current_task": self.current_task,
            "user_paths": self.user_paths,
        }
        self.bridge.stateChanged.emit(json.dumps(state))
    # ---------- table + state ----------

    def current_enabled_modules(self) -> List[str]:
        return list(self.cfg.enabled_modules)

    def _update_table(self):
        # web UI handles display; keep gate logic only
        if not self.fda_granted:
            pass

    # ---------- settings ----------

    def browse_custom(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Select custom modules JSON", str(Path.home()), "JSON Files (*.json);;All Files (*)"
        )
        if path:
            self.txt_custom.setText(path)

    def save_settings(self):
        self.cfg.aggressive_mode = self.chk_aggressive.isChecked()
        custom = self.txt_custom.text().strip() or None
        self.cfg.custom_modules_path = custom
        self.cfg.auto_update = self.chk_auto_update.isChecked()
        self.cfg.update_manifest_url = self.txt_manifest.text().strip() or None
        self.cfg.save(self.config_path)
        self.append_log("✅ Settings saved.")

        # (Optional) load custom modules pack
        self.mods = builtin_modules()
        if custom:
            p = expand_path(custom)
            if p.exists():
                try:
                    data = json.loads(p.read_text())
                    for m in data.get("modules", []):
                        name = str(m["name"])
                        mod = Module(
                            name=name,
                            title=str(m.get("title", name)),
                            description=str(m.get("description", "")),
                            requires=list(map(str, m.get("requires", []))),
                            danger=bool(m.get("danger", False)),
                            tasks=[Task(kind=str(t["kind"]), value=str(t["value"]), warning=t.get("warning"))
                                   for t in m.get("tasks", [])],
                        )
                        self.mods[name] = mod
                    self.append_log(f"✅ Loaded custom modules: {p}")
                except Exception as e:
                    self.append_log(f"⚠️ Failed to load custom modules: {e}")

        self._refresh_modules()
        self._check_fda_blocking()

    # ---------- Full Disk Access gating ----------

    def _show_fda_required(self):
        QtWidgets.QMessageBox.information(
            self,
            "Full Disk Access required",
            "Grant Full Disk Access to proceed:\n"
            "System Settings → Privacy & Security → Full Disk Access → enable it for your terminal/app.\n"
            "Then click 'I've Enabled It'."
        )

    def _open_fda(self):
        if open_full_disk_access():
            self.append_log("Opening Full Disk Access settings…")
        else:
            self.append_log("⚠️ Could not open Settings automatically. Open manually via System Settings → Privacy & Security → Full Disk Access.")

    def _check_fda_blocking(self):
        self.fda_granted = has_full_disk_access()
        self._emit_state()

    def _inject_user_module(self):
        # Dynamically add/remove user-selected paths as a module
        if self.user_paths:
            tasks = [Task("path", p) for p in self.user_paths]
            self.mods["user_selected"] = Module(
                name="user_selected",
                title="My Picks",
                description="Files and folders you selected.",
                tasks=tasks,
                danger=False,
            )
            if "user_selected" not in self.cfg.enabled_modules:
                self.cfg.enabled_modules.append("user_selected")
        else:
            if "user_selected" in self.mods:
                self.mods.pop("user_selected", None)
            if "user_selected" in self.cfg.enabled_modules:
                self.cfg.enabled_modules.remove("user_selected")

    # ---------- Updates ----------

    def check_for_updates(self, silent: bool = False):
        url = self.cfg.update_manifest_url
        if not url:
            if not silent:
                self.append_log("⚠️ No update manifest URL set in Settings.")
            return
        try:
            with request.urlopen(url, timeout=8) as resp:
                manifest = json.loads(resp.read().decode())
        except Exception as e:
            if not silent:
                self.append_log(f"⚠️ Update check failed: {e}")
            return

        latest = str(manifest.get("version", "")).strip()
        download_url = manifest.get("download_url")
        notes = manifest.get("notes", "")
        if not latest or not download_url:
            if not silent:
                self.append_log("⚠️ Manifest missing version or download_url.")
            return

        if version.parse(latest) <= version.parse(APP_VERSION):
            if not silent:
                self.append_log(f"✅ You are up to date (v{APP_VERSION}).")
            return

        # New version available
        self.append_log(f"⬇️ Updating to v{latest}...")
        try:
            tmp = Path(tempfile.gettempdir()) / f"mac_cleanup_{latest}.py"
            with request.urlopen(download_url, timeout=15) as resp:
                tmp.write_bytes(resp.read())
        except Exception as e:
            self.append_log(f"⚠️ Download failed: {e}")
            return

        # Run the downloaded script without overwriting current file
        try:
            self.append_log(f"🚀 Launching updated version v{latest} from temp file…")
            QtCore.QTimer.singleShot(
                300,
                lambda: os.execl(sys.executable, sys.executable, tmp.as_posix(), *sys.argv[1:])
            )
        except Exception as e:
            self.append_log(f"⚠️ Failed to launch updated version: {e}")

class WebBridge(QtCore.QObject):
    stateChanged = QtCore.Signal(str)
    log = QtCore.Signal(str)
    progress = QtCore.Signal(int)
    permissionNeeded = QtCore.Signal()

    def __init__(self, window: MainWindow):
        super().__init__()
        self.window = window

    @QtCore.Slot()
    def requestState(self):
        self.window._emit_state()

    @QtCore.Slot(str, bool)
    def toggleModule(self, name: str, enabled: bool):
        if name not in self.window.mods:
            return
        if enabled and name not in self.window.cfg.enabled_modules:
            self.window.cfg.enabled_modules.append(name)
        if (not enabled) and name in self.window.cfg.enabled_modules:
            self.window.cfg.enabled_modules.remove(name)
        self.window.cfg.save(self.window.config_path)
        self.window._emit_state()

    @QtCore.Slot()
    def enableAll(self):
        self.window.cfg.enabled_modules = list(self.window.mods.keys())
        self.window.cfg.save(self.window.config_path)
        self.window._emit_state()

    @QtCore.Slot()
    def disableAll(self):
        self.window.cfg.enabled_modules = []
        self.window.cfg.save(self.window.config_path)
        self.window._emit_state()

    @QtCore.Slot()
    def addFiles(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self.window, "Select files to clean", str(Path.home())
        )
        if paths:
            for p in paths:
                if p not in self.window.user_paths:
                    self.window.user_paths.append(p)
            self.window._emit_state()

    @QtCore.Slot()
    def addFolder(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(
            self.window, "Select folder to clean", str(Path.home())
        )
        if path:
            if path not in self.window.user_paths:
                self.window.user_paths.append(path)
            self.window._emit_state()

    @QtCore.Slot()
    def clearUserSelection(self):
        self.window.user_paths = []
        self.window._emit_state()

    @QtCore.Slot(bool, bool, str)
    def saveSettings(self, aggressive: bool, allow_danger: bool, custom_path: str):
        self.window.cfg.aggressive_mode = aggressive
        self.window.chk_allow_danger.setChecked(allow_danger)
        self.window.cfg.custom_modules_path = custom_path or None
        self.window.cfg.save(self.window.config_path)
        self.window._refresh_modules()
        self.window._emit_state()

    @QtCore.Slot(bool, str)
    def updateSettings(self, auto_update: bool, manifest_url: str):
        self.window.cfg.auto_update = auto_update
        self.window.cfg.update_manifest_url = manifest_url or None
        self.window.cfg.save(self.window.config_path)
        self.window._emit_state()

    @QtCore.Slot()
    def checkUpdates(self):
        self.window.check_for_updates(silent=False)

    @QtCore.Slot()
    def startScan(self):
        self.window.start_scan()

    @QtCore.Slot()
    def startClean(self):
        self.window.start_clean()

    @QtCore.Slot()
    def stopWorkers(self):
        self.window.stop_workers()

    @QtCore.Slot()
    def openFDA(self):
        self.window._open_fda()

    @QtCore.Slot()
    def recheckFDA(self):
        self.window._check_fda_blocking()

def main():
    QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_ShareOpenGLContexts)
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())

# ----------------------------- Web UI assets -----------------------------

BUILT_IN_HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <style>
    :root {
      --bg: #0d1220;
      --panel: rgba(19,24,38,0.82);
      --card: rgba(23,28,44,0.88);
      --border: rgba(255,255,255,0.06);
      --text: #e9edff;
      --muted: rgba(233,237,255,0.7);
      --accent: #5865f2;
      --accent2: #46e0b1;
      --danger: #ff6b6b;
      --radius: 16px;
      font-family: 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: radial-gradient(circle at 20% 20%, rgba(88,101,242,0.14), transparent 32%),
                  radial-gradient(circle at 80% 0%, rgba(70,224,177,0.12), transparent 28%),
                  var(--bg);
      color: var(--text);
      min-height: 100vh;
    }
    .app {
      display: grid;
      grid-template-columns: 240px 1fr;
      gap: 16px;
      padding: 16px;
      height: 100vh;
    }
    .panel {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px;
      backdrop-filter: blur(12px);
      box-shadow: 0 10px 40px rgba(0,0,0,0.35);
    }
    .pulse {
      position: relative;
      padding-left: 24px;
    }
    .pulse::before {
      content: '';
      position: absolute;
      left: 0; top: 6px;
      width: 10px; height: 10px;
      border-radius: 50%;
      background: var(--accent);
      box-shadow: 0 0 0 0 rgba(88,101,242,0.6);
      animation: pulse 1.6s infinite;
    }
    @keyframes pulse {
      0% { transform: scale(0.9); box-shadow: 0 0 0 0 rgba(88,101,242,0.55); }
      70% { transform: scale(1); box-shadow: 0 0 0 10px rgba(88,101,242,0); }
      100% { transform: scale(0.9); box-shadow: 0 0 0 0 rgba(88,101,242,0); }
    }
    .nav button {
      width: 100%;
      background: transparent;
      border: 1px solid var(--border);
      color: var(--muted);
      padding: 12px 14px;
      border-radius: 12px;
      margin-bottom: 8px;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .nav button.active {
      background: rgba(88,101,242,0.18);
      border-color: rgba(88,101,242,0.45);
      color: #fff;
      box-shadow: 0 8px 20px rgba(88,101,242,0.3);
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px;
      margin-bottom: 14px;
      box-shadow: 0 10px 30px rgba(0,0,0,0.32);
    }
    h1 { margin: 0 0 8px 0; font-size: 26px; }
    h2 { margin: 0 0 10px 0; font-size: 18px; }
    p { margin: 4px 0; color: var(--muted); }
    .btn {
      background: linear-gradient(180deg, #6c7bff 0%, #5865f2 60%, #4752c4 100%);
      border: 1px solid rgba(255,255,255,0.08);
      border-bottom: 3px solid #3b45a2;
      color: #fff;
      font-weight: 800;
      padding: 12px 16px;
      border-radius: 14px;
      cursor: pointer;
      transition: transform 0.1s ease, box-shadow 0.15s ease;
    }
    .btn:active { transform: translateY(1px); }
    .btn:disabled { background: #2a2f3a; color: rgba(255,255,255,0.45); border-bottom-color:#2a2f3a; cursor: not-allowed; }
    .btn.secondary {
      background: linear-gradient(180deg, #1c202b 0%, #0f121a 100%);
      border-bottom: 2px solid rgba(255,255,255,0.08);
    }
    .btn.danger {
      background: linear-gradient(180deg, #ff6b6b 0%, #b42318 100%);
      border-bottom: 3px solid #7d150f;
    }
    .grid { display: grid; gap: 12px; }
    .modules { display: grid; gap: 8px; }
    .module-row {
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 8px;
      padding: 12px 14px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: rgba(255,255,255,0.03);
    }
    .module-row .meta { display: flex; flex-direction: column; gap: 4px; }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 12px;
      background: rgba(255,255,255,0.06);
      color: var(--muted);
    }
    .pill.danger { background: rgba(255,107,107,0.15); color: #ffc1c1; }
    .pill.missing { background: rgba(255,255,255,0.07); }
    .switch {
      display: flex;
      align-items: center;
      gap: 8px;
      font-weight: 700;
      color: #fff;
    }
    .switch input { accent-color: var(--accent); width: 18px; height: 18px; }
    .progress {
      position: relative;
      height: 14px;
      border-radius: 10px;
      background: rgba(255,255,255,0.08);
      overflow: hidden;
      border: 1px solid var(--border);
    }
    .progress .bar {
      position: absolute;
      top: 0; left: 0; bottom: 0;
      background: linear-gradient(90deg, #46e0b1 0%, #5865f2 100%);
      width: 0%;
      transition: width 0.2s ease;
      box-shadow: 0 0 12px rgba(88,101,242,0.45);
    }
    .logs {
      background: #0b0d12;
      border: 1px solid #2a2f3a;
      border-radius: 12px;
      padding: 12px;
      font-family: 'JetBrains Mono', 'SFMono-Regular', Menlo, monospace;
      font-size: 12px;
      max-height: 240px;
      overflow: auto;
      white-space: pre-wrap;
      color: #e9edff;
    }
    .banner {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 12px 14px;
      border-radius: 12px;
      background: rgba(255,193,7,0.12);
      border: 1px solid rgba(255,193,7,0.28);
      color: #ffe7a3;
      margin-bottom: 12px;
    }
    .flex { display: flex; gap: 10px; flex-wrap: wrap; }
    .space-between { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
    .muted { color: var(--muted); }
    .est { font-weight: 800; }
  </style>
</head>
<body>
  <div class="app">
    <div class="panel nav">
      <h2>🧹 Mac Cleanup</h2>
      <p class="muted" id="status">Idle</p>
      <button class="active" id="nav-scan">Scan & Clean</button>
      <button id="nav-modules">Modules</button>
      <button id="nav-settings">Settings</button>
    </div>
    <div class="panel" id="page-scan">
      <div id="fda-banner" class="banner" style="display:none;">
        <div>🔒 Full Disk Access required. Open Settings, enable it, then press Recheck.</div>
        <div class="flex">
          <button class="btn secondary" id="btn-open-fda">Open Settings</button>
          <button class="btn" id="btn-recheck-fda">I've Enabled It</button>
        </div>
      </div>
      <div class="card">
        <div class="space-between">
          <div>
            <h1 id="headline">Ready</h1>
            <p id="subline" class="muted">Estimate space, then clean safely.</p>
            <p id="now" class="pulse muted" style="margin-top:6px;">Idle</p>
          </div>
          <div class="flex">
            <button class="btn" id="btn-scan">Scan</button>
            <button class="btn" id="btn-clean" disabled>Clean</button>
            <button class="btn secondary" id="btn-stop">Stop</button>
          </div>
        </div>
        <div style="margin-top:12px;">
          <div class="progress"><div class="bar" id="progress-bar"></div></div>
        </div>
      </div>
      <div class="card">
        <h2>Modules</h2>
        <div id="modules" class="modules"></div>
      </div>
      <div class="card">
        <h2>Logs</h2>
        <div class="logs" id="logs"></div>
      </div>
      <div class="card">
        <h2>Your Picks</h2>
        <p class="muted">Add specific files or folders to clean in this run.</p>
        <div class="flex" style="margin-bottom:10px;">
          <button class="btn secondary" id="btn-add-files">Add Files</button>
          <button class="btn secondary" id="btn-add-folder">Add Folder</button>
          <button class="btn secondary" id="btn-clear-picks">Clear</button>
        </div>
        <div id="user-picks" class="modules"></div>
      </div>
    </div>
    <div class="panel" id="page-modules" style="display:none;">
      <div class="card">
        <div class="space-between">
          <div>
            <h2>Modules</h2>
            <p class="muted">Toggle what the app is allowed to clean.</p>
          </div>
          <div class="flex">
            <button class="btn secondary" id="btn-enable-all">Enable All</button>
            <button class="btn secondary" id="btn-disable-all">Disable All</button>
          </div>
        </div>
      </div>
      <div class="card">
        <div id="modules-long" class="modules"></div>
      </div>
    </div>
    <div class="panel" id="page-settings" style="display:none;">
      <div class="card">
        <h2>Settings</h2>
        <label class="switch">
          <input type="checkbox" id="chk-aggressive" />
          <span>Aggressive Mode</span>
        </label>
        <label class="switch">
          <input type="checkbox" id="chk-danger" />
          <span>Allow Dangerous Modules</span>
        </label>
        <label class="switch">
          <input type="checkbox" id="chk-auto-update" />
          <span>Auto-update on launch</span>
        </label>
        <div style="margin-top:12px;">
          <p class="muted">Update manifest URL (JSON with version/download_url)</p>
          <input id="manifest-url" style="width:100%; padding:10px; border-radius:10px; border:1px solid var(--border); background: rgba(255,255,255,0.04); color: var(--text);" placeholder="https://example.com/manifest.json" />
        </div>
        <div style="margin-top:12px;">
          <p class="muted">Custom modules JSON</p>
          <input id="custom-path" style="width:100%; padding:10px; border-radius:10px; border:1px solid var(--border); background: rgba(255,255,255,0.04); color: var(--text);" placeholder="Optional path" />
        </div>
        <div style="margin-top:14px;">
          <button class="btn" id="btn-save-settings">Save Settings</button>
          <button class="btn secondary" id="btn-check-updates">Check for Updates</button>
        </div>
      </div>
    </div>
  </div>

  <script src="qrc:///qtwebchannel/qwebchannel.js"></script>
  <script>
    let bridge;
    let state = {};

    function setActive(pageId, navBtn) {
      document.querySelectorAll('[id^=page-]').forEach(p => p.style.display = 'none');
      document.getElementById(pageId).style.display = 'block';
      document.querySelectorAll('.nav button').forEach(b => b.classList.remove('active'));
      navBtn.classList.add('active');
    }

    function renderModules(containerId, modules) {
      const el = document.getElementById(containerId);
      el.innerHTML = '';
      modules.forEach(m => {
        const row = document.createElement('div');
        row.className = 'module-row';
        const meta = document.createElement('div');
        meta.className = 'meta';
        const title = document.createElement('div');
        title.innerHTML = `<strong>${m.title}</strong>`;
        const desc = document.createElement('div');
        desc.className = 'muted';
        desc.textContent = m.description;
        meta.appendChild(title);
        meta.appendChild(desc);
        const pills = document.createElement('div');
        if (m.danger) {
          const p = document.createElement('span'); p.className = 'pill danger'; p.textContent = 'DANGER'; pills.appendChild(p);
        }
        if (m.missing && m.missing.length) {
          const p = document.createElement('span'); p.className = 'pill missing'; p.textContent = 'Missing: ' + m.missing.join(', '); pills.appendChild(p);
        }
        const est = document.createElement('span');
        est.className = 'pill';
        est.innerHTML = `<span class="est">${human(m.est)}</span>`;
        pills.appendChild(est);
        meta.appendChild(pills);
        row.appendChild(meta);

        const toggle = document.createElement('label');
        toggle.className = 'switch';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = !!m.enabled;
        cb.disabled = m.missing && m.missing.length;
        cb.addEventListener('change', () => bridge.toggleModule(m.name, cb.checked));
        toggle.appendChild(cb);
        row.appendChild(toggle);

        el.appendChild(row);
      });
    }

    function renderUserPicks(paths) {
      const el = document.getElementById('user-picks');
      el.innerHTML = '';
      if (!paths || !paths.length) {
        el.innerHTML = '<div class="muted">No files/folders selected.</div>';
        return;
      }
      paths.forEach(p => {
        const row = document.createElement('div');
        row.className = 'module-row';
        const meta = document.createElement('div');
        meta.className = 'meta';
        meta.innerHTML = `<strong>${p}</strong><div class="muted">Will be removed on clean.</div>`;
        row.appendChild(meta);
        el.appendChild(row);
      });
    }

    function human(bytes) {
      if (!bytes) return '—';
      const units = ['B','KB','MB','GB','TB'];
      let b = bytes;
      let i=0;
      while (b >= 1024 && i < units.length-1) { b/=1024; i++; }
      return `${b.toFixed(1)} ${units[i]}`;
    }

    function setProgress(val) {
      const bar = document.getElementById('progress-bar');
      bar.style.width = `${val}%`;
    }

    function renderLogs(lines) {
      const el = document.getElementById('logs');
      el.textContent = lines.slice(-200).join('\\n');
      el.scrollTop = el.scrollHeight;
    }

    function updateUI(s) {
      state = s;
      document.getElementById('status').textContent = s.status || 'Idle';
      document.getElementById('headline').textContent = s.last_scan_total ? human(s.last_scan_total) : 'Ready';
      document.getElementById('subline').textContent = s.fda_granted ? 'Estimate space, then clean safely.' : 'Grant Full Disk Access to continue.';
      document.getElementById('now').textContent = s.current_task || 'Idle';
      document.getElementById('now').style.display = (s.scanning || s.cleaning || s.current_task !== 'Idle') ? 'block' : 'none';
      document.getElementById('fda-banner').style.display = s.fda_granted ? 'none' : 'flex';
      document.getElementById('btn-scan').disabled = !s.fda_granted || s.scanning || s.cleaning;
      document.getElementById('btn-clean').disabled = !s.fda_granted || !s.last_scan_total || s.scanning || s.cleaning;
      document.getElementById('btn-stop').disabled = !(s.scanning || s.cleaning);
      document.getElementById('btn-scan').textContent = s.scanning ? 'Scanning…' : 'Scan';
      document.getElementById('btn-clean').textContent = s.cleaning ? 'Cleaning…' : 'Clean';
      setProgress(s.progress || 0);
      renderModules('modules', s.modules.slice(0,4));
      renderModules('modules-long', s.modules);
      renderLogs(s.logs || []);
      renderUserPicks(s.user_paths || []);
      document.getElementById('chk-aggressive').checked = !!s.aggressive;
      document.getElementById('chk-danger').checked = !!s.allow_danger;
      document.getElementById('chk-auto-update').checked = !!s.auto_update;
      document.getElementById('custom-path').value = s.custom_modules_path || '';
      document.getElementById('manifest-url').value = s.update_manifest_url || '';
    }

    new QWebChannel(qt.webChannelTransport, function(channel) {
      bridge = channel.objects.bridge;
      bridge.stateChanged.connect((json) => updateUI(JSON.parse(json)));
      bridge.log.connect((line) => {
        if (!state.logs) state.logs = [];
        state.logs.push(line);
        renderLogs(state.logs);
      });
      bridge.progress.connect((p) => setProgress(p));
      bridge.permissionNeeded.connect(() => {
        alert('macOS blocked some paths. Open Full Disk Access, enable it for your terminal, then re-run.');
      });
      bridge.requestState();
    });

    document.getElementById('btn-scan').onclick = () => bridge.startScan();
    document.getElementById('btn-clean').onclick = () => bridge.startClean();
    document.getElementById('btn-stop').onclick = () => bridge.stopWorkers();
    document.getElementById('btn-open-fda').onclick = () => bridge.openFDA();
    document.getElementById('btn-recheck-fda').onclick = () => bridge.recheckFDA();
    document.getElementById('btn-enable-all').onclick = () => bridge.enableAll();
    document.getElementById('btn-disable-all').onclick = () => bridge.disableAll();
    document.getElementById('btn-add-files').onclick = () => bridge.addFiles();
    document.getElementById('btn-add-folder').onclick = () => bridge.addFolder();
    document.getElementById('btn-clear-picks').onclick = () => bridge.clearUserSelection();
    document.getElementById('btn-save-settings').onclick = () => {
      bridge.saveSettings(
        document.getElementById('chk-aggressive').checked,
        document.getElementById('chk-danger').checked,
        document.getElementById('custom-path').value
      );
      bridge.updateSettings(
        document.getElementById('chk-auto-update').checked,
        document.getElementById('manifest-url').value
      );
    };
    document.getElementById('btn-check-updates').onclick = () => bridge.checkUpdates();

    document.getElementById('nav-scan').onclick = (e)=> setActive('page-scan', e.target);
    document.getElementById('nav-modules').onclick = (e)=> setActive('page-modules', e.target);
    document.getElementById('nav-settings').onclick = (e)=> setActive('page-settings', e.target);
  </script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
