#!/usr/bin/env python3
"""Install-GUI.py - graphical front-end for Install.sh / Update.sh.

Install.sh stays the engine. This wizard only asks the questions the terminal
installer would ask, exports them as DF_ANSWER_<KEY> variables (read by
installSupportScripts/Utils.sh), and then runs the real script inside a
pseudo-terminal, so its output appears as it happens and anything it asks that
was not anticipated (a sudo password, a surprise prompt) shows up as a dialog
instead of hanging.

Wallpaper-changer is handled the same way: Install.sh asks Utils.sh to run it,
and Utils.sh prefers Wallpaper-changer's own Install-Linux-GUI.py whenever that
file exists and a display is available, falling back to Install-Linux.sh. This
wizard can choose which of the three (GUI, terminal, skip).

    python3 Install-GUI.py                    # open the wizard
    python3 Install-GUI.py --bootstrap-only   # just make sure PyQt6 is installed
"""
import codecs
import fcntl
import html
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import sys
import termios
from pathlib import Path

REPO = Path(__file__).resolve().parent
SUPPORT = REPO / "installSupportScripts"
INSTALLER = REPO / "Install.sh"
UPDATER = REPO / "Update.sh"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))

CONFIG_DIRS = ["hypr", "matugen", "vicinae", "waybar", "swaync", "wlogout", "quickshell"]
MARKER = ".hypr-dotfiles-managed"

# Mirrors the lists in Install.sh; keep the order identical, the presets are 1-based.
EDITOR_CANDIDATES = ["nano", "vim", "nvim", "code", "micro", "emacs", "hx", "kate", "gedit"]
LAYOUTS = ["master", "dwindle", "scrolling"]
SUSPEND_OPTIONS = ["No - lock the session and blank the screens only",
                   "Yes - suspend the machine after 20 minutes of idle"]
WAYBAR_LABELS = ["Desktop default", "Laptop default", "Desktop default (primary display only)"]
WAYBAR_FILES = ["[TOP] fc3243d4", "[TOP] fc3243d4-laptop", "[TOP] fc3243d4-primary-display-only"]


# --------------------------------------------------------------------------- #
# Bootstrap: PyQt6 first, using the installer's own package manager layer.
# --------------------------------------------------------------------------- #
def _notify(message: str, error: bool = True):
    """Best effort to reach a user who launched this without a terminal."""
    print(message, file=sys.stderr if error else sys.stdout)
    for cmd in ([("notify-send", "Dotfiles installer", message),
                 ("kdialog", "--error" if error else "--msgbox", message),
                 ("zenity", "--error" if error else "--info", "--text", message)]):
        if shutil.which(cmd[0]) and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            subprocess.call(cmd, stderr=subprocess.DEVNULL)
            return


# Same PkgManager.sh the installer uses. python-pyqt6 is the Arch name; every
# other distro in that script spells it python3-pyqt6.
_PKG_STEP = ('source "$1/PkgManager.sh" || exit 1; sync_repos; '
             'case "$PKG_MANAGER" in pacman) install_pkgs python-pyqt6 ;; '
             '*) install_pkgs python3-pyqt6 ;; esac')


def _install_pyqt6() -> int:
    """Returns 0 on success. Asks for privileges without needing a terminal when it can."""
    graphical = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if graphical and shutil.which("pkexec"):
        rc = subprocess.call(["pkexec", "bash", "-c", 'sudo() { "$@"; }; ' + _PKG_STEP, "bash", str(SUPPORT)], cwd=REPO)
        if rc == 126:                      # dialog dismissed or not authorised: respect that
            _notify("Authentication was cancelled, so PyQt6 was not installed.")
            return 126
        if rc != 127:                      # 127 = no polkit agent could ask; anything else is the real result
            return rc
        print("No polkit authentication agent is running; trying the terminal instead.")
    if sys.stdin.isatty():
        return subprocess.call(["bash", "-c", _PKG_STEP, "bash", str(SUPPORT)], cwd=REPO)
    _notify("PyQt6 has to be installed first, which needs administrator rights, and neither a polkit "
            "authentication dialog nor a terminal is available. Start this from a terminal instead.")
    return 127


def ensure_pyqt6():
    try:
        import PyQt6.QtWidgets  # noqa: F401
        return
    except ImportError:
        pass

    print("PyQt6 is not installed. Installing it first...")
    rc = _install_pyqt6()
    if rc in (126, 127):
        sys.exit(1)
    if rc != 0:
        _notify("Could not install PyQt6. Install your distribution's PyQt6 package and run this again.")
        sys.exit(1)

    for py in (sys.executable, "/usr/bin/python3"):
        if py and os.path.exists(py) and subprocess.call(
                [py, "-c", "import PyQt6.QtWidgets"], stderr=subprocess.DEVNULL) == 0:
            os.execv(py, [py] + sys.argv)
    _notify("PyQt6 is still not importable after the package step. If the package manager reported an error, "
            "install your distribution's PyQt6 package yourself; if you use a virtualenv, run: /usr/bin/python3 " + sys.argv[0])
    sys.exit(1)


if __name__ == "__main__":
    if not INSTALLER.exists():
        sys.exit(f"Install.sh not found next to this script ({REPO}).")
    ensure_pyqt6()
    if "--bootstrap-only" in sys.argv:
        print("PyQt6 is installed.")
        sys.exit(0)

from PyQt6.QtCore import QObject, QSocketNotifier, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QFrame, QHBoxLayout, QLabel,
                             QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QScrollArea,
                             QSpinBox, QInputDialog, QMessageBox, QTextBrowser, QVBoxLayout, QWidget,
                             QWizard, QWizardPage)


# --------------------------------------------------------------------------- #
# System detection (read-only; nothing here changes anything)
# --------------------------------------------------------------------------- #
def _run(cmd, timeout=15) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "") + (p.stderr or "")
    except Exception:
        return ""


def package_manager() -> str:
    for name in ("pacman", "apt", "dnf", "zypper"):
        if shutil.which(name):
            return name
    return "none found"


def connected_displays() -> list:
    """The same xrandr output Install.sh uses, so the answer matches what it expects."""
    if not shutil.which("xrandr"):
        return []
    out = _run(["xrandr", "--query"])
    return [ln.split()[0] for ln in out.splitlines() if " connected" in ln]


def hyprland_session() -> bool:
    return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))


def desktop() -> str:
    current = os.environ.get("XDG_CURRENT_DESKTOP", "")
    if "KDE" in current.upper():
        return "KDE Plasma"
    if "GNOME" in current.upper():
        return "GNOME"
    if hyprland_session():
        return "Hyprland session"
    return current or "unknown"


def nvidia_gpu() -> bool:
    if shutil.which("lspci"):
        return "nvidia" in _run(["lspci"]).lower()
    return False


def editor_options() -> list:
    found = [c for c in EDITOR_CANDIDATES if shutil.which(c)]
    if "nano" not in found:
        found.insert(0, "nano")
    return found


def config_dir_state() -> list:
    """(name, status) for every folder Install.sh syncs."""
    state = []
    for name in CONFIG_DIRS:
        dest = CONFIG_HOME / name
        if not dest.exists():
            state.append((name, "not present - will be created"))
        elif dest.is_symlink():
            state.append((name, "symlink - will be replaced"))
        elif (dest / MARKER).exists():
            state.append((name, "already managed by these dotfiles"))
        elif Path(str(dest) + ".bak").exists():
            state.append((name, "exists, a backup of it is already kept"))
        else:
            state.append((name, "exists - will be backed up to {}.bak once".format(dest)))
    return state


def wallpaper_changer_info() -> dict:
    """Where the Wallpaper-changer checkout is, and which front ends it has."""
    parent = REPO.parent
    candidate = None
    for name in ("Wallpaper-changer", "WallpaperChanger", "wallpaper-changer", "wallpaperChanger"):
        if (parent / name).is_dir():
            candidate = parent / name
            break
    if candidate is None:
        for sib in sorted(parent.iterdir()):
            if sib.is_dir() and re.search(r"wallpaper[-_]?changer", sib.name, re.IGNORECASE):
                candidate = sib
                break
    if candidate is None:
        candidate = parent / "Wallpaper-changer"      # Utils.sh clones it there
    return {"dir": candidate,
            "gui": candidate / "Install-Linux-GUI.py",
            "cli": candidate / "Install-Linux.sh",
            "cloned": candidate.is_dir()}


def gui_usable(info: dict) -> bool:
    return info["gui"].is_file() and bool(shutil.which("python3")) and \
        (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


# --------------------------------------------------------------------------- #
# Prompt plumbing (identical to Wallpaper-changer's GUI)
# --------------------------------------------------------------------------- #
PASSWORD_RE = re.compile(r"(?i)(pass(word|phrase)|\bpin\b)[^:]*:\s*$")
PROMPT_RE = re.compile(r"[\]?:>)]\s*$")
PROGRESS_RE = re.compile(r"(\d{1,3})%|[█░]|\[[=>#. -]{5,}\]")
YESNO_RE = re.compile(r"\[[yY]/[nN]\]|\[[nN]/[yY]\]")


class Term:
    """Just enough of a terminal for installer output: strips ANSI, honours \\r and \\b."""
    ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]|\x1b[=>78]")

    def __init__(self):
        self.cur = ""
        self.lines = []
        self.overwrite = False
        self.pending = ""
        self.dec = codecs.getincrementaldecoder("utf-8")("replace")

    def feed(self, data: bytes) -> list:
        text = self.pending + self.dec.decode(data)
        self.pending = ""
        text = self.ANSI.sub("", text)
        esc = text.rfind("\x1b")            # an escape sequence cut in half by the read: wait for the rest
        if esc != -1:
            self.pending, text = text[esc:], text[:esc]
        finished = []
        for ch in text:
            if ch == "\r":
                self.overwrite = True
            elif ch == "\n":
                self.lines.append(self.cur)
                finished.append(self.cur)
                self.cur, self.overwrite = "", False
            elif ch == "\b":
                self.cur = self.cur[:-1]
            else:
                if self.overwrite:
                    self.cur, self.overwrite = "", False
                self.cur += ch
        return finished


class PtyRunner(QObject):
    output = pyqtSignal(list, str)      # newly finished lines, the live unfinished line
    prompt = pyqtSignal(str, str)       # kind ("password" | "yesno" | "text"), prompt text
    finished = pyqtSignal(int)

    def __init__(self, argv, env, cwd, parent=None):
        super().__init__(parent)
        self.argv, self.env, self.cwd = argv, env, cwd
        self.term = Term()
        self.proc = None
        self.master = -1
        self.waiting = False
        self.idle = QTimer(self, singleShot=True, interval=800)
        self.idle.timeout.connect(self._idle)
        self.poll = QTimer(self, interval=150)
        self.poll.timeout.connect(self._check_exit)

    def start(self):
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.proc = subprocess.Popen(
            self.argv, stdin=slave, stdout=slave, stderr=slave, cwd=self.cwd, env=self.env,
            start_new_session=True, close_fds=True,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))   # sudo & co want a controlling tty
        os.close(slave)
        os.set_blocking(self.master, False)
        self.notifier = QSocketNotifier(self.master, QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self._readable)
        self.poll.start()

    def _drain(self) -> bool:
        got = False
        while True:
            try:
                data = os.read(self.master, 65536)
            except BlockingIOError:
                break
            except OSError:
                break
            if not data:
                break
            got = True
            self.waiting = False
            lines = self.term.feed(data)
            self.output.emit(lines, self.term.cur)
        return got

    def _readable(self):
        if self._drain():
            self.idle.start()

    def _check_exit(self):
        rc = self.proc.poll()
        if rc is None:
            return
        self.poll.stop()
        self.idle.stop()
        self._drain()
        self.notifier.setEnabled(False)
        if self.term.cur:
            self.output.emit([self.term.cur], "")
        os.close(self.master)
        self.finished.emit(rc)

    def _idle(self):
        live = self.term.cur
        if self.proc.poll() is not None or self.waiting or not live.strip():
            return
        if PASSWORD_RE.search(live):
            kind = "password"
        elif PROGRESS_RE.search(live):
            return
        elif YESNO_RE.search(live):
            kind = "yesno"
        elif PROMPT_RE.search(live):
            kind = "text"
        else:
            return
        self.waiting = True
        self.prompt.emit(kind, live.strip())

    def reply(self, text: str, kind: str):
        self.waiting = False
        if kind == "yesno":
            line_mode = bool(termios.tcgetattr(self.master)[3] & termios.ICANON)
            os.write(self.master, (text[:1] + ("\n" if line_mode else "")).encode())
        else:
            os.write(self.master, (text + "\n").encode())

    def cancel(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGINT)
            except ProcessLookupError:
                return
            QTimer.singleShot(4000, self._kill)

    def _kill(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def yn(flag: bool) -> str:
    return "y" if flag else "n"


# --------------------------------------------------------------------------- #
# Widgets
# --------------------------------------------------------------------------- #
STYLESHEET = """
QFrame#StatusBanner, QFrame#DetectedBox {
    border: 1px solid palette(midlight);
    border-radius: 8px;
    background: palette(base);
    color: palette(windowText);
}
QFrame#ActionCard {
    border: 1px solid palette(midlight);
    border-radius: 8px;
    background: palette(base);
    color: palette(windowText);
}
QFrame#ActionCard:hover {
    border: 1px solid palette(highlight);
}
QFrame#ActionCard[selected="true"] {
    border: 2px solid palette(highlight);
}
QTextBrowser#CompletionCard {
    border: 1px solid palette(midlight);
    border-radius: 8px;
    background: palette(base);
    color: palette(text);
    padding: 12px;
}
"""


def label(text, wrap=True, bold=False, point_delta=0, align=None):
    lab = QLabel(text)
    lab.setWordWrap(wrap)
    f = lab.font()
    if bold:
        f.setBold(True)
    if point_delta:
        sz = f.pointSizeF()
        if sz > 0:
            f.setPointSizeF(sz + point_delta)
    if bold or point_delta:
        lab.setFont(f)
    if align is not None:
        lab.setAlignment(align)
    return lab


class ActionCard(QFrame):
    """Selectable option card using native system palette roles."""

    def __init__(self, radio: QRadioButton, title: str, desc: str, parent=None):
        super().__init__(parent)
        self.radio = radio
        self.setObjectName("ActionCard")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(12)

        radio.setText("")
        lay.addWidget(radio, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(label(title, bold=True))
        col.addWidget(label(desc))
        lay.addLayout(col, 1)

        radio.toggled.connect(self._sync_state)
        self._sync_state(radio.isChecked())

    def _sync_state(self, checked: bool):
        self.setProperty("selected", checked and self.isEnabled())
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, event):
        if self.isEnabled() and event.button() == Qt.MouseButton.LeftButton:
            self.radio.setChecked(True)
        super().mousePressEvent(event)


class ScrollPage(QWizardPage):
    """Page whose content lives in a scroll area, so nothing gets cropped."""

    def __init__(self):
        super().__init__()
        self.body = QWidget()
        self.body.setAutoFillBackground(False)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.viewport().setAutoFillBackground(False)
        area.setWidget(self.body)
        self.area = area
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(area)


def info_box(lines, title=None):
    box = QFrame()
    box.setObjectName("DetectedBox")
    box.setFrameShape(QFrame.Shape.StyledPanel)
    lay = QVBoxLayout(box)
    lay.setContentsMargins(20, 12, 20, 12)
    lay.setSpacing(6)
    if title:
        lay.addWidget(label(title, bold=True, align=Qt.AlignmentFlag.AlignCenter))
    for line in lines:
        lay.addWidget(label(line, align=Qt.AlignmentFlag.AlignCenter))
    return box


# --------------------------------------------------------------------------- #
# Wizard pages
# --------------------------------------------------------------------------- #
P_START, P_STATE, P_PREFS, P_EXTRAS, P_SUMMARY, P_RUN = range(6)

ACTIONS = [
    ("install", "Install (or reinstall) the dotfiles",
     "Dependencies, Hyprland and KDE config, support scripts, cursor theme, Wallpaper-changer.", None),
    ("update", "Update the config only",
     "rsyncs the config folders into ~/.config. No dependency installs.", None),
]


class StartPage(ScrollPage):
    def __init__(self):
        super().__init__()
        self.setTitle("hypr-dotfiles")
        self.setSubTitle("Choose what you want to do.")

        self._action = "install"
        group = QButtonGroup(self)
        layout = QVBoxLayout(self.body)
        layout.setSpacing(16)

        for key, title, desc, _flag in ACTIONS:
            radio = QRadioButton()
            group.addButton(radio)
            card = ActionCard(radio, title, desc)
            radio.toggled.connect(lambda on, k=key: on and setattr(self, "_action", k))
            layout.addWidget(card)

        info = wallpaper_changer_info()
        lines = [
            "Package manager: {}".format(package_manager()),
            "Desktop: {}".format(desktop()),
            "Displays: {}".format(", ".join(connected_displays()) or "none detected by xrandr"),
            "NVIDIA GPU: {}".format("yes" if nvidia_gpu() else "no"),
        ]
        if not info["cloned"]:
            lines.append("Wallpaper-changer will be cloned into {}".format(info["dir"]))
        elif gui_usable(info):
            lines.append("Wallpaper-changer found at {} (its GUI installer is available)".format(info["dir"]))
        else:
            lines.append("Wallpaper-changer found at {} (terminal installer only)".format(info["dir"]))
        layout.addWidget(info_box(lines, "This system"))

    def action(self) -> str:
        return self._action

    def nextId(self):
        # the update path has nothing to detect or configure
        return P_STATE if self._action == "install" else P_EXTRAS

    def isComplete(self):
        return True


class StatePage(ScrollPage):
    def __init__(self):
        super().__init__()
        self.setTitle("What is already here")
        self.setSubTitle("Config folders in {} that this installer touches.".format(CONFIG_HOME))

        layout = QVBoxLayout(self.body)
        layout.setSpacing(10)
        for name, status in config_dir_state():
            layout.addWidget(label("{}: {}".format(name, status)))
        layout.addWidget(label(
            "A folder that was not created by these dotfiles is copied to <name>.bak once, the first time "
            "it is touched, and then synced into. Nothing is deleted.", point_delta=-1))

    def isComplete(self):
        return True

    def nextId(self):
        return P_PREFS


class PrefsPage(ScrollPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Hyprland preferences")
        self.setSubTitle("These are the questions Install.sh would ask.")

        layout = QVBoxLayout(self.body)
        layout.setSpacing(16)

        self.displays = connected_displays()
        if self.displays:
            layout.addWidget(label("Primary display", bold=True))
            self.display_group = QButtonGroup(self)
            for i, name in enumerate(self.displays):
                radio = QRadioButton(name)
                self.display_group.addButton(radio, i + 1)
                if i == 0:
                    radio.setChecked(True)
                layout.addWidget(radio)

            layout.addWidget(label("Lock screen displays", bold=True))
            layout.addWidget(label(
                "hyprlock cannot skip a display, so the lock screen is tiered: the primary "
                "display shows the lock screen itself, the displays you tick here stay "
                "see-through while the session is locked (you can see the desktop on them, "
                "but keyboard and mouse input goes to the lock screen), and every other "
                "display is switched off until the session unlocks."
            ))
            self.xray_boxes = {}
            for name in self.displays:
                box = QCheckBox("{}  (see through)".format(name))
                self.xray_boxes[name] = box
                layout.addWidget(box)
            self.display_group.clicked.connect(self._sync_xray_boxes)
            self._sync_xray_boxes()
        else:
            layout.addWidget(label("xrandr is not available, so the primary display step is skipped."))

        row = QHBoxLayout()
        row.addWidget(label("Persistent workspaces", bold=True))
        self.workspaces = QSpinBox()
        self.workspaces.setRange(1, 20)
        self.workspaces.setValue(5)
        row.addWidget(self.workspaces)
        row.addStretch(1)
        layout.addLayout(row)

        layout.addWidget(label("Default layout", bold=True))
        self.layout_group = QButtonGroup(self)
        for i, name in enumerate(LAYOUTS):
            radio = QRadioButton(name)
            self.layout_group.addButton(radio, i + 1)
            if i == 0:
                radio.setChecked(True)
            layout.addWidget(radio)

        editors = editor_options()
        layout.addWidget(label("Default editor", bold=True))
        self.editor_group = QButtonGroup(self)
        for i, name in enumerate(editors):
            radio = QRadioButton(name)
            self.editor_group.addButton(radio, i + 1)
            if i == 0:
                radio.setChecked(True)
            layout.addWidget(radio)

    def _primary_name(self) -> str:
        idx = self.display_group.checkedId() or 1
        return self.displays[idx - 1]

    def _sync_xray_boxes(self):
        # The primary display is tier 1, so it can never be a see-through one.
        primary = self._primary_name()
        for name, box in self.xray_boxes.items():
            if name == primary:
                box.setChecked(False)
                box.setEnabled(False)
            else:
                box.setEnabled(True)

    def answers(self) -> dict:
        a = {"WORKSPACES": str(self.workspaces.value())}
        if self.displays:
            a["PRIMARY_DISPLAY"] = str(self.display_group.checkedId() or 1)
            xray = [name for name, box in self.xray_boxes.items() if box.isChecked()]
            a["XRAY"] = ",".join(xray) if xray else "none"
        a["LAYOUT"] = str(self.layout_group.checkedId() or 1)
        a["EDITOR"] = str(self.editor_group.checkedId() or 1)
        return a

    def nextId(self):
        return P_EXTRAS

    def isComplete(self):
        return True


class ExtrasPage(ScrollPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Waybar, idle behaviour, wallpapers")
        self.setSubTitle("Optional parts of the setup.")

        layout = QVBoxLayout(self.body)
        layout.setSpacing(16)

        self.waybar_box = QWidget()
        waybar_lay = QVBoxLayout(self.waybar_box)
        waybar_lay.setSpacing(8)
        waybar_lay.addWidget(label("Waybar layout", bold=True))
        self.waybar_group = QButtonGroup(self)
        for i, name in enumerate(WAYBAR_LABELS):
            radio = QRadioButton("{}  ({})".format(name, WAYBAR_FILES[i]))
            self.waybar_group.addButton(radio, i + 1)
            if i == 0:
                radio.setChecked(True)
            waybar_lay.addWidget(radio)
        layout.addWidget(self.waybar_box)

        self.suspend_box = QWidget()
        suspend_lay = QVBoxLayout(self.suspend_box)
        suspend_lay.setSpacing(8)
        suspend_lay.addWidget(label("Idle suspend", bold=True))
        self.suspend_group = QButtonGroup(self)
        for i, name in enumerate(SUSPEND_OPTIONS):
            radio = QRadioButton(name)
            self.suspend_group.addButton(radio, i + 1)
            if i == 0:
                radio.setChecked(True)
            suspend_lay.addWidget(radio)
        layout.addWidget(self.suspend_box)

        info = wallpaper_changer_info()
        self.wallpaper_box = QWidget()
        wallpaper_lay = QVBoxLayout(self.wallpaper_box)
        wallpaper_lay.setSpacing(8)
        wallpaper_lay.addWidget(label("Wallpaper-changer", bold=True))
        self.wallpaper_group = QButtonGroup(self)
        choices = [
            ("Run Wallpaper-changer's own GUI installer",
             "Install-Linux-GUI.py, the same front end as this one." if gui_usable(info)
             else "Not available here - its GUI is missing, or python3 or a display is not present."),
            ("Run Wallpaper-changer's terminal installer",
             "Install-Linux.sh, answered through the environment so it does not re-ask."),
            ("Skip Wallpaper-changer",
             "Install the dotfiles only. Run Wallpaper-changer yourself later."),
        ]
        for i, (title, desc) in enumerate(choices):
            radio = QRadioButton()
            self.wallpaper_group.addButton(radio, i + 1)
            if i == 0:
                radio.setChecked(True)
            wallpaper_lay.addWidget(ActionCard(radio, title, desc))
        layout.addWidget(self.wallpaper_box)
        layout.addStretch()

    def initializePage(self):
        # Update.sh only syncs configs, so only the wallpaper question is real there.
        installing = self.wizard().action() == "install"
        self.waybar_box.setVisible(installing)
        self.suspend_box.setVisible(installing)
        if not installing:
            self.setSubTitle("Update.sh syncs the config folders; just say what to do with Wallpaper-changer.")

    def answers(self) -> dict:
        return {
            "WAYBAR_LAYOUT": str(self.waybar_group.checkedId() or 1),
            "SUSPEND": str(self.suspend_group.checkedId() or 1),
            "WALLPAPER_MODE": ["gui", "cli", "skip"][max(0, (self.wallpaper_group.checkedId() or 1) - 1)],
        }

    def nextId(self):
        return P_SUMMARY

    def isComplete(self):
        return True


class SummaryPage(ScrollPage):
    def __init__(self):
        super().__init__()
        self.setTitle("About to run")
        self.browser = QTextBrowser()
        self.browser.setObjectName("CompletionCard")
        lay = QVBoxLayout(self.body)
        lay.addWidget(self.browser)

    def initializePage(self):
        w = self.wizard()
        action = w.action()
        env = w.run_env()
        rows = []
        if action == "install":
            rows.append("Primary display: {}".format(env.get("DF_ANSWER_PRIMARY_DISPLAY", "not asked (no xrandr)")))
            rows.append("Workspaces: {}".format(env.get("DF_ANSWER_WORKSPACES", "5")))
            rows.append("Layout: {}".format(LAYOUTS[int(env.get("DF_ANSWER_LAYOUT", "1")) - 1]))
            rows.append("Editor: {}".format(editor_options()[int(env.get("DF_ANSWER_EDITOR", "1")) - 1]))
            rows.append("Waybar: {}".format(WAYBAR_LABELS[int(env.get("DF_ANSWER_WAYBAR_LAYOUT", "1")) - 1]))
            rows.append("Idle suspend: {}".format("yes" if env.get("DF_ANSWER_SUSPEND") == "2" else "no"))
            rows.append("Lock screen see-through displays: {}".format(env.get("DF_ANSWER_XRAY", "none")))
            mode = env.get("DF_WALLPAPER_MODE", "gui")
            rows.append("Wallpaper-changer: {}".format({"gui": "its GUI installer", "cli": "terminal installer",
                                                        "skip": "skipped"}[mode]))
        else:
            rows.append("Config folders synced with rsync (nothing deleted).")
            rows.append("Wallpaper-changer scripts: {}".format("updated" if env.get("DF_ANSWER_UPDATE_WALLPAPERS") == "y"
                                                               else "left alone"))
        rows.append("Command: bash {}".format(INSTALLER if action == "install" else UPDATER))
        self.browser.setHtml("<ul>" + "".join("<li>{}</li>".format(html.escape(r)) for r in rows) + "</ul>")

    def isComplete(self):
        return True


class RunPage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Working")
        self.done = False
        self.runner = None
        self._log_lines = []

        lay = QVBoxLayout(self)
        lay.setSpacing(8)

        header = QHBoxLayout()
        self.status = label("Starting...", bold=True)
        self.toggle_log_btn = QPushButton("Show log")
        self.toggle_log_btn.setCheckable(True)
        self.toggle_log_btn.setVisible(False)
        self.toggle_log_btn.toggled.connect(self._on_toggle_log)
        header.addWidget(self.status, 1)
        header.addWidget(self.toggle_log_btn)
        lay.addLayout(header)

        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        lay.addWidget(self.bar)

        self.summary_card = QTextBrowser()
        self.summary_card.setObjectName("CompletionCard")
        self.summary_card.setVisible(False)
        lay.addWidget(self.summary_card, 1)

        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(mono)
        self.log.setMaximumBlockCount(5000)
        lay.addWidget(self.log, 1)

        self.liveline = QLabel()
        self.liveline.setFont(mono)
        self.liveline.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.liveline)

    def _on_toggle_log(self, checked: bool):
        self.log.setVisible(checked)
        self.summary_card.setVisible(not checked)
        self.toggle_log_btn.setText("Hide log" if checked else "Show log")

    def isComplete(self):
        return self.done

    def initializePage(self):
        w = self.wizard()
        self.done = False
        self._log_lines = []
        script = INSTALLER if w.action() == "install" else UPDATER
        env = dict(os.environ, TERM="xterm-256color", **w.run_env())

        self.log.clear()
        self.log.setVisible(True)
        self.summary_card.clear()
        self.summary_card.setVisible(False)
        self.toggle_log_btn.setChecked(False)
        self.toggle_log_btn.setVisible(False)
        self.liveline.clear()
        self.bar.setRange(0, 0)
        self.status.setText("Starting...")

        self.runner = PtyRunner(["bash", str(script)], env, str(REPO), self)
        self.runner.output.connect(self._output)
        self.runner.prompt.connect(self._prompt)
        self.runner.finished.connect(self._finished)
        self.runner.start()

    def _output(self, lines, live):
        for ln in lines:
            self._log_lines.append(ln)
            self.log.appendPlainText(ln)
        self.liveline.setText(live)
        m = re.search(r"(\d{1,3})%", live)
        if m:
            self.bar.setRange(0, 100)
            self.bar.setValue(min(100, int(m.group(1))))
        elif lines:
            self.bar.setRange(0, 0)
        text = (lines[-1] if lines else live).strip()
        if text and not re.search(r"[█░]", text):
            self.status.setText(text[:110])

    def _prompt(self, kind, text):
        if kind == "password":
            pw, ok = QInputDialog.getText(self, "Password needed", text, QLineEdit.EchoMode.Password)
            if not ok:
                self.runner.cancel()
                return
            self.runner.reply(pw, "password")
        elif kind == "yesno":
            default_yes = bool(re.search(r"\[Y/n\]", text))
            btns = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            r = QMessageBox.question(self, "The installer asks", text, btns,
                                     QMessageBox.StandardButton.Yes if default_yes else QMessageBox.StandardButton.No)
            self.runner.reply("y" if r == QMessageBox.StandardButton.Yes else "n", "yesno")
        else:
            ans, ok = QInputDialog.getText(self, "The installer asks", text)
            if not ok:
                self.runner.cancel()
                return
            self.runner.reply(ans, "text")

    def _finished(self, rc):
        self.done = True
        self.bar.setRange(0, 100)
        self.bar.setValue(100 if rc == 0 else self.bar.value())
        self.liveline.clear()

        if rc == 0:
            self.status.setText("Done.")
            self.toggle_log_btn.setVisible(True)
            self.summary_card.setHtml(self._summary())
            self.summary_card.setVisible(True)
            self.log.setVisible(False)
        else:
            self.status.setText("The installer exited with code {} - see the log.".format(rc))
            self.toggle_log_btn.setChecked(True)
            self.toggle_log_btn.setVisible(True)

    def _summary(self) -> str:
        cfg = html.escape(str(CONFIG_HOME))
        rows = [
            "<h3 style='margin: 0 0 6px 0;'>Dotfiles installed</h3>",
            "<p style='margin: 0 0 10px 0;'>Config folders were synced into <code>{}</code> and the support "
            "scripts were installed.</p>".format(cfg),
            "<p style='margin: 0 0 4px 0;'><b>Re-run this wizard any time</b></p>",
            "<p style='margin: 0;'><code>cd {} && python3 Install-GUI.py</code></p>".format(html.escape(str(REPO))),
            "<p style='margin: 8px 0 4px 0;'><b>Config-only updates</b></p>",
            "<p style='margin: 0;'><code>cd {} && python3 Install-GUI.py</code> then choose "
            "\"Update the config only\" (or <code>./Update.sh</code>).</p>".format(html.escape(str(REPO))),
        ]
        mode = self._finished_mode()
        if mode == "gui":
            rows.append("<p style='margin: 8px 0 4px 0;'><b>Wallpaper-changer</b></p>")
            rows.append("<p style='margin: 0;'>Its own GUI installer ran. Open it again with its "
                        "<code>Install-Linux-GUI.py</code>.</p>")
        elif mode == "cli":
            rows.append("<p style='margin: 8px 0 4px 0;'><b>Wallpaper-changer</b></p>")
            rows.append("<p style='margin: 0;'>Its terminal installer ran.</p>")
        else:
            rows.append("<p style='margin: 8px 0 4px 0;'><b>Wallpaper-changer</b></p>")
            rows.append("<p style='margin: 0;'>Skipped. Run it yourself later.</p>")
        return "".join(rows)

    def _finished_mode(self) -> str:
        for ln in self._log_lines:
            if "Wallpaper-changer step skipped" in ln:
                return "skip"
            if "graphical installer" in ln:
                return "gui"
            if "Install-Linux.sh" in ln:
                return "cli"
        return "skip"


class DotfilesWizard(QWizard):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("hypr-dotfiles installer")
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.setOption(QWizard.WizardOption.NoBackButtonOnLastPage, True)
        self.setStyleSheet(STYLESHEET)
        self.setMinimumSize(420, 320)
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(780, screen.width() - 40), min(600, screen.height() - 80))
        self.setPage(P_START, StartPage())
        self.setPage(P_STATE, StatePage())
        self.setPage(P_PREFS, PrefsPage())
        self.setPage(P_EXTRAS, ExtrasPage())
        self.setPage(P_SUMMARY, SummaryPage())
        self.setPage(P_RUN, RunPage())

    def action(self) -> str:
        return self.page(P_START).action()

    def run_env(self) -> dict:
        extras = self.page(P_EXTRAS).answers()
        env = {"DF_WALLPAPER_MODE": extras["WALLPAPER_MODE"]}
        if self.action() == "install":
            env.update({"DF_ANSWER_" + k: v for k, v in self.page(P_PREFS).answers().items()})
            env.update({"DF_ANSWER_" + k: v for k, v in extras.items()})
        else:
            env["DF_ANSWER_UPDATE_WALLPAPERS"] = "n" if extras["WALLPAPER_MODE"] == "skip" else "y"
        return env


def main():
    app = QApplication(sys.argv)
    wiz = DotfilesWizard()
    wiz.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
