"use strict";
const $ = id => document.getElementById(id);
let user = null, incidents = [], selected = null, generation = 0, busy = false;
const base = "/api/v1/incidents";
function node(tag, text, parent) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = String(text);
    if (parent) parent.append(el);
    return el;
}
function notice(message = "", failed = false) { const n = $("notice"); n.textContent = message; n.classList.toggle("error", failed); if (failed) n.scrollIntoView({block:"nearest"}); }
function signedOut() {
    generation++; user = null; incidents = []; selected = null;
    $("queue").replaceChildren(); $("detail").replaceChildren(); $("count").textContent = "";
    $("search").value = ""; $("state").value = "";
    $("identity").textContent = ""; $("workspace").hidden = true;
    $("tools").hidden = true; $("stats").textContent = ""; $("logout").hidden = true; $("login").hidden = false;
}
async function api(path, method = "GET", body) {
    const headers = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET" && user) headers["X-CSRF-Token"] = user.csrf_token;
    const response = await fetch(path, {method, headers, credentials:"same-origin", cache:"no-store",
        redirect:"error", body:body === undefined ? undefined : JSON.stringify(body)});
    if (response.status === 401) { signedOut(); throw Error(path === "/auth/login" ? "Invalid username or password, or account unavailable." : "Sign in again to continue."); }
    if (!response.ok) {
        const error = await response.json().catch(()=>({}));
        const detail = error.detail;
        const message = typeof error.message === "string" ? error.message :
            typeof detail === "string" ? detail :
            typeof detail?.message === "string" ? detail.message :
            Array.isArray(detail) ? detail.map(e => (e.loc || []).filter(k=>k!=="body").join(".") + ": " + (e.msg || "Invalid value")).join("; ") :
            "Request failed (" + response.status + "). Check permissions or refresh the incident.";
        throw Error(message);
    }
    return response.status === 204 ? null : response.json();
}
async function run(fn) {
    if (busy) return;
    busy = true; notice("");
    try { await fn(); } catch (error) { notice(error.message || "An unexpected error occurred.", true); } finally { busy = false; }
}
function renderQueue() {
    const query = $("search").value.toLowerCase(), state = $("state").value;
    const matches = incidents.filter(i => (!state || i.state === state) &&
        [i.title,i.id,i.source].some(v => String(v ?? "").toLowerCase().includes(query)));
    $("count").textContent = matches.length + " of " + incidents.length + " incidents";
    $("queue").replaceChildren();
    for (const i of matches) {
        const button = node("button", i.title + " — " + i.state, node("li", undefined, $("queue")));
        button.addEventListener("click", () => run(() => show(i.id)));
    }
}
async function refresh() {
    const epoch = generation;
    const rows = await api(base);
    if (!user || epoch !== generation) return;
    incidents = rows; renderQueue(); $("stats").textContent = "Total: " + rows.length + " | " + Object.entries(rows.reduce((a,i)=>(a[i.state]=(a[i.state]||0)+1,a),{})).map(([k,v])=>k+": "+v).join(" | ");
}
function section(parent, title, value) {
    const el = node("section", undefined, parent);
    node("h3", title, el);
    node("pre", typeof value === "string" ? value : JSON.stringify(value, null, 2), el);
    return el;
}
async function show(id) {
    const epoch = generation, path = base + "/" + encodeURIComponent(id);
    const [i, reviews, drafts, evidence, audit] = await Promise.all([api(path), api(path+"/reviews"), api(path+"/disclosures"), api(path+"/evidence"), api(path+"/audit")]);
    const revision = Math.max(0, ...evidence.map(e=>e.revision));
    if (!user || epoch !== generation) return;
    selected = id;
    const d = $("detail"); d.replaceChildren();
    node("h2", i.title, d); node("p", i.state + " | " + i.id, d);
    section(d, "Submitted evidence (unverified)", i.log);
    section(d, "Incident metadata", {source:i.source, occurredAt:i.occurredAt, createdAt:i.createdAt});
    section(d, "Automated assessment", i.assessment ? (i.assessment.potentiallyMaterial ? "Potentially material" : "Not flagged as material") + "\n" + i.assessment.explanation + "\nIndicators: " + i.assessment.indicators.join(", ") : "Not assessed");
    section(d, "Related incidents", i.relatedIncidentIds);
    section(d, "Human review history", reviews.map(r=>r.decision+" — "+r.reviewer+" — "+r.reviewedAt+"\n"+(r.rationale||"No rationale supplied")).join("\n\n") || "No reviews");
    section(d, "Disclosure drafts — not final", drafts.map(r=>r.generatedAt+"\n"+r.draft).join("\n\n") || "No drafts");
    const ep = node("section",undefined,d); node("h3","Evidence history — revision "+revision,ep);
    for(const e of evidence){
        const item=node("section",undefined,ep);
        node("h4","Revision "+e.revision+" · "+e.kind+(e.supersededByEvidenceId?" (superseded)":""),item);
        node("p",(e.submittedBy||"Unattributed")+" · "+e.submittedAt,item);
        node("pre",e.content,item);
        if(e.reason) node("p","Reason: "+e.reason,item);
    }
    section(d,"Audit history",audit.map(e=>e.recordedAt+" · "+e.action+" · "+(e.actor||"Unattributed")+"\n"+JSON.stringify(e.detail,null,2)).join("\n\n")||"No audit events");
    if(i.state!=="CLOSED" && user.roles.some(r=>["CONTRIBUTOR","REVIEWER","ADMINISTRATOR"].includes(r))){
        const f=node("form",undefined,ep);
        const target=node("select",undefined,node("label","Evidence operation",f));
        node("option","Append evidence note",target).value="";
        for(const e of evidence.filter(e=>!e.supersededByEvidenceId)) node("option","Correct revision "+e.revision,target).value=e.id;
        const content=field(f,"Evidence content","textarea"), reason=field(f,"Reason (required for corrections)");
        content.required=true; content.maxLength=100000; reason.maxLength=2000;
        node("button","Save evidence",f);
        f.addEventListener("submit",event=>{event.preventDefault();run(async()=>{
            const body={content:content.value};
            if(reason.value.trim()) body.reason=reason.value;
            if(target.value){
                if(!reason.value.trim()) throw Error("A reason is required when correcting evidence.");
                body.supersedesEvidenceId=target.value;
            }
            await api(path+"/evidence","POST",body); await show(id); notice("Evidence saved.");
        });});
    }
    if (!user.roles.some(r => ["REVIEWER","ADMINISTRATOR"].includes(r))) return;
    const actions = node("section", undefined, d); node("h3", "Review actions", actions);
    const action = (label, suffix, body) => {
        const b = node("button", label, actions);
        b.addEventListener("click", () => run(async () => {
            if (suffix === "/review" && !confirm("Submit this materiality decision?")) return;
            b.disabled = true;
            try { await api(path+suffix,"POST",body ? body() : undefined); await refresh(); await show(id); notice("Saved."); }
            finally { b.disabled = false; }
        }));
    };
    if (i.state === "RECEIVED") action("Run assessment","/assessment");
    if (["POTENTIALLY_MATERIAL","UNDER_REVIEW","NOT_MATERIAL"].includes(i.state)) {
        const label = node("label","Review rationale",actions), rationale = node("textarea",undefined,label);
        action("Confirm material","/review",()=>({decision:"MATERIAL",reviewer:user.username,rationale:rationale.value,evidenceRevision:revision}));
        if (i.state !== "NOT_MATERIAL") action("Mark not material","/review",()=>({decision:"NOT_MATERIAL",reviewer:user.username,rationale:rationale.value,evidenceRevision:revision}));
    }
    if (i.state === "MATERIAL_CONFIRMED") action("Generate non-final draft","/disclosure");
    if (i.state !== "CLOSED") {
        const label = node("label","Related incident ID",actions), related = node("input",undefined,label);
        action("Link incident","/related",()=>({relatedIncidentId:related.value.trim()}));
    }
}
async function enter(account) {
    user = account; generation++;
    $("identity").textContent = account.display_name + " · " + account.roles.join(", ");
    $("tools").hidden = false; $("accounts").hidden = !account.roles.includes("ADMINISTRATOR"); $("login").hidden = true; $("workspace").hidden = false; $("logout").hidden = false;
    await refresh();
}
$("login-form").addEventListener("submit", event => {
    event.preventDefault();
    run(async () => {
        const password = $("password").value; $("password").value = "";
        await enter(await api("/auth/login","POST",{identifier:$("identifier").value,password}));
    });
});
$("logout").addEventListener("click",()=>run(async()=>{await api("/auth/logout","POST"); signedOut();}));
$("refresh").addEventListener("click",()=>run(async()=>{await refresh(); if(selected) await show(selected);}));
$("search").addEventListener("input",renderQueue);
$("state").addEventListener("change",renderQueue);
run(async()=>{try { await enter(await api("/auth/me")); } catch(error) { if(error.message !== "Sign in again to continue.") throw error; }});

function field(parent, label, type="text") {
    const l = node("label",label,parent);
    const input = node(type==="textarea"?"textarea":"input",undefined,l);
    if(type!=="textarea") input.type=type;
    return input;
}
function panel(title) {
    selected=null; const d=$("detail"); d.replaceChildren(); node("h2",title,d); return d;
}
$("new-incident").addEventListener("click",()=>run(async()=>{
    const d=panel("Submit incident"), f=node("form",undefined,d);
    const title=field(f,"Title"), source=field(f,"Source (optional)"), time=field(f,"Occurrence time (local)","datetime-local"), log=field(f,"Evidence","textarea");
    title.required=time.required=log.required=true; title.maxLength=200; source.maxLength=100;
    node("button","Submit",f);
    f.addEventListener("submit",e=>{e.preventDefault();run(async()=>{
        const body={title:title.value,log:log.value,occurredAt:new Date(time.value).toISOString()};
        if(source.value) body.source=source.value;
        const i=await api(base,"POST",body); await refresh(); await show(i.id); notice("Incident submitted.");
    });});
}));
async function accountsPanel(){
    const rows=await api("/accounts"), d=panel("Manage accounts");
    const f=node("form",undefined,d);
    const username=field(f,"Username"), email=field(f,"Email","email"), name=field(f,"Display name"), password=field(f,"Initial password","password");
    username.required=email.required=name.required=password.required=true;
    node("button","Create account",f);
    f.addEventListener("submit",e=>{e.preventDefault();run(async()=>{
        const body={username:username.value,email:email.value,display_name:name.value,password:password.value}; password.value="";
        await api("/accounts","POST",body); await accountsPanel(); notice("Account created. Assign a role below.");
    });});
    for(const u of rows){
        const p=node("section",undefined,d); node("h3",u.username+" — "+u.display_name,p);
        node("p",(u.active?"Active":"Disabled")+" | "+u.roles.join(", "),p);
        const role=node("select",undefined,node("label","Role",p));
        for(const r of ["CONTRIBUTOR","REVIEWER","ADMINISTRATOR"]) node("option",r,role);
        const reason=field(p,"Reason (optional)"), pw=field(p,"New password","password");
        const act=(label,suffix,body)=>{const b=node("button",label,p); b.addEventListener("click",()=>run(async()=>{
            if(!confirm(label+" for "+u.username+"?")) return;
            await api("/accounts/"+encodeURIComponent(u.id)+"/"+suffix,"POST",body?body():undefined);
            await accountsPanel(); notice("Account updated.");
        }));};
        act("Grant role","grant",()=>({role:role.value,reason:reason.value}));
        act("Revoke role","revoke",()=>({role:role.value,reason:reason.value}));
        act(u.active?"Disable":"Enable",u.active?"disable":"enable");
        act("Reset password","password",()=>{const value=pw.value;pw.value="";return {password:value};});
    }
}
$("accounts").addEventListener("click",()=>run(accountsPanel));

$("change-password").addEventListener("click",()=>run(async()=>{
    const d=panel("Change password"), f=node("form",undefined,d);
    const current=field(f,"Current password","password"), next=field(f,"New password (at least 15 characters)","password"), again=field(f,"Confirm new password","password");
    current.required=next.required=again.required=true; next.minLength=15;
    current.autocomplete="current-password"; next.autocomplete=again.autocomplete="new-password";
    node("button","Change password and sign out",f);
    f.addEventListener("submit",e=>{e.preventDefault();run(async()=>{
        if(next.value!==again.value) throw Error("Passwords do not match.");
        const body={current_password:current.value,new_password:next.value};
        current.value=next.value=again.value="";
        await api("/account/password","POST",body); signedOut(); notice("Password changed. Sign in again.");
    });});
}));
