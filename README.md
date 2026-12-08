# Calibre-Web on-demand PDF Docker Mod

Adds a **PDF (converted from EPUB)** entry to the Calibre-Web book download dropdown. Clicking it starts a conversion in a background thread and shows a small in-page toast — animated progress bar, current conversion stage, and elapsed time — while the book page stays fully usable. When the conversion finishes, the download starts automatically. Refreshing or navigating away does not interrupt the conversion: coming back to the book page brings the toast back with live progress. The generated PDF is kept for a configurable retention period and then removed from the temporary directory. It is not added to the Calibre library.

## Compatibility and behavior

- Intended for LinuxServer.io `calibre-web` with the `universal-calibre` mod.
- Patch anchors currently target the Calibre-Web 0.6.27 source layout. The init script checks every anchor and is idempotent.
- If the upstream source no longer matches, the patch logs a warning and Calibre-Web continues to start without the added PDF feature. Review/update the patcher for the new source layout.
- Requires a local library, an EPUB source, and a working `ebook-convert` executable configured in Calibre-Web's External Binaries settings.
- Google Drive-backed libraries are not supported.
- The toast UI requires JavaScript. Without it, clicking the entry falls back to a self-refreshing status page that also shows the current stage.
- Conversions keep running while you browse elsewhere; the toast only appears on the book's page. Task state is in memory, so restarting the container cancels running conversions.

## Configure Compose

Keep your existing `linuxserver/mods:universal-calibre` mod and append this mod after it, separated by `|`:

```yaml
environment:
    - DOCKER_MODS=linuxserver/mods:universal-calibre|ghcr.io/theasel/calibre-web-pdf:latest
```

Then recreate the service:

```bash
docker compose pull calibre-web
docker compose up -d --force-recreate calibre-web
```

LinuxServer downloads/applies the mod when the container starts. Your regular image update workflow can remain `docker compose pull` followed by `docker compose up -d`; the mod's `latest` tag is fetched on container startup as well.

## Verify

```bash
docker logs --tail=200 calibre-web
```

Look for `[calibre-web-pdf] On-demand PDF patch is ready.` Also verify `ebook-convert`:

```bash
docker exec calibre-web ebook-convert --version
```

In Calibre-Web, set **Admin → Basic Configuration → External Binaries → Path to Calibre Binaries** to the directory containing `ebook-convert` (commonly `/usr/bin/`), if not already configured.

Open a book that has an EPUB but no stored PDF. Its Download dropdown should offer **PDF (converted from EPUB)**. Clicking it shows a toast with an animated progress bar, the current conversion stage, and elapsed time; the download starts automatically when the conversion finishes. Try refreshing the page mid-conversion — the toast reappears with live progress.
