"""
System service installation for the memsync daemon.

Supports:
  Linux   — systemd unit file at /etc/systemd/system/memsync.service
  Mac     — launchd plist at ~/Library/LaunchAgents/com.memsync.daemon.plist
  Windows — Task Scheduler ONLOGON task via schtasks

IMPORTANT: systemd install requires root (sudo memsync daemon install).
The default LLM backends are CLI tools (claude, gemini) signed in under a
user account, so the unit runs as the user who invoked sudo. Running as root
would hide those logins and every backend but Ollama would fail.
"""
from __future__ import annotations

import os
import platform
import subprocess
from pathlib import Path

SYSTEMD_UNIT = """\
[Unit]
Description=memsync daemon
After=network.target

[Service]
Type=simple
{user_line}ExecStart={memsync_bin} daemon start
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""

LAUNCHD_PLIST = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.memsync.daemon</string>
  <key>ProgramArguments</key>
  <array>
    <string>{memsync_bin}</string>
    <string>daemon</string>
    <string>start</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>{log_dir}/memsync-daemon.log</string>
  <key>StandardErrorPath</key>
  <string>{log_dir}/memsync-daemon.err</string>
</dict>
</plist>
"""


_WINDOWS_TASK_NAME = "memsync daemon"


def install_service() -> None:
    """Install the memsync daemon as a system service."""
    system = platform.system()
    memsync_bin = _find_memsync_bin()

    if system == "Linux":
        _install_systemd(memsync_bin)
    elif system == "Darwin":
        _install_launchd(memsync_bin)
    elif system == "Windows":
        _install_taskscheduler(memsync_bin)
    else:
        raise NotImplementedError(f"Service install not supported on {system}.")


def uninstall_service() -> None:
    """Remove the memsync daemon system service registration."""
    system = platform.system()
    if system == "Linux":
        _uninstall_systemd()
    elif system == "Darwin":
        _uninstall_launchd()
    elif system == "Windows":
        _uninstall_taskscheduler()
    else:
        raise NotImplementedError(f"Service uninstall not supported on {system}.")


def _install_systemd(memsync_bin: str) -> None:
    unit_path = Path("/etc/systemd/system/memsync.service")
    unit_content = render_systemd_unit(memsync_bin, os.environ.get("SUDO_USER", ""))
    unit_path.write_text(unit_content, encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "memsync"], check=True)
    subprocess.run(["systemctl", "start", "memsync"], check=True)
    print(f"Service installed: {unit_path}")
    if "User=" not in unit_content:
        print(
            "Warning: service runs as root, so it can't see your claude/gemini CLI logins.\n"
            "Add 'User=<you>' with: sudo systemctl edit memsync"
        )


def render_systemd_unit(memsync_bin: str, user: str) -> str:
    """Build the systemd unit, running as `user` when one is given."""
    user_line = f"User={user}\n" if user and user != "root" else ""
    return SYSTEMD_UNIT.format(memsync_bin=memsync_bin, user_line=user_line)


def _install_launchd(memsync_bin: str) -> None:
    log_dir = Path.home() / "Library" / "Logs" / "memsync"
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_dir.mkdir(parents=True, exist_ok=True)
    plist_path = plist_dir / "com.memsync.daemon.plist"
    plist_content = LAUNCHD_PLIST.format(memsync_bin=memsync_bin, log_dir=log_dir)
    plist_path.write_text(plist_content, encoding="utf-8")
    subprocess.run(["launchctl", "load", str(plist_path)], check=True)
    print(f"Service installed: {plist_path}")
    print(f"Logs: {log_dir}/memsync-daemon.log")


def _uninstall_systemd() -> None:
    subprocess.run(["systemctl", "stop", "memsync"], check=False)
    subprocess.run(["systemctl", "disable", "memsync"], check=False)
    unit_path = Path("/etc/systemd/system/memsync.service")
    if unit_path.exists():
        unit_path.unlink()
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    print("Service removed.")


def _uninstall_launchd() -> None:
    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.memsync.daemon.plist"
    if plist_path.exists():
        subprocess.run(["launchctl", "unload", str(plist_path)], check=False)
        plist_path.unlink()
    print("Service removed.")


_WINDOWS_RUN_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run"
_WINDOWS_RUN_VALUE = "memsync-daemon"


def _install_taskscheduler(memsync_bin: str) -> None:
    import winreg
    log_file = Path.home() / ".config" / "memsync" / "daemon.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    startup_cmd = f'"{memsync_bin}" daemon start --detach'
    key = winreg.OpenKey(  # noqa: S609
        winreg.HKEY_CURRENT_USER, _WINDOWS_RUN_KEY, 0, winreg.KEY_SET_VALUE
    )
    try:
        winreg.SetValueEx(key, _WINDOWS_RUN_VALUE, 0, winreg.REG_SZ, startup_cmd)
    finally:
        winreg.CloseKey(key)
    print(f"Registry startup entry added: HKCU\\...\\Run\\{_WINDOWS_RUN_VALUE}")
    print("Daemon will auto-start on every login.")
    print(f"Logs: {log_file}")


def _uninstall_taskscheduler() -> None:
    import winreg
    try:
        key = winreg.OpenKey(  # noqa: S609
            winreg.HKEY_CURRENT_USER, _WINDOWS_RUN_KEY, 0, winreg.KEY_SET_VALUE
        )
        try:
            winreg.DeleteValue(key, _WINDOWS_RUN_VALUE)
        finally:
            winreg.CloseKey(key)
        print(f"Registry startup entry removed: HKCU\\...\\Run\\{_WINDOWS_RUN_VALUE}")
    except FileNotFoundError:
        print("No registry startup entry found — nothing to remove.")


def _find_memsync_bin() -> str:
    import shutil

    bin_path = shutil.which("memsync")
    if not bin_path:
        raise FileNotFoundError(
            "memsync not found in PATH. Install with: pip install memsync[daemon]"
        )
    return bin_path
