"""Start the installed Kupasok app at macOS login."""

import os
import plistlib
import subprocess
from pathlib import Path

label = "dev.deksden.kupasok.bridge"
home = Path.home()
support = home / "Library" / "Application Support" / "Kupasok"
binary = home / "Applications" / "Купасок.app" / "Contents" / "MacOS" / "KupasokBridge"
config = support / "config.json"
domain = f"gui/{os.getuid()}"
agents = home / "Library" / "LaunchAgents"
destination = agents / (label + ".plist")

entry = {
    "Label": label,
    "ProgramArguments": [str(binary), "run"],
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "ProcessType": "Background",
    "ThrottleInterval": 60,
    "StandardOutPath": str(support / "bridge.out.log"),
    "StandardErrorPath": str(support / "bridge.err.log"),
}

if __name__ == "__main__":
    os.umask(0o077)
    if not binary.is_file() or not config.is_file():
        raise SystemExit("Build and configure the bridge before installing the LaunchAgent.")
    agents.mkdir(mode=0o700, parents=True, exist_ok=True)
    with destination.open("xb") as target:
        plistlib.dump(entry, target)
    try:
        subprocess.run(["/usr/bin/plutil", "-lint", str(destination)], check=True)
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(destination)], check=True)
    except subprocess.CalledProcessError:
        destination.unlink()
        raise
