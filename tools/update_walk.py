# update_walk.py OUT goes from HTPC Settings through every state of the update window, with a screenshot of each in OUT
# It runs on hidden KWin screens with a throwaway home and a fake updater, and needs KDE, xdotool and ImageMagick
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from gui_walk import SUITE, make_home

LOOKS = {"default": {}, "large": {"text_size": "Large"}, "largest-contrast": {"text_size": "Largest", "contrast": True}}
SIZES = {"default": (1920, 1080), "large": (1280, 800), "largest-contrast": (1920, 1080)}
# Each part of the walk runs apart from the others, so they run at the same time
PARTS = ("handoff", "current", "failed", "canceled")
# Stands in for htpc_suite.py --update-all, one line at a time as the real one prints them
FAKE = r"""
import os, sys, time
from pathlib import Path
from suite_common import INSTALLER_STARTED, PAST_SAFE_POINT, SHARE
case = os.environ["UPDATE_WALK"]
def say(text, wait=0.4):
    print(text, flush=True)
    time.sleep(wait)
say("Checking your programs for updates", 1.5)
if case == "current":
    say("Checking for a new version of HTPC Suite")
    say("HTPC Suite is up to date")
    sys.exit(0)
say("Updating RetroArch (1 of 9)")
say("RetroArch updated")
say("Skipped Cemu because the update changes a program that was installed before HTPC Suite. Update it from HTPC Suite on the desktop.")
if case == "failed":
    say("Couldn't update Patched Azahar: The download stopped before it finished, so the version already installed was kept")
    say("HTPC Suite is up to date")
    sys.exit(1)
for n in range(7):
    if os.path.exists(os.environ["HTPC_UPDATE_CANCEL"]):
        time.sleep(2)
        say("Stopped before the next part")
        sys.exit(0)
    say(f"Updating Sample program {n + 1} ({n + 3} of 9)")
    say(f"Sample program {n + 1} updated", 0.6)
say(PAST_SAFE_POINT)
(SHARE / "suite-update.result").unlink(missing_ok=True)
(SHARE / "suite-update.shown").unlink(missing_ok=True)
plan = SHARE / "suite-update-plan.json"
plan.write_text("{}")
log = SHARE / "suite-update.log"
log.write_text("")
say(f"Installing 4 changes to HTPC Suite. {INSTALLER_STARTED}")
if os.fork():
    sys.exit(0)
os.setsid()
for stream in (1, 2):
    os.dup2(os.open(os.devnull, os.O_WRONLY), stream)
for n, line in enumerate((
    "Updating HTPC Suite (v0.7.0-62-gf7386a0 to v0.7.0-66-gc0dd1de)",
    "Checking the programs HTPC Suite needs",
    "Copying files",
    "Copying L3 + R3 close and the game links",
    "Updating system files",
    "Updating the parts you use",
    "Restarting HTPC Suite",
    "Done. Your on and off choices were kept",
)):
    with log.open("a") as f:
        f.write(f"\033[1m==>\033[0m {line}\n")
    time.sleep(0.5)
# The restarted tray app takes the result at once, before the window can look
(SHARE / "suite-update.result").write_text("HTPC Suite updated\n")
os.replace(SHARE / "suite-update.result", SHARE / "suite-update.shown")
time.sleep(0.5)
plan.unlink()
"""
# A session bus of its own that starts no services, so no portals, wallets or notifications come up
BUS = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:tmpdir=/tmp</listen><auth>EXTERNAL</auth>
<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>
"""
# HTPC Settings with its check answered at once, as if updates were found, so Update now goes straight to the handoff
SETTINGS = """
import settings_tv
settings_tv.SuiteParts.update_everything = lambda self: self.install_updates()
settings_tv.SuiteParts.refresh = lambda self, *args, **kwargs: None
settings_tv.main()
"""


def tool(*args):
    return subprocess.run(args, capture_output=True, text=True).stdout.strip()


# Runs inside the hidden screen
class Walk:
    def __init__(self, out, look, part, suite):
        self.out, self.look, self.part, self.suite = out, look, part, suite
        self.shots, self.proc = [], None

    def window(self, name, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            found = tool("xdotool", "search", "--onlyvisible", "--name", name).split()
            if found:
                return found[-1]
            time.sleep(0.2)
        raise SystemExit(f"No window named {name} came up")

    def start(self, script, case):
        self.proc = subprocess.Popen([sys.executable, str(self.suite / script)], env=dict(os.environ, UPDATE_WALK=case), cwd=self.suite)

    def key(self, name, wait=0.5):
        tool("xdotool", "key", name)
        time.sleep(wait)

    def shoot(self, name, title="HTPC Suite"):
        path = self.out / f"{self.look}-{self.part}-{len(self.shots):02}-{name}.png"
        shot = subprocess.run(["import", "-silent", "-window", self.window(title), str(path)])
        self.shots.append({"file": path.name, "saved": shot.returncode == 0})

    # Waits for the result line the window writes to its log
    def until(self, text, seconds=60):
        log, end = Path.home() / ".local/share/htpc-suite/steam-update.log", time.monotonic() + seconds
        while time.monotonic() < end:
            if log.exists() and text in log.read_text():
                time.sleep(0.6)
                return
            time.sleep(0.2)
        raise SystemExit(f"The window never said: {text}")

    def closed(self, name):
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.shots.append({"check": f"{name} closed", "exit": self.proc.returncode})
        (Path.home() / ".local/share/htpc-suite/steam-update.log").unlink(missing_ok=True)

    def run(self):
        getattr(self, self.part)()
        (self.out / f"{self.look}-{self.part}.json").write_text(json.dumps(self.shots, indent=1))

    def handoff(self):
        self.start("walk_settings.py", "installs")
        window = self.window("HTPC Settings")
        time.sleep(2)
        tool("xdotool", "windowactivate", window)
        # Page Down moves through the pages as RB does, and Right enters the page at Update now
        for _ in range(12):
            self.key("Next", 0.25)
            if (self.suite / "page").exists() and (self.suite / "page").read_text() == "Updates":
                break
        self.key("Right")
        self.shoot("settings-updates-page", "HTPC Settings")
        self.key("Return", 0)
        window = self.window("Update HTPC Suite")
        self.shoot("checking")
        tool("xdotool", "windowactivate", window)
        self.until("Sample program 1 updated")
        self.shoot("working")
        self.key("Right")
        self.shoot("cancel-focused")
        self.key("Return")
        self.shoot("confirm")
        self.key("Return")
        self.until("Installing 4 changes")
        self.shoot("installing")
        self.until("Restarting HTPC Suite")
        self.shoot("installer-lines")
        self.until("HTPC Suite updated")
        self.shoot("finished")
        self.key("Right")
        self.key("Return")
        self.shoot("news", "What's new")
        for _ in range(6):
            self.key("Down", 0.1)
        self.shoot("news-scrolled", "What's new")
        self.key("Escape")
        self.closed("finished")

    def current(self):
        self.result("Everything is already up to date")

    def failed(self):
        self.result("Couldn't update Patched")

    def result(self, said):
        self.start("steam_update.py", self.part)
        tool("xdotool", "windowactivate", self.window("Update HTPC Suite"))
        self.until(said)
        time.sleep(1.5)
        self.shoot(self.part)
        self.key("Escape")
        self.closed(self.part)

    def canceled(self):
        self.start("steam_update.py", "installs")
        tool("xdotool", "windowactivate", self.window("Update HTPC Suite"))
        self.until("Sample program 1 updated")
        for name in ("Right", "Return", "Right", "Return"):
            self.key(name, 0.2)
        self.shoot("stopping")
        self.until("Update canceled")
        self.shoot("canceled")
        self.key("Escape")
        self.closed("canceled")


# The suite copied apart, with the fake updater, and an evdev that can't load so real controllers are never read
def copy_suite(home):
    suite = home / "suite"
    shutil.copytree(SUITE, suite, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    # HTPC Settings still imports names from htpc_suite.py, but running it only ever reaches the fake
    (suite / "fake_update.py").write_text(FAKE)
    real = (suite / "htpc_suite.py").read_text()
    (suite / "htpc_suite.py").write_text('if __name__ == "__main__":\n    import fake_update\n\n    raise SystemExit\n' + real)
    (suite / "evdev.py").write_text("raise ImportError\n")
    # Tells the walk which page is open
    page = "import pathlib\nopen_page = settings_tv.Shell.open_page\ndef told(self, index, animate=True):\n    open_page(self, index, animate)\n"
    page += '    pathlib.Path("page").write_text(self.tabs[index].text())\nsettings_tv.Shell.open_page = told\n'
    (suite / "walk_settings.py").write_text(SETTINGS.replace("settings_tv.main()", page + "settings_tv.main()"))
    return suite


# One part of the walk at one look, on a hidden screen of its own. Returns whether it reached its end
def walk(out, look, part):
    home = make_home()
    suite = copy_suite(home)
    share = home / ".local/share/htpc-suite"
    (share / "settings-tv.json").write_text(json.dumps(dict(LOOKS[look], sounds=False, reduce_motion=True)))
    (share / "steam-update.log").unlink(missing_ok=True)
    width, height = SIZES[look]
    env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), QT_QPA_PLATFORM="", PULSE_SERVER="unix:/nonexistent", PIPEWIRE_REMOTE="none")
    script = home / "walk.sh"
    script.write_text(
        f'#!/bin/bash\nexport QT_QPA_PLATFORM=xcb\nexec "{sys.executable}" "{Path(__file__).resolve()}" inside "{out}" {look} {part} "{suite}"\n'
    )
    script.chmod(0o755)
    (home / "bus.conf").write_text(BUS)
    # Lets xdotool press keys on this screen, which KWin otherwise asks about
    (home / ".config/kwinrc").write_text("[Xwayland]\nXwaylandEisNoPrompt=true\n")
    kwin = ["kwin_wayland", "--virtual", "--no-lockscreen", "--width", str(width), "--height", str(height), "--xwayland"]
    kwin += ["--socket", f"htpc-update-walk-{os.getpid()}-{look}-{part}", "--exit-with-session", str(script)]
    # Its own process group, so everything the hidden screen started stops with it
    with open(out / f"{look}-{part}.log", "w") as log:
        proc = subprocess.Popen(
            ["dbus-run-session", f"--config-file={home / 'bus.conf'}", "--", *kwin], env=env, stdout=log, stderr=log, start_new_session=True
        )
        try:
            proc.wait(70)
        except subprocess.TimeoutExpired:
            pass
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
    shutil.rmtree(home, ignore_errors=True)
    return (out / f"{look}-{part}.json").exists()


def main():
    if sys.argv[1] == "inside":
        Walk(Path(sys.argv[2]), sys.argv[3], sys.argv[4], Path(sys.argv[5])).run()
        return
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    jobs = [(look, part) for part in PARTS for look in LOOKS]
    # Half the cores at most, since each job draws its own screen
    with ThreadPoolExecutor(max(1, min(6, (os.cpu_count() or 2) // 2))) as pool:
        worked = list(pool.map(lambda job: walk(out, *job), jobs))
    failed = [f"{look}-{part}" for (look, part), ok in zip(jobs, worked) if not ok]
    if failed:
        sys.exit(f"The walk failed for {', '.join(failed)}, see their logs in {out}")
    print(out)


if __name__ == "__main__":
    main()
