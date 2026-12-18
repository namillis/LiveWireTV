#!/usr/bin/env python3
"""Build the Google Play bundle (AAB) for a LiveWire version and upload it to a Play track.

Run from the repo root on a clean checkout of a commit that is on main:

    python3 scripts/play_release.py 1.0.0 --dry-run
    python3 scripts/play_release.py 1.0.0 --track alpha

Steps:
  1. Build the play flavor's release bundle with the same versionName and versionCode as the
     Forgejo release of that version, signed with the release key.
  2. Check the bundle is signed with the release certificate. Play App Signing for
     com.livewire.tv uses this same key, so Play installs and sideloaded APKs update each other.
  3. Upload it to the track as a draft release, which you then send for review in Play Console.
     --dry-run stops before this step.

Tracks: internal, alpha (closed testing), beta (open testing), production.

Environment:
  LIVEWIRE_KEYSTORE, LIVEWIRE_KEYSTORE_PASS(_FILE), ANDROID_HOME, JAVA_HOME   as for release.py
  PLAY_SERVICE_ACCOUNT_JSON   path to the Google Cloud service account key with release access
                              in Play Console; not needed for --dry-run
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from release import CERT_SHA256, DIST, KEY_ALIAS, PACKAGE, ROOT, git, run, secret, version_code  # noqa: E402

AAB_DIR = ROOT / "app" / "build" / "outputs" / "bundle" / "playRelease"
PLAY_API = f"https://androidpublisher.googleapis.com/androidpublisher/v3/applications/{PACKAGE}"
PLAY_UPLOAD = f"https://androidpublisher.googleapis.com/upload/androidpublisher/v3/applications/{PACKAGE}"
TRACKS = ("internal", "alpha", "beta", "production")


def die(msg: str) -> None:
    print(f"play_release: {msg}", file=sys.stderr)
    sys.exit(1)


def build(ver: str, code: int, keystore: str, password: str) -> Path:
    env = dict(os.environ, KEYSTORE_FILE=keystore, KEYSTORE_PASSWORD=password,
               KEY_ALIAS=KEY_ALIAS, KEY_PASSWORD=password)
    log = DIST / "play-build.log"
    print(f"play_release: building the Play bundle (log: {log})")
    with open(log, "w") as fh:
        rc = subprocess.run(
            [str(ROOT / "gradlew"), "--console=plain", f"-PversionName={ver}", f"-PversionCode={code}",
             "clean", ":app:testPlayDebugUnitTest", ":app:lintPlayRelease", ":app:bundlePlayRelease"],
            cwd=ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
    if rc != 0:
        die(f"Gradle failed (exit {rc}); see {log}")
    built = sorted(AAB_DIR.glob("*.aab"))
    if len(built) != 1:
        die(f"expected one AAB in {AAB_DIR}, found {[p.name for p in built]}")
    aab = DIST / f"livewire-{ver}.aab"
    aab.write_bytes(built[0].read_bytes())
    return aab


def verify(aab: Path) -> None:
    certs = run(["keytool", "-printcert", "-jarfile", str(aab)], stderr=subprocess.DEVNULL)
    digests = [d.replace(":", "").lower() for d in re.findall(r"SHA256: ([0-9A-F:]{95})", certs)]
    if digests != [CERT_SHA256]:
        die(f"bundle is signed with {digests}, not the release certificate {CERT_SHA256}")


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def access_token(key_path: str) -> str:
    key = json.loads(Path(key_path).expanduser().read_text())
    now = int(time.time())
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = b64url(json.dumps({
        "iss": key["client_email"], "scope": "https://www.googleapis.com/auth/androidpublisher",
        "aud": key["token_uri"], "iat": now, "exp": now + 3600}).encode())
    with tempfile.NamedTemporaryFile("w", delete=False) as fh:
        fh.write(key["private_key"])
        pem = fh.name
    try:
        os.chmod(pem, 0o600)
        signature = subprocess.run(["openssl", "dgst", "-sha256", "-sign", pem],
                                   input=f"{header}.{claims}".encode(), capture_output=True, check=True).stdout
    finally:
        os.unlink(pem)
    body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                   "assertion": f"{header}.{claims}.{b64url(signature)}"}).encode()
    with urllib.request.urlopen(key["token_uri"], body, timeout=60) as r:
        return json.load(r)["access_token"]


def play(token: str, method: str, url: str, body: dict | None = None, data: bytes | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif data is not None:
        headers["Content-Type"] = "application/octet-stream"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        die(f"{method} {url} failed with HTTP {e.code}: {e.read()[:500].decode(errors='replace')}")
    return json.loads(raw) if raw else {}


def upload(aab: Path, ver: str, code: int, track: str, notes: str) -> None:
    token = access_token(os.environ.get("PLAY_SERVICE_ACCOUNT_JSON") or die("set PLAY_SERVICE_ACCOUNT_JSON"))
    edit = play(token, "POST", f"{PLAY_API}/edits", body={})["id"]
    bundle = play(token, "POST", f"{PLAY_UPLOAD}/edits/{edit}/bundles?uploadType=media", data=aab.read_bytes())
    if bundle.get("versionCode") != code:
        die(f"Play reports versionCode {bundle.get('versionCode')}, expected {code}")
    play(token, "PUT", f"{PLAY_API}/edits/{edit}/tracks/{track}", body={
        "track": track,
        "releases": [{"name": ver, "versionCodes": [str(code)], "status": "draft",
                      "releaseNotes": [{"language": "en-US", "text": notes[:500]}]}]})
    play(token, "POST", f"{PLAY_API}/edits/{edit}:commit")
    print(f"play_release: uploaded {ver} ({code}) to the {track} track as a draft; "
          "send it for review in Play Console")


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(description="Build and upload LiveWire's Google Play bundle.")
    ap.add_argument("version", help="release version without the v, for example 1.0.0")
    ap.add_argument("--track", default="internal", choices=TRACKS)
    ap.add_argument("--notes", default="Bug fixes and improvements.", help="what's new, up to 500 characters")
    ap.add_argument("--dry-run", action="store_true", help="build and verify only; upload nothing")
    args = ap.parse_args()

    ver = args.version
    code = version_code(ver)
    if git("status", "--porcelain"):
        die("the worktree has uncommitted changes")

    keystore = os.environ.get("LIVEWIRE_KEYSTORE") or die("set LIVEWIRE_KEYSTORE")
    password = secret("LIVEWIRE_KEYSTORE_PASS") or die("set LIVEWIRE_KEYSTORE_PASS or LIVEWIRE_KEYSTORE_PASS_FILE")

    DIST.mkdir(exist_ok=True)
    aab = build(ver, code, keystore, password)
    verify(aab)
    print(f"play_release: {PACKAGE} {ver} ({code}), {aab.stat().st_size} bytes, signed with the release key")
    if args.dry_run:
        print("play_release: dry run, nothing uploaded")
        return
    upload(aab, ver, code, args.track, args.notes)


if __name__ == "__main__":
    main()
