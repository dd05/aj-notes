"""Stable AJ Notes supervisor. Applies only locally approved signed releases."""
import argparse
import hashlib
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from aj_notes_update import (UpdateManager, UpdateError, DATA_DIR, PROJECT,
    atomic_write, code_version, read_json, validate_release, version_tuple, write_json)

RESTART_EXIT = 75
STARTUP_TIMEOUT = 120

class Supervisor:
    def __init__(self, manager, foreground=False, python=sys.executable):
        self.manager, self.foreground, self.python = manager, foreground, python
        self.app = manager.project / "aj_notes.py"
        self.trial = manager.root / "trial.json"
        self.trial_backup = manager.root / "trial-backup.py"
        self.child = None
        self.stopping = False

    def report(self, text):
        print(text, flush=True)
        write_json(self.manager.result, {"text": text})

    def stop(self, *_):
        self.stopping = True
        if self.child and self.child.poll() is None:
            self.child.terminate()

    def abort_trial(self, reason):
        if not self.trial_backup.exists():
            raise UpdateError("Trial backup missing; manual recovery required.")
        previous = self.trial_backup.read_bytes()
        version = code_version(previous)
        atomic_write(self.app, previous)
        self.trial.unlink(missing_ok=True)
        self.trial_backup.unlink(missing_ok=True)
        self.manager.request.unlink(missing_ok=True)
        self.report(f"AJ Notes restored v{version}. Update did not complete: {reason}")

    def apply_request(self):
        """Only called after the running child explicitly exits for an approved update."""
        request = read_json(self.manager.request)
        current = self.app.read_bytes()
        current_version = code_version(current)
        if request.get("action") == "install":
            code = (self.manager.root / "pending.py").read_bytes()
            metadata = (self.manager.root / "pending.json").read_bytes()
            manifest = validate_release(metadata, code, self.manager.key.read_bytes())
            if (request.get("version") != manifest["version"] or
                request.get("sha256") != manifest["sha256"] or
                version_tuple(manifest["version"]) <= version_tuple(current_version)):
                raise UpdateError("Staged release does not match approval.")
            version = manifest["version"]
        elif request.get("action") == "rollback":
            code = self.manager.previous.read_bytes()
            version = code_version(code)
            if version != request.get("version") or version == current_version:
                raise UpdateError("Rollback does not match approval.")
        else:
            raise UpdateError("Unsupported staged action.")
        # Write recovery journal BEFORE replacing the active script.
        atomic_write(self.trial_backup, current)
        write_json(self.trial, {"version": version, "prior": current_version,
                                "sha256": hashlib.sha256(code).hexdigest()})
        atomic_write(self.app, code)
        self.manager.request.unlink(missing_ok=True)
        for name in ("pending.py", "pending.json"):
            (self.manager.root / name).unlink(missing_ok=True)
        return version

    def start(self, trial_version=None):
        nonce = secrets.token_hex(20)
        self.manager.ready.unlink(missing_ok=True)
        env = os.environ.copy()
        env["AJNOTES_SUPERVISED"] = "1"
        env["AJNOTES_BOOT_NONCE"] = nonce
        args = [self.python, "-u", str(self.app)]
        if not self.foreground:
            args.append("--service")
        self.child = subprocess.Popen(args, cwd=self.manager.project, env=env)
        if trial_version is not None:
            deadline = time.monotonic() + STARTUP_TIMEOUT
            ready = False
            while self.child.poll() is None and not self.stopping and time.monotonic() < deadline:
                try:
                    ready = read_json(self.manager.ready).get("nonce") == nonce
                except (FileNotFoundError, OSError, ValueError, AttributeError):
                    pass
                if ready:
                    break
                time.sleep(0.5)
            if not ready:
                if self.child.poll() is None:
                    self.child.terminate()
                    try:
                        self.child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.child.kill()
                        self.child.wait()
                return False, self.child.returncode
            # Keep last known working script. The database and Keychain are never replaced.
            atomic_write(self.manager.previous, self.trial_backup.read_bytes())
            self.trial.unlink(missing_ok=True)
            self.trial_backup.unlink(missing_ok=True)
            self.report(f"AJ Notes v{trial_version} is running. Release installed successfully.")
        try:
            return True, self.child.wait()
        except KeyboardInterrupt:
            self.stop()
            try:
                self.child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
            return True, 0

    def run(self):
        self.manager.root.mkdir(parents=True, exist_ok=True)
        # Interrupted installation is reverted, rather than silently applied later.
        if self.trial.exists():
            self.abort_trial("previous installation was interrupted")
        if self.manager.request.exists():
            self.manager.request.unlink()
            self.report("An interrupted update approval was discarded. Check for the release again.")
        trial_version = None
        while not self.stopping:
            ready, status = self.start(trial_version)
            if not ready:
                self.abort_trial("new version did not start successfully")
                trial_version = None
                continue
            trial_version = None
            if self.stopping:
                return 0
            if status != RESTART_EXIT:
                return status
            try:
                trial_version = self.apply_request()
            except Exception as exc:
                if self.trial.exists():
                    self.abort_trial("could not apply the release")
                else:
                    self.manager.request.unlink(missing_ok=True)
                    self.report("Update not installed. The existing version was retained. "
                                "Check release files and try again.")
                print("Update error:", type(exc).__name__, flush=True)
                trial_version = None
        return 0

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--foreground", action="store_true", help="Run supervised from Terminal on Windows or Mac")
    args = p.parse_args()
    os.umask(0o077)
    manager = UpdateManager()
    supervisor = Supervisor(manager, args.foreground)
    signal.signal(signal.SIGTERM, supervisor.stop)
    signal.signal(signal.SIGINT, supervisor.stop)
    raise SystemExit(supervisor.run())

if __name__ == "__main__":
    main()
