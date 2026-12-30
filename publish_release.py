"""Run on Darshan's development PC only. Create signed AJ Notes releases."""
import argparse
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from aj_notes_update import REPO, SCHEMA, PROJECT, atomic_write, canonical, code_version, validate_release

KEY_PATH = Path.home() / ".aj-notes-publisher" / "signing-key.pem"

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--init", action="store_true", help="Create a signing key if none exists")
    p.add_argument("--notes", required=True)
    args = p.parse_args()
    if not args.notes or len(args.notes) > 1000:
        p.error("Provide release notes of 1–1000 characters.")
    os.umask(0o077)
    if not KEY_PATH.exists():
        if not args.init:
            p.error("No signing key. Run with --init once.")
        password = getpass.getpass("Choose a password for your private signing key: ")
        if len(password) < 10 or password != getpass.getpass("Repeat password: "):
            p.error("Passwords must match and have at least 10 characters.")
        key = Ed25519PrivateKey.generate()
        KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(KEY_PATH, key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(password.encode())))
        print("Created encrypted signing key outside the repository:", KEY_PATH)
        print("Keep a secure backup. NEVER upload or send this private key.")
    else:
        password = getpass.getpass("Private signing key password: ")
        key = serialization.load_pem_private_key(KEY_PATH.read_bytes(), password=password.encode())
    if not isinstance(key, Ed25519PrivateKey):
        p.error("Unexpected private key type.")
    code = (PROJECT / "aj_notes.py").read_bytes()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    old_key = PROJECT / "release-public.pem"
    if old_key.exists() and old_key.read_bytes() != public:
        p.error("Signing key changed. Do not replace an existing release key.")
    manifest = {"schema": SCHEMA, "repo": REPO, "version": code_version(code),
                "sha256": hashlib.sha256(code).hexdigest(), "notes": args.notes}
    envelope = {"manifest": manifest,
                "signature": base64.b64encode(key.sign(canonical(manifest))).decode("ascii")}
    metadata = canonical(envelope) + b"\n"
    validate_release(metadata, code, public)
    atomic_write(PROJECT / "release-public.pem", public)
    atomic_write(PROJECT / "release.json", metadata)
    print("Signed AJ Notes", manifest["version"])
    print("Upload aj_notes.py and release.json in the SAME GitHub commit.")
    print("For the first release, upload release-public.pem and the stable support files too.")

if __name__ == "__main__":
    main()
