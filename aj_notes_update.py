"""Stable AJ Notes signed-update support. Never accepts commands or URLs from Telegram."""
import argparse
import ast
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = "dd05/aj-notes"
BRANCH = "main"
API = "https://api.github.com/repos/" + REPO
SCHEMA = 1
KEYRING_SERVICE = "AJNotes.GiftPrinter"
KEYRING_ACCOUNT = "GitHubReadOnlyToken"
MAX_CODE = 850_000
MAX_MANIFEST = 8192
MAX_RESPONSE = 1_500_000
DATA_DIR = (Path.home() / "Library" / "Application Support" / "AJNotes"
            if sys.platform == "darwin" else
            Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AJNotes")
PROJECT = Path(__file__).resolve().parent

class UpdateError(RuntimeError):
    pass

def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", value):
        raise UpdateError("Invalid version.")
    return tuple(map(int, value.split(".")))

def code_version(code):
    if len(code) > MAX_CODE:
        raise UpdateError("Source file exceeds the update size limit.")
    try:
        parsed = ast.parse(code, filename="aj_notes.py")
        compile(parsed, "aj_notes.py", "exec")
        for node in parsed.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in node.targets):
                val = ast.literal_eval(node.value)
                version_tuple(val)
                return val
    except (SyntaxError, ValueError, TypeError, UnicodeError) as exc:
        raise UpdateError("Source validation failed.") from exc
    raise UpdateError("Script has no recognized VERSION.")

def validate_release(manifest_bytes, code, public_key):
    """Verify signature, repository, dependency protocol, exact source digest and VERSION."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if len(manifest_bytes) > MAX_MANIFEST:
        raise UpdateError("Release metadata is too large.")
    try:
        envelope = json.loads(manifest_bytes)
        manifest = envelope["manifest"]
        if set(manifest) != {"schema", "repo", "version", "sha256", "notes"}:
            raise UpdateError("Unsupported release metadata.")
        if manifest["schema"] != SCHEMA or manifest["repo"] != REPO:
            raise UpdateError("Release is for another repository or updater protocol.")
        if not isinstance(manifest["notes"], str) or len(manifest["notes"]) > 1000:
            raise UpdateError("Invalid release notes.")
        key = serialization.load_pem_public_key(public_key)
        if not isinstance(key, Ed25519PublicKey):
            raise UpdateError("Unexpected signing key type.")
        key.verify(base64.b64decode(envelope["signature"], validate=True), canonical(manifest))
        if hashlib.sha256(code).hexdigest() != manifest["sha256"]:
            raise UpdateError("Release file does not match its signed checksum.")
        if code_version(code) != manifest["version"]:
            raise UpdateError("Release version does not match source.")
        return manifest
    except UpdateError:
        raise
    except (InvalidSignature, ValueError, TypeError, KeyError, AttributeError, UnicodeError) as exc:
        raise UpdateError("Release signature or metadata verification failed.") from exc

def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ajnotes-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def write_json(path, value):
    atomic_write(path, canonical(value))

def read_json(path):
    return json.loads(Path(path).read_bytes())

class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never send the repository credential to another URL/host.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def github_json(path, token):
    if not path.startswith("/") or ".." in path or "://" in path:
        raise UpdateError("Invalid repository endpoint.")
    req = urllib.request.Request(API + path, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "AJNotes-Updates/1",
    })
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=18) as response:
            data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise UpdateError("Repository response is too large.")
        return json.loads(data)
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub HTTP {exc.code}. Check the read-only token, repository and release files.") from None
    except UpdateError:
        raise
    except Exception:
        raise UpdateError("GitHub could not be reached.") from None

def content(filename, commit, token, limit):
    if filename not in {"release.json", "aj_notes.py"} or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise UpdateError("Invalid release file reference.")
    obj = github_json("/contents/" + filename + "?ref=" + commit, token)
    try:
        if obj["type"] != "file" or obj["encoding"] != "base64" or obj["size"] > limit:
            raise UpdateError("Invalid release file.")
        value = base64.b64decode("".join(obj["content"].split()), validate=True)
        if len(value) != obj["size"] or len(value) > limit:
            raise UpdateError("Invalid release file size.")
        return value
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise UpdateError("Malformed GitHub file response.") from exc

def fetch_release(token, public_key):
    commit = github_json("/commits/" + BRANCH, token).get("sha")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise UpdateError("Invalid GitHub commit reference.")
    metadata = content("release.json", commit, token, MAX_MANIFEST)
    code = content("aj_notes.py", commit, token, MAX_CODE)
    manifest = validate_release(metadata, code, public_key)
    return {"manifest": manifest, "metadata": metadata, "code": code, "commit": commit}

class UpdateManager:
    def __init__(self, data_dir=DATA_DIR, project=PROJECT):
        self.root = Path(data_dir) / "updates"
        self.project = Path(project)
        self.key = self.root / "trusted-release-key.pem"
        self.request = self.root / "request.json"
        self.previous = self.root / "previous.py"
        self.result = self.root / "result.json"
        self.ready = self.root / "ready.json"

    def token(self):
        import keyring
        token = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        if not token:
            raise UpdateError("GitHub updates are not configured. Run aj_notes_update.py --setup locally.")
        return token

    def configured(self):
        return self.key.is_file()

    def check(self, current_version):
        if not self.configured():
            raise UpdateError("Updates are not configured on this computer.")
        candidate = fetch_release(self.token(), self.key.read_bytes())
        if version_tuple(candidate["manifest"]["version"]) <= version_tuple(current_version):
            return None
        return candidate

    def stage(self, candidate, current_version):
        if self.request.exists():
            raise UpdateError("Another update request is already staged.")
        manifest = validate_release(candidate["metadata"], candidate["code"], self.key.read_bytes())
        if version_tuple(manifest["version"]) <= version_tuple(current_version):
            raise UpdateError("Only newer releases can be installed as updates.")
        # Request committed last; launcher verifies staged bytes again.
        atomic_write(self.root / "pending.py", candidate["code"])
        atomic_write(self.root / "pending.json", candidate["metadata"])
        write_json(self.request, {"action": "install", "version": manifest["version"],
                                  "sha256": manifest["sha256"], "created": int(time.time())})

    def stage_rollback(self):
        if self.request.exists():
            raise UpdateError("Another update request is already staged.")
        if not self.previous.is_file():
            raise UpdateError("No previous version is available.")
        version = code_version(self.previous.read_bytes())
        write_json(self.request, {"action": "rollback", "version": version, "created": int(time.time())})
        return version

    def setup(self):
        """Local consent only. The trusted key cannot be swapped by a remote release."""
        import keyring
        key_bytes = (self.project / "release-public.pem").read_bytes()
        local_code = (self.project / "aj_notes.py").read_bytes()
        local_release = (self.project / "release.json").read_bytes()
        manifest = validate_release(local_release, local_code, key_bytes)
        if self.configured() and self.key.read_bytes() != key_bytes:
            raise UpdateError("Trusted signing key differs. A local key migration is required.")
        print("Repository:", REPO, "| Local signed release:", manifest["version"])
        print("Only the recipient may approve a verified application update.")
        if input("Enable read-only GitHub updates on this computer? [y/N] ").strip().lower() != "y":
            return
        token = getpass.getpass("Paste fine-grained GitHub read-only token (hidden): ").strip()
        if not token:
            raise UpdateError("No GitHub token entered.")
        remote = fetch_release(token, key_bytes)
        if version_tuple(remote["manifest"]["version"]) < version_tuple(manifest["version"]):
            raise UpdateError("Remote release is older than the local release.")
        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, token)
        atomic_write(self.key, key_bytes)
        print("GitHub access verified. Trusted signing key and token stored locally.")
        print("Available GitHub release:", remote["manifest"]["version"])

    def restore_token(self):
        """Rotate an expired token without needing the original release manifest."""
        import keyring
        if not self.configured():
            raise UpdateError("First-time setup is required.")
        token = getpass.getpass("Paste new fine-grained read-only GitHub token (hidden): ").strip()
        if not token:
            raise UpdateError("No token entered.")
        remote = fetch_release(token, self.key.read_bytes())
        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, token)
        print("Replacement token verified. GitHub release:", remote["manifest"]["version"])

def mark_ready(manager):
    nonce = os.environ.get("AJNOTES_BOOT_NONCE")
    if nonce:
        write_json(manager.ready, {"nonce": nonce, "time": time.time()})

def main():
    p = argparse.ArgumentParser(description=__doc__)
    modes = p.add_mutually_exclusive_group(required=True)
    modes.add_argument("--setup", action="store_true")
    modes.add_argument("--rotate-token", action="store_true")
    args = p.parse_args()
    try:
        os.umask(0o077)
        manager = UpdateManager()
        manager.setup() if args.setup else manager.restore_token()
    except (UpdateError, OSError) as exc:
        print("Update setup failed:", exc)
        raise SystemExit(1)
    except Exception as exc:
        print("Update setup failed:", type(exc).__name__)
        raise SystemExit(1)

if __name__ == "__main__":
    main()
