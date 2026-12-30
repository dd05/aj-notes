# AJ Notes 2.1.0

Private Telegram-to-PPP1 thermal gift printer. Repository: https://github.com/dd05/aj-notes

## Before the visit — Darshan’s Windows PC

1. Extract this ZIP into a new local folder (e.g. D:\Downloads\AJNotes-release).
2. Open PowerShell there. Run:
   ```powershell
   python -m pip install cryptography
   python publish_release.py --init --notes "AJ Notes 2.1: recipient-approved updates and rollback"
   python aj_notes.py --version
   ```
   Choose a signing-key password (at least ten characters). Your encrypted PRIVATE
   key lives outside the project at `%USERPROFILE%\.aj-notes-publisher\signing-key.pem`.
   Keep a secure backup of it and the password; do NOT put either in GitHub, send
   them to the recipient, or put them in Telegram or this chat.
3. Upload the files in this folder to the PRIVATE repository on GitHub's main
   branch, including the generated `release.json` and `release-public.pem`, in
   the SAME commit. Replace the old aj_notes.py. The public signing key is
   intended to be shared. Do not upload the private key, any bot token, database,
   logs, virtual environment, or old test scripts. 
4. On GitHub, go to https://github.com/settings/personal-access-tokens/new .
   Create a fine-grained personal access token, name it AJ Notes Mac read-only,
   choose an appropriate expiration and grant access ONLY to dd05/aj-notes.
   Repository permissions: Contents → Read-only; Metadata read-only is implicit.
   Do not grant write access, account-wide repository access or unrelated permissions.
   Store the generated token securely until local setup. Never send it through Telegram.
   The recipient should know what access it grants. You can revoke it from GitHub.
5. Copy the signed release folder to the Mac (or transfer the GitHub ZIP downloaded
   on your own computer). No Git, Node, Telegram desktop or GitHub account login
   is needed on her Mac. Keep the whole folder, not only the Python script.

## Optional Windows preflight

Use a separate test copy of the signed release, not your release-authoring folder.
Stop the v2.0 bot first (one polling bot process per token). In the test copy:
```powershell
python -m pip install -r requirements.txt
python aj_notes_update.py --setup
python aj_notes.py --version
python aj_notes_launcher.py --foreground
```
The existing Windows bot token and role settings in the local credential store
and AJNotes database are reused. Test /status, /battery, /testprint, and /testlong.
Use /checkupdate (the same version should report up to date).
For an actual update test, make a new release in the AUTHORING folder, not the
running test folder: bump VERSION in aj_notes.py to 2.1.1, sign it using the same
publisher key, then upload aj_notes.py and release.json together. In Telegram,
check for the release and approve from the recipient account. Verify /version.
Do not run the Windows and Mac copies simultaneously against the same bot.

## At her place — MacBook one-time setup

1. Install Python 3.12 from https://www.python.org/downloads/macos/ if needed.
2. Put the signed project folder in `~/AJNotes` (the folder must directly contain
   aj_notes.py, aj_notes_update.py, aj_notes_launcher.py, requirements.txt,
   release.json, and release-public.pem).
3. Open Terminal:

   ```bash
   cd ~/AJNotes
   python3 --version
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install --upgrade pip
   python -m pip install -r requirements.txt
   python aj_notes.py --pair-printer
   python aj_notes.py --setup
   python aj_notes_update.py --setup
   python aj_notes.py
   ```

   Switch on the printer, disconnect Luck Jingle, allow Bluetooth and select the
   PPP1 printer. Mac BLE uses its own UUID. The model and battery are verified.
   Enter the existing BotFather token at the first hidden prompt; enter the
   separate read-only GitHub token at the update setup prompt. Enter either
   credential only locally on the Mac. The tokens are saved in the OS Keychain.
   If your Windows bot has waiting notes, let it finish, and stop it before
   connecting the Mac bot. Do not copy your Windows database to the recipient Mac.

4. Recipient sends the displayed /claim command to @ajnotes_bot from HER phone.
   Darshan sends /claimadmin from his phone after the recipient claim.
   She confirms his admin request with /allowadmin ID. Darshan sends /request;
   she approves him as a sender separately. Test a normal message.
5. From her phone: /battery, /testlong, /status, /checkupdate, /pause and /resume.
   Confirm the actual receipt, battery response and role access.
6. Ctrl+C in Terminal. With the venv still active, install the login service:
   ```bash
   python aj_notes.py --install-service
   ```
   Confirm the local prompt. Wait and verify /status, /battery, /version and a
   test note with Terminal closed. If asked, allow the Python interpreter's
   Bluetooth/Keychain access. Check after a logout/login or restart too.
   The login service only operates while her user is logged in and the Mac awake.
   If the Mac is asleep, shut down or offline, messages wait; Telegram itself
   retains uncollected updates for up to 24 hours. A queued note on the Mac
   remains in its database. An off/unreachable printer cannot report its battery.

## Future release workflow

- Keep a development copy separate from the running installation.
- Change only aj_notes.py for routine updates; keep schema changes backward
  compatible and leave the stable supervisor/updater and dependencies intact.
- Increase VERSION (for example 2.1.1 -> 2.2.0) and test on Windows.
- On the development PC:
  ```powershell
  python publish_release.py --notes "Describe the new feature"
  ```
- Upload aj_notes.py and release.json together in a single commit to main.
  Do not sign or publish code you haven't reviewed. The recipient is trusting
  the publisher to release safe software.
- From Telegram, the admin sends /checkupdate. The recipient receives the
  version, signed release notes and exact commit ID with Install / Not now.
  The recipient can also send /update. Automatic checks occur every six hours.
  Only the recipient can approve. A release is checked against a pinned public
  key and its signed SHA-256 checksum; the launcher re-verifies it before
  installing. It waits until printer use finishes, then restarts using the
  existing virtual environment. The old source is retained for rollback.
- Use /version afterward. On startup failure the launcher restores the prior
  script; the recipient can also use /rollback and confirm. This is code-only
  rollback, not a database backup. Updates that require new dependencies,
  launcher changes or incompatible migrations need local maintenance instead.
- If the GitHub token expires, locally run:
  ```bash
  cd ~/AJNotes
  source .venv/bin/activate
  python aj_notes_update.py --rotate-token
  ```
  The printer can continue working even if updates cannot be checked. The
  recipient can stop the login service with `python aj_notes.py --uninstall-service`.

## Troubleshooting and controls

- Logs: ~/Library/Application Support/AJNotes/service.log and service-error.log.
  Use `tail -n 50 "$HOME/Library/Application Support/AJNotes/service-error.log"`.
- Bluetooth permission: System Settings → Privacy & Security → Bluetooth.
- macOS lid closure/sleep usually suspends printing. Her Mac, printer and local
  settings stay under her control; use the battery/power options she chooses.
- The print interval is 30 seconds; Telegram polling is separate. Battery is
  checked every five minutes with a one-time alert under 20%, rearmed at 25%.
- If actual paper output is uncertain, /queue, /retry ID, /cancel ID and
  /printerready let the recipient recover without blindly reprinting.
- Recipient's sender approvals and pause control take priority over admin.
- On Mac the font may differ if Segoe UI Semibold isn't installed.
- Service startup, Bluetooth permissions, printer behavior and live GitHub
  credential access must be verified on the actual Mac. Simulations are not
  physical hardware verification.
