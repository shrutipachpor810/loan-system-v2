import { FormEvent, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

type Job = { id: string; name: string; files: number; done: number; status: "Pending" | "Processing" | "Ready" | "Failed";
  uploaded: number; expected: number; started: number | null; finished: number | null; note: string; pdf: boolean };

const when = (t: number) => new Date(t * 1000).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });

const span = (sec: number) => sec < 60 ? "less than a minute" : `about ${Math.ceil(sec / 60)} min`;

function Progress({ job }: { job: Job }) {
  const now = Date.now() / 1000;
  if (job.status === "Pending") return <small>Waiting in queue. Ready in {span(Math.max(job.expected - now, 0))}.</small>;
  if (job.status === "Ready" && job.started && job.finished)
    return <small>Finished {when(job.finished)}, took {span(job.finished - job.started)}.</small>;
  if (job.status !== "Processing") return null;
  const { done, files } = job;
  const writing = done >= files;
  const left = done && job.started ? (now - job.started) / done * (files - done) + 30 : job.expected - now;
  const percent = writing ? 95 : Math.round(done / files * 90);
  return <div className="work">
    <span className="spin" aria-hidden="true" /> {writing ? "Building the report" : `Extracted ${done} of ${files} files`} ({percent}%)
    <progress value={percent} max={100} />
    <small>{left > 0 ? `Time left: ${span(left)}` : "Taking longer than estimated, still working"}</small>
  </div>;
}

function App() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [name, setName] = useState("");
  const [drive, setDrive] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);

  const load = () => fetch("/api/jobs").then(r => { if (!r.ok) throw 0; return r.json(); }).then(setJobs)
    .catch(() => setMsg("Cannot reach the backend."));
  useEffect(() => { load(); const t = setInterval(load, 3000); return () => clearInterval(t); }, []);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = e.currentTarget;
    if (!files.length && !drive.trim()) return setMsg("Add files or a Drive link.");
    const body = new FormData();
    body.append("name", name);
    body.append("drive_url", files.length ? "" : drive);
    files.forEach(f => body.append("files", f));
    setBusy(true); setMsg("Uploading…");
    try {
      const r = await fetch("/api/jobs", { method: "POST", body });
      if (!r.ok) throw new Error((await r.json()).detail);
      setName(""); setDrive(""); setFiles([]); form.reset();
      setMsg("Received. You can add the next application."); load();
    } catch (err) { setMsg(`Upload failed: ${(err as Error).message}`); }
    setBusy(false);
  }

  return <main>
    <header><h1>Loan Desk</h1><p>Upload applications and track their reports.</p></header>
    <form onSubmit={submit} className="card">
      <label>Application name<input required value={name} onChange={e => setName(e.target.value)} /></label>
      <label className="drop">Documents (PDF or images)
        <input type="file" multiple accept=".pdf,.png,.jpg,.jpeg,.webp" onChange={e => setFiles([...(e.target.files ?? [])])} />
      </label>
      <label>Or a Google Drive folder link<input value={drive} onChange={e => setDrive(e.target.value)} /></label>
      <button disabled={busy}>Submit application</button>
      <span role="status">{msg}</span>
    </form>
    <section className="card">
      <h2>Applications</h2>
      {!jobs.length ? <p>No applications yet.</p> : <div className="scroll"><table>
        <thead><tr><th>Application</th><th>Uploaded</th><th>Expected by</th><th>Status</th><th>Output</th></tr></thead>
        <tbody>{jobs.map(j => <tr key={j.id}>
          <td>{j.name}<small>{j.note}</small></td><td>{when(j.uploaded)}</td><td>{when(j.expected)}</td>
          <td><span className={`pill ${j.status}`}>{j.status}</span>
            <Progress job={j} /></td>
          <td>{j.status === "Ready" ? <>
            <a href={`/api/jobs/${j.id}/html`} target="_blank" rel="noreferrer">Web report</a>
            {j.pdf && <a href={`/api/jobs/${j.id}/pdf`}>PDF</a>}</> : "—"}</td>
        </tr>)}</tbody>
      </table></div>}
    </section>
  </main>;
}

createRoot(document.getElementById("root")!).render(<App />);