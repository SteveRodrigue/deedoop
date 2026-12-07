# Configuration

How the container is set up: paths, permissions, environment variables, HTTPS and
building the image yourself. The step-by-step Unraid install is in
[install-unraid.md](install-unraid.md). Everything else (shares, exclusions, disk
mode, schedule, scanners, sign-in options) is set in the app on the Setup screen.

## Paths and permissions

The template maps:

| Container | Host | Mode |
|---|---|---|
| `/mnt` | `/mnt` | **read-only**, always |
| `/mnt/diskN/<folder>` (optional, one per folder) | the same path | read-write: the folders deedoop may change (see below) |
| `/config` | `/mnt/user/appdata/deedoop` | read-write (index database `deedoop.db`, and `deedoop-web.db` with the account, sessions, security log and settings) |
| `/var/local/emhttp` | `/var/local/emhttp` | **read-only**: Unraid's array status, so jobs wait during a parity check ([Parity checks](install-unraid.md#parity-checks)) |
| `8080` | `8080` | web UI |

**Add `/var/local/emhttp` on Unraid.** Without it deedoop can't tell whether a parity check, parity sync or data rebuild is running, so it never waits: a scan during one can make both very slow and deedoop's pages unresponsive. The Dashboard and Setup warn until the path is added; outside Unraid, untick **Setup > Unraid parity checks** to hide the warning. A container created before this option existed doesn't get the path from the template: add it by hand (see [Parity checks](install-unraid.md#parity-checks)).

Keep `/config` on a pool (cache), not the array: every index write on an array disk also updates parity (no pool: see [No cache pool](install-unraid.md#no-cache-pool)). Mapping it to the pool directly (for example `/mnt/cache/appdata/deedoop`) also keeps the index writes off `/mnt/user`, Unraid's share layer; see [Sharing the server with other containers](install-unraid.md#sharing-the-server-with-other-containers).

To let deedoop remove duplicates or apply plans, keep `/mnt` read-only and add a **Read/Write - Slave** path for each folder to clean, with the same host and container path, on a disk path (`/mnt/disk1/Photos`, never `/mnt/user/...`); then sign in and tick **Allow changes** on the Setup screen. Both are needed; until then deedoop cannot change a file, and it only ever changes files inside those folders. deedoop reads the container's mount table to find them; Setup lists them. Step by step, and why: [Let deedoop change files](install-unraid.md#let-deedoop-change-files). A read/write `/mnt` still works but Setup warns that it is broader than needed.

The container runs as `nobody:users` (99:100) with a read-only root filesystem, no Linux capabilities and `no-new-privileges`. Forgot the admin password? From the Unraid terminal: `docker exec -it deedoop deedoop reset-password`. For HTTPS on your network, set **HTTPS** to `on` in the template (see [Environment variables](#environment-variables)). For access from outside your home, use a VPN or a reverse proxy with HTTPS and set **Trusted proxies**; see [SECURITY.md](../SECURITY.md).

## Building the image

The image is built by GitHub Actions and published to `ghcr.io/steverodrigue/deedoop:latest` and `ghcr.io/steverodrigue/deedoop:<version>` on every push to `main`. To build it yourself:

```sh
docker build -t deedoop .
docker run -d --name deedoop -p 8080:8080 --user 99:100 \
  --read-only --tmpfs /tmp --cap-drop=ALL --security-opt=no-new-privileges --cpu-shares=256 \
  -v /mnt:/mnt:ro,rslave -v /mnt/user/appdata/deedoop:/config deedoop
```

See [`docker-compose.yml`](../docker-compose.yml) for a Compose example.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `DEEDOOP_CONFIG` | `/config` | Where the index database lives |
| `DEEDOOP_MNT` | `/mnt` | Where the host's `/mnt` is mounted |
| `DEEDOOP_PORT` | `8080` | Web UI port |
| `DEEDOOP_ADMIN_PASSWORD` | (none) | First run only: creates the admin (user name `admin`). Ignored once an admin exists |
| `DEEDOOP_TRUSTED_PROXIES` | (none) | Comma-separated reverse-proxy addresses or networks whose `X-Forwarded-For`/`-Proto` headers are believed |
| `DEEDOOP_HTTPS` | `off` | `on` serves HTTPS on the web UI port instead of HTTP |
| `DEEDOOP_TLS_CERT`, `DEEDOOP_TLS_KEY` | `/config/tls/cert.pem`, `/config/tls/key.pem` | Your certificate (with any intermediates) and its key. If missing or unusable, deedoop uses a self-signed certificate in `/config/tls/self-signed.*` |
| `DEEDOOP_THUMBS` | `/config/thumbs` | Thumbnail and video frame cache (one frame per video, made with ffmpeg the first time it is shown). `/tmp/deedoop-thumbs` keeps it in RAM (rebuilt after a restart), useful when `/config` is on the array. A path under `/mnt` is ignored |
| `DEEDOOP_INDEX_RAM` | (none) | A folder in RAM (for example `/tmp/deedoop-index`) to keep the index in; `/config/deedoop.db` becomes its saved copy. See [Keep the index in RAM](install-unraid.md#no-cache-pool). Not `/config` and nothing under `/mnt` |
| `DEEDOOP_INDEX_SAVE_MINUTES` | `60` | With `DEEDOOP_INDEX_RAM`: how often the index is saved to `/config` while a job runs (at least 5); it is also saved after every job and at a stop |
| `DEEDOOP_THUMB_CACHE_MB` | `1024` | Size limit of the thumbnail cache, checked once a day; the ones looked at least recently go first |
| `DEEDOOP_UMASK` | `000` | Octal umask for folders deedoop creates in writable folders (quarantine, plan destinations): `000` gives 777 like Unraid's shares, `002` gives 775. Files keep their own mode |
| `DEEDOOP_UNRAID_VAR` | `/var/local/emhttp/var.ini` | Where deedoop reads Unraid's array status, for an unusual mount. Only the `mdResync…` fields are read |
| `DEEDOOP_TLS_NAMES` | (none) | Comma-separated extra host names and IP addresses for the self-signed certificate, for example `tower.local,192.168.1.10` |

With HTTPS on, deedoop serves `https://` on the web UI port. Plain `http://` on the same port gets only a redirect to `https://` (no page, no cookie), so Unraid's **WebUI** link and old bookmarks keep working. You can still change the template's **WebUI** link to `https://[IP]:[PORT:8080]/` to skip the redirect. The self-signed certificate is valid for about 13 months and is renewed on a container restart within its last 30 days. deedoop does not send HSTS: with a self-signed certificate it would make the browser warning impossible to pass.

**Upgrading from 0.6.0 or earlier:** `DEEDOOP_PASSWORD` was the basic-auth password before 0.6.5. If you had set the old **Password** (`DEEDOOP_PASSWORD`), it becomes the admin password (user name `admin`) on the first start; then remove the variable. Basic auth is gone.
