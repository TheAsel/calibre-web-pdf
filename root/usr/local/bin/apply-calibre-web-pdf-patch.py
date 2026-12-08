#!/usr/bin/env python3
import re
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
#
# Edit these values, push the change so the mod image rebuilds, then restart
# the container. All values are re-applied on every container start, so a
# plain restart is enough for changes to take effect.
# ---------------------------------------------------------------------------
# How often a client may START a PDF conversion, as a flask-limiter rule
# (e.g. "25 per hour" or "50 per day"). Beyond the limit: HTTP 429.
RATE_LIMIT = "60 per hour"
# Maximum seconds a single ebook-convert run may take before it is killed.
CONVERSION_TIMEOUT = 600
# Seconds a generated PDF stays available for download after conversion.
PDF_RETENTION = 3600
# Maximum number of conversions allowed to run at the same time.
MAX_CONCURRENT_CONVERSIONS = 2

if (
    not isinstance(RATE_LIMIT, str)
    or not RATE_LIMIT.strip()
    or any(ch in RATE_LIMIT for ch in '"\\\n')
    or any(ord(ch) < 32 for ch in RATE_LIMIT)
):
    raise SystemExit(
        "RATE_LIMIT must be a non-empty, single-line flask-limiter rule "
        'without quotes, backslashes, or control characters, e.g. "60 per hour"'
    )
if not isinstance(CONVERSION_TIMEOUT, int) or CONVERSION_TIMEOUT <= 0:
    raise SystemExit("CONVERSION_TIMEOUT must be a positive whole number of seconds")
if not isinstance(PDF_RETENTION, int) or PDF_RETENTION <= 0:
    raise SystemExit("PDF_RETENTION must be a positive whole number of seconds")
if not isinstance(MAX_CONCURRENT_CONVERSIONS, int) or MAX_CONCURRENT_CONVERSIONS <= 0:
    raise SystemExit("MAX_CONCURRENT_CONVERSIONS must be a positive whole number")

ROOT = Path("/app/calibre-web")
WEB = ROOT / "cps" / "web.py"
DETAIL = ROOT / "cps" / "templates" / "detail.html"

# Snapshot taken before the first write so a broken result can be rolled back.
WEB_ORIGINAL = WEB.read_text(encoding="utf-8")


def replace_once(path: Path, old: str, new: str, label: str, marker: str = "") -> None:
    text = path.read_text(encoding="utf-8")
    if new in text or (marker and marker in text):
        print(f"{label}: already patched")
        return
    count = text.count(old)
    if count == 0:
        raise SystemExit(f"Cannot patch {path}: expected anchor not found ({label}).")
    if count != 1:
        raise SystemExit(f"Cannot patch {path}: anchor occurs {count} times ({label}).")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print(f"{label}: patched")


replace_once(
    WEB,
    "import os\nimport json\nimport mimetypes\n",
    "import os\nimport json\nimport mimetypes\nimport shutil\nimport subprocess\nimport tempfile\nimport threading\nimport time\n",
    "web.py imports",
)
replace_once(
    WEB,
    "from flask import Blueprint, jsonify, request, redirect, send_from_directory, make_response, flash, abort, url_for\n",
    "from flask import Blueprint, jsonify, request, redirect, send_from_directory, send_file, make_response, flash, abort, url_for\n",
    "Flask send_file import",
)

# The generated code lives between two fixed upstream anchors. Replacing the
# whole block (instead of only inserting when absent) lets configuration
# changes take effect when an already-patched container is restarted with a
# newer mod image.
route_prefix = "    return get_download_link(book_id, book_format, client)\n\n\n"
route_suffix = "@web.route('/send/<int:book_id>/<book_format>/<int:convert>', methods=[\"POST\"])\n"

# Note: this block is embedded verbatim into web.py. Avoid backslash escapes
# in its string literals; where one is needed (see the join below), write it
# double-escaped so the generated code receives the correct escape.
route_block = """PDF_RATE_LIMIT = "__RATE_LIMIT__"
PDF_CONVERSION_TIMEOUT = __CONVERSION_TIMEOUT__
PDF_RETENTION = __PDF_RETENTION__
PDF_MAX_CONCURRENT = __MAX_CONCURRENT__

pdf_tasks = {}
pdf_tasks_lock = threading.Lock()


def _pdf_escape(text):
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _pdf_sweep_tasks(now):
    # Caller must hold pdf_tasks_lock. Converting tasks are skipped: the
    # subprocess timeout guarantees the worker thread finishes on its own.
    for task_id in list(pdf_tasks):
        task = pdf_tasks[task_id]
        if (
            task["status"] != "converting"
            and task["finished"] is not None
            and now - task["finished"] > PDF_RETENTION
        ):
            shutil.rmtree(task["temp_dir"], ignore_errors=True)
            del pdf_tasks[task_id]


# Benign headless-converter chatter (QtWebEngine GPU probing on a machine
# without a GPU, CSS-engine notices). Kept out of the displayed stage, but
# still captured in the error-detail buffer. Extend as new noise appears.
_PDF_NOISE = (
    "GPUInfo",
    "Unable to detect GPU vendor",
    "QVulkanInstance",
    "createPlatformVulkanInstance",
    "QRhiGles2",
    "WebEngineContext is used before",
    "No suitable graphics backend found",
    "libpng warning",
    "Ignoring CSS rule with invalid selector",
)


def _pdf_read_stream(stream, task, lines):
    # Runs in the worker's own thread. Keeps the most recent converter output
    # line as the task's "stage" and a capped tail of lines for error logs.
    try:
        for line in iter(stream.readline, ""):
            line = line.strip()
            if not line:
                continue
            lines.append(line)
            if len(lines) > 200:
                del lines[:-200]
            if any(marker in line for marker in _PDF_NOISE):
                continue
            with pdf_tasks_lock:
                task["stage"] = line[-160:]
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _pdf_convert_worker(task, converter_path, source_path):
    process = None
    output_lines = []
    try:
        process = subprocess.Popen(
            [converter_path, source_path, task["path"]],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        reader = threading.Thread(
            target=_pdf_read_stream,
            args=(process.stdout, task, output_lines),
            name=f"pdf-stage-{task['book_id']}",
            daemon=True,
        )
        reader.start()
        try:
            process.wait(timeout=PDF_CONVERSION_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            with pdf_tasks_lock:
                log.error("PDF conversion timed out for book %s", task["book_id"])
                task["status"] = "failed"
                task["error"] = "PDF conversion timed out."
                task["finished"] = time.monotonic()
                shutil.rmtree(task["temp_dir"], ignore_errors=True)
            return
        reader.join(timeout=2)
        with pdf_tasks_lock:
            if process.returncode == 0 and os.path.isfile(task["path"]):
                task["status"] = "done"
            else:
                details = "\\n".join(output_lines[-50:])[-2000:] or "No converter output"
                log.error("PDF conversion failed for book %s: %s", task["book_id"], details)
                task["status"] = "failed"
                task["error"] = "PDF conversion failed. Check the Calibre-Web logs for details."
                shutil.rmtree(task["temp_dir"], ignore_errors=True)
            task["finished"] = time.monotonic()
    except Exception:
        with pdf_tasks_lock:
            log.exception("PDF conversion crashed for book %s", task["book_id"])
            task["status"] = "failed"
            task["error"] = "PDF conversion failed unexpectedly. Check the Calibre-Web logs."
            task["finished"] = time.monotonic()
            shutil.rmtree(task["temp_dir"], ignore_errors=True)
    finally:
        if process is not None and process.poll() is None:
            try:
                process.kill()
                process.wait()
            except Exception:
                pass


def _pdf_status_page(heading, message, book_id, meta_content=None, download_href=None):
    book_url = url_for("web.show_book", book_id=book_id)
    refresh_tag = ""
    if meta_content is not None:
        refresh_tag = '<meta http-equiv="refresh" content="' + str(meta_content) + '">'
    download_link = ""
    if download_href is not None:
        download_link = '<p><a href="' + download_href + '">Download PDF now</a></p>'
    return (
        "<!doctype html>"
        '<html lang="en">'
        "<head>"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        + refresh_tag
        + "<title>PDF conversion</title>"
        + "<style>"
        + "body { font-family: system-ui, sans-serif; background: #f2f2f2; color: #222; "
        + "display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }"
        + ".pdf-card { background: #fff; border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,.2); "
        + "padding: 1.5rem 2rem; max-width: 32rem; margin: 1rem; }"
        + ".pdf-card h1 { font-size: 1.4rem; margin-top: 0; }"
        + ".pdf-card a { color: #0b5cad; }"
        + "</style>"
        + "</head>"
        + "<body>"
        + '<div class="pdf-card">'
        + "<h1>" + heading + "</h1>"
        + "<p>" + message + "</p>"
        + download_link
        + '<p><a href="' + book_url + '">Back to the book</a></p>'
        + "</div>"
        + "</body>"
        + "</html>"
    )


@web.route("/download-pdf/<int:book_id>")
@login_required_if_no_ano
@download_required
@limiter.limit(PDF_RATE_LIMIT, key_func=get_remote_address)
def download_pdf(book_id):
    # Start (or reuse) an on-demand EPUB-to-PDF conversion for this book.
    book = calibre_db.get_filtered_book(book_id, allow_show_archived=True)
    if not book:
        abort(404)

    # This implementation deliberately supports local Calibre libraries only.
    if config.config_use_google_drive:
        abort(503, description="On-demand PDF conversion requires a local library.")

    epub_data = next((item for item in book.data if item.format.upper() == "EPUB"), None)
    if not epub_data:
        abort(404, description="This book has no EPUB source.")

    converter_path = resolve_binary_path(
        config.config_converterpath, ["ebook-convert"]
    )
    if not converter_path:
        abort(503, description="Calibre ebook-convert is not configured or available.")

    library_root = os.path.realpath(config.get_book_path())
    source_path = os.path.realpath(
        os.path.join(library_root, book.path, epub_data.name + ".epub")
    )
    try:
        if os.path.commonpath((library_root, source_path)) != library_root:
            abort(404)
    except ValueError:
        abort(404)

    if not os.path.isfile(source_path):
        abort(404, description="The EPUB source file is unavailable.")

    with pdf_tasks_lock:
        _pdf_sweep_tasks(time.monotonic())
        task = pdf_tasks.get(book_id)
        reusable = task is not None and (
            task["status"] == "converting"
            or (task["status"] == "done" and os.path.isfile(task["path"]))
        )
        if reusable:
            result = {"status": task["status"]}
            if task["status"] == "done":
                result["url"] = url_for("web.download_pdf_file", book_id=book_id)
        else:
            running = sum(1 for t in pdf_tasks.values() if t["status"] == "converting")
            if running >= PDF_MAX_CONCURRENT:
                result = {
                    "status": "too_many",
                    "message": "Too many conversions are running. Please wait for them to finish and try again.",
                }
            else:
                temp_dir = tempfile.mkdtemp(prefix="calibre-web-pdf-")
                task = {
                    "book_id": book_id,
                    "status": "converting",
                    "temp_dir": temp_dir,
                    "path": os.path.join(temp_dir, f"{book_id}.pdf"),
                    "title": book.title,
                    "stage": None,
                    "error": None,
                    "started": time.monotonic(),
                    "finished": None,
                }
                pdf_tasks[book_id] = task
                threading.Thread(
                    target=_pdf_convert_worker,
                    args=(task, converter_path, source_path),
                    name=f"pdf-convert-{book_id}",
                    daemon=True,
                ).start()
                log.info(
                    "Started PDF conversion for book %s (requested by %s)",
                    book_id,
                    current_user.name if current_user.is_authenticated else "anonymous",
                )
                result = {"status": "converting"}

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(result)
    if result["status"] == "too_many":
        return _pdf_status_page(
            "Too many conversions running", result["message"], book_id
        )
    return redirect(url_for("web.download_pdf_status", book_id=book_id))


@web.route("/download-pdf-status/<int:book_id>")
@login_required_if_no_ano
@download_required
def download_pdf_status(book_id):
    # No-JavaScript fallback: a self-refreshing page showing conversion state.
    with pdf_tasks_lock:
        _pdf_sweep_tasks(time.monotonic())
        task = pdf_tasks.get(book_id)
        if task is None:
            return _pdf_status_page(
                "Conversion not found",
                "This conversion is no longer being tracked. Please start it again from the book page.",
                book_id,
            )
        if task["status"] == "converting":
            message = "This page refreshes automatically. Large books can take a few minutes."
            stage = task.get("stage")
            if stage:
                message = "Latest: " + _pdf_escape(stage) + "<br>" + message
            return _pdf_status_page(
                "Converting to PDF&hellip;",
                message,
                book_id,
                meta_content="3",
            )
        if task["status"] == "done" and os.path.isfile(task["path"]):
            file_url = url_for("web.download_pdf_file", book_id=book_id)
            return _pdf_status_page(
                "PDF ready",
                "The download should start automatically.",
                book_id,
                meta_content="0;url=" + file_url,
                download_href=file_url,
            )
        return _pdf_status_page(
            "PDF conversion failed",
            task["error"] or "PDF conversion failed. Check the Calibre-Web logs.",
            book_id,
        )


@web.route("/download-pdf-status-json/<int:book_id>")
@login_required_if_no_ano
@download_required
def download_pdf_status_json(book_id):
    # JSON variant of the status page, polled by the toast UI.
    with pdf_tasks_lock:
        _pdf_sweep_tasks(time.monotonic())
        task = pdf_tasks.get(book_id)
        if task is None:
            return jsonify(status=None)
        payload = {
            "status": task["status"],
            "stage": task.get("stage"),
            "elapsed": int(time.monotonic() - task["started"]),
            "error": task.get("error"),
        }
        if task["status"] == "done":
            payload["url"] = url_for("web.download_pdf_file", book_id=book_id)
    return jsonify(payload)


@web.route("/download-pdf-file/<int:book_id>")
@login_required_if_no_ano
@download_required
def download_pdf_file(book_id):
    # Stream a finished converted PDF. The file is kept until the retention
    # sweep removes it, so interrupted downloads can be retried.
    with pdf_tasks_lock:
        _pdf_sweep_tasks(time.monotonic())
        task = pdf_tasks.get(book_id)
        if task is None or task["status"] != "done" or not os.path.isfile(task["path"]):
            abort(404)
        output_path = task["path"]
        title = task["title"]
    response = send_file(
        output_path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"{title}.pdf",
        conditional=False,
    )
    response.headers["Cache-Control"] = "no-store"
    if current_user.is_authenticated:
        ub.update_download(book_id, int(current_user.id))
    log.info(
        "Delivered generated PDF for book %s to %s",
        book_id,
        current_user.name if current_user.is_authenticated else "anonymous",
    )
    return response


"""
route_block = (
    route_block.replace("__RATE_LIMIT__", RATE_LIMIT)
    .replace("__CONVERSION_TIMEOUT__", str(CONVERSION_TIMEOUT))
    .replace("__PDF_RETENTION__", str(PDF_RETENTION))
    .replace("__MAX_CONCURRENT__", str(MAX_CONCURRENT_CONVERSIONS))
)


def replace_block(path: Path, start: str, end: str, block: str, label: str) -> None:
    # Replace whatever sits between the two fixed anchors with block. Used so
    # that changes to generated content (config values, toast UI) are applied
    # in place when an already-patched container is restarted.
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(re.escape(start) + r"(.*?)" + re.escape(end), re.DOTALL)
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise SystemExit(
            f"Cannot patch {path}: expected {label} insertion point not found "
            f"exactly once (found {len(matches)})."
        )
    match = matches[0]
    if match.group(1) == block:
        print(f"{label}: already patched")
        return
    path.write_text(
        text[: match.start(1)] + block + text[match.end(1) :], encoding="utf-8"
    )
    print(f"{label}: patched")


replace_block(WEB, route_prefix, route_suffix, route_block, "PDF download route")

detail_anchor = """        entry.audio_entries = []
        for media_format in entry.data:
            if media_format.format.lower() in constants.EXTENSIONS_AUDIO:
                entry.audio_entries.append(media_format.format.lower())

        return render_title_template('detail.html',
"""
detail_patch = """        entry.audio_entries = []
        for media_format in entry.data:
            if media_format.format.lower() in constants.EXTENSIONS_AUDIO:
                entry.audio_entries.append(media_format.format.lower())

        has_epub = any(item.format.upper() == \"EPUB\" for item in entry.data)
        has_pdf = any(item.format.upper() == \"PDF\" for item in entry.data)
        entry.pdf_conversion_available = (
            has_epub
            and not has_pdf
            and not config.config_use_google_drive
            and bool(resolve_binary_path(
                config.config_converterpath, ["ebook-convert"]
            ))
        )

        return render_title_template('detail.html',
"""
replace_once(WEB, detail_anchor, detail_patch, "book detail availability flag")

replace_once(
    DETAIL,
    "{% if entry.data|length < 2 %}",
    "{% if entry.data|length < 2 and not entry.pdf_conversion_available %}",
    "show dropdown when generated PDF is available",
)

dropdown_anchor = """                                        {% for format in entry.data %}
                                            <li>
                                                <a href="{{ url_for('web.download_link', book_id=entry.id, book_format=format.format|lower, anyname=entry.id|string+'.'+format.format|lower|replace('kepub', 'kepub.epub')) }}">{{ format.format }}
                                                    ({{ format.uncompressed_size|filesizeformat }})</a></li>
                                        {% endfor %}
                                    </ul>
"""
dropdown_patch = """                                        {% for format in entry.data %}
                                            <li>
                                                <a href="{{ url_for('web.download_link', book_id=entry.id, book_format=format.format|lower, anyname=entry.id|string+'.'+format.format|lower|replace('kepub', 'kepub.epub')) }}">{{ format.format }}
                                                    ({{ format.uncompressed_size|filesizeformat }})</a></li>
                                        {% endfor %}
                                        {% if entry.pdf_conversion_available %}
                                            <li><a href="{{ url_for('web.download_pdf', book_id=entry.id) }}">PDF (converted from EPUB)</a></li>
                                        {% endif %}
                                    </ul>
"""
# The dropdown patch's output is later modified by the data-attribute patch
# below, so its "new" text is no longer present once everything is applied.
# The marker detects the patched state in both forms.
replace_once(
    DETAIL,
    dropdown_anchor,
    dropdown_patch,
    "PDF dropdown item",
    marker="PDF (converted from EPUB)",
)

# The toast UI reads the JSON status endpoint URL from this data attribute.
# Anchored on the link produced by the dropdown patch above, so it applies to
# both freshly patched and already-patched templates.
replace_once(
    DETAIL,
    """                                            <li><a href="{{ url_for('web.download_pdf', book_id=entry.id) }}">PDF (converted from EPUB)</a></li>
""",
    """                                            <li><a href="{{ url_for('web.download_pdf', book_id=entry.id) }}" data-status-url="{{ url_for('web.download_pdf_status_json', book_id=entry.id) }}">PDF (converted from EPUB)</a></li>
""",
    "PDF dropdown data attribute",
)

# Toast styles and behavior, inserted after the template's last script tag
# (inside the {% block js %} of the page layout).
fullscreen_anchor = """<script src="{{ url_for('static', filename='js/fullscreen.js') }}"></script>
"""
toast_ui = """<style>
.cw-pdf-toast { position: fixed; right: 16px; bottom: 16px; z-index: 3000; width: 320px; max-width: calc(100vw - 32px); background: #fff; color: #222; border: 1px solid #ddd; border-radius: 8px; box-shadow: 0 2px 10px rgba(0, 0, 0, 0.25); padding: 12px 14px; font-size: 13px; }
.cw-pdf-toast-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
.cw-pdf-toast-title { font-weight: 600; }
.cw-pdf-toast-close { border: 0; background: none; font-size: 16px; line-height: 1; cursor: pointer; color: #666; padding: 0 2px; }
.cw-pdf-toast-msg { word-wrap: break-word; }
.cw-pdf-toast-elapsed { color: #666; font-size: 12px; margin-top: 4px; }
.cw-pdf-toast-bar { height: 8px; border-radius: 4px; background: #e6e6e6; overflow: hidden; margin-top: 6px; }
.cw-pdf-toast-bar-fill { height: 100%; border-radius: 4px; background: repeating-linear-gradient(45deg, #337ab7, #337ab7 10px, #5a9bd5 10px, #5a9bd5 20px); animation: cw-pdf-stripes 0.8s linear infinite; }
@keyframes cw-pdf-stripes { from { background-position: 0 0; } to { background-position: 28px 0; } }
.cw-pdf-toast a { color: #0b5cad; }
</style>
<script>
(function () {
    "use strict";
    var link = document.querySelector("a[data-status-url]");
    if (!link) {
        return;
    }
    var statusUrl = link.getAttribute("data-status-url");
    var toast = null;
    var pollTimer = null;
    var polling = false;
    var dismissed = false;

    function part(cls) {
        return toast.querySelector("." + cls);
    }

    function ensureToast() {
        if (toast) {
            return;
        }
        toast = document.createElement("div");
        toast.className = "cw-pdf-toast";
        toast.innerHTML =
            '<div class="cw-pdf-toast-head"><span class="cw-pdf-toast-title">PDF conversion</span>' +
            '<button type="button" class="cw-pdf-toast-close" aria-label="Dismiss">&times;</button></div>' +
            '<div class="cw-pdf-toast-msg"></div>' +
            '<div class="cw-pdf-toast-bar"><div class="cw-pdf-toast-bar-fill"></div></div>' +
            '<div class="cw-pdf-toast-elapsed"></div>';
        document.body.appendChild(toast);
        part("cw-pdf-toast-close").addEventListener("click", function () {
            dismissed = true;
            polling = false;
            if (pollTimer) {
                clearTimeout(pollTimer);
                pollTimer = null;
            }
            toast.remove();
            toast = null;
        });
    }

    function fmtElapsed(seconds) {
        var m = Math.floor(seconds / 60);
        var s = seconds % 60;
        return "elapsed " + m + ":" + (s < 10 ? "0" : "") + s;
    }

    function render(state, data) {
        ensureToast();
        var msg = part("cw-pdf-toast-msg");
        var bar = part("cw-pdf-toast-bar");
        var elapsed = part("cw-pdf-toast-elapsed");
        bar.style.display = "none";
        elapsed.style.display = "none";
        msg.textContent = "";
        if (state === "converting" || state === "starting") {
            msg.textContent = state === "starting" ? "Starting conversion\\u2026" : "Converting to PDF\\u2026";
            if (data && data.stage) {
                var stage = document.createElement("div");
                stage.textContent = data.stage;
                msg.appendChild(document.createElement("br"));
                msg.appendChild(stage);
            }
            bar.style.display = "";
            if (data && typeof data.elapsed === "number") {
                elapsed.textContent = fmtElapsed(data.elapsed);
                elapsed.style.display = "";
            }
        } else if (state === "done") {
            msg.textContent = "PDF ready. The download should start automatically.";
            if (data && data.url) {
                var a = document.createElement("a");
                a.href = data.url;
                a.textContent = "Download again";
                msg.appendChild(document.createElement("br"));
                msg.appendChild(a);
            }
        } else if (state === "gone") {
            msg.textContent = "This conversion is no longer being tracked. Please try again.";
        } else if (state === "network") {
            msg.textContent = "Connection problem. Retrying\\u2026";
        } else {
            msg.textContent = (data && data.error) || "The conversion could not be completed. Please try again.";
        }
    }

    function stopPolling() {
        polling = false;
        if (pollTimer) {
            clearTimeout(pollTimer);
            pollTimer = null;
        }
    }

    function poll() {
        if (!polling) {
            return;
        }
        fetch(statusUrl, { headers: { Accept: "application/json" } })
            .then(function (r) {
                return r.json();
            })
            .then(function (j) {
                if (!polling || dismissed) {
                    return;
                }
                if (j.status === "converting") {
                    render("converting", j);
                    pollTimer = setTimeout(poll, 1000);
                } else if (j.status === "done") {
                    stopPolling();
                    if (j.url) {
                        window.location.href = j.url;
                    }
                    render("done", j);
                } else if (j.status === "failed") {
                    stopPolling();
                    render("failed", j);
                } else {
                    stopPolling();
                    render("gone", {});
                }
            })
            .catch(function () {
                if (!polling || dismissed) {
                    return;
                }
                render("network", {});
                pollTimer = setTimeout(poll, 5000);
            });
    }

    function startPolling() {
        if (polling || dismissed) {
            return;
        }
        polling = true;
        render("starting", {});
        poll();
    }

    link.addEventListener("click", function (ev) {
        ev.preventDefault();
        if (polling) {
            return;
        }
        dismissed = false;
        fetch(link.href, { headers: { "X-Requested-With": "XMLHttpRequest", Accept: "application/json" } })
            .then(function (r) {
                return r.json().catch(function () {
                    return {};
                }).then(function (j) {
                    return { ok: r.ok, status: r.status, j: j };
                });
            })
            .then(function (res) {
                if (dismissed) {
                    return;
                }
                if (!res.ok) {
                    render("error", { error: "Could not start the conversion (HTTP " + res.status + ")." });
                    return;
                }
                if (res.j.status === "done") {
                    if (res.j.url) {
                        window.location.href = res.j.url;
                    }
                    render("done", res.j);
                    return;
                }
                if (res.j.status === "too_many") {
                    render("error", { error: res.j.message });
                    return;
                }
                startPolling();
            })
            .catch(function () {
                if (dismissed) {
                    return;
                }
                render("error", { error: "Network error while starting the conversion." });
            });
    });

    // Rehydrate after a page refresh or navigation: if a conversion for this
    // book is still running on the server, show the toast again and resume.
    fetch(statusUrl, { headers: { Accept: "application/json" } })
        .then(function (r) {
            return r.json();
        })
        .then(function (j) {
            if (j && j.status === "converting") {
                dismissed = false;
                startPolling();
            }
        })
        .catch(function () {});
})();
</script>
"""
# The toast UI is replaced as a block between two stable template anchors so
# that changes to it (e.g. the poll interval) apply in place on restarts of
# already-patched containers instead of stacking duplicate copies.
toast_end_anchor = """<script type="text/javascript">
"""
replace_block(DETAIL, fullscreen_anchor, toast_end_anchor, toast_ui, "PDF toast UI")

# Safety net: never leave a non-compiling web.py behind (e.g. after a bad
# configuration edit). The template patches degrade gracefully on their own,
# so only web.py needs the rollback.
try:
    compile(WEB.read_text(encoding="utf-8"), str(WEB), "exec")
except SyntaxError as exc:
    WEB.write_text(WEB_ORIGINAL, encoding="utf-8")
    raise SystemExit(
        f"Patched web.py does not compile ({exc}); restored the pre-patch file."
    )

print("Calibre-Web on-demand PDF patch applied successfully.")
