# Install deedoop on Unraid (private)

deedoop is not in Community Applications, and its image
`ghcr.io/steverodrigue/deedoop` is private. You install it from the template in
this repo, after signing your Unraid server in to GitHub's registry. Nothing
here publishes anything.

You need: Unraid 6.10 or later, a terminal on the server (the `>_` icon in the
web UI, or SSH), and a GitHub account that can read the package.

Each step below does one thing. Step 1 is on github.com, steps 2 to 5 in the
Unraid terminal, steps 6 to 8 in the Unraid web UI.

## 1. Create a read-only GitHub token (on github.com)

The server signs in to GitHub's registry with a token, not your password.

| What | Value |
|---|---|
| Token type | **Personal access token (classic)**. The registry does not accept fine-grained tokens ([GitHub docs](https://docs.github.com/en/packages/learn-github-packages/about-permissions-for-github-packages#about-scopes-and-permissions-for-package-registries)) |
| Scope | **`read:packages`** only: it can download images and nothing else |
| Expiration | **90 days**. Avoid "No expiration" |

1. Open <https://github.com/settings/tokens/new> (Settings > Developer settings >
   Personal access tokens > **Tokens (classic)**).
2. **Note**: `unraid deedoop pull`. **Expiration**: 90 days.
3. Under **Select scopes**, tick **only** `read:packages`. Leave `repo`,
   `write:packages` and every other box empty.
4. Click **Generate token** and copy it (it starts with `ghp_`). GitHub shows it
   once; you only need it for step 3.

## 2. Open the Unraid terminal

In the Unraid web UI, click the `>_` icon at the top right (or connect with
SSH as `root`). Steps 3 to 5 run here.

## 3. Sign in to ghcr.io with the token

Replace `YOUR_GITHUB_LOGIN`, run these lines, and paste the token when the
cursor waits (nothing is shown):

```sh
read -rs GHCR_TOKEN
printf '%s' "$GHCR_TOKEN" | docker login ghcr.io -u YOUR_GITHUB_LOGIN --password-stdin
unset GHCR_TOKEN
```

You should see `Login Succeeded`. The token stays out of the shell history.

**After a reboot this sign-in is gone** (Unraid keeps `/root` in memory).
deedoop keeps running, but updates fail until you repeat this step. To stay
signed in, see [Staying signed in](#staying-signed-in).

## 4. Download the image

```sh
docker pull ghcr.io/steverodrigue/deedoop:latest
```

If this fails with `denied` or `unauthorized`, redo step 3 (wrong login,
expired token, or a scope other than `read:packages`).

## 5. Add the template

Still in the Unraid terminal:

```sh
wget -O /boot/config/plugins/dockerMan/templates-user/my-deedoop.xml \
  https://raw.githubusercontent.com/SteveRodrigue/deedoop/main/unraid/deedoop.xml
```

This is the last terminal command; you can close the terminal. (Without the
terminal: copy [`unraid/deedoop.xml`](../unraid/deedoop.xml) through the
`flash` share as `config/plugins/dockerMan/templates-user/my-deedoop.xml`.)

## 6. Create the container (Unraid web UI)

1. **Docker** tab > **Add Container**, then pick **deedoop** in the **Template**
   list.
2. Check the settings in the table below. The defaults are fine for a first look.
3. Click **Apply**.

| Setting | Default | What it is |
|---|---|---|
| Web UI port | `8080` | Port of the web UI on the server |
| Disks and shares | `/mnt` → `/mnt`, **Read Only - Slave** | What deedoop can see. Read-only means it cannot change a file, whatever happens in the app. To allow changes in some folders, see [Let deedoop change files](#let-deedoop-change-files) |
| Appdata | `/mnt/user/appdata/deedoop` → `/config` | The index database and, with HTTPS, the `tls` folder. Keep it on the cache pool |
| Unraid array status | `/var/local/emhttp` → `/var/local/emhttp`, **Read Only** | Optional. Lets deedoop pause while Unraid checks or rebuilds parity; see [Parity checks](#parity-checks) |
| Admin password (first run only) | empty | Creates the `admin` account on first start. Ignored afterwards |
| HTTPS | `off` | `on` serves HTTPS on the same port |
| Certificate names (advanced) | empty | Extra names and IPs for the self-signed certificate, like `tower.local,192.168.1.10` |
| UMASK (advanced) | `000` | Mode of folders deedoop creates in writable folders: `000` gives 777 like Unraid, `002` gives 775 |
| Trusted proxies (advanced) | empty | Only behind a reverse proxy such as SWAG or Nginx Proxy Manager |

The template also runs the container as `nobody:users` (99:100) with a
read-only root filesystem, a private `/tmp`, no Linux capabilities and
`no-new-privileges` (**Extra Parameters**, in the advanced view). Leave them.
`--cpu-shares=256` there gives other containers the CPU first; see
[Sharing the server](#sharing-the-server-with-other-containers).

## 7. Create the admin account

1. Open `http://<server>:8080` (`https://` if you turned HTTPS on). deedoop
   asks for a **setup code**.
2. Get it from the container log: on the **Docker** tab, click the deedoop
   icon > **Logs**, and copy the code at the end of the line
   `deedoop has no admin account yet. … setup code: XXXX-XXXX-XXXX-XXXX`.
   Or in the terminal: `docker logs deedoop 2>&1 | grep "setup code" | tail -1`.
3. Enter the code and click **Continue**. A code lasts 60 minutes; after that,
   reload the page and a new one is written to the log.
4. Choose your user name and password, and click **Create the admin account**.

(Or fill **Admin password (first run only)** in step 6, and remove it once you
have signed in.)

## 8. Start a scan

In deedoop's **Setup**, tick your shares, then start a scan from the
**Dashboard**.

The first scan reads every file once, so on a large array it can take many
hours, even days. It runs in the background: the web UI stays usable, a bar at
the bottom of each page shows how far it is, and you can pause or stop it (it
carries on from where it was). Later scans only read new and changed files and
are much quicker.

## Sharing the server with other containers

A scan reads the same disks as Plex, the \*arr apps and your other containers,
and writes its index next to their appdata. If they stutter or time out while
deedoop scans:

1. **Keep Setup > Disk mode > Sharing the server on Gentle** (the default from
   0.12.0). deedoop then reads at the lowest I/O priority (only when no other
   program is waiting on that disk), keeps each disk about **50% busy** (the
   Busy column of the monitor at the top right; change the number there), and
   writes its index every 10 seconds instead of every 2. When Plex, a parity
   update or the index keeps a disk busier, deedoop slows down on that disk by
   itself. You can choose a fixed cap in MB/s instead (40 MB/s before this
   option existed). **Full speed** is for when nothing else needs the server,
   for example a scheduled night scan.
2. **Leave "Step aside while another app reads a disk" on** (from this
   version). When Jellyfin plays a film, or Plex loads posters, from a disk
   deedoop is reading, deedoop stops reading that disk until no other app has
   read it for 15 seconds; its other disks keep their pace. A film or a long
   library scan holds that disk's part of the scan for as long as it runs. The busy
   target alone shared the disk's time half and half, and each of deedoop's
   seeks between the player's reads made the player wait. deedoop tells the
   two apart from the kernel's counters (the bytes each disk read and the
   bytes deedoop read); the scan log says when it steps aside.
3. **Give deedoop a lower CPU share.** Docker gives every container the same
   share of the CPU, whatever priority the programs inside run at, so
   deedoop's ffmpeg and ExifTool compete with a Jellyfin transcode as equals.
   Add `--cpu-shares=256` to **Extra Parameters** (advanced view; the template
   has it from this version, but a container you already created keeps its
   own settings): under load deedoop then gets about a tenth of a default
   container's share, and all the CPU the others leave idle. Setup says
   when the share is still the default. A gentle scan also runs ffmpeg with
   one thread instead of one per core.
4. **Lower the busy target, or read fewer disks at once.** At 50% busy the
   benchmark proposes as many disks as fit in half the speed your controller
   and CPU delivered, often all of them. If your other containers still
   stutter, try 30%, or one disk at a time, the quietest.
5. **Keep the index on a pool, not the array.** In **Shares > appdata**, the
   primary storage should be your cache pool with no move to the array (no pool:
   see [No cache pool](#no-cache-pool)). An
   index on an array disk makes every write update parity too. Setup warns when
   it finds deedoop's database on an array disk.
6. **Optional: map `/config` to the pool directly**, for example
   `/mnt/cache/appdata/deedoop` instead of `/mnt/user/appdata/deedoop`. The
   `/mnt/user` path goes through Unraid's share layer (`shfs`), which every
   container goes through; the direct path takes deedoop's writes off it. Stop
   the container before you change the path; the files are the same.

### No cache pool

Without a pool, the index lives on an array disk, and each write there also
reads and writes parity. From 0.13.1 deedoop notices this and, during a scan,
keeps new files and hashes in memory and writes them **about once a minute** in
one go; SQLite also copies its log into the database about once a minute
instead of every 4 MB. A crash or power cut loses at most that minute of
reading, which the next scan redoes. What you can do on top:

1. **Best: give deedoop a small SSD outside the array.** Even an old 120 GB SSD
   is plenty (the index of about 2 million files is under 1 GB). Add it as a
   pool (**Main > Add Pool**), or mount it with the Unassigned Devices plugin
   and map **Appdata** to its folder, for example
   `/mnt/disks/ssd/appdata/deedoop`. No parity, no array disk kept busy.
2. **Map Appdata to the array disk directly.** In **Shares > appdata**, press
   **Compute** to see which disk holds it (say `disk1`), stop deedoop, and set
   **Appdata** to `/mnt/disk1/appdata/deedoop`. Same files, but deedoop's writes
   skip Unraid's share layer, which all containers go through.
3. **Keep thumbnails in RAM.** Add a Variable `DEEDOOP_THUMBS` =
   `/tmp/deedoop-thumbs` (the template has it under advanced settings). They
   are rebuilt after a restart; `DEEDOOP_THUMB_CACHE_MB` caps them (default
   1024).
4. Keep **Gentle**. Its busy target slows a disk down while it also holds the
   index and the index is being written.

5. **Keep the index in RAM, with a copy saved in Appdata** (from 0.42). Add a
   Variable `DEEDOOP_INDEX_RAM` = `/tmp/deedoop-index` (the template has it
   under advanced settings) and add `--stop-timeout 120` to **Extra
   Parameters**. Pages then read the index from memory: on a 2-million-file
   index every page answers in under a tenth of a second, also during a scan,
   where the same pages took seconds to minutes from the array disk. It needs
   about twice the index's size in free RAM (the Dashboard's **Index size**;
   about 2 GB for 2 million files).

   deedoop saves the index to `/config/deedoop.db` after every job, every hour
   while a job runs (`DEEDOOP_INDEX_SAVE_MINUTES`), hourly when idle and
   anything changed, and when the container stops. Each save writes the whole
   index once, in order, to a temporary file and then replaces the old copy, so
   a power cut during a save keeps the previous copy. At the next start deedoop
   copies the saved index back into RAM (seconds to a minute). A power cut or
   crash loses what was indexed since the last save, which the next scan finds
   again, and, for a change running at that moment, its list of what it moved
   since the last save (the moved files stay in the `.deedoop-quarantine`
   folder of each disk). The Dashboard shows when the index was last saved.
   Your account, sessions and settings are always written to Appdata at once
   (`deedoop-web.db`).

   `/tmp` inside the container is RAM already (the template runs it with
   `--tmpfs /tmp`). To keep the RAM copy across container restarts too (an
   update still restarts it), map a Path of the host's RAM, for example host
   `/tmp/deedoop` to container `/ram`, and use `DEEDOOP_INDEX_RAM` = `/ram`.

How much the I/O priority helps depends on each disk's I/O scheduler (on the
Unraid terminal: `cat /sys/block/sdX/queue/scheduler`). `bfq` honours it fully,
`mq-deadline` mostly; the read cap works whatever the scheduler.

## Parity checks

A parity check (or a parity sync, a data rebuild, a disk clear) reads every
disk of the array for hours, like a scan. Running both at once slows both down,
and each write deedoop makes on the array, to its index or by moving a file,
also updates parity. So deedoop waits while Unraid works on the array:

- A running scan or change **pauses** when the operation starts and carries on
  by itself when it ends. A job you start meanwhile waits in the queue. The
  status bar and the Dashboard say what it waits for and how far Unraid is.
- When Unraid pauses its own check (its **Pause** button, or the Parity Check
  Tuning plugin outside its hours), deedoop carries on.
- **Run anyway** on the Dashboard lets the job share the disks this time.
- The **benchmark** never runs during such an operation, whatever the setting:
  its numbers would include Unraid's reads. It can't be started then, and one
  that is running stops (run it again afterwards).
- **Setup > Unraid parity checks** turns the waiting off and shows whether
  deedoop can see the array status.

deedoop learns this from `/var/local/emhttp/var.ini`, where Unraid keeps the
array state in RAM (reading it never spins up a disk). The template mounts
**Unraid array status**: `/var/local/emhttp` to the same path, **Read Only**.
If your container was created before this option existed, add it: **Docker** tab > deedoop >
**Edit** > **Add another Path, Port, Variable, Label or Device**, Config Type
**Path**, Container Path and Host Path `/var/local/emhttp`, Access Mode
**Read Only**, then **Apply**. Without it deedoop can't tell whether a parity check is
running and never waits: a scan during a check can make both very slow and
deedoop's pages unresponsive. The Dashboard and Setup show a warning until the
path is added (or until you untick the option, for example on a server that is
not Unraid).

That file also holds settings of the Unraid web UI, including its form token.
deedoop reads only the four `mdResync…` fields that describe the operation and
drops every other line as it reads; nothing else is stored, logged or shown.
The folder is mounted read-only, so deedoop cannot change it.

## Let deedoop change files

Read-only is the default on purpose. Keep **Disks and shares** (`/mnt`) on
**Read Only - Slave** for good, and give deedoop write access only to the
folders you want it to clean. Two things are needed:

1. **A writable folder per disk path to clean** (Unraid web UI). Edit the
   deedoop container and click **Add another Path, Port, Variable, Label or
   Device**:
   - **Config Type**: Path
   - **Name**: for example `Writable Photos disk1`
   - **Container Path** and **Host Path**: the **same** folder, for example
     `/mnt/disk1/Photos`
   - **Access Mode**: **Read/Write - Slave**

   Add one per disk that holds the share (Photos on disk1, disk2 and disk5
   means three paths). deedoop's **Setup > Changes to your files > How to make
   a folder writable** lists the exact disk paths for each share you scan. A
   subfolder works too (`/mnt/disk2/Photos/Takeout`), and so does a whole disk
   (`/mnt/disk3`).
2. **Allow changes** (deedoop). Sign in as the admin and tick **Allow
   changes** in **Setup**.

Setup then lists the folders deedoop can change. Everything else stays
read-only: you can still mark copies there, but the Changes screen shows them
as skipped before anything starts.

**Why disk paths, never `/mnt/user`.** On Unraid the same file is both
`/mnt/user/Photos/a.jpg` (the share layer, shfs) and `/mnt/disk1/Photos/a.jpg`
(the disk). deedoop indexes and changes files by their disk path, and copying
a file from one of its names onto the other can truncate it. A read/write
mount under `/mnt/user` (or `/mnt/user0`) is ignored and Setup says so. A plan
that copies a file from another device into a share writes it on a writable
disk that already holds the share.

**Why the same path on both sides.** The index stores disk paths, so the
writable folder must appear inside the container where the read-only `/mnt`
shows it. Linux also refuses a rename or a hardlink between two mounts, even of
the same disk. deedoop knows this: the quarantine goes in the share folder on
that disk, or at the top of the writable folder when only a subfolder is
writable, so a removal is always an instant rename. **Replace with a hardlink**
needs the kept copy in the same writable folder, and a plan move between two
writable folders is copied, checked, and the original quarantined.

**Permissions.** deedoop runs as `nobody:users` (99:100), like your shares.
A file it cannot change (one written by a container running as root, for
example) is listed as skipped on the Changes screen; **Tools > New
Permissions** on the share fixes that. Folders deedoop creates (quarantine,
plan destinations) get mode 777, Unraid's convention, so your SMB users can
keep using them; set **UMASK** (advanced view) to `002` for 775. Files keep
their own owner and mode.

**If Setup lists a whole disk you did not add.** Older Docker versions (before
25, as in Unraid 6.12) do not make the disks under a read-only `/mnt`
read-only too. deedoop shows the truth: if Setup lists `/mnt/disk1` without
you adding it, the container can write there. Upgrade Unraid, or turn
**Allow changes** off.

**Upgrading from 0.17 or earlier with `/mnt` on Read/Write.** It still works,
but Setup warns that the whole of `/mnt` is writable. Set it back to **Read
Only - Slave** and add the folders as above.

## HTTPS

Set **HTTPS** to `on`. deedoop uses `cert.pem` and `key.pem` from
`/mnt/user/appdata/deedoop/tls/` if you put them there, otherwise it makes a
self-signed certificate (your browser warns once; Setup shows the fingerprint
to compare). The Docker tab's **WebUI** link still says `http://`, and that
is fine: plain `http://` on that port only answers with a redirect to
`https://`. If you prefer to skip the redirect, edit the container in the
advanced view and change **WebUI** to `https://[IP]:[PORT:8080]/`.

## Updating

Unraid checks for updates without your sign-in, so for a private image the
Docker tab may say the update status is **not available** instead of offering
an update. To update:

1. Sign in again if the server rebooted since (step 3).
2. Docker tab, switch to the **Advanced View**, and click **force update** on
   deedoop. Or, in the terminal: `docker pull ghcr.io/steverodrigue/deedoop:latest`,
   then edit the container and click **Apply**.

The first start after an update, or after the container stopped in the middle
of a scan, can take a while on a big index: deedoop may need to upgrade its
database or fold a large write-ahead log back into it, which means writing
several GB to the appdata disk. Meanwhile the web UI shows a **getting its
database ready** page that reloads by itself and says what it is doing (step x
of y, a progress bar and the time left for the big steps, and the deedoop version
at the bottom), and the container log shows each step. If little space is free
next to the index, the page warns before the big steps start. If the database
cannot be opened, the page says why and what to do. Leave it running if you can:
the biggest steps work in batches and pick up where they stopped after a
restart, but a step that was half-way through a batch redoes that batch. A scan
that was running carries on from its phase once deedoop is ready.

Each version is also tagged (`ghcr.io/steverodrigue/deedoop:0.10.0`, …). To stay
on one, or to roll back, change **Repository** in the template to that tag.

## Staying signed in

Optional. This keeps the token on the flash drive, which anyone who can read
the `flash` share can copy, so keep that share private (Main > click **Flash** >
**SMB Security Settings** > Export: **No**, or Private) and keep the token to `read:packages`.

1. After `docker login` (step 3), save the sign-in on the flash drive:

   ```sh
   mkdir -p /boot/config/deedoop
   cp /root/.docker/config.json /boot/config/deedoop/docker-config.json
   ```

2. Restore it at boot by adding these lines to `/boot/config/go`, before the
   `emhttp` line:

   ```sh
   mkdir -p /root/.docker
   install -m 600 /boot/config/deedoop/docker-config.json /root/.docker/config.json
   ```

When the token expires, make a new one, sign in again and copy the file again.
To undo: delete `/boot/config/deedoop/docker-config.json`, remove the two lines
from `go`, revoke the token on GitHub.

## The icon

The template's icon is `unraid/deedoop-icon.png` in this repo, loaded from
`raw.githubusercontent.com`. The repo is public, so the icon shows without
publishing the image or listing deedoop anywhere. Unraid downloads it once and
caches it. If the server cannot reach GitHub, the Docker tab shows a generic
icon; nothing else is affected.

## Removing deedoop

Docker tab > deedoop > **Remove** (tick removing the image too). Then delete
`/mnt/user/appdata/deedoop` (the index) and
`/boot/config/plugins/dockerMan/templates-user/my-deedoop.xml`. Files
deedoop put in quarantine live in `.deedoop-quarantine` folders inside your
shares: empty the quarantine in the app first, or delete those folders.
Finally, `docker logout ghcr.io` and revoke the token on GitHub.
