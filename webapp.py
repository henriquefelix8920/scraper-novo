#!/usr/bin/env python3
"""Authenticated browser UI and persistent single-worker queue for Railway."""
from __future__ import annotations

import base64
import csv
import hmac
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/gmapsdata/scraper_novo"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR = DATA_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR = DATA_DIR / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "web_jobs.json"
DB_FILE = DATA_DIR / "state.sqlite3"
CSV_FILE = DATA_DIR / "businesses.csv"
REVIEWS_FILE = DATA_DIR / "reviews.csv"
APP_PASSWORD = os.environ.get("APP_PASSWORD", "").strip()
PORT = int(os.environ.get("PORT", "8080"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scraper-web")
jobs_lock = threading.RLock()
jobs: dict[str, dict] = {}
work_queue: queue.Queue[str] = queue.Queue()
csv_lock = threading.Lock()


def merge_job_csv(job_csv: Path) -> int:
    """Add a completed job CSV to the all-jobs CSV, deduplicating by place identity."""
    if not job_csv.exists() or job_csv.stat().st_size == 0:
        return 0
    with job_csv.open("r", newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames:
            return 0
        fieldnames = reader.fieldnames
        rows = list(reader)
    if not rows:
        return 0

    def row_key(row: dict) -> str:
        return (row.get("place_id") or row.get("google_maps_url")
                or (row.get("name", "") + "|" + row.get("address", ""))).strip()

    with csv_lock:
        known = set()
        has_file = CSV_FILE.exists() and CSV_FILE.stat().st_size > 0
        if has_file:
            with CSV_FILE.open("r", newline="", encoding="utf-8-sig") as existing:
                for old in csv.DictReader(existing):
                    key = row_key(old)
                    if key:
                        known.add(key)
        added = []
        for row in rows:
            key = row_key(row)
            if key and key not in known:
                added.append(row)
                known.add(key)
        if added:
            with CSV_FILE.open("a" if has_file else "w", newline="", encoding="utf-8") as target:
                writer = csv.DictWriter(target, fieldnames=fieldnames, extrasaction="ignore")
                if not has_file:
                    writer.writeheader()
                writer.writerows(added)
        return len(added)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save_jobs() -> None:
    with jobs_lock:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(list(jobs.values()), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)


def load_jobs() -> None:
    if not STATE_FILE.exists():
        return
    try:
        for item in json.loads(STATE_FILE.read_text(encoding="utf-8")):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item.get("status") == "working":
                item["status"] = "failed"
                item["message"] = "O servidor reiniciou durante esta pesquisa. Envie-a novamente."
                item["finished_at"] = now_iso()
            jobs[item["id"]] = item
            if item.get("status") == "pending":
                work_queue.put(item["id"])
    except Exception:
        log.exception("Could not restore persisted web job state")


def update_job(job_id: str, **fields) -> None:
    with jobs_lock:
        item = jobs.get(job_id)
        if item is not None:
            item.update(fields)
            item["updated_at"] = now_iso()
            save_jobs()


def worker_loop() -> None:
    while True:
        job_id = work_queue.get()
        try:
            with jobs_lock:
                job = jobs.get(job_id)
                if not job or job.get("status") != "pending":
                    continue
                job["status"] = "working"
                job["started_at"] = now_iso()
                job["message"] = "Pesquisa em andamento."
                job["log_tail"] = []
                save_jobs()

            job_dir = JOBS_DIR / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            job_csv = job_dir / "businesses.csv"
            job_reviews = job_dir / "reviews.csv"
            job_db = job_dir / "state.sqlite3"

            args = [
                sys.executable, str(ROOT / "main.py"), "scrape",
                "--category", job["category"],
                "--location", job["location"],
                "--out", str(job_csv),
                "--reviews-out", str(job_reviews),
                "--db", str(job_db),
                "--direct", "--workers", "1",
                "--max-pages", str(job["max_pages"]),
                "--research",
                "--min-interval", "2",
                "--delay-min", "3", "--delay-max", "6",
                "--lang", "pt", "--gl", "br",
            ]
            if not job.get("collect_emails", True):
                args.append("--no-emails")

            log_path = LOG_DIR / (job_id + ".log")
            lines: list[str] = []
            started = time.monotonic()
            try:
                with log_path.open("w", encoding="utf-8") as logfile:
                    proc = subprocess.Popen(
                        args, cwd=ROOT, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True,
                        encoding="utf-8", errors="replace", bufsize=1,
                    )
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        logfile.write(line)
                        logfile.flush()
                        lines.append(line.rstrip())
                        lines = lines[-12:]
                        update_job(job_id, log_tail=lines)
                    return_code = proc.wait()

                elapsed = round(time.monotonic() - started, 1)
                if return_code == 0:
                    try:
                        merged = merge_job_csv(job_csv)
                        log.info("Job %s: %d novas empresas adicionadas ao CSV consolidado", job_id, merged)
                    except Exception:
                        log.exception("Could not merge job CSV %s into consolidated CSV", job_id)
                    update_job(job_id, status="ok", message="Pesquisa finalizada.",
                               result_file=str(job_csv), finished_at=now_iso(),
                               duration_seconds=elapsed, log_tail=lines)
                else:
                    update_job(job_id, status="failed",
                               message="O scraper terminou com código " + str(return_code) + ". Veja as últimas mensagens.",
                               finished_at=now_iso(), duration_seconds=elapsed, log_tail=lines)
            except Exception as exc:
                log.exception("Job %s failed", job_id)
                update_job(job_id, status="failed",
                           message="Falha ao iniciar o scraper: " + str(exc),
                           finished_at=now_iso(), log_tail=lines)
        finally:
            work_queue.task_done()


def authorized(header: str | None) -> bool:
    if not APP_PASSWORD or not header or not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
        _, password = decoded.split(":", 1)
        return hmac.compare_digest(password, APP_PASSWORD)
    except Exception:
        return False


PAGE = r"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Google Maps Scraper</title>
<style>
:root{font-family:system-ui,sans-serif;color:#172033;background:#f4f6fb}*{box-sizing:border-box}body{margin:0}
.wrap{max-width:1080px;margin:36px auto;padding:0 18px}header{margin-bottom:22px}h1{margin:0 0 8px;font-size:28px}
p{color:#5b6475;line-height:1.5}.grid{display:grid;grid-template-columns:minmax(280px,360px) 1fr;gap:18px}
.card{background:#fff;border:1px solid #e1e6ef;border-radius:14px;padding:20px;box-shadow:0 3px 16px #192b4d0a}
label{display:block;font-weight:650;margin:14px 0 6px}input[type=text],input[type=number]{width:100%;padding:11px 12px;border:1px solid #cbd3df;border-radius:8px;font:inherit}
.check{display:flex;gap:9px;align-items:center;font-weight:500}.check input{width:17px;height:17px}
button{margin-top:18px;background:#2459d3;color:#fff;border:0;border-radius:9px;padding:12px 16px;font:inherit;font-weight:700;cursor:pointer}
button:disabled{opacity:.6;cursor:wait}.muted{font-size:13px;color:#737e90}.job{border-bottom:1px solid #edf0f5;padding:14px 0}.job:last-child{border:0}
.jobtop{display:flex;justify-content:space-between;gap:10px;align-items:center;flex-wrap:wrap}
.status{font-size:12px;font-weight:750;text-transform:uppercase;padding:5px 9px;border-radius:100px;background:#edf0f5}
.status-working{background:#e8efff;color:#1f4db1}.status-ok{background:#e4f7eb;color:#176b37}
.status-failed{background:#fde8e8;color:#a12525}.status-pending{background:#fff4d7;color:#77520b}
a{color:#2459d3;font-weight:650}.empty{padding:24px 0;color:#737e90}.error{color:#a12525}
.logs{font:12px ui-monospace,monospace;white-space:pre-wrap;background:#f7f8fb;padding:9px;border-radius:7px;color:#475166;max-height:150px;overflow:auto}
@media(max-width:760px){.grid{grid-template-columns:1fr}.wrap{margin:20px auto}h1{font-size:24px}}
</style></head><body><div class="wrap">
<header><h1>Google Maps Scraper</h1><p>Pesquise empresas por categoria e cidade. A coleta roda no servidor e você baixa o CSV pelo navegador.</p></header>
<div class="grid"><section class="card"><h2>Nova pesquisa</h2>
<form id="search"><label for="category">O que deseja encontrar?</label>
<input id="category" type="text" required maxlength="120" placeholder="Ex.: dentistas, oficinas, restaurantes">
<label for="location">Cidade, estado e país</label><input id="location" type="text" required maxlength="160" placeholder="Ex.: Frutal, MG, Brasil">
<label for="pages">Profundidade da busca (páginas)</label><input id="pages" type="number" min="1" max="30" value="3">
<p class="muted">Cada página pode trazer até cerca de 20 resultados. Pesquisas mais profundas demoram mais e podem sofrer bloqueios; comece com 3.</p>
<label class="check"><input type="checkbox" id="emails" checked> Tentar extrair e-mails dos sites</label>
<button id="submit" type="submit">Iniciar pesquisa</button><p id="message" class="muted" aria-live="polite"></p></form>
</section><section class="card"><div class="jobtop"><h2>Pesquisas</h2><a href="/download">Baixar CSV consolidado</a></div>
<p class="muted">A lista atualiza automaticamente. O CSV reúne os resultados das pesquisas deste servidor.</p>
<div id="jobs"><div class="empty">Carregando...</div></div></section></div></div>
<script>
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels={pending:'Na fila',working:'Em andamento',ok:'Concluída',failed:'Falhou'};
async function refresh(){
 try{
  const r=await fetch('/api/jobs');if(!r.ok)throw new Error('Falha ao carregar pesquisas');
  const data=await r.json(),root=document.getElementById('jobs');
  if(!data.length){root.innerHTML='<div class="empty">Nenhuma pesquisa ainda.</div>';return;}
  root.innerHTML=data.map(j=>{
   let html='<div class="job"><div class="jobtop"><strong>'+esc(j.category)+' — '+esc(j.location)+'</strong><span class="status status-'+esc(j.status)+'">'+(labels[j.status]||esc(j.status))+'</span></div>';
   html+='<div class="muted">'+esc(j.created_at||'')+' · '+esc(j.message||'')+'</div>';
   if(j.status==='ok'&&j.result_file)html+='<p><a href="/download?id='+encodeURIComponent(j.id)+'">Baixar CSV desta pesquisa</a></p>';
   if(j.log_tail&&j.log_tail.length)html+='<details><summary class="muted">Ver últimas mensagens</summary><div class="logs">'+esc(j.log_tail.join('\n'))+'</div></details>';
   return html+'</div>';
  }).join('');
 }catch(e){document.getElementById('jobs').textContent=e.message;}
}
document.getElementById('search').addEventListener('submit',async e=>{
 e.preventDefault();const btn=document.getElementById('submit'),msg=document.getElementById('message');
 btn.disabled=true;msg.textContent='Enviando pesquisa...';
 const body=new URLSearchParams({category:document.getElementById('category').value.trim(),
 location:document.getElementById('location').value.trim(),max_pages:document.getElementById('pages').value,
 collect_emails:document.getElementById('emails').checked?'yes':'no'});
 try{const r=await fetch('/api/jobs',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body});
 const d=await r.json();if(!r.ok)throw new Error(d.error||'Não foi possível iniciar');
 msg.textContent='Pesquisa adicionada à fila.';await refresh();}
 catch(err){msg.textContent=err.message;msg.className='error';}finally{btn.disabled=false;}
});
refresh();setInterval(refresh,5000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "ScraperWeb/1.0"

    def send_body(self, code: int, body: bytes, content_type: str = "text/html; charset=utf-8", headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def require_auth(self) -> bool:
        if authorized(self.headers.get("Authorization")):
            return True
        self.send_body(401, b"Autenticacao necessaria", "text/plain; charset=utf-8",
                       {"WWW-Authenticate": 'Basic realm="Google Maps Scraper", charset="UTF-8"'})
        return False

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/healthz":
            self.send_body(200, b'{"ok":true}', "application/json")
            return
        if not self.require_auth():
            return
        if path == "/":
            self.send_body(200, PAGE.encode("utf-8"))
        elif path == "/api/jobs":
            with jobs_lock:
                data = sorted(jobs.values(), key=lambda x: x.get("created_at", ""), reverse=True)[:50]
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_body(200, body, "application/json; charset=utf-8")
        elif path == "/download":
            params = parse_qs(urlsplit(self.path).query)
            requested_id = params.get("id", [""])[0].strip()
            if requested_id:
                with jobs_lock:
                    job = jobs.get(requested_id)
                if not job or job.get("status") != "ok" or not job.get("result_file"):
                    self.send_body(404, "Resultado dessa pesquisa ainda não está disponível.".encode("utf-8"), "text/plain; charset=utf-8")
                    return
                download_path = JOBS_DIR / requested_id / "businesses.csv"
                if not download_path.exists():
                    self.send_body(404, "CSV dessa pesquisa não encontrado.".encode("utf-8"), "text/plain; charset=utf-8")
                    return
                download_name = f"google-maps-pesquisa-{requested_id[:8]}.csv"
            else:
                download_path = CSV_FILE
                download_name = "google-maps-consolidado.csv"
                if not download_path.exists():
                    self.send_body(404, "Ainda não há CSV. Conclua uma pesquisa primeiro.".encode("utf-8"), "text/plain; charset=utf-8")
                    return
            self.send_body(200, download_path.read_bytes(), "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="{download_name}"'})
        else:
            self.send_body(404, b"Not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        if not self.require_auth():
            return
        if urlsplit(self.path).path != "/api/jobs":
            self.send_body(404, b'{"error":"Not found"}', "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 16000:
                raise ValueError("Formulário inválido.")
            form = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
            category = form.get("category", [""])[0].strip()
            location = form.get("location", [""])[0].strip()
            if not category or not location:
                raise ValueError("Informe a categoria e a cidade.")
            if len(category) > 120 or len(location) > 160:
                raise ValueError("Texto muito longo.")
            pages = max(1, min(int(form.get("max_pages", ["3"])[0]), 30))
            item = {
                "id": str(uuid.uuid4()), "category": category, "location": location,
                "max_pages": pages, "collect_emails": form.get("collect_emails", ["no"])[0] == "yes",
                "status": "pending", "message": "Aguardando processamento.",
                "created_at": now_iso(), "updated_at": now_iso(), "log_tail": [],
            }
            with jobs_lock:
                jobs[item["id"]] = item
                save_jobs()
            work_queue.put(item["id"])
            self.send_body(202, json.dumps({"id": item["id"], "status": "pending"}).encode("utf-8"), "application/json")
        except Exception as exc:
            self.send_body(400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def log_message(self, fmt: str, *args) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    if not APP_PASSWORD:
        raise SystemExit("APP_PASSWORD precisa estar configurada. O servidor nao sera exposto sem senha.")
    load_jobs()
    threading.Thread(target=worker_loop, name="scraper-worker", daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("Web UI listening on port %s; persistent data at %s", PORT, DATA_DIR)
    server.serve_forever()


if __name__ == "__main__":
    main()
