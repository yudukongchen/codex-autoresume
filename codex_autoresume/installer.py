"""OS-native unattended runners (per-user, no administrator required).

Windows:  Task Scheduler job at logon, running pythonw.exe (windowless)
macOS:    LaunchAgent plist + launchctl
Linux:    systemd user unit
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

TASK_NAME = "codex-autoresume"
PLIST_ID = "com.codex-autoresume"


def _pythonw() -> str:
    """pythonw.exe next to the current interpreter when available."""
    exe = Path(sys.executable)
    if os.name == "nt":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def _repo_root() -> str | None:
    """Checkout root when running from a source tree (not site-packages)."""
    here = Path(__file__).resolve().parent
    root = here.parent
    if (root / "pyproject.toml").exists() and here.name == "codex_autoresume":
        return str(root)
    return None


def _daemon_cmd(state_dir: str | None = None) -> list[str]:
    """Argument list for the runner.

    From a source checkout the runner must import the package from the repo
    without relying on the working directory (Task Scheduler starts in the
    profile dir). A ``python -c`` bootstrap keeps it a SINGLE process so
    that `schtasks /End` / service stop kills the actual daemon instead of
    leaving an orphan behind a ``cmd`` wrapper. Installed via pip, the
    console script is self-contained.
    """
    root = _repo_root()
    if root is None:
        argv = ["codex-autoresume", "daemon"]
    else:
        code = ("import sys; sys.path.insert(0, %r); "
                "from codex_autoresume.cli import main; "
                "sys.argv = ['codex-autoresume', 'daemon']; "
                "raise SystemExit(main())") % root
        argv = [_pythonw(), "-c", code]
    env = os.environ.get("CODEX_AUTORESUME_HOME")
    if state_dir:
        argv += ["--state-dir", state_dir]
    elif env:
        argv += ["--state-dir", env]
    return argv


def _runner_command(argv: list[str]) -> str:
    return _quote(argv)


def _quote(argv: list[str]) -> str:
    if os.name == "nt":
        return " ".join('"%s"' % a for a in argv)
    return " ".join(argv.replace('"', '\\"') if " " in a else a for a in argv)


# `schtasks /Create` gives ONLOGON tasks the default three-day execution
# cap. The daemon is meant to run until logoff, so installs register the
# task with an explicit unlimited setting; the repair below stays for tasks
# created by older installers.
_CREATE_TASK_PS = (
    "$ErrorActionPreference='Stop';"
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "try {"
    "$u=[Security.Principal.WindowsIdentity]::GetCurrent().Name;"
    "$a=New-ScheduledTaskAction -Execute %s -Argument %s;"
    "$t=New-ScheduledTaskTrigger -AtLogOn -User $u;"
    "$p=New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive "
    "-RunLevel Limited;"
    "$s=New-ScheduledTaskSettingsSet "
    "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) "
    "-ExecutionTimeLimit ([TimeSpan]::Zero) "
    "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
    "-StartWhenAvailable -MultipleInstances IgnoreNew;"
    "Register-ScheduledTask -TaskName '%s' -Action $a -Trigger $t "
    "-Principal $p -Settings $s -Force | Out-Null;"
    "$now=(Get-ScheduledTask -TaskName '%s' -ErrorAction Stop)"
    ".Settings.ExecutionTimeLimit;"
    "if ($now -eq 'PT0S' -or -not $now) {'OK'} "
    "else {'FAIL: registered cap ' + $now}"
    "} catch {'FAIL: ' + $_.Exception.Message}"
)
_TASK_LIMIT_PS = (
    "$ErrorActionPreference='Stop';"
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "try {$t=Get-ScheduledTask -TaskName '%s' -ErrorAction Stop}"
    "catch {if ($_.FullyQualifiedErrorId -like '*NotFound*') "
    "{'ABSENT'; exit 0}; 'FAIL: ' + $_.Exception.Message; exit 0};"
    "$cur=$t.Settings.ExecutionTimeLimit;"
    "if ($cur -eq 'PT0S' -or -not $cur) {'OK'; exit 0};"
    "try {"
    "$s=New-ScheduledTaskSettingsSet "
    "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) "
    "-ExecutionTimeLimit ([TimeSpan]::Zero) "
    "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
    "-StartWhenAvailable -MultipleInstances IgnoreNew;"
    "Set-ScheduledTask -TaskName '%s' -Settings $s -ErrorAction Stop | Out-Null"
    "} catch {'FAIL: ' + $_.Exception.Message; exit 0};"
    "try {$now=(Get-ScheduledTask -TaskName '%s').Settings.ExecutionTimeLimit}"
    "catch {'FAIL: ' + $_.Exception.Message; exit 0};"
    "if ($now -eq 'PT0S' -or -not $now) {'FIXED: was ' + $cur} "
    "else {'FAIL: cap is ' + $now}"
)
_TASK_LIMIT_READ_PS = (
    "try {(Get-ScheduledTask -TaskName '%s' -ErrorAction Stop)"
    ".Settings.ExecutionTimeLimit} catch {'ABSENT'}"
)


def _powershell(script: str, timeout: float = 30.0):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive",
         "-WindowStyle", "Hidden", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=flags)


def _last_line(stdout: str | None) -> str:
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _one_line(text: str | None, limit: int = 300) -> str:
    return " ".join((text or "").split())[:limit]


def _ps_quote(value: str | Path) -> str:
    return "'%s'" % str(value).replace("'", "''")


def _result_detail(result) -> str:
    return _one_line(_last_line(result.stdout) or _last_line(result.stderr))


def _register_task_unlimited_nt(pythonw: str, launcher: str | Path
                                ) -> tuple[bool, str]:
    """Register the logon task without an execution limit.

    Works without elevation for per-user tasks; older admin-owned tasks may
    still be denied, in which case the caller falls back to the Startup
    shortcut. The detail is surfaced so a failure is never silent.
    """
    script = _CREATE_TASK_PS % (
        _ps_quote(pythonw),
        _ps_quote('"%s"' % launcher),
        TASK_NAME, TASK_NAME,
    )
    try:
        r = _powershell(script)
    except (OSError, subprocess.SubprocessError) as e:
        return False, _one_line("powershell failed: %s" % e)
    token = _last_line(r.stdout)
    if token == "OK":
        return True, ""
    return False, _result_detail(r) or "no output from powershell"


def _ensure_task_unlimited_nt_detail() -> tuple[bool | None, str]:
    try:
        r = _powershell(_TASK_LIMIT_PS % (TASK_NAME, TASK_NAME, TASK_NAME))
    except (OSError, subprocess.SubprocessError) as e:
        return False, _one_line("powershell failed: %s" % e)
    token = _last_line(r.stdout)
    if token == "OK":
        return True, ""
    if token.startswith("FIXED"):
        return True, token.split(":", 1)[1].strip()
    if token == "ABSENT":
        return None, "no logon task"
    return False, _result_detail(r) or "no output from powershell"


def _ensure_task_unlimited_nt() -> bool | None:
    return _ensure_task_unlimited_nt_detail()[0]


def ensure_task_unlimited() -> bool | None:
    """Clear the logon task's 72h cap; None when the task is not installed."""
    if os.name != "nt":
        return None
    return _ensure_task_unlimited_nt()


def _task_time_limit_nt() -> str | None:
    try:
        r = _powershell(_TASK_LIMIT_READ_PS % TASK_NAME, timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        return None
    value = _last_line(r.stdout)
    return None if not value or value == "ABSENT" else value


def task_time_limit() -> str | None:
    """ExecutionTimeLimit of the logon task (e.g. ``PT72H``), or None."""
    if os.name != "nt":
        return None
    return _task_time_limit_nt()


def repair_runner_limit_detail(state_dir: str) -> tuple[bool | None, str]:
    """Best-effort cap repair for the canonical instance, with a reason."""
    from .config import default_state_dir
    try:
        canonical = (os.path.abspath(state_dir)
                     == os.path.abspath(default_state_dir()))
    except OSError as e:
        return None, _one_line("state dir check failed: %s" % e)
    if not canonical:
        return None, "not the canonical instance"
    return _ensure_task_unlimited_nt_detail()


def repair_runner_limit(state_dir: str) -> bool | None:
    """Best-effort cap repair for the canonical instance only."""
    return repair_runner_limit_detail(state_dir)[0]


def install(state_dir: str | None = None) -> str:
    system = platform.system()
    if system == "Windows":
        return _install_windows(state_dir)
    if system == "Darwin":
        return _install_macos(state_dir)
    return _install_linux(state_dir)


def uninstall() -> str:
    system = platform.system()
    if system == "Windows":
        subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
                       capture_output=True, text=True)
        lnk = _startup_lnk_path()
        if lnk.exists():
            try:
                lnk.unlink()
            except OSError:
                pass
        return "scheduled task %s (and Startup shortcut) removed" % TASK_NAME
    if system == "Darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / (PLIST_ID + ".plist")
        subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
        if plist.exists():
            plist.unlink()
        return "LaunchAgent removed"
    subprocess.run(["systemctl", "--user", "disable", "--now", TASK_NAME],
                   capture_output=True)
    unit = Path.home() / ".config" / "systemd" / "user" / (TASK_NAME + ".service")
    if unit.exists():
        unit.unlink()
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    return "systemd user unit removed"


def status() -> str:
    system = platform.system()
    if system == "Windows":
        out = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if out.returncode == 0:
            return "installed (logon task)"
        if _startup_lnk_path().exists():
            return "installed (startup shortcut)"
        return "not installed"
    if system == "Darwin":
        out = subprocess.run(["launchctl", "list", PLIST_ID],
                             capture_output=True, text=True)
        return "installed" if out.returncode == 0 else "not installed"
    out = subprocess.run(["systemctl", "--user", "is-enabled", TASK_NAME],
                         capture_output=True, text=True)
    return "installed" if out.returncode == 0 else "not installed"


# ------------------------------------------------------------------ windows

def _launcher_path(state_dir: str) -> Path:
    """Tiny bootstrap script in the state dir.

    Task Scheduler's /TR argument is capped at 261 characters; pointing the
    task at this file keeps the command short while still importing the
    package from the source checkout.
    """
    return Path(state_dir) / "daemon_launcher.py"


def _write_launcher(state_dir: str) -> Path:
    root = _repo_root()
    launcher = _launcher_path(state_dir)
    argv_extra = ""
    if os.path.abspath(state_dir) != os.path.abspath(
            os.path.join(os.path.expanduser("~"), ".codex-autoresume")):
        argv_extra = "\nsys.argv += ['--state-dir', %r]" % state_dir
    if root is None:
        body = ("from codex_autoresume.cli import main\n"
                "import sys\n"
                "sys.argv = ['codex-autoresume', 'daemon']\n"
                "%s\n"
                "raise SystemExit(main())\n" % argv_extra)
    else:
        body = ("import sys\n"
                "sys.path.insert(0, %r)\n"
                "from codex_autoresume.cli import main\n"
                "sys.argv = ['codex-autoresume', 'daemon']\n"
                "%s\n"
                "raise SystemExit(main())\n" % (root, argv_extra))
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(body, encoding="utf-8")
    return launcher


def _startup_lnk_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    return (Path(base) / "Microsoft" / "Windows" / "Start Menu"
            / "Programs" / "Startup" / (TASK_NAME + ".lnk"))


def _create_startup_shortcut(target: str, args: str) -> bool:
    """Per-user Startup-folder shortcut (works without administrator)."""
    lnk = _startup_lnk_path()
    try:
        lnk.parent.mkdir(parents=True, exist_ok=True)
        ps = ("$s=(New-Object -ComObject WScript.Shell)"
              ".CreateShortcut('%s');$s.TargetPath='%s';"
              "$s.Arguments='%s';$s.WorkingDirectory='%s';"
              "$s.WindowStyle=7;$s.Save()" % (
                  str(lnk).replace("'", "''"),
                  target.replace("'", "''"),
                  args.replace("'", "''"),
                  str(lnk.parent).replace("'", "''")))
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=60)
        return r.returncode == 0 and lnk.exists()
    except Exception:
        return False


def _start_detached(argv: list[str]) -> None:
    flags = 0x00000008 | 0x08000000      # DETACHED_PROCESS | NO_WINDOW
    subprocess.Popen(argv, creationflags=flags, close_fds=True,
                     cwd=str(Path.home()))


def _remove_startup_shortcut() -> None:
    lnk = _startup_lnk_path()
    if not lnk.exists():
        return
    try:
        lnk.unlink()
    except OSError:
        pass


def _install_windows(state_dir: str | None) -> str:
    sd = state_dir or os.path.join(os.path.expanduser("~"),
                                   ".codex-autoresume")
    launcher = _write_launcher(sd)
    py = _pythonw()
    cmd = '"%s" "%s"' % (py, launcher)
    registered, detail = _register_task_unlimited_nt(py, launcher)
    if registered:
        _remove_startup_shortcut()
        subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME],
                       capture_output=True)
        return ("scheduled task '%s' created at logon with no execution "
                "limit and started now (runs: %s)" % (TASK_NAME, cmd))
    # Older Windows builds lock an admin-owned task down; fall back to the
    # legacy schtasks creation, then to a per-user Startup shortcut when the
    # default 72h cap cannot be lifted.
    create = ["schtasks", "/Create", "/TN", TASK_NAME, "/TR", cmd,
              "/SC", "ONLOGON", "/F"]
    out = subprocess.run(
        create,
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode == 0:
        if ensure_task_unlimited() is True:
            subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME],
                           capture_output=True)
            return ("scheduled task '%s' created at logon, 72h execution "
                    "cap cleared, and started now (runs: %s)"
                    % (TASK_NAME, cmd))
        removed = subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True).returncode == 0
        _start_detached([py, launcher])
        if _create_startup_shortcut(py, '"%s"' % launcher):
            note = "" if removed else (
                " The existing logon task could not be removed without "
                "elevation; run `codex-autoresume install` from an elevated "
                "terminal to replace it.")
            return ("could not register an unlimited logon task (%s) or "
                    "clear the Windows 72h default; installed Startup "
                    "shortcut '%s' and started the daemon now (runs: %s).%s"
                    % (detail or "denied", _startup_lnk_path(), cmd, note))
        # Keep at least one autostart path; the next install can retry.
        subprocess.run(
            create,
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME],
                       capture_output=True)
        return ("could not register an unlimited logon task (%s) and the "
                "Startup shortcut failed; daemon started now, but Windows "
                "will stop it after 3 days — re-run `codex-autoresume "
                "install` from an elevated terminal (runs: %s)"
                % (detail or "denied", cmd))
    # ONLOGON creation was denied too; use the per-user Startup shortcut.
    _start_detached([py, launcher])
    if _create_startup_shortcut(py, '"%s"' % launcher):
        return ("logon scheduled task was denied (%s); installed Startup "
                "shortcut '%s' and started the daemon now (runs: %s)"
                % (detail or "needs admin", _startup_lnk_path(), cmd))
    return ("logon task denied (%s) and Startup shortcut failed; daemon "
            "started now only — autostart must be configured manually "
            "(runs: %s)" % (detail or "needs admin", cmd))


# -------------------------------------------------------------------- macos

def _install_macos(state_dir: str | None) -> str:
    import plistlib
    argv = _daemon_cmd(state_dir)
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = agents / (PLIST_ID + ".plist")
    payload = {
        "Label": PLIST_ID,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(Path.home() / ".codex-autoresume" / "launchd.out"),
        "StandardErrorPath": str(Path.home() / ".codex-autoresume" / "launchd.err"),
    }
    root = _repo_root()
    if root:
        payload["WorkingDirectory"] = root
    plist.write_bytes(plistlib.dumps(payload))
    subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
    out = subprocess.run(["launchctl", "load", str(plist)], capture_output=True,
                         text=True)
    if out.returncode != 0:
        raise RuntimeError("launchctl failed: %s" % out.stderr)
    return "LaunchAgent %s loaded" % plist


# -------------------------------------------------------------------- linux

def _install_linux(state_dir: str | None) -> str:
    argv = _daemon_cmd(state_dir)
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / (TASK_NAME + ".service")
    root = _repo_root()
    body = "\n".join([
        "[Unit]",
        "Description=codex-autoresume unattended resume watcher",
        "",
        "[Service]",
        "ExecStart=%s" % _quote(argv),
        "Restart=always",
        "RestartSec=30",
    ] + (["WorkingDirectory=%s" % root] if root else []) + [
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])
    unit.write_text(body, encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    out = subprocess.run(
        ["systemctl", "--user", "enable", "--now", TASK_NAME],
        capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError("systemctl failed: %s" % (out.stderr or out.stdout))
    return "systemd user unit enabled: %s" % unit
