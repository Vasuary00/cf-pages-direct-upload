#!/usr/bin/env python3
"""Deploy a static site to Cloudflare Pages via the REST API. No wrangler needed.

    python cf_pages_deploy.py ./dist --project my-site

Auth: set CLOUDFLARE_API_TOKEN to an API token with Pages:Edit permission,
and CLOUDFLARE_ACCOUNT_ID to your account id (or pass --account-id).

What this does, step by step (the wrangler Direct Upload protocol):
  0. GET  /accounts/{id}/pages/projects/{project}/upload-token
         -> short-lived JWT for the assets service.
  1. POST /pages/assets/check-missing   (JWT auth)  -> which file hashes
         Cloudflare still needs.
  2. POST /pages/assets/upload          (JWT auth)  -> missing files as a
         JSON array: [{key, value: base64, metadata: {contentType},
         base64: true}].
  3. POST /pages/assets/upsert-hashes   (JWT auth).
  4. POST /accounts/{id}/pages/projects/{project}/deployments
         (API-token auth, multipart) with the manifest + branch, and
         _headers / _redirects / _routes.json as File parts.
  5. GET  the project back to confirm the latest deployment matches.

Two gotchas this tool exists for (learned the hard way, Nov 2026):
  * File hash is NOT sha256 of the bytes. Wrangler hashes
    blake3(base64(file_bytes) + extension_without_dot), first 32 hex
    chars. A wrong hash still "deploys" fine -- and every file 404s.
  * _headers / _redirects / _routes.json must be sent as multipart File
    parts in the deployment-create call. Sent as manifest assets they
    are served as plain static files and Pages never parses them, so
    your headers silently never apply.
"""

import argparse
import base64
import json
import mimetypes
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile

try:
    import blake3
except ImportError:  # pragma: no cover
    sys.stderr.write(
        "Missing dependency: pip install blake3\n"
    )
    raise

BASE = "https://api.cloudflare.com/client/v4"
SPECIAL_FILES = ("_headers", "_redirects", "_routes.json")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def call(method, path, token=None, jwt=None, body=None,
         content_type="application/json", timeout=120):
    url = path if path.startswith("https://") else BASE + path
    data = None
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if jwt:
        headers["Authorization"] = "Bearer " + jwt
    if body is not None:
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, json.loads(
                response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"raw": raw[:2000]}
        return e.code, parsed


def file_hash(data: bytes, ext: str) -> str:
    """Wrangler's real hash (deploy-helpers hash.ts):
    blake3(base64(contents) + extension_without_dot).hex()[:32].
    ext arrives with the dot (os.path.splitext); strip it."""
    ext_no_dot = ext[1:] if ext.startswith(".") else ext
    payload = base64.b64encode(data) + ext_no_dot.encode("ascii")
    return blake3.blake3(payload).hexdigest()[:32]


def multipart(parts):
    """parts: list of (name, filename_or_None, content_type, bytes)"""
    boundary = "----cfpagesdeploy" + uuid.uuid4().hex
    out = []
    for name, filename, ctype, data in parts:
        disp = 'Content-Disposition: form-data; name="%s"' % name
        if filename is not None:
            disp += '; filename="%s"' % filename
        head = "--%s\r\n%s\r\nContent-Type: %s\r\n\r\n" % (boundary, disp, ctype)
        out.append(head.encode("utf-8") + data + b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(out), "multipart/form-data; boundary=%s" % boundary


def fail(step, status, payload):
    print("FAIL at step: %s  HTTP %s" % (step, status))
    print(json.dumps(payload, indent=2, ensure_ascii=False)[:3000])
    sys.exit(1)


def collect(source_dir):
    """Walk a directory -> (files, special). files: list of
    (relpath_posix, data, hash, mime). special: {name: bytes} for the
    root-level _headers / _redirects / _routes.json."""
    files, special = [], {}
    for root, _dirs, names in os.walk(source_dir):
        for n in sorted(names):
            ap = os.path.join(root, n)
            rel = os.path.relpath(ap, source_dir).replace(os.sep, "/")
            with open(ap, "rb") as fh:
                data = fh.read()
            if rel in SPECIAL_FILES:
                special[rel] = data
                continue
            ext = os.path.splitext(n)[1]
            mime = mimetypes.guess_type(n)[0] or "application/octet-stream"
            files.append((rel, data, file_hash(data, ext), mime))
    return files, special


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Deploy a static site to Cloudflare Pages "
                    "via the REST API (no wrangler).")
    parser.add_argument("source", help="directory (or .zip) with the site")
    parser.add_argument("--project", required=True,
                        help="Pages project name")
    parser.add_argument("--account-id", default=os.environ.get(
        "CLOUDFLARE_ACCOUNT_ID"), help="Cloudflare account id "
        "(or CLOUDFLARE_ACCOUNT_ID)")
    parser.add_argument("--branch", default="main",
                        help="branch name for the deployment (default: main)")
    parser.add_argument("--dry-run", action="store_true",
                        help="hash files and print the manifest, "
                             "but make no API calls")
    args = parser.parse_args(argv)

    if not args.account_id:
        parser.error("--account-id is required (or set CLOUDFLARE_ACCOUNT_ID)")
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not args.dry_run and not token:
        parser.error("CLOUDFLARE_API_TOKEN is not set")

    tmp = None
    source_dir = args.source
    if zipfile.is_zipfile(args.source):
        tmp = tempfile.mkdtemp(prefix="cfpages_")
        with zipfile.ZipFile(args.source) as zf:
            zf.extractall(tmp)
        source_dir = tmp
    try:
        files, special = collect(source_dir)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    if special:
        print("special files (sent as File parts):",
              ", ".join(sorted(special)))
    print("%s: %d files, %d bytes" % (
        args.project, len(files), sum(len(f[1]) for f in files)))

    manifest = {"/" + rel: h for rel, _d, h, _m in files}
    if args.dry_run:
        print(json.dumps(manifest, indent=2, sort_keys=True))
        print("dry-run: no API calls made")
        return 0

    hashes = [f[2] for f in files]

    # Step 0: short-lived upload JWT (assets endpoints take this JWT,
    # not the account API token, and live at /pages/assets/*).
    status, payload = call(
        "GET",
        "/accounts/%s/pages/projects/%s/upload-token"
        % (args.account_id, args.project), token=token)
    if status != 200 or not payload.get("success"):
        fail("upload-token", status, payload)
    jwt = (payload.get("result") or {}).get("jwt")
    if not jwt:
        fail("upload-token-no-jwt", status, payload)
    print("upload-token OK")

    # Step 1: check-missing
    status, payload = call("POST", "/pages/assets/check-missing", jwt=jwt,
                           body=json.dumps({"hashes": hashes}))
    if status != 200 or not payload.get("success"):
        fail("check-missing", status, payload)
    result = payload.get("result")
    if isinstance(result, list):
        missing = set(result)
    elif isinstance(result, dict):
        missing = set(result.get("missing") or [])
    else:
        missing = set(hashes)
    print("check-missing OK: %d of %d hashes missing"
          % (len(missing), len(hashes)))

    # Step 2: upload missing assets as a JSON array (NOT multipart).
    if missing:
        payload_files = [
            {"key": h,
             "value": base64.b64encode(data).decode("ascii"),
             "metadata": {"contentType": mime},
             "base64": True}
            for rel, data, h, mime in files if h in missing
        ]
        body = json.dumps(payload_files)
        print("upload: %d files, JSON body %d bytes"
              % (len(payload_files), len(body)))
        status, payload = call("POST", "/pages/assets/upload", jwt=jwt,
                               body=body, content_type="application/json",
                               timeout=600)
        if status != 200 or not payload.get("success"):
            fail("upload", status, payload)
        print("upload OK")
    else:
        print("upload skipped (nothing missing)")

    # Step 3: upsert-hashes
    status, payload = call("POST", "/pages/assets/upsert-hashes", jwt=jwt,
                           body=json.dumps({"hashes": hashes}))
    if status != 200 or not payload.get("success"):
        fail("upsert-hashes", status, payload)
    print("upsert-hashes OK")

    # Step 4: create deployment (multipart; special files as File parts).
    parts = [
        ("manifest", None, "application/json",
         json.dumps(manifest).encode("utf-8")),
        ("branch", None, "text/plain", args.branch.encode("utf-8")),
    ]
    for sname in SPECIAL_FILES:
        if sname in special:
            parts.append((sname, sname, "text/plain", special[sname]))
    body, ctype = multipart(parts)
    status, payload = call(
        "POST",
        "/accounts/%s/pages/projects/%s/deployments"
        % (args.account_id, args.project),
        token=token, body=body, content_type=ctype, timeout=600)
    if status not in (200, 201) or not payload.get("success"):
        fail("create-deployment", status, payload)
    dep = payload.get("result") or {}
    print("DEPLOYMENT CREATED:")
    print(json.dumps({
        "id": dep.get("id"),
        "url": dep.get("url"),
        "environment": dep.get("environment"),
        "created_on": dep.get("created_on"),
    }, indent=2, ensure_ascii=False))

    # Step 5: verify via GET project.
    status, payload = call(
        "GET",
        "/accounts/%s/pages/projects/%s" % (args.account_id, args.project),
        token=token)
    if status != 200 or not payload.get("success"):
        fail("verify-get-project", status, payload)
    latest = (payload.get("result") or {}).get("latest_deployment") or {}
    print("LATEST_DEPLOYMENT:", latest.get("url"))
    if latest.get("id") != dep.get("id"):
        print("WARNING: latest_deployment id does not match "
              "the deployment just created")
    return 0


if __name__ == "__main__":
    sys.exit(main())
