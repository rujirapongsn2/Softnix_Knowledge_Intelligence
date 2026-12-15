// Keep the same key across a lost response, drawer close and reload in this tab.
// Scope by account, KB and payload so a different copy can proceed independently.
const fallback = new Map();

export async function submitCopy(api, actor, source, body) {
  const slot = JSON.stringify(["kb-copy", actor, source, body]);
  let key = fallback.get(slot);
  try { key ||= sessionStorage.getItem(slot); } catch { /* Storage may be disabled. */ }
  let result;
  if (key) {
    result = await api("/v1/duplication-jobs/by-request", {headers:{"Idempotency-Key":key}});
  } else {
    key = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2,"0")).join("");
    fallback.set(slot,key);
    try { sessionStorage.setItem(slot,key); } catch { /* Keep the in-memory key. */ }
  }
  if (!result?.id) {
    result = await api(`/v1/knowledge-bases/${source}/duplicate`, {
      method:"POST", headers:{"Content-Type":"application/json","Idempotency-Key":key}, body
    });
  }
  if (!result?.id) throw new Error("COPY_RESPONSE_INVALID");
  fallback.delete(slot);
  try {
    if (sessionStorage.getItem(slot) === key) sessionStorage.removeItem(slot);
  } catch { /* Storage may be disabled. */ }
  return result;
}

export async function finishedCopies(api, previous, current) {
  const active = new Set(current.map(job => job.id));
  const finished = previous.filter(job => !active.has(job.id));
  return Promise.all(finished.map(job => api("/v1/duplication-jobs/" + job.id)));
}

export function copyTitle(job) {
  return job.mode === "append" && job.source_name && job.source_access !== false
    ? job.source_name + " → " + job.name : job.name;
}

export function copyHint(code) {
  if (["SOURCE_CHANGED","FILE_NOT_FOUND","CHECKSUM_MISMATCH","MISSING_TEXT","MISSING_CHUNKS"].includes(code)) return "copy.checkFile";
  if (["SOURCE_UNAVAILABLE","TARGET_UNAVAILABLE"].includes(code)) return "copy.checkAccess";
  if (/^(RETRIEVAL_ENGINE|EMBEDDING|LLM)_/.test(code)) return "copy.checkService";
  return "copy.checkJob";
}
