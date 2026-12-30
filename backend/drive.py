import os, re, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import pipeline as P

dl_workers = int(os.getenv("DRIVE_WORKERS", "4"))
DRIVE_API = "https://www.googleapis.com/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
COMPRESS_OVER = 3 * 1024 * 1024
IMG_MAX_SIDE = 2400
IMG_QUALITY = 80
MAX_ATTEMPTS = 5
SUPPORTED_EXT = {e.lower() for e in P.SUPPORTED}
# ------------------------------------------------------- resilient HTTP layer
_local = threading.local()


def new_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=4, connect=4, read=4, backoff_factor=1.5,
                  status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"])
    adapter = HTTPAdapter(max_retries=retry, pool_connections=dl_workers + 2, pool_maxsize=dl_workers + 2)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def get_session(fresh: bool = False) -> requests.Session:
    if fresh or not hasattr(_local, "s"):
        if hasattr(_local, "s"):
            try:
                _local.s.close()
            except Exception:
                pass
        _local.s = new_session()
    return _local.s


def api_get_json(params: dict) -> dict:
    last = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            r = get_session(fresh=attempt > 0).get(DRIVE_API, params=params, timeout=(15, 60))
            if r.status_code == 200:
                return r.json()
            try:
                msg = r.json()["error"]["message"]
            except Exception:
                msg = r.text[:300]
            if r.status_code in (400, 401, 403, 404):
                raise RuntimeError(f"Drive API error {r.status_code}: {msg}")
            last = RuntimeError(f"Drive API error {r.status_code}: {msg}")
        except RuntimeError:
            raise
        except requests.exceptions.RequestException as e:
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Could not reach Google Drive after {MAX_ATTEMPTS} attempts: {last}")


# --------------------------------------------------------------- Google Drive
def extract_folder_id(url: str) -> str:
    url = url.strip()
    m = re.search(r"/folders/([A-Za-z0-9_-]+)", url) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", url)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{15,}", url):
        return url
    raise ValueError("Could not find a folder ID in that link.")


def list_drive_files(folder_id: str, key: str, jobs: list, used: set, depth: int = 0) -> None:
    page_token = None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "key": key,
            "fields": "nextPageToken, files(id, name, mimeType)",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        data = api_get_json(params)

        for f in data.get("files", []):
            name, mime, fid = f["name"], f["mimeType"], f["id"]
            if mime == FOLDER_MIME:
                if depth < 5:
                    list_drive_files(fid, key, jobs, used, depth + 1)
                continue
            if mime.startswith("application/vnd.google-apps."):
                url = f"{DRIVE_API}/{fid}/export"
                req_params = {"mimeType": "application/pdf", "key": key}
                if not name.lower().endswith(".pdf"):
                    name += ".pdf"
            else:
                url = f"{DRIVE_API}/{fid}"
                req_params = {"alt": "media", "key": key, "supportsAllDrives": "true"}

            if Path(name).suffix.lower() not in SUPPORTED_EXT:
                continue
            base = Path(name).name
            stem, suffix, n = Path(base).stem, Path(base).suffix, 1
            while base.lower() in used:
                base = f"{stem}_{n}{suffix}"
                n += 1
            used.add(base.lower())
            jobs.append((url, req_params, base))

        page_token = data.get("nextPageToken")
        if not page_token:
            break


def _download_one(job, dest: str):
    url, params, name = job
    target = Path(dest) / name
    part = target.with_name(name + ".part")
    err = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            sess = get_session(fresh=attempt > 0)
            with sess.get(url, params=params, stream=True, timeout=(15, 120)) as resp:
                if resp.status_code != 200:
                    err = f"HTTP {resp.status_code}"
                    if resp.status_code in (401, 403, 404):
                        break
                    time.sleep(1.5 * (attempt + 1))
                    continue
                with open(part, "wb") as out:
                    for chunk in resp.iter_content(1024 * 256):
                        if chunk:
                            out.write(chunk)
            os.replace(part, target)
            return True, name, None
        except Exception as e:
            err = f"{type(e).__name__}"
            time.sleep(1.5 * (attempt + 1))
    part.unlink(missing_ok=True)
    return False, name, err


def download_drive_folder(folder_id: str, dest: str, key: str, progress=None):
    jobs: list = []
    list_drive_files(folder_id, key, jobs, set())
    total, done, ok, failed = len(jobs), 0, 0, []
    with ThreadPoolExecutor(max_workers=dl_workers) as ex:
        futures = [ex.submit(_download_one, j, dest) for j in jobs]
        for fut in as_completed(futures):
            success, name, err = fut.result()
            if success:
                ok += 1
            else:
                failed.append(f"{name} ({err})")
            done += 1
            if progress:
                progress(done, total)
    return ok, failed


