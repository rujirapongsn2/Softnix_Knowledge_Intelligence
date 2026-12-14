import React, {useEffect, useRef, useState} from "react";
import {useLanguage} from "./language.jsx";
import {Button, useDialogFocus} from "./ui.jsx";
import "./knowledge-copy.css";
import {finishedCopies, submitCopy} from "./copy-requests.mjs";

export function CopyDrawer({api, actorId, source, onClose, onStart}) {
  const {t} = useLanguage();
  const drawer = useRef(null);
  const input = useRef(null);
  useDialogFocus({open:true, dialogRef:drawer, initialFocusRef:input, onClose});
  const [name, setName] = useState(source.name.slice(0,248) + " - Copy");
  const [mode, setMode] = useState("structure_only");
  const [options, setOptions] = useState({copy_cover:true, copy_retrieval_policy:true, copy_document_templates:true,
    include_inactive_templates:false, copy_reference_files:true, preserve_manual_metadata:true, reuse_embeddings:true, include_failed_documents:false});
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const path = `/v1/knowledge-bases/${source.id}/duplicate`;
  const full = mode === "full_copy";
  useEffect(() => {
    let active = true;
    setPreview(null);
    setError("");
    api(path+"-preview", {method:"POST", body:JSON.stringify({mode, options})})
      .then(data => { if (active) setPreview(data); })
      .catch(err => { if (active) setError(err.message); });
    return () => { active = false; };
  }, [api, mode, options, path]);

  async function submit(event) {
    event.preventDefault();
    if (!name.trim() || busy || !preview) return;
    setBusy(true);
    const body = JSON.stringify({mode, options, name:name.trim()});
    try { onStart(await submitCopy(api, actorId, source.id, body)); }
    catch (err) { setError(err.message); setBusy(false); }
  }
  const option = key => <label className="copy-choice"><input type="checkbox" checked={options[key]}
    onChange={() => setOptions({...options, [key]:!options[key]})}/>{t(`copy.${key}`)}</label>;
  return <div className="document-type-drawer-overlay" onMouseDown={e => { if (e.target === e.currentTarget) onClose(); }}>
    <aside ref={drawer} className="document-type-drawer rename-kb-drawer copy-drawer" role="dialog" aria-modal="true" aria-labelledby="copy-title">
      <header className="document-type-drawer-header">
        <div><h2 id="copy-title">{t("copy.title")}</h2><p>{source.name}</p></div>
        <button type="button" className="drawer-close" aria-label={t("documentType.drawer.close")} onClick={onClose}>×</button>
      </header>
      <form className="stacked-form" onSubmit={submit}>
        <label className="native-field">{t("copy.name")}<input ref={input} required maxLength={255} value={name} onChange={e=>setName(e.target.value)}/></label>
        <div className="copy-modes">{["structure_only","full_copy"].map(m =>
          <label key={m} className="copy-choice"><input type="radio" name="mode" value={m} checked={mode===m} onChange={()=>setMode(m)}/>{t(`copy.${m}`)}</label>)}</div>
        <details><summary>{t("copy.advanced")}</summary>
          {option("copy_cover")}{option("copy_retrieval_policy")}{option("copy_document_templates")}
          {options.copy_document_templates && option("include_inactive_templates")}
          {full && <>{option("copy_reference_files")}{option("preserve_manual_metadata")}{option("reuse_embeddings")}{option("include_failed_documents")}</>}
        </details>
        <div className="copy-estimate" role="status">
          {preview ? <>
            <strong>{t("copy.summary",{types:preview.templates,count:preview.documents,mb:(preview.bytes/1048576).toLocaleString(undefined,{maximumFractionDigits:3})})}</strong>
            {full && preview.skipped>0 && <span>{t("copy.skipped",{count:preview.skipped})}</span>}
            {full && <span>{t(options.preserve_manual_metadata ? "copy.text" : "copy.noManual")}</span>}
            {full && <span>{t("copy.vectors",preview)}</span>}
            {full && !preview.embedding_enabled && preview.rebuild>0 && <strong className="inline-error">{t("copy.disabled")}</strong>}
            {full && !options.copy_document_templates && preview.templates>0 && <span>{t("copy.archived")}</span>}
            {preview.reindex>0 && <strong>{t("copy.ai",{count:preview.reindex})}</strong>}
          </> : !error && t("copy.loading")}
          <span>{t("copy.draft")}</span>
        </div>
        {error && <p role="alert" className="inline-error">{error}</p>}
        <div className="preview-actions"><Button type="submit" variant="primary" label={t("copy.action")} isDisabled={!preview || !name.trim() || busy} isLoading={busy}/>
          <Button type="button" variant="ghost" label={t("common.cancel")} onClick={onClose}/></div>
      </form>
    </aside>
  </div>;
}

function CopyErrors({api, job, onOpen}) {
  const {t} = useLanguage();
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState(null);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!offset) return;
    let active = true;
    api(`/v1/duplication-jobs/${job.id}?offset=${offset}&limit=20`)
      .then(data => { if (active) setPage(data); })
      .catch(err => { if (active) setError(err.message); });
    return () => { active = false; };
  }, [api, job.id, offset]);
  function move(next) {
    setError("");
    setPage(null);
    setOffset(next);
  }
  if (!job.failed) return <span role="alert">{job.error}</span>;
  const rows = offset ? page?.errors : job.errors;
  return <details>
    <summary>{t("copy.errors",{count:job.failed})} · {job.error}</summary>
    {error && <span role="alert">{error}</span>}
    {!rows && !error && t("copy.loading")}
    {rows?.map(e => <div className="copy-file" key={e.document_id}>
      {e.available ? <button type="button" onClick={()=>onOpen(job.source_id,e)}>{e.filename}</button> : e.filename || e.document_id}
      <span>{e.error}</span>
    </div>)}
    {job.failed>20 && <div className="preview-actions">
      <Button size="sm" label={t("common.previous")} isDisabled={!offset} onClick={()=>move(offset-20)}/>
      <span>{1+offset/20} / {Math.ceil(job.failed/20)}</span>
      <Button size="sm" label={t("common.next")} isDisabled={offset+20>=job.failed} onClick={()=>move(offset+20)}/>
    </div>}
  </details>;
}

export function CopyJobs({api, latest, refresh, onOpen}) {
  const {t} = useLanguage();
  const [jobs, setJobs] = useState([]);
  const [notices, setNotices] = useState([]);
  const tracked = useRef(new Map());
  const [error, setError] = useState("");
  const reload = useRef(refresh);
  reload.current = refresh;
  useEffect(() => {
    let stopped = false, timer;
    if (latest) tracked.current.set(latest.id,latest);
    async function poll() {
      try {
        const rows = await api("/v1/duplication-jobs");
        if (stopped) return;
        const finished = await finishedCopies(api, [...tracked.current.values()], rows);
        if (stopped) return;
        if (finished.length) {
          await reload.current?.();
          if (stopped) return;
          setNotices(old => [...old, ...finished]);
        }
        tracked.current = new Map(rows.map(job => [job.id,job]));
        setJobs(rows);
        setError("");
      } catch (err) { if (!stopped) setError(err.message); }
      if (!stopped) timer = setTimeout(poll, tracked.current.size ? 3500 : 30000);
    }
    poll();
    return () => { stopped = true; clearTimeout(timer); };
  }, [api, latest]);
  async function change(job, action) {
    if (action==="cancel" && !window.confirm(t("copy.confirm"))) return;
    try {
      const next = await api(`/v1/duplication-jobs/${job.id}/${action}`, {method:"POST"});
      setJobs(rows => rows.map(r => r.id===job.id ? next : r));
    } catch (err) { setError(err.message); }
  }
  return <>
    {error && <p className="inline-error" role="alert">{error}</p>}
    {notices.map(notice => <div key={notice.id} className="copy-job" role="status"><strong>{notice.name} · {t(`copy.${notice.status}`)}</strong>
      {notice.status==="completed" && <Button size="sm" label={t("kb.hub.open")} onClick={()=>onOpen(notice.target_id)}/>}
      <button type="button" className="drawer-close" aria-label={t("documentType.drawer.close")} onClick={()=>setNotices(list=>list.filter(item=>item.id!==notice.id))}>×</button></div>)}
    {jobs.map(j => <div className="copy-job" key={j.id}>
      <strong>{j.name}</strong>
      <span>{t(`copy.${j.cancelling && j.status!=="failed" ? "cleaning" : j.stage==="waiting_for_provider" ? "waiting" : j.status}`)} · {j.completed}/{j.total}</span>
      <progress value={j.progress_percent} max={100} aria-label={j.name}/>
      {j.status==="failed" && (j.source_access!==false || j.cancelling) && <Button size="sm" label={t("copy.retry")} onClick={()=>change(j,"retry")}/>}
      {!j.cancelling && <Button size="sm" variant="ghost" label={t("common.cancel")} onClick={()=>change(j,"cancel")}/>}
      {j.source_access===false ? <span>{t("copy.restricted")}</span> :
        j.status === "failed" && j.error && <CopyErrors job={j} api={api} onOpen={onOpen}/>}
    </div>)}
  </>;
}
