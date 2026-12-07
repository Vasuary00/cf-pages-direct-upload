# cf-pages-direct-upload

Deploy a static site to [Cloudflare Pages](https://pages.cloudflare.com/)
with one Python script and the REST API — no wrangler, no Node, no dashboard.

```bash
pip install blake3
export CLOUDFLARE_API_TOKEN="your-token"      # Pages:Edit permission
export CLOUDFLARE_ACCOUNT_ID="your-account-id"
python cf_pages_deploy.py ./dist --project my-site
```

It prints the deployment URL and verifies it against the project, so you
know the deploy actually landed:

```
my-site: 42 files, 381204 bytes
upload-token OK
check-missing OK: 3 of 42 hashes missing
upload OK
upsert-hashes OK
DEPLOYMENT CREATED:
  "url": "https://abc123.my-site.pages.dev"
LATEST_DEPLOYMENT: https://abc123.my-site.pages.dev
```

## Options

| Flag | What it does |
| --- | --- |
| `source` | Directory with the site, or a `.zip` of it |
| `--project` | Pages project name **(required)** |
| `--account-id` | Cloudflare account id (or `CLOUDFLARE_ACCOUNT_ID`) |
| `--branch` | Branch name for the deployment (default: `main`) |
| `--dry-run` | Hash the files and print the manifest, make no API calls |

Unchanged files are skipped automatically — only missing hashes are
uploaded, so repeat deploys are fast.

## Why this tool exists

The Direct Upload protocol is only half-documented, and two mistakes
fail silently:

1. **The file hash is not sha256 of the bytes.** Wrangler hashes
   `blake3(base64(file_bytes) + extension_without_dot)` and takes the
   first 32 hex characters. Get it wrong and the deploy still succeeds —
   then every file serves a 404.
2. **`_headers`, `_redirects` and `_routes.json` are not manifest
   assets.** They must be sent as multipart `File` parts in the
   deployment-create call. Sent any other way, Pages serves them as
   ordinary static files and never applies them — your security headers
   silently do nothing.

This script implements the protocol exactly as wrangler does, including
both of those details.

## How it works

1. `GET /accounts/{id}/pages/projects/{project}/upload-token` → a
   short-lived JWT for the assets service.
2. `POST /pages/assets/check-missing` (JWT auth) → which hashes
   Cloudflare still needs. Note the assets endpoints live at
   `/pages/assets/*` and take the JWT, not the account API token.
3. `POST /pages/assets/upload` (JWT auth) → missing files as a JSON
   array: `[{key, value: base64, metadata: {contentType}, base64: true}]`.
   Not multipart — multipart returns a 500 here.
4. `POST /pages/assets/upsert-hashes` (JWT auth).
5. `POST /accounts/{id}/pages/projects/{project}/deployments`
   (API-token auth, multipart) with the manifest, the branch, and the
   special files (`_headers`, `_redirects`, `_routes.json`) as File parts.
6. `GET` the project back and confirm the latest deployment is the one
   just created.

## Requirements

- Python 3.9+
- `blake3` (`pip install blake3`)
- A Cloudflare API token with **Pages:Edit** on the account, and the
  account id from the Cloudflare dashboard URL.

## License

MIT — see [LICENSE](LICENSE).
