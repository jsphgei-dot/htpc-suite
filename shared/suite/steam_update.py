# The full screen update window HTPC Settings opens, in the same look and worked with a controller, keyboard or mouse
# It runs htpc_suite.py --update-all, follows the installer after it, and never takes the focus back
import os
import queue
import re
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from suite_common import INSTALLER_STARTED, NO_WINDOW, PAST_SAFE_POINT, SHARE  # noqa: E402

HERE = Path(__file__).resolve().parent
LOG = SHARE / "steam-update.log"
SUITE_LOG = SHARE / "suite-update.log"
SUITE_RESULT = SHARE / "suite-update.result"
# The same result after the restarted tray app has shown it, and the file that is there until the update's guard is done
SUITE_SHOWN = SHARE / "suite-update.shown"
SUITE_PLAN = SHARE / "suite-update-plan.json"
# This window's request to stop. Only its own update is told the path, so the tray's updates can never see it
CANCEL_FILE = SHARE / "suite-update.cancel"
CANCELLED = "Update canceled. Anything already updated stays updated."
UP_TO_DATE = "Everything is already up to date"
UNKNOWN = "Couldn't tell how the update of HTPC Suite went. Open HTPC Suite on the desktop to check."
# The version numbers stay in the installer's own log
VERSIONS = "Updating HTPC Suite ("
STEP = re.compile(r"^Updating .+ \((\d+) of (\d+)\)$")
INSTALL_LIMIT = 15 * 60
CLOSE_AFTER = 20
# A failure stays up long enough to be read from the couch
FAILED_CLOSE_AFTER = 5 * 60
GOOD = ("Updates installed", UP_TO_DATE, "HTPC Suite updated", CANCELLED)
# Often enough that a controller press feels immediate
POLL_MS = 40
# XInput's button bits
PAD_UP = 0x0001
PAD_DOWN = 0x0002
PAD_LEFT = 0x0004
PAD_RIGHT = 0x0008
PAD_LB = 0x0100
PAD_RB = 0x0200
PAD_L3 = 0x0040
PAD_A = 0x1000
PAD_B = 0x2000
PAD_X = 0x4000
PAD_Y = 0x8000
# XInput keeps the triggers apart from the buttons, so they get bits past its own
PAD_LT = 0x10000
PAD_RT = 0x20000
# How far a trigger has to be pulled to count as a press, out of XInput's 255
TRIGGER_PULL = 128
# How far the left stick has to move to count as a press on the directional pad
STICK_PUSH = 16000
# The pad Steam Input makes on Linux repeats the real one, so reading both would count each press twice
STEAM_VIRTUAL_PAD = (0x28DE, 0x11FF)
# The colors and arrow the installer puts around its lines for a terminal
TERMINAL_MARKS = re.compile(r"\x1b\[[0-9;]*m")

# The on screen buttons in each phase. The first is highlighted, so a stray press never cancels or closes anything
ACTIONS = {
    "working": (("hide", "Use the PC"), ("cancel", "Cancel update")),
    "confirm": (("keep", "Keep updating"), ("stop", "Yes, cancel")),
    "stopping": (("hide", "Use the PC"),),
    "installing": (("hide", "Use the PC"), ("cancel", "Cancel update")),
    "retry": (("retry", "Try again"), ("close", "Close")),
    "done": (("close", "Close"),),
    "updated": (("close", "Close"), ("news", "What's new")),
    "news": (("close", "Close"),),
}
# Shown greyed out and skipped by the highlight, since the update is past its last safe place to stop
LOCKED = {"installing": {"cancel"}}
# What B and Esc do in each phase. An update is only ever moved aside, since closing it could stop it halfway
BACK = {
    "working": "hide",
    "confirm": "keep",
    "stopping": "hide",
    "installing": "hide",
    "retry": "close",
    "done": "close",
    "updated": "close",
    "news": "close",
}
# What the footer says B does
BACK_LABELS = {"hide": "Use the PC", "keep": "Back", "close": "Close"}
HINTS = {
    "working": "The update keeps running while you use the PC.",
    "confirm": "Canceling stops after the current step, so nothing is left half installed.",
    "stopping": "The update stops after the current step. You can use the PC meanwhile.",
    "installing": "The final install can't be stopped safely, so Cancel is off. You can use the PC meanwhile.",
    "news": "Up and down to scroll.",
}


def close_delay(text):
    return FAILED_CLOSE_AFTER if update_failed(text) else CLOSE_AFTER


# The installer can put notes above its last line, so a good result is judged by that line and by no part having failed
def update_failed(text):
    lines = text.splitlines()
    return not lines or not lines[-1].startswith(GOOD) or any(l.startswith("Couldn't") for l in lines)


def result_heading(text):
    if update_failed(text):
        return "Update failed"
    if text == UP_TO_DATE:
        return "You're up to date"
    return "Update canceled" if text.startswith(CANCELLED) else "Update finished"


# The time moves every second, so a long quiet step doesn't look frozen
def activity_text(seconds):
    whole = int(seconds)
    return f"Working for {whole // 60}:{whole % 60:02d}"


def plain_line(text):
    return TERMINAL_MARKS.sub("", text).strip().removeprefix("==> ")


# Which on screen button is highlighted
class Menu:
    def __init__(self):
        self.keys = []
        self.index = 0

    def show(self, phase):
        self.keys = [key for key, _label in ACTIONS[phase] if key not in LOCKED.get(phase, ())]
        self.index = 0

    def move(self, step):
        self.index = max(0, min(len(self.keys) - 1, self.index + step))

    def current(self):
        return self.keys[self.index]


# Reads the controllers through XInput on Windows and evdev on Linux, so the window can be used from the couch with no keyboard
class PadButtons:
    def __init__(self):
        self.buttons = {}
        self.devices = []
        self.axes = {}
        try:
            import ctypes

            self.xinput = ctypes.windll.xinput1_4
            # Unsigned, since a signed byte can't be turned back into bytes when Y or R3 is held
            self.state = (ctypes.c_ubyte * 16)()
        except (AttributeError, OSError):
            self.xinput = None
            self.open_evdev()
        self.newly()

    def open_evdev(self):
        try:
            import evdev
        except ImportError:
            return
        self.evdev = evdev
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue
            steams = (dev.info.vendor, dev.info.product) == STEAM_VIRTUAL_PAD
            if not steams and evdev.ecodes.BTN_SOUTH in dev.capabilities().get(evdev.ecodes.EV_KEY, []):
                self.devices.append(dev)
            else:
                dev.close()

    def slots(self):
        return range(4) if self.xinput else range(len(self.devices))

    # The same bits as XInput from what an evdev pad holds right now
    def read_evdev(self, dev):
        e = self.evdev.ecodes
        # What a pad has doesn't change, so its axes are looked up once instead of on every poll
        abs_codes = self.axes.setdefault(id(dev), dict(dev.capabilities().get(e.EV_ABS, [])))
        try:
            keys = set(dev.active_keys())
            x = dev.absinfo(e.ABS_HAT0X).value if e.ABS_HAT0X in abs_codes else 0
            y = dev.absinfo(e.ABS_HAT0Y).value if e.ABS_HAT0Y in abs_codes else 0
            x = x or self.stick_side(dev.absinfo(e.ABS_X) if e.ABS_X in abs_codes else None)
            y = y or self.stick_side(dev.absinfo(e.ABS_Y) if e.ABS_Y in abs_codes else None)
            pulls = [self.pulled(dev.absinfo(code)) if code in abs_codes else False for code in (e.ABS_Z, e.ABS_RZ)]
        except OSError:
            return None
        held = (PAD_A if e.BTN_SOUTH in keys else 0) | (PAD_B if e.BTN_EAST in keys else 0)
        held |= (PAD_X if e.BTN_X in keys else 0) | (PAD_Y if e.BTN_Y in keys else 0) | (PAD_L3 if e.BTN_THUMBL in keys else 0)
        held |= (PAD_LB if e.BTN_TL in keys else 0) | (PAD_RB if e.BTN_TR in keys else 0)
        held |= (PAD_LT if pulls[0] or e.BTN_TL2 in keys else 0) | (PAD_RT if pulls[1] or e.BTN_TR2 in keys else 0)
        held |= (PAD_UP if y < 0 else 0) | (PAD_DOWN if y > 0 else 0)
        return held | (PAD_LEFT if x < 0 else 0) | (PAD_RIGHT if x > 0 else 0)

    # Whether an analog trigger is pulled past half way
    @staticmethod
    def pulled(trigger):
        return trigger.max > trigger.min and trigger.value - trigger.min > (trigger.max - trigger.min) / 2

    # Which way a stick is pushed past half way, as -1, 0 or 1
    @staticmethod
    def stick_side(stick):
        if not stick or stick.max <= stick.min:
            return 0
        middle, half = (stick.max + stick.min) / 2, (stick.max - stick.min) / 2
        return -1 if stick.value - middle < -half / 2 else 1 if stick.value - middle > half / 2 else 0

    # The buttons held, with the left stick counted as the left and right of the directional pad
    def read(self, n):
        if not self.xinput:
            return self.read_evdev(self.devices[n])
        if self.xinput.XInputGetState(n, self.state) != 0:
            return None
        held = int.from_bytes(bytes(self.state[4:6]), "little")
        held |= (PAD_LT if self.state[6] > TRIGGER_PULL else 0) | (PAD_RT if self.state[7] > TRIGGER_PULL else 0)
        stick = int.from_bytes(bytes(self.state[8:10]), "little", signed=True)
        # XInput's stick Y grows upward
        rise = int.from_bytes(bytes(self.state[10:12]), "little", signed=True)
        held |= (PAD_UP if rise > STICK_PUSH else 0) | (PAD_DOWN if rise < -STICK_PUSH else 0)
        return held | (PAD_LEFT if stick < -STICK_PUSH else 0) | (PAD_RIGHT if stick > STICK_PUSH else 0)

    # The buttons that went down since the last look. A pad seen for the first time only sets its starting state
    def newly(self):
        hit = 0
        for n in self.slots():
            now = self.read(n)
            if now is None:
                self.buttons.pop(n, None)
                continue
            if n in self.buttons:
                hit |= now & ~self.buttons[n]
            self.buttons[n] = now
        return hit

    def pressed(self):
        return bool(self.newly())


def write_log(text):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def clear_cancel():
    try:
        CANCEL_FILE.unlink(missing_ok=True)
    except OSError:
        pass


# The last line the update printed that says how it went, for the big line at the end
def summary(code, lines, result=None, cancelled=False):
    problems = [l for l in lines if l.startswith("Couldn't")]
    if cancelled:
        return "\n".join(problems + [CANCELLED])
    # A part that failed before the installer ran still failed, even when the installer then says it updated
    if result:
        return "\n".join(problems + [result]) if code != 0 and problems else result
    if code != 0:
        return "\n".join(problems) if problems else "The update didn't finish. Try Update now from HTPC Suite on the desktop."
    skipped = ", and some need the desktop (see above)" if any(l.startswith("Skipped") for l in lines) else ""
    # Each part suite_core.update installs prints "<name> updated"; with none, nothing changed
    if not any(l.endswith(" updated") for l in lines):
        return UP_TO_DATE + skipped.replace(", and some", ". Some updates")
    return "Updates installed" + skipped


def run_update(out):
    clear_cancel()
    cmd = [sys.executable, str(HERE / "htpc_suite.py"), "--update-all", *(a for a in sys.argv[1:] if a == "--confirmed")]
    # Unbuffered, or a piped child holds its lines back and the window can't show progress or the last safe point
    env = {**os.environ, "HTPC_UPDATE_CANCEL": str(CANCEL_FILE), "HTPC_UPDATE_STEPS": "1", "PYTHONUNBUFFERED": "1"}
    # Steam preloads its overlay into what a shortcut starts and the installer and tray app have no use for it
    env.pop("LD_PRELOAD", None)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **NO_WINDOW,
    )
    lines = []
    for line in proc.stdout:
        line = plain_line(line)
        if line:
            lines.append(line)
            out.put(("line", line))
    code = proc.wait()
    result = None
    installing = any(INSTALLER_STARTED in l for l in lines)
    if installing:
        # The checkouts have moved on by now, so a second run would find nothing to do and wrongly say all is up to date
        out.put(("installer", ""))
        result = follow_installer(out)
    # A request that came after the last safe point didn't cancel anything
    cancelled = CANCEL_FILE.exists() and not any(PAST_SAFE_POINT in l for l in lines)
    clear_cancel()
    out.put(("done", summary(code, lines, result, cancelled)))


def read_result():
    for path in (SUITE_RESULT, SUITE_SHOWN):
        try:
            text = path.read_text(encoding="utf-8-sig").strip()
        except OSError:
            continue
        if text:
            return text
    return None


# Passes on the installer's log until its guard is done, which also covers going back to the previous version
def follow_installer(out):
    pos, end = 0, time.monotonic() + INSTALL_LIMIT
    while True:
        running = SUITE_PLAN.exists() and time.monotonic() < end
        try:
            with open(SUITE_LOG, encoding="utf-8", errors="replace") as f:
                f.seek(pos)
                new = f.read()
                pos = f.tell()
        except OSError:
            new = ""
        for line in map(plain_line, new.splitlines()):
            if line and not line.startswith(VERSIONS):
                out.put(("line", line))
        if not running:
            return read_result() or UNKNOWN
        time.sleep(0.25)


# HTPC Settings imports this file for its controller reading, so the window's own imports wait until it's made
def make_window(app):
    from PySide6.QtCore import QEvent, Qt, QTimer
    from PySide6.QtWidgets import QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar, QPushButton, QTextBrowser, QVBoxLayout, QWidget

    import settings_tv
    import suite_gui

    look = settings_tv.Look(app)
    out = queue.Queue()
    pads = PadButtons()
    menu = Menu()
    buttons = []
    state = {"phase": "working", "at": None, "started": time.monotonic(), "done": False, "installer": False}
    keys = {
        Qt.Key.Key_Left: lambda: step(-1),
        Qt.Key.Key_Right: lambda: step(1),
        Qt.Key.Key_Return: lambda: select(),
        Qt.Key.Key_Enter: lambda: select(),
        Qt.Key.Key_Space: lambda: select(),
        Qt.Key.Key_Escape: lambda: back(),
        Qt.Key.Key_Up: lambda: scroll_by(-120),
        Qt.Key.Key_Down: lambda: scroll_by(120),
    }

    class Window(QWidget):
        # Closing the window during an update only moves it aside, the same as B
        def closeEvent(self, event):
            if not state["done"]:
                event.ignore()
                back()
                return
            timer.stop()
            clear_cancel()
            event.accept()
            app.quit()

        # The buttons send their keys here first. A key still held from HTPC Settings repeats, which must not select
        def eventFilter(self, _obj, event):
            if event.type() != QEvent.Type.KeyPress or event.key() not in keys:
                return False
            if not event.isAutoRepeat() or event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                keys[event.key()]()
            return True

    root = Window()
    root.setObjectName("shell")
    root.updates = out
    root.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
    root.setWindowTitle("Update HTPC Suite")
    root.setWindowIcon(suite_gui.app_icon())

    def label(name, text=""):
        widget = QLabel(text)
        widget.setObjectName(name)
        widget.setTextFormat(Qt.TextFormat.PlainText)
        widget.setWordWrap(True)
        return widget

    heading = label("heading", "Updating HTPC Suite")
    status = label("status", "Checking for updates...")
    activity = label("notice", activity_text(0))
    progress = QProgressBar()
    progress.setTextVisible(False)
    progress.setAccessibleName("Update progress")
    news = QTextBrowser()
    news.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    news.document().setDocumentMargin(round(14 * look.scale))
    news.hide()
    body = QPlainTextEdit()
    body.setReadOnly(True)
    body.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    body.setAccessibleName("Update steps")
    body.document().setDocumentMargin(round(14 * look.scale))
    # Keeps the newest line in view, also when a longer hint makes the box shorter
    scroll = body.verticalScrollBar()
    scroll.rangeChanged.connect(lambda _low, high: scroll.setValue(high))
    bar = QHBoxLayout()
    bar.addStretch()
    content = QVBoxLayout()
    content.setContentsMargins(60, 0, 60, 14)
    content.setSpacing(12)
    content.addWidget(heading)
    content.addWidget(status)
    content.addWidget(activity)
    content.addWidget(progress)
    content.addWidget(body, 1)
    content.addWidget(news, 1)
    content.addLayout(bar)
    footer = QWidget()
    footer.setObjectName("footer")
    foot = QHBoxLayout(footer)
    foot.setContentsMargins(40, 14, 40, 14)
    hint, controls = label("help"), QLabel()
    controls.setObjectName("hints")
    foot.addWidget(hint, 1)
    foot.addSpacing(30)
    foot.addWidget(controls)
    layout = QVBoxLayout(root)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    layout.addLayout(content, 1)
    layout.addWidget(footer)
    ring = settings_tv.FocusRing(root, look)

    # A bar that moves while the number of steps isn't known, or an empty one with reduced motion
    def show_progress(done=0, total=0):
        if total == 0 and look.prefs["reduce_motion"]:
            total = 1
        progress.setRange(0, total)
        progress.setValue(done)

    def scroll_by(amount):
        shown = (news if state["phase"] == "news" else body).verticalScrollBar()
        shown.setValue(shown.value() + round(amount * look.scale))

    def paint(animate=True):
        buttons[menu.index].setFocus(Qt.FocusReason.TabFocusReason)
        ring.follow(buttons[menu.index], animate)

    def show(phase):
        state["phase"] = phase
        menu.show(phase)
        old = [bar.itemAt(n).widget() for n in range(1, bar.count())]
        buttons.clear()
        for key, text in ACTIONS[phase]:
            button = QPushButton(text)
            bar.addWidget(button)
            if key in LOCKED.get(phase, ()):
                button.setEnabled(False)
                continue
            button.installEventFilter(root)
            button.clicked.connect(lambda _checked=False, k=key: act(k))
            buttons.append(button)
            # Only a button on screen can take the focus
            if root.isVisible():
                button.show()
        if phase in HINTS:
            hint.setText(HINTS[phase])
        controls.setText(f"Ⓐ  Select      Ⓑ  {BACK_LABELS[BACK[phase]]}")
        controls.setAccessibleName(f"A selects, and B does this: {BACK_LABELS[BACK[phase]]}")
        paint(animate=False)
        for button in old:
            bar.removeWidget(button)
            button.hide()
            button.deleteLater()

    def begin():
        threading.Thread(target=lambda: guard(run_update, out), daemon=True).start()

    def act(key):
        if key == "hide":
            root.setWindowState(root.windowState() | Qt.WindowState.WindowMinimized)
        elif key == "cancel":
            show("confirm")
        elif key == "keep":
            show("working")
        elif key == "stop":
            try:
                CANCEL_FILE.touch()
            except OSError as e:
                body.appendPlainText(f"Couldn't cancel: {e}")
                return show("working")
            status.setText("Stopping after the current step...")
            write_log("cancel requested")
            show("stopping")
        elif key == "retry":
            state.update(at=None, done=False, started=time.monotonic(), installer=False)
            heading.setText("Updating HTPC Suite")
            status.setText("Trying again...")
            root.setWindowTitle("Update HTPC Suite")
            activity.show()
            show_progress()
            progress.show()
            body.appendPlainText("Trying again")
            show("working")
            begin()
        elif key == "news":
            state["at"] = None
            heading.setText("What's new")
            root.setWindowTitle("What's new")
            news.setMarkdown(suite_gui.Changelog.FILE.read_text(encoding="utf-8").partition("\n")[2])
            for widget in (status, body):
                widget.hide()
            news.show()
            show("news")
        elif key == "close":
            root.close()

    def select():
        look.sounds.play("select")
        act(menu.current())

    def back():
        look.sounds.play("back")
        act(BACK[state["phase"]])

    def step(amount):
        before = menu.index
        menu.move(amount)
        look.sounds.play("edge" if menu.index == before else "move")
        paint()

    def finish(text):
        failed = update_failed(text)
        state.update(at=time.monotonic() + close_delay(text), done=True)
        heading.setText(result_heading(text))
        status.setText(text)
        activity.hide()
        progress.hide()
        if state["installer"]:
            show("done" if failed or text.startswith(CANCELLED) else "updated")
        else:
            show("retry" if failed else "done")

    def pump():
        while not out.empty():
            kind, text = out.get()
            if kind == "installer":
                if not state["installer"]:
                    state["installer"] = True
                    show("installing")
                continue
            write_log(text)
            if kind == "line":
                body.appendPlainText(text)
                if PAST_SAFE_POINT in text and not state["installer"]:
                    state["installer"] = True
                    show("installing")
                step_line = STEP.match(text)
                if step_line:
                    show_progress(int(step_line[1]) - 1, int(step_line[2]))
                elif not text.endswith(" updated"):
                    show_progress()
                if state["phase"] != "stopping":
                    status.setText(textwrap.shorten(text, 90, placeholder="..."))
            else:
                finish(text)
        if state["at"]:
            left = int(state["at"] - time.monotonic())
            if left <= 0:
                root.close()
                return
            hint.setText(f"This window closes by itself in {left} s.")
            root.setWindowTitle(f"Update HTPC Suite (closes in {left}s)")
        elif not state["done"]:
            activity.setText(activity_text(time.monotonic() - state["started"]))
        hit = pads.newly()
        # Only while this window is in use, so a button pressed in another program does nothing here
        if root.isActiveWindow():
            if hit & PAD_LEFT:
                step(-1)
            if hit & PAD_RIGHT:
                step(1)
            held = 0
            for pressed in pads.buttons.values():
                held |= pressed
            if held & (PAD_UP | PAD_DOWN):
                scroll_by(-24 if held & PAD_UP else 24)
            if hit & PAD_A:
                select()
            elif hit & PAD_B:
                back()

    show_progress()
    timer = QTimer(root)
    timer.timeout.connect(pump)
    show("working")
    begin()
    timer.start(POLL_MS)
    return root


def main():
    from PySide6.QtWidgets import QApplication

    write_log("started from Steam")
    app = QApplication(sys.argv)
    app.setDesktopFileName("htpc-suite")
    root = make_window(app)
    # Not kept on top and never brought to the front again, so Alt+Tab and other windows work the whole time
    root.showFullScreen()
    if os.name == "nt":
        import screens

        screens.bring_to_front(int(root.winId()))
    return app.exec()


def guard(fn, out):
    try:
        fn(out)
    except Exception as e:  # noqa: BLE001 the window has to end with a result, whatever happened
        out.put(("done", f"The update failed: {e}"))


if __name__ == "__main__":
    os.chdir(HERE)
    sys.exit(main())
