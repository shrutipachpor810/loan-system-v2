import json, os, queue, shutil, threading, time, uuid
from pathlib import Path
from dotenv import load_dotenv
load_dotenv()
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import pipeline as P
import report as R
import drive as D

BASE = Path(__file__).parent
JOBS = BASE / "jobs"; JOBS.mkdir(exist_ok=True)
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
WORKERS = int(os.getenv("GEMINI_WORKERS", "6"))
FIELDS = P.load_fields(str(BASE / os.getenv("FIELDS_FILE", "fields.xlsx")))
todo: "queue.Queue[str]" = queue.Queue()
app = FastAPI()
import base64, secrets
from fastapi.responses import Response

@app.middleware("http")
async def password_gate(request, call_next):
    want = "Basic " + base64.b64encode(f"sir:{os.getenv('APP_PASSWORD', '')}".encode()).decode()
    got = request.headers.get("authorization", "")
    if os.getenv("APP_PASSWORD") and secrets.compare_digest(got.encode(), want.encode()):
        return await call_next(request)
    return Response(status_code=401, headers={"WWW-Authenticate": "Basic"})
file_lock = threading.RLock()   # one reader or writer at a time (Windows blocks replacing an open file)

def save(job):
    d = JOBS / job["id"]
    with file_lock:
        (d / "job.tmp").write_text(json.dumps(job))
        for attempt in range(20):       # antivirus or sync tools can hold the file briefly
            try:
                os.replace(d / "job.tmp", d / "job.json")
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.1)

def all_jobs():
    with file_lock:
        return [json.loads(p.read_text()) for p in JOBS.glob("*/job.json")]

def estimate(n_files):
    done = [j for j in all_jobs() if j["status"] == "Ready" and j["files"]]
    per = sum(j["finished"] - j["started"] for j in done) / sum(j["files"] for j in done) if done else 15
    return per * n_files + 30

def process(job_id):
    d = JOBS / job_id
    job = json.loads((d / "job.json").read_text())
    job.update(status="Processing", started=time.time()); save(job)
    inp = d / "input"
    try:
        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is missing in backend/.env")
        if job["drive_url"]:
            dkey = os.getenv("GOOGLE_DRIVE_API_KEY")
            if not dkey:
                raise RuntimeError("GOOGLE_DRIVE_API_KEY is missing in backend/.env")
            _, failed = D.download_drive_folder(D.extract_folder_id(job["drive_url"]), str(inp), dkey)
            if failed:
                job["note"] = f"{len(failed)} Drive file(s) could not be downloaded"
        files, skipped = P.collect_files(str(inp))
        if not files:
            raise RuntimeError("No supported files found")
        job["files"] = len(files); save(job)
        def progress(i, n, name):
            job.update(done=i); save(job)
        result, docs = P.process(files, key, MODEL, FIELDS, WORKERS, progress=progress)
        if not any(x.get("status") == "OK" for x in docs):
            raise RuntimeError(docs[0].get("status", "Extraction failed"))
        rep = R.build_report(result, docs, FIELDS, skipped, api_key=key, model=MODEL)
        (d / "report.html").write_text(rep["html"], encoding="utf-8")
        if rep["pdf"]:
            (d / "report.pdf").write_bytes(rep["pdf"])
        bad = sum(x.get("status") != "OK" for x in docs)
        if bad:
            job["note"] = f"{bad} file(s) could not be read"
        job.update(status="Ready", pdf=bool(rep["pdf"]))
    except Exception as e:
        job.update(status="Failed", note=str(e)[:300])
    finally:
        job["finished"] = time.time(); save(job)
        shutil.rmtree(inp, ignore_errors=True)

def worker():
    while True:
        job_id = todo.get()
        try:
            process(job_id)
        except Exception as e:
            print("worker error:", e)

for j in sorted(all_jobs(), key=lambda j: j["uploaded"]):   # recover after restart
    if j["status"] in ("Pending", "Processing"):
        todo.put(j["id"])
threading.Thread(target=worker, daemon=True).start()

@app.post("/api/jobs")
def create(name: str = Form(...), drive_url: str = Form(""), files: list[UploadFile] = File([])):
    if not files and not drive_url.strip():
        raise HTTPException(400, "Add files or a Drive link")
    if len(files) > P.MAX_FILES:
        raise HTTPException(400, f"Maximum {P.MAX_FILES} files per application")
    job_id = uuid.uuid4().hex
    inp = JOBS / job_id / "input"; inp.mkdir(parents=True)
    for i, f in enumerate(files):
        fname = Path(f.filename).name
        if (inp / fname).exists():
            fname = f"{i}_{fname}"
        with open(inp / fname, "wb") as out:
            shutil.copyfileobj(f.file, out)
    now = time.time()
    ahead = [j for j in all_jobs() if j["status"] in ("Pending", "Processing")]
    start = max([now] + [j["expected"] for j in ahead])
    n = len(files) or 30
    save(dict(id=job_id, name=name, drive_url=drive_url.strip(), files=n, done=0, status="Pending",
              uploaded=now, expected=start + estimate(n), started=None, finished=None, note="", pdf=False))
    todo.put(job_id)
    return {"id": job_id}

@app.get("/api/jobs")
def jobs():
    return sorted(all_jobs(), key=lambda j: -j["uploaded"])

@app.get("/api/jobs/{job_id}/{kind}")
def report_file(job_id: str, kind: str):
    if not job_id.isalnum() or kind not in ("html", "pdf"):
        raise HTTPException(404)
    path = JOBS / job_id / f"report.{kind}"
    if not path.exists():
        raise HTTPException(404, "Report not ready")
    return FileResponse(path, filename="loan_report.pdf" if kind == "pdf" else None)

dist = BASE.parent / "frontend" / "dist"
if dist.exists():
    app.mount("/", StaticFiles(directory=dist, html=True))