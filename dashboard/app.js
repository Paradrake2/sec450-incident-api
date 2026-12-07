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
function notice(message = "") { $("notice").textContent = message; }
function signedOut() {
    generation++; user = null; incidents = []; selected = null;
    $("queue").replaceChildren(); $("detail").replaceChildren(); $("count").textContent = "";
    $("search").value = ""; $("state").value = "";
    $("identity").textContent = ""; $("workspace").hidden = true;
    $("logout").hidden = true; $("login").hidden = false;
}
async function api(path, method = "GET", body) {
    const headers = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET" && user) headers["X-CSRF-Token"] = user.csrf_token;
    const response = await fetch(path, {method, headers, credentials:"same-origin", cache:"no-store",
        redirect:"error", body:body === undefined ? undefined : JSON.stringify(body)});
    if (response.status === 401) { signedOut(); throw Error("Sign in again to continue."); }
    if (!response.ok) throw Error("Request failed (" + response.status + "). Check permissions or refresh the incident.");
    return response.status === 204 ? null : response.json();
}
async function run(fn) {
    if (busy) return;
    busy = true; notice("");
    try { await fn(); } catch (error) { notice(error.message); } finally { busy = false; }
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
    incidents = rows; renderQueue();
}
function section(parent, title, value) {
    const el = node("section", undefined, parent);
    node("h3", title, el);
    node("pre", typeof value === "string" ? value : JSON.stringify(value, null, 2), el);
    return el;
}
async function show(id) {
    const epoch = generation, path = base + "/" + encodeURIComponent(id);
    const [i, reviews, drafts] = await Promise.all([api(path), api(path+"/reviews"), api(path+"/disclosures")]);
    if (!user || epoch !== generation) return;
    selected = id;
    const d = $("detail"); d.replaceChildren();
    node("h2", i.title, d); node("p", i.state + " | " + i.id, d);
    section(d, "Submitted evidence (unverified)", i.log);
    section(d, "Incident metadata", {source:i.source, occurredAt:i.occurredAt, createdAt:i.createdAt});
    section(d, "Automated assessment", i.assessment ?? "Not assessed");
    section(d, "Related incidents", i.relatedIncidentIds);
    section(d, "Human review history", reviews);
    section(d, "Disclosure drafts — not final", drafts);
    if (!user.roles.some(r => ["REVIEWER","ADMINISTRATOR"].includes(r))) return;
    const actions = node("section", undefined, d); node("h3", "Review actions", actions);
    const action = (label, suffix, body) => {
        const b = node("button", label, actions);
        b.addEventListener("click", () => run(async () => {
            b.disabled = true;
            try { await api(path+suffix,"POST",body ? body() : undefined); await refresh(); await show(id); notice("Saved."); }
            finally { b.disabled = false; }
        }));
    };
    if (i.state === "RECEIVED") action("Run assessment","/assessment");
    if (["POTENTIALLY_MATERIAL","UNDER_REVIEW","NOT_MATERIAL"].includes(i.state)) {
        const label = node("label","Review rationale",actions), rationale = node("textarea",undefined,label);
        action("Confirm material","/review",()=>({decision:"MATERIAL",reviewer:user.username,rationale:rationale.value}));
        if (i.state !== "NOT_MATERIAL") action("Mark not material","/review",()=>({decision:"NOT_MATERIAL",reviewer:user.username,rationale:rationale.value}));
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
    $("login").hidden = true; $("workspace").hidden = false; $("logout").hidden = false;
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
run(async()=>{try { await enter(await api("/auth/me")); } catch(error) { if(user) throw error; notice(""); }});
