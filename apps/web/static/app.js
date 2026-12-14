"use strict";
const $ = id => document.getElementById(id);
const state = {token:"", workspace:null, next:null, generation:0, detail:null, detailGeneration:0, detailLoading:false};
const source = {user:"用户任务", runtime:"执行记录", agent:"研究笔记"};
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const basePrefix = (() => {
  const path = location.pathname.endsWith("/") ? location.pathname.slice(0, -1) : location.pathname.replace(/\/index\.html$/, "");
  return path === "/" ? "" : path;
})();
const apiPrefix = `${basePrefix}/api/`;
let authenticate;
async function api(path) {
  const normalized = path.startsWith("/api/") ? `${basePrefix}${path}` : path;
  const target = new URL(normalized, location.href);
  if (target.origin !== location.origin || !target.pathname.startsWith(apiPrefix)) throw Error("无效的读取地址");
  const result = await fetch(target, {cache:"no-store", headers: state.token ? {Authorization:`Bearer ${state.token}`} : {}});
  if (result.status === 401) {
    state.token = "";
    if (!authenticate) authenticate = new Promise((resolve, reject) => {
      const dialog = $("auth");
      const cleanup = () => { $("auth-form").onsubmit = null; dialog.oncancel = null; dialog.onclose = null; authenticate = null; };
      $("auth-form").onsubmit = event => {event.preventDefault(); state.token = $("token").value; $("token").value=""; cleanup(); dialog.close(); resolve();};
      dialog.oncancel = () => { $("token").value=""; cleanup(); reject(Error("需要访问令牌")); };
      dialog.onclose = () => { if (authenticate) { $("token").value=""; cleanup(); reject(Error("需要访问令牌")); } };
      if (!dialog.open) dialog.showModal();
    });
    await authenticate; return api(path);
  }
  const data = await result.json();
  if (!result.ok) throw Error(data.error || "读取失败");
  return data;
}
const route = path => `/api/workspace/${encodeURIComponent(state.workspace)}/${path}`;
function failure(error) {$("status").textContent=error.message; $("status").className="error";}
function recordCard(row) {return `<article class="record"><p class="meta">${esc(source[row.origin] || row.kind)} · ${esc(row.created_at || "")}</p><h3>${esc(row.title)}</h3><pre>${esc(row.excerpt ?? row.content)}</pre><button data-ref="${esc(row.ref)}">查看完整记录</button></article>`;}
function taskCard(row) {return `<article class="record"><p class="meta">${esc(source.user)}</p><pre>${esc(row.content)}</pre><button data-ref="${esc(row.ref)}">查看完整记录</button></article>`;}
async function refresh() {
  const generation=++state.generation;
  if (!state.workspace) return;
  const data=await api(route("snapshot"));
  if (generation !== state.generation) return;
  const view=data.snapshot;
  $("progress").innerHTML="<h2>研究问题</h2>"+view.nodes.map(node=>`<article class="record"><h3>${esc(node.title)}</h3><p class="meta">${esc(node.status)}</p><pre>${esc(node.goal)}</pre>${node.assessment ? `<p>当前判断：${esc(node.assessment.content)}</p>` : ""}${(node.recent_notes?.records || []).map(note=>`<p>过程笔记：${esc(note.content)} <button data-ref="${esc(note.ref)}">查看笔记</button></p>`).join("")}<button data-ref="${esc(node.id)}">查看思路、结果与关系</button></article>`).join("");
  $("tasks").innerHTML="<h2>原始任务</h2>"+view.tasks.map(taskCard).join("");
  $("jobs").innerHTML="<h2>运行中或待收集的计算</h2>"+[...view.running_jobs,...view.uncollected_jobs].map(job=>`<p><code>${esc(job.job_id)}</code> · ${esc(job.state)} · ${esc(job.collection_state)}</p>`).join("");
  $("status").className=""; $("status").textContent=Object.values(view.bounds.omitted || {}).some(count => Number(count) > 0) ? "当前为部分进度快照。请检索下方记录查看完整历史。" : "已读取最新进度";
  await search(false,generation);
}
async function search(append=false,generation=state.generation) {
  const params=new URLSearchParams({query:$("query").value,offset:String(append ? state.next : 0),limit:"20"});
  if ($("origin").value) params.set("origin",$("origin").value);
  const data=await api(route(`records?${params}`));
  if(generation!==state.generation)return;
  if (!append) $("records").replaceChildren();
  $("records").insertAdjacentHTML("beforeend",data.records.map(recordCard).join(""));
  state.next=data.next_offset; $("more").hidden=state.next===null;
}
async function detail(ref,offset=0) {
  if (offset > 0 && state.detailLoading) return;
  const workspace=state.workspace;
  const generation=offset === 0 ? ++state.detailGeneration : state.detailGeneration;
  state.detailLoading=true;
  let result;
  try {
    result=await api(route(`record/${encodeURIComponent(ref)}?offset=${offset}`));
  } finally {
    if (generation === state.detailGeneration) state.detailLoading=false;
  }
  if(workspace!==state.workspace || generation!==state.detailGeneration)return;
  if(!offset) {
    $("detail-content").textContent="";
    $("detail-links")?.remove();
    if(result.node) {
      const navigation=document.createElement("div"); navigation.id="detail-links";
      const titles=new Map((result.related_nodes || []).map(node=>[node.id,node.title]));
      const owned=new Set([ref,...(result.results || []).map(item=>item.id)]);
      const links=[...(result.related_nodes || []),...(result.relations || []).flatMap(link=>
        [link.source,link.target].filter(id=>!owned.has(id)).map(id=>({id,title:`${link.kind} · ${titles.get(id) || id}`}))),
        ...(result.results || []).map(item=>({id:item.id,title:item.summary}))];
      navigation.innerHTML=[...new Map(links.map(item=>[item.id,item])).values()].map(item=>`<button data-ref="${esc(item.id)}">${esc(item.title)}</button>`).join("");
      $("detail-content").before(navigation);
    }
  }
  $("detail-content").textContent+=result.text;
  state.detail={ref,offset:result.next_offset}; $("detail-more").hidden=result.next_offset===null;
  if (!$("detail").open) $("detail").showModal();
}
document.addEventListener("click",event=>{const ref=event.target.closest("[data-ref]")?.dataset.ref;if(ref)detail(ref).catch(failure);});
$("close").onclick=()=>$("detail").close();
$("detail-more").onclick=()=>detail(state.detail.ref,state.detail.offset).catch(failure);
$("more").onclick=()=>search(true).catch(failure);
$("search").onsubmit=event=>{event.preventDefault();search(false,++state.generation).catch(failure);};
$("refresh").onclick=()=>refresh().catch(failure);
$("workspace").onchange=()=>{state.workspace=$("workspace").value;refresh().catch(failure);};
(async()=>{const catalog=await api("/api/workspaces");$("workspace").innerHTML=catalog.workspaces.map(row=>`<option value="${esc(row.workspace_id)}">${esc(row.label)}</option>`).join("");state.workspace=catalog.default_workspace;$("workspace").value=state.workspace || "";if(state.workspace)await refresh();else $("status").textContent="尚无已登记的工作区";})().catch(failure);
