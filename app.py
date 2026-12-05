"""PageHarbor - self-hosted public website page exporter.

Run: python app.py  |  Requires: pip install -r requirements.txt
"""
from __future__ import annotations

import base64
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, unquote
from uuid import uuid4

from crawler import CrawlError, PermissionBlocked, PublicFetcher, JobCache, ImageBudget, assert_public_url, discover, extract_reader_rich, pagination_info, same_site
from exporters import export_epub, export_pdf, export_zip, export_txt, export_html, export_docx
from offline_import import import_saved, MAX_UPLOAD

ROOT = Path(__file__).resolve().parent
STORAGE = ROOT / "storage"
STORAGE.mkdir(exist_ok=True)
STATIC = ROOT / "static"
LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
EXECUTOR = ThreadPoolExecutor(max_workers=1)
MAX_PAGES = 500
MAX_EXPORT_PAGES = 500
MAX_TOTAL_CHARACTERS = 4_000_000
STALE_SECONDS = 5 * 60 * 60
ACCESS_PASSWORD = os.getenv("PAGEHARBOR_PASSWORD", "")
FORMATS = ("zip", "pdf", "epub", "txt", "html", "docx")
IMPORT_LOCK = threading.Lock()


def update_job(jid, **changes):
    with LOCK:
        job = JOBS.get(jid)
        if job is not None:
            job.update(changes)
            job["updated_at"] = time.time()


def snapshot(jid):
    with LOCK:
        job = JOBS.get(jid)
        if not job:
            return None
        public = {k: job.get(k) for k in ("id", "state", "step", "progress", "title", "mode", "pages", "error", "saved", "failed", "file_name", "file_format", "report", "subpages", "images", "missing_images", "unique_images", "cache_hits", "warning_count", "selection_ids", "image_limit", "export_page_limit")}
        public["count"] = len(job.get("pages", []))
        return public


def new_job(url, max_pages, depth, quick=False):
    jid = uuid4().hex
    with LOCK:
        JOBS[jid] = {"id": jid, "url": url, "title": "", "pages": [], "state": "scanning",
                     "progress": 0, "step": "Checking site access", "error": None, "saved": 0, "failed": 0,
                     "max_pages": max_pages, "created_at": time.time(), "updated_at": time.time()}
    EXECUTOR.submit(scan_worker, jid, url, max_pages, depth, quick)
    return jid


def scan_worker(jid, url, max_pages, depth, quick=False):
    try:
        def on_progress(msg, number):
            update_job(jid, step=msg, progress=number)
        title, pages, mode = discover(url, max_pages, depth, on_progress, cache=JobCache(STORAGE/jid/"cache"), quick=quick)
        update_job(jid, state="scanned", step="Select the pages you want to export", title=title,
                   mode=mode, pages=[p.to_dict() for p in pages], progress=100)
    except (CrawlError, PermissionBlocked) as exc:
        update_job(jid, state="error", step="Scan stopped", error=str(exc))
    except Exception as exc:
        update_job(jid, state="error", step="Scan stopped", error=f"Unexpected scan error: {type(exc).__name__}: {exc}")


def export_worker(jid, format_name, selected_ids, image_limit, limit):
    with LOCK:
        job = JOBS[jid]
        pages = [p for p in job["pages"] if p["id"] in selected_ids]
        title = job["title"] or "Offline reading copy"
        origin = job["url"]
    cache = JobCache(STORAGE/jid/"cache")
    fetcher = PublicFetcher(cache=cache)
    chapters, failures, total_chars = [], [], 0
    def image_progress(stats):
        update_job(jid, images=stats["image_occurrences_saved"], missing_images=stats["image_occurrences_missing"], unique_images=stats["unique_image_assets"], cache_hits=cache.hits)
    image_budget = ImageBudget(asset_limit=image_limit, progress=image_progress)
    seen = set(); total_parts = 0; records = []; all_warnings = []
    selected_urls = {p["url"] for p in pages}
    try:
        for idx, page in enumerate(pages, 1):
            if page["url"] in seen:
                continue
            current = page["url"]
            initial_saved, initial_missing = image_budget.saved, image_budget.missing
            blocks=[]; texts=[]; part_urls=[]; chapter_warnings=[]; expected=None; last_number=None; chapter_title=page["title"]
            while current:
                update_job(jid, step=f"Reading selection {idx}/{len(pages)} - subpage {len(part_urls)+1}",
                           progress=min(84,int((idx-1)*84/len(pages))), subpages=total_parts, images=image_budget.saved, missing_images=image_budget.missing, unique_images=len(image_budget.assets), cache_hits=cache.hits)
                try:
                    if total_parts >= limit: raise CrawlError("Maximum pages reached; increase the limit and rescan.")
                    if current in seen: raise CrawlError("Duplicate or looped continuation link.")
                    if not same_site(origin, current): raise CrawlError("Page is outside the source website.")
                    final, html = fetcher.get_html(current)
                    if final != current and final in seen: raise CrawlError("Redirect repeats a saved page.")
                    counter, nxt, problem = pagination_info(html, final, origin)
                    if counter:
                        number, count = counter
                        if expected is None:
                            expected = count
                            if number != 1: chapter_warnings.append(f"Started at subpage {number}/{count}, not page 1.")
                        elif count != expected or (last_number is not None and number != last_number+1):
                            chapter_warnings.append(f"Unexpected counter {number}/{count}; stopped to avoid skipping or reordering pages.")
                            break
                        last_number=number
                    elif expected is not None:
                        chapter_warnings.append("Continuation no longer displays a recognizable page counter.")
                    real_title, content, rich, image_count, warnings = extract_reader_rich(html, page["title"], final, origin, fetcher, image_budget)
                    if len(content.strip()) < 25 and not image_count: raise CrawlError("Page appears empty or needs JavaScript rendering.")
                    if total_chars + len(content) > MAX_TOTAL_CHARACTERS: raise CrawlError("Safe total text limit reached.")
                    seen.update((current,final)); total_parts+=1; total_chars+=len(content)
                    part_urls.append(final); blocks.extend(rich); texts.append(content)
                    if len(part_urls)==1 and page["kind"] != "chapter": chapter_title=real_title
                    chapter_warnings.extend(warnings)
                    if problem:
                        chapter_warnings.append(problem); break
                    if nxt and nxt in selected_urls and expected is None:
                        # Another explicitly selected item will be exported separately.
                        break
                    current=nxt
                except (CrawlError, PermissionBlocked) as exc:
                    failures.append({"title": page["title"], "url": current, "reason": str(exc)})
                    chapter_warnings.append(str(exc)); break
            if expected is not None and len(part_urls)!=expected:
                chapter_warnings.append(f"Saved {len(part_urls)} of {expected} indicated subpages.")
            # Warnings are recorded even for content that cannot be reconstructed.
            unique_warnings=list(dict.fromkeys(chapter_warnings))
            record={"title":chapter_title,"url":page["url"],"saved_subpages":len(part_urls),"expected_subpages":expected,"urls":part_urls,"warnings":unique_warnings,"image_occurrences_saved":image_budget.saved-initial_saved,"image_occurrences_missing":image_budget.missing-initial_missing}
            records.append(record)
            all_warnings.extend({"title":chapter_title,"warning":w} for w in unique_warnings)
            if texts:
                chapters.append({"n":len(chapters)+1,"title":chapter_title,"url":page["url"],"text":"\n\n".join(texts),"blocks":blocks,"warnings":unique_warnings})
            update_job(jid,saved=len(chapters),failed=len(failures),subpages=total_parts,images=image_budget.saved, missing_images=image_budget.missing, unique_images=len(image_budget.assets), cache_hits=cache.hits,warning_count=len(all_warnings))
        if not chapters: raise CrawlError("No readable pages could be downloaded. Check site permissions and access restrictions.")
        report={"selected_entries":len(pages),"saved_entries":len(chapters),"saved_subpages":total_parts,"saved_images":image_budget.saved,**image_budget.stats(),"cache_hits":cache.hits,"export_page_limit":limit,"failures":failures,"warnings":all_warnings,"chapters":records,"scope":"Selected publicly permitted HTML links only; unknown counters and unlinked content cannot be verified. Image text is not OCR-transcribed."}
        update_job(jid,step=f"Creating {format_name.upper()} file",progress=89)
        directory=STORAGE/jid; directory.mkdir(exist_ok=True)
        outname=f"PageHarbor_{total_parts}_Pages.{format_name}"
        destination=directory/outname
        if format_name=="zip": export_zip(destination,title,chapters,failures,report)
        elif format_name=="pdf": export_pdf(destination,title,chapters)
        elif format_name=="txt": export_txt(destination,title,chapters)
        elif format_name=="epub": export_epub(destination,title,chapters)
        elif format_name=="html": export_html(destination,title,chapters)
        else: export_docx(destination,title,chapters)
        report["created_file"]=outname
        (directory/"export-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        update_job(jid,images=image_budget.saved,missing_images=image_budget.missing,unique_images=len(image_budget.assets),cache_hits=cache.hits,state="ready",progress=100,step="Export ready - review report" if not (failures or all_warnings) else "Export ready with warnings - check report",file_name=outname,file_format=format_name,report=True)
    except (CrawlError, PermissionBlocked, RuntimeError) as exc:
        update_job(jid, state="error", error=str(exc), step="Export stopped")
    except Exception as exc:
        update_job(jid, state="error", error=f"Export error: {type(exc).__name__}: {exc}", step="Export stopped")


def import_worker(jid, files, fmt, title):
    try:
        def progress(message,pct,budget,count):
            update_job(jid,step=message,progress=pct,subpages=count,images=budget.saved,missing_images=budget.missing,unique_images=len(budget.assets))
        chapters,report=import_saved(files,progress)
        directory=STORAGE/jid; directory.mkdir(exist_ok=True)
        name=f"PageHarbor_Imported_{len(chapters)}_Pages.{fmt}"
        dest=directory/name
        update_job(jid,step=f"Creating {fmt.upper()} file from saved pages",progress=89)
        if fmt=="zip": export_zip(dest,title,chapters,report["failures"],report)
        elif fmt=="pdf": export_pdf(dest,title,chapters)
        elif fmt=="epub": export_epub(dest,title,chapters)
        elif fmt=="txt": export_txt(dest,title,chapters)
        elif fmt=="html": export_html(dest,title,chapters)
        else: export_docx(dest,title,chapters)
        report["created_file"]=name
        (directory/"export-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        update_job(jid,state="ready",step="Import ready - review report",progress=100,file_name=name,file_format=fmt,report=True,saved=len(chapters),subpages=len(chapters),failed=len(report["failures"]),warning_count=len(report["warnings"]),images=report["image_occurrences_saved"],missing_images=report["image_occurrences_missing"],unique_images=report["unique_image_assets"])
    except Exception as exc:
        update_job(jid,state="error",step="Import stopped",error=str(exc) if isinstance(exc,(CrawlError,ValueError)) else f"Import error: {type(exc).__name__}: {exc}")


def cleanup():
    now = time.time()
    stale = []
    with LOCK:
        completed = sorted(((jid,j) for jid,j in JOBS.items() if j["state"] not in ("scanning","exporting")), key=lambda item:item[1]["updated_at"])
        for i,(jid,job) in enumerate(completed):
            if now-job["updated_at"] > STALE_SECONDS or i < len(completed)-7:
                stale.append(jid);del JOBS[jid]
    for jid in stale:
        directory = STORAGE / jid
        if directory.exists(): shutil.rmtree(directory, ignore_errors=True)
    # Orphaned files from a prior server process cannot be resumed.
    with LOCK: live_ids=set(JOBS)
    for directory in STORAGE.iterdir():
        if directory.is_dir() and re.fullmatch(r"[0-9a-f]{32}",directory.name) and directory.name not in live_ids:
            if now-directory.stat().st_mtime > STALE_SECONDS: shutil.rmtree(directory,ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "PageHarbor/4.0"
    def log_message(self, fmt, *args):
        if os.getenv("QUIET") != "1":
            print(f"[{self.log_date_time_string()}] {fmt % args}")

    def auth_ok(self):
        if not ACCESS_PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            valid = False
        else:
            try:
                raw = base64.b64decode(header[6:], validate=True).decode("utf-8")
                user, pwd = raw.split(":", 1)
                valid = hmac.compare_digest(user, "admin") and hmac.compare_digest(pwd, ACCESS_PASSWORD)
            except (ValueError, UnicodeError):
                valid = False
        if not valid:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="PageHarbor - private downloader"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return False
        return True

    def json_response(self, obj, status=200):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 1 or length > 100000:
            raise ValueError("Request data is missing or too large.")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def static_file(self, path):
        file = STATIC / path
        if not file.is_file() or ".." in file.parts:
            self.send_error(404)
            return
        data = file.read_bytes()
        types = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml"}
        self.send_response(200)
        self.send_header("Content-Type", types.get(file.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' https://fonts.googleapis.com 'unsafe-inline'; font-src 'self' https://fonts.gstatic.com; script-src 'self'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path != "/health" and not self.auth_ok():
            return
        if path == "/":
            self.static_file("index.html")
        elif path in ("/main.css", "/main.js"):
            self.static_file(path[1:])
        elif path == "/health":
            self.json_response({"ok": True, "service": "PageHarbor", "live": True, "version": "4.0"})
        elif re.fullmatch(r"/api/jobs/[0-9a-f]{32}", path):
            jid = path.rsplit("/", 1)[-1]
            snap = snapshot(jid)
            self.json_response(snap, 200) if snap else self.json_response({"error": "Job not found or expired"}, 404)
        elif re.fullmatch(r"/api/jobs/[0-9a-f]{32}/report", path):
            jid=path.split("/")[3]
            job=snapshot(jid); file=STORAGE/jid/"export-report.json"
            if not job or job["state"]!="ready" or not file.is_file():
                self.json_response({"error":"Report not ready"},404); return
            data=file.read_bytes()
            self.send_response(200); self.send_header("Content-Type","application/json; charset=utf-8"); self.send_header("Content-Disposition",'attachment; filename="PageHarbor_report.json"'); self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data)
        elif re.fullmatch(r"/api/jobs/[0-9a-f]{32}/download", path):
            jid = path.split("/")[3]
            job = snapshot(jid)
            if not job or job["state"] != "ready":
                self.json_response({"error": "File is not ready"}, 404)
                return
            file = STORAGE / jid / job["file_name"]
            if not file.exists():
                self.json_response({"error": "File has expired"}, 404)
                return
            mime = {"pdf": "application/pdf", "epub": "application/epub+zip", "zip": "application/zip", "txt":"text/plain; charset=utf-8", "html":"text/html; charset=utf-8", "docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}[job["file_format"]]
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Disposition", f'attachment; filename="{file.name}"')
            self.send_header("Content-Length", str(file.stat().st_size))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with file.open("rb") as source:
                while block := source.read(128 * 1024):
                    self.wfile.write(block)
        else:
            self.send_error(404)

    def handle_import(self):
        length=int(self.headers.get("Content-Length") or 0)
        content_type=self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data;") or length<1 or length>MAX_UPLOAD+256*1024:
            raise ValueError("Choose saved files totaling at most 16 MiB per import.")
        cleanup()
        with LOCK:
            if sum(1 for j in JOBS.values() if j["state"] in ("scanning","exporting")) >= 3:
                self.json_response({"error":"Server queue is full."},429); return
        self.connection.settimeout(40)
        raw=self.rfile.read(length)
        msg=BytesParser(policy=policy.default).parsebytes(("Content-Type: "+content_type+"\r\nMIME-Version: 1.0\r\n\r\n").encode("ascii")+raw)
        if not msg.is_multipart(): raise ValueError("Invalid file upload.")
        fields={}; files=[]
        for part in msg.iter_parts():
            field=part.get_param("name",header="content-disposition")
            data=part.get_payload(decode=True) or b""
            if field=="files" and part.get_filename():
                filename=part.get_filename().replace("\\","/").rsplit("/",1)[-1][:240]
                files.append((filename,data))
            elif field in ("authorized","format","title") and len(data)<=1024:
                fields[field]=data.decode("utf-8",errors="replace")
        if fields.get("authorized")!="true": raise ValueError("Confirm permission to archive the supplied files.")
        if not files or len(files)>100 or sum(len(data) for _,data in files)>MAX_UPLOAD:
            raise ValueError("Choose 1 to 100 files, totaling no more than 16 MiB.")
        fmt=fields.get("format","zip")
        if fmt not in FORMATS: raise ValueError("Unsupported export format.")
        title=fields.get("title","").strip()[:180] or "Imported reading copy"
        jid=uuid4().hex
        with LOCK:
            if sum(1 for j in JOBS.values() if j["state"] in ("scanning","exporting"))>=3:
                self.json_response({"error":"Server queue is full."},429); return
            JOBS[jid]={"id":jid,"url":"offline:","title":title,"mode":"browser-import","pages":[],"state":"exporting","progress":0,"step":"Reading saved files", "created_at":time.time(),"updated_at":time.time(),"saved":0,"failed":0,"file_format":fmt}
        EXECUTOR.submit(import_worker,jid,files,fmt,title)
        self.json_response({"job_id":jid},202)

    def do_POST(self):
        if not self.auth_ok():
            return
        path = urlsplit(self.path).path
        try:
            if path == "/api/import":
                if not IMPORT_LOCK.acquire(blocking=False):
                    self.json_response({"error":"Another saved-file upload is in progress."},429); return
                try:
                    self.handle_import()
                finally:
                    IMPORT_LOCK.release()
                return
            obj = self.json_body()
            if not obj.get("authorized"):
                self.json_response({"error": "Confirm you own or are permitted to archive this content."}, 400)
                return
            if path == "/api/scan":
                url = str(obj.get("url") or "")
                if len(url) > 2048:
                    raise ValueError("URL is too long.")
                validated = assert_public_url(url)
                max_pages = min(MAX_PAGES, max(1, int(obj.get("max_pages", 250))))
                depth = min(5, max(1, int(obj.get("depth", 2))))
                cleanup()
                with LOCK:
                    active = sum(1 for j in JOBS.values() if j["state"] in ("scanning", "exporting"))
                if active >= 3:
                    self.json_response({"error": "The server is already working on three downloads. Try again after one finishes."}, 429)
                    return
                jid = new_job(validated, max_pages, depth, quick=obj.get("quick") is True)
                self.json_response({"job_id": jid}, 202)
            elif re.fullmatch(r"/api/jobs/[0-9a-f]{32}/export", path):
                jid = path.split("/")[3]
                fmt = obj.get("format")
                image_limit = min(4000, max(1, int(obj.get("image_limit", 1500))))
                export_limit = min(MAX_EXPORT_PAGES, max(1, int(obj.get("export_page_limit", MAX_EXPORT_PAGES))))
                ids = obj.get("ids", [])
                if fmt not in FORMATS:
                    raise ValueError("Select a supported format.")
                if not isinstance(ids, list) or not ids or len(ids) > MAX_EXPORT_PAGES or any(type(i) is not int for i in ids):
                    raise ValueError("Select 1 to 500 pages to export.")
                with LOCK:
                    job = JOBS.get(jid)
                    if not job or job["state"] not in ("scanned", "ready", "error"):
                        self.json_response({"error": "This scan is not ready for export."}, 409)
                        return
                    if not job.get("pages"):
                        self.json_response({"error": "No successful scan to retry."}, 409); return
                    if sum(1 for j in JOBS.values() if j["state"] in ("scanning", "exporting")) >= 3:
                        self.json_response({"error": "Server queue is full."}, 429); return
                    available = {p["id"] for p in job["pages"]}
                    if not set(ids) <= available:
                        raise ValueError("The selected page IDs are not part of this scan.")
                    job.update({"state": "exporting", "step": "Starting download", "progress": 0,
                                "saved": 0, "failed": 0, "subpages": 0, "images": 0, "missing_images":0,"unique_images":0,"cache_hits":0,"warning_count":0, "report":False, "file_name": None, "error":None,"selection_ids":ids,"image_limit":image_limit,"export_page_limit":export_limit,"file_format":fmt})
                EXECUTOR.submit(export_worker, jid, fmt, set(ids), image_limit, export_limit)
                self.json_response({"job_id": jid}, 202)
            else:
                self.send_error(404)
        except (ValueError, CrawlError) as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            self.json_response({"error": f"Request failed: {type(exc).__name__}"}, 500)


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    http = ThreadingHTTPServer((host, port), Handler)
    print(f"PageHarbor is running at http://127.0.0.1:{port} - public pages only, robots respected")
    try:
        http.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        http.server_close()
        EXECUTOR.shutdown(wait=False, cancel_futures=True)
