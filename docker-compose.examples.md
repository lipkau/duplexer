# Docker Compose Examples for Duplexer

`ghcr.io/lipkau/duplexer:1` follows the newest 1.x release. Pin a full version from the
[releases](https://github.com/lipkau/duplexer/releases) instead to update only when you choose to. The README lists
the [available tags](README.md#quick-start-with-docker) and the
[environment variables](README.md#environment-variables). The image has its own health check.

## Minimal Example

```yaml
# compose.yaml
services:
  duplexer:
    image: ghcr.io/lipkau/duplexer:1
    restart: unless-stopped
    volumes:
      - ./scans:/ingest
      - ./completed:/completed
```

Drop a scan into `scans/`. Once it has stopped changing for 5 seconds, the interleaved PDF appears in `completed/`
and the original moves to `scans/archive/` (or to `scans/failed/` if it can't be processed):

```bash
# Duplexer runs as UID 1000 and must be able to write to both folders.
# Create them first: Docker would create missing ones owned by root.
# Your group keeps write access, so you can still drop scans in.
mkdir -p scans completed
chmod 775 scans completed
sudo chown 1000:"$(id -g)" scans completed

docker compose up -d
cp scan.pdf scans/
docker compose logs -f duplexer
```

Duplexer's output files get the mode of any new file. With Docker's default umask, 022, that is 0644, so any user who
can open `completed/` can read them.

## Integration with paperless-ngx

Duplexer writes straight into paperless-ngx's consume folder, which paperless then picks up like any other new file.
Add the `duplexer` service to the Compose file you run paperless-ngx with; for that file, start from one of
[paperless-ngx's own Compose files](https://github.com/paperless-ngx/paperless-ngx/tree/main/docker/compose).

```yaml
# compose.yaml of your paperless-ngx installation
services:
  # broker, db, webserver ... from paperless-ngx's Compose file

  duplexer:
    image: ghcr.io/lipkau/duplexer:1
    restart: unless-stopped
    volumes:
      - ./duplex-scans:/ingest
      # The same folder paperless-ngx mounts as /usr/src/paperless/consume
      - ./consume:/completed
    environment:
      # A scan with an odd page count gets a blank last back page instead of moving to failed
      INSERT_BLANK_LASTBACK: "true"
```

Point the scanner's manual-duplex output at `duplex-scans/` and keep single-sided scans going to `consume/` directly.
As in the minimal example, create `duplex-scans/` before starting so that both UID 1000 and you can write to it, and
let UID 1000 write to `consume/`. With the default umask, paperless-ngx can read Duplexer's output whatever its
`USERMAP_UID`, but it must also be able to write to `consume/` to remove the files it has consumed.
