import test from "node:test";
import assert from "node:assert/strict";
import {finishedCopies,submitCopy} from "../src/copy-requests.mjs";

test("a reload resolves an accepted request without submitting another copy", async t => {
  const slots = new Map();
  Object.defineProperty(globalThis,"sessionStorage",{configurable:true,value:{
    getItem:key=>slots.get(key), setItem:(k,v)=>slots.set(k,v), removeItem:k=>slots.delete(k)
  }});
  t.after(()=>{delete globalThis.sessionStorage;});
  let key;
  await assert.rejects(submitCopy(async (path, init)=>{
    key = init.headers["Idempotency-Key"];
    throw new Error("response lost");
  },"user","kb","{}"));
  assert.equal(slots.size,1);
  const reloaded = await import("../src/copy-requests.mjs?reload");
  const job = await reloaded.submitCopy(async (path,init)=>{
    assert.equal(path,"/v1/duplication-jobs/by-request");
    assert.equal(init.headers["Idempotency-Key"],key);
    return {id:"existing"};
  },"user","kb","{}");
  assert.equal(job.id,"existing");
  assert.equal(slots.size,0);
});

test("retry after an unreceived request reuses its original key",async ()=>{
  const keys=[];
  const api=async (path,init)=>{
    keys.push(init.headers["Idempotency-Key"]);
    if (keys.length===1) throw new Error("offline");
    return path.endsWith("by-request") ? null : {id:"accepted"};
  };
  await assert.rejects(submitCopy(api,"user2","kb","{}"));
  assert.equal((await submitCopy(api,"user2","kb","{}")).id,"accepted");
  assert.equal(keys.length,3);
  assert.equal(new Set(keys).size,1);
});

test("all jobs finishing during a poll get a notice", async ()=>{
  const api=async path=>path.split("/").at(-1);
  assert.deepEqual(await finishedCopies(api,[{id:"a"},{id:"b"},{id:"c"}],[{id:"b"}]),["a","c"]);
});

test("append identifies both ends without exposing restricted names",async ()=>{
  const {copyTitle,copyHint}=await import("../src/copy-requests.mjs");
  const job={mode:"append",source_name:"Land Law",name:"Target"};
  assert.equal(copyTitle(job),"Land Law → Target");
  assert.equal(copyTitle({...job,source_access:false,name:"—"}),"—");
  assert.equal(copyHint("CHECKSUM_MISMATCH"),"copy.checkFile");
  assert.equal(copyHint("RETRIEVAL_ENGINE_BUSY"),"copy.checkService");
  assert.equal(copyHint("TARGET_UNAVAILABLE"),"copy.checkAccess");
});
