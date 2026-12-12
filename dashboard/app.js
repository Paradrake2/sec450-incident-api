"use strict";
const $ = id => document.getElementById(id);
let user = null, incidents = [], selected = null, generation = 0, busy = false;
let activeSection = "overview", analysisRefresh = null;
const base = "/api/v1/incidents";
const reviewRoles = ["REVIEWER", "ADMINISTRATOR"];
const providerNames = {gemini:"Gemini", openai:"OpenAI", synthetic:"Synthetic preview"};
const stateLabels = {
    RECEIVED:"Received", POTENTIALLY_MATERIAL:"Potentially material", UNDER_REVIEW:"Under review",
    NOT_MATERIAL:"Not material", MATERIAL_CONFIRMED:"Material confirmed", CLOSED:"Closed",
};
const caseSections = [
    ["overview", "Overview"], ["evidence", "Evidence"], ["analysis", "Analysis"],
    ["review", "Decision"], ["disclosure", "Disclosure"], ["audit", "Audit"],
];
const eastern = new Intl.DateTimeFormat("en-US", {
    timeZone:"America/New_York", dateStyle:"medium", timeStyle:"short",
});
const easternDate = new Intl.DateTimeFormat("en-US", {timeZone:"America/New_York", dateStyle:"long"});
function node(tag, text, parent) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = String(text);
    if (parent) parent.append(el);
    return el;
}
function notice(message = "", failed = false) { const n = $("notice"); n.textContent = message; n.classList.toggle("error", failed); if (failed) n.scrollIntoView({block:"nearest"}); }
function signedOut() {
    generation++; user = null; incidents = []; selected = null;
    activeSection = "overview";
    clearTimeout(analysisRefresh);
    $("queue").replaceChildren(); $("detail").replaceChildren(); $("count").textContent = "";
    $("search").value = ""; $("state").value = "";
    $("identity").textContent = ""; $("workspace").hidden = true;
    $("tools").hidden = true; $("stats").textContent = ""; $("logout").hidden = true; $("login").hidden = false;
}
async function api(path, method = "GET", body, format = "json") {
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
    if (format === "pdf") {
        if (response.headers.get("Content-Type")?.split(";")[0] !== "application/pdf") {
            throw Error("The server did not return a PDF.");
        }
        return response.blob();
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
    const open = incidents.filter(i => i.state !== "CLOSED").length;
    const review = incidents.filter(i => ["POTENTIALLY_MATERIAL", "UNDER_REVIEW"].includes(i.state)).length;
    $("stats").textContent = open + " open · " + review + " awaiting a decision";
    $("count").textContent = matches.length + " of " + incidents.length + " incidents";
    $("queue").replaceChildren();
    for (const i of matches) {
        const button = node("button", undefined, node("li", undefined, $("queue")));
        if (i.id === selected) button.setAttribute("aria-current", "true");
        node("span", i.title, button).className = "case-card-title";
        node("span", stateLabels[i.state] || i.state, button).className = "case-card-status";
        button.addEventListener("click", () => run(() => show(i.id)));
    }
}
async function refresh() {
    const epoch = generation;
    const rows = await api(base);
    if (!user || epoch !== generation) return;
    incidents = rows;
    renderQueue();
}
function section(parent, title, value) {
    const el = node("section", undefined, parent);
    node("h3", title, el);
    if (value !== undefined) node("pre", typeof value === "string" ? value : JSON.stringify(value, null, 2), el);
    return el;
}
function selectCaseSection(key, focusTab = false) {
    if (!$("case-tab-" + key)) return;
    activeSection = key;
    for (const [name] of caseSections) {
        const current = name === key;
        const tab = $("case-tab-" + name);
        tab.setAttribute("aria-selected", String(current));
        tab.tabIndex = current ? 0 : -1;
        $("case-panel-" + name).hidden = !current;
    }
    if (focusTab) $("case-tab-" + key).focus();
}
function tabs(parent) {
    const bar = node("div", undefined, parent);
    bar.className = "case-tabs";
    bar.setAttribute("role", "tablist");
    bar.setAttribute("aria-label", "Case workflow");
    return Object.fromEntries(caseSections.map(([key, caption], index) => {
        const tab = node("button", caption, bar);
        tab.type = "button";
        tab.id = "case-tab-" + key;
        tab.setAttribute("role", "tab");
        tab.setAttribute("aria-controls", "case-panel-" + key);
        tab.addEventListener("click", () => selectCaseSection(key));
        tab.addEventListener("keydown", event => {
            const target = {
                ArrowLeft:(index + caseSections.length - 1) % caseSections.length,
                ArrowRight:(index + 1) % caseSections.length, Home:0, End:caseSections.length - 1,
            }[event.key];
            if (target === undefined) return;
            event.preventDefault();
            selectCaseSection(caseSections[target][0], true);
        });
        const panel = node("div", undefined, parent);
        panel.id = "case-panel-" + key;
        panel.className = "case-panel";
        panel.setAttribute("role", "tabpanel");
        panel.setAttribute("aria-labelledby", tab.id);
        return [key, panel];
    }));
}
function deadlineCountdown(clock) {
    const ms = new Date(clock.dataset.filingCutoff).getTime() - Date.now();
    const minutes = Math.floor(ms / 60000);
    const days = Math.floor(minutes / 1440);
    const hours = Math.floor((minutes % 1440) / 60);
    const parts = [days > 0 && days + "d", hours > 0 && hours + "h", minutes % 60 > 0 && minutes % 60 + "m"].filter(Boolean);
    const text = ms < 0 ? "Filing cutoff passed" : minutes < 1 ? "Less than one minute to cutoff" : parts.join(" ") + " to cutoff";
    if (clock.textContent !== text) clock.textContent = text;
}
setInterval(() => document.querySelectorAll("[data-filing-cutoff]").forEach(deadlineCountdown), 15000);

function filingDeadline(parent, deadline) {
    if (!deadline) return;
    const panel = section(parent, "Form 8-K Item 1.05 filing deadline");
    panel.className = "deadline-card";
    const details = node("p", undefined, panel);
    details.className = "deadline-main";
    const cutoff = node("time", eastern.format(new Date(deadline.dueAt)) + " Eastern", details);
    cutoff.dateTime = deadline.dueAt;
    const clock = node("strong", undefined, details);
    clock.dataset.filingCutoff = deadline.dueAt;
    deadlineCountdown(clock);
    node("p", "First material determination: " + eastern.format(new Date(deadline.determinedAt)) +
        " Eastern. The deadline falls four business days after this determination.", panel);
}
function citedFinding(parent, finding, evidenceById) {
    if (!finding) return;
    node("p", finding.text, parent);
    for (const ref of finding.evidenceRefs || []) {
        const evidence = evidenceById.get(ref.evidenceId);
        if (evidence) {
            const link = node("a", "Evidence revision " + evidence.revision, parent);
            link.href = "#evidence-" + encodeURIComponent(evidence.id);
            link.addEventListener("click", event => {
                const target = $("evidence-" + evidence.id);
                if (target) {
                    event.preventDefault();
                    selectCaseSection("evidence");
                    target.focus();
                }
            });
        }
        node("pre", ref.quote, node("blockquote", undefined, parent));
    }
}
function citedGroup(parent, label, findings, evidenceById) {
    if (!findings?.length) return;
    node("h4", label, parent);
    for (const finding of findings) citedFinding(parent, finding, evidenceById);
}
function textGroup(parent, label, lines) {
    if (!lines?.length) return;
    node("h4", label, parent);
    for (const line of lines) node("p", line, parent);
}
function workflowButton(parent, label, work) {
    const button = node("button", label, parent);
    button.type = "button";
    button.addEventListener("click", () => run(async () => {
        button.disabled = true;
        try { await work(); } finally { button.disabled = false; }
    }));
    return button;
}
function analysisPanel(parent, workflow, evidenceById, path, canWrite, id, revision) {
    const panel = section(parent, "AI analysis");
    panel.id = "workflow-analysis";
    panel.querySelector("h3").tabIndex = -1;
    if (!workflow.aiEnabled) node("p", "AI analysis is unavailable. Reviewers can use the rule-based assessment.", panel);
    const analysis = workflow.analysis;
    if (analysis?.status === "running") {
        node("p", "Analyzing the current evidence. This view updates when the result is saved.", panel).className = "draft-status";
    } else if (analysis) {
        node("p", [providerNames[analysis.engine] || analysis.engine, analysis.model, "Evidence revision " +
            analysis.evidenceRevision].filter(Boolean).join(" · "), panel);
        if (analysis.stale) node("strong", "Evidence changed. This analysis describes a previous revision.", panel);
        if (analysis.status === "failed") node("p", analysis.error?.message || "Analysis could not be completed.", panel);
        const result = analysis.result;
        if (result) {
            const recommendation = result.materialityRecommendation;
            if (recommendation) {
                node("h4", "Advisory materiality recommendation", panel);
                node("strong", recommendation.potentiallyMaterial ? "Potentially material" : "Potential materiality not identified", panel);
                citedFinding(panel, recommendation.rationale, evidenceById);
                if (recommendation.indicators?.length) {
                    node("p", "Indicators: " + recommendation.indicators.map(value => value.replaceAll("_", " ")).join(", "), panel);
                }
            }
            citedGroup(panel, "Incident summary", [result.incidentSummary].filter(Boolean), evidenceById);
            if (result.unknowns?.length) {
                node("h4", "Needs manual verification", panel);
                const gaps = node("ul", undefined, panel);
                for (const gap of result.unknowns) node("li", gap, gaps);
                const openEvidence = node("button", "Open source evidence", panel);
                openEvidence.type = "button";
                openEvidence.className = "button-secondary";
                openEvidence.addEventListener("click", () => selectCaseSection("evidence", true));
            }
            citedGroup(panel, "Reported facts", result.facts, evidenceById);
            citedGroup(panel, "Conflicting reports", result.conflicts, evidenceById);
            textGroup(panel, "Follow-up questions", result.followUpQuestions);
            if (result.documents?.length) {
                node("h4", "Findings by evidence document", panel);
                for (const document of result.documents) {
                    const details = node("details", undefined, panel);
                    const record = evidenceById.get(document.evidenceId);
                    node("summary", record ? "Evidence revision " + record.revision + " · " + evidenceKind(record) : "Evidence document", details);
                    citedFinding(details, document.summary, evidenceById);
                    citedGroup(details, "Reported facts", document.facts, evidenceById);
                }
            }
        }
    } else if (workflow.aiEnabled) {
        node("p", workflow.aiAutoAnalysisEnabled
            ? "Analysis starts when evidence is submitted. A case summary and findings for each document appear here."
            : "Run analysis to extract findings from each evidence document and summarize the case for the reviewer.", panel);
    }
    if (canWrite && workflow.aiEnabled && analysis?.status !== "running") {
        const label = analysis?.status === "failed" ? "Retry AI analysis" : analysis ? "Rerun AI analysis" : "Run AI analysis";
        workflowButton(panel, label, async () => {
            const provider = providerNames[workflow.aiProvider] || "the configured AI provider";
            if (workflow.aiProvider !== "synthetic" &&
                !confirm("Send the incident title and current evidence to " + provider + " for analysis?")) return;
            notice("Analyzing the current evidence…");
            const updated = await api(path+"/workflow/analysis", "POST", {evidenceRevision:revision});
            await refresh(); await show(id);
            selectCaseSection("analysis");
            $("workflow-analysis")?.querySelector("h3").focus();
            if (updated.analysis?.status === "failed") notice(updated.analysis.error?.message || "AI analysis failed.", true);
            else notice("AI analysis saved. Check the sources before making a determination.");
        });
    }
}

async function downloadDraft(path, draft) {
    const basePath = path + "/workflow/drafts/" + encodeURIComponent(draft.id);
    const file = draft.document
        ? {blob:await api(basePath + "/pdf", "POST", {}, "pdf"), filename:"form-8-k-item-1-05-draft-" + draft.id + ".pdf"}
        : await api(basePath + "/download", "POST", {});
    const url = URL.createObjectURL(file.blob || new Blob([file.text], {type:"text/plain;charset=utf-8"}));
    const link = node("a", undefined, document.body);
    link.href = url;
    link.download = file.filename;
    link.hidden = true;
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
}

const filingCheckboxes = [
    ["writtenCommunications", "Written communications pursuant to Rule 425 under the Securities Act"],
    ["solicitingMaterial", "Soliciting material pursuant to Rule 14a-12 under the Exchange Act"],
    ["preCommencementTender", "Pre-commencement communications pursuant to Rule 14d-2(b) under the Exchange Act"],
    ["preCommencementIssuerTender", "Pre-commencement communications pursuant to Rule 13e-4(c) under the Exchange Act"],
];
const securityColumns = [
    ["classTitle", "Title of each class"], ["tradingSymbol", "Trading Symbol(s)"],
    ["exchange", "Name of each exchange on which registered"],
];
const disclosureFields = [
    ["nature", "Nature"], ["scope", "Scope"], ["timing", "Timing"],
    ["impact", "Material or reasonably likely material impact"],
];
function bindPaperText(parent, data, key, label, multiline = false) {
    const input = node(multiline ? "textarea" : "input", undefined, parent);
    input.setAttribute("aria-label", label);
    input.autocomplete = "off";
    input.value = data[key] || "";
    input.maxLength = multiline ? 12000 : 200;
    if (multiline) input.rows = Math.min(8, Math.max(3, Math.ceil(input.value.length / 100)));
    input.addEventListener("input", () => { data[key] = input.value; });
    return input;
}
function paperLine(parent, data, key, label, editable, inline = false) {
    const line = node(editable ? "label" : "div", undefined, parent);
    line.className = inline ? "paper-field paper-field-inline" : "paper-field";
    if (inline) node("span", label, line).className = "paper-label";
    if (editable) bindPaperText(line, data, key, label);
    else node("span", data[key] || "", line).className = "paper-value";
    if (!inline) node("span", label, line).className = "paper-label";
}
function paperCheck(parent, data, key, label, editable) {
    const row = node(editable ? "label" : "div", undefined, parent);
    row.className = "paper-check";
    if (editable) {
        const checkbox = node("input", undefined, row);
        checkbox.type = "checkbox";
        checkbox.checked = Boolean(data[key]);
        checkbox.addEventListener("change", () => { data[key] = checkbox.checked; });
    } else {
        const checkbox = node("span", data[key] ? "☒" : "☐", row);
        checkbox.className = "paper-checkbox";
        checkbox.setAttribute("role", "img");
        checkbox.setAttribute("aria-label", data[key] ? "Checked" : "Unchecked");
    }
    node("span", label, row);
}
function securitiesTable(page, cover, editable) {
    node("p", "Securities registered pursuant to Section 12(b) of the Act", page);
    const table = node("table", undefined, page);
    table.className = "paper-securities";
    const header = node("tr", undefined, node("thead", undefined, table));
    for (const [, caption] of securityColumns) node("th", caption, header).scope = "col";
    const body = node("tbody", undefined, table);
    const securities = cover.securities || [];
    let add = null;
    const renderRows = () => {
        body.replaceChildren();
        if (!securities.length) {
            const blank = node("tr", undefined, body);
            for (const [, label] of securityColumns) node("td", " ", blank).setAttribute("aria-label", label + " blank");
        }
        securities.forEach((security, index) => {
            const row = node("tr", undefined, body);
            for (const [key, caption] of securityColumns) {
                const cell = node("td", undefined, row);
                if (!editable) {
                    cell.textContent = security[key];
                    continue;
                }
                bindPaperText(cell, security, key, caption + " " + (index + 1));
                if (key === "exchange") {
                    const remove = node("button", "Remove", cell);
                    remove.type = "button";
                    remove.className = "remove-security button-secondary";
                    remove.setAttribute("aria-label", "Remove security row " + (index + 1));
                    remove.addEventListener("click", () => {
                        securities.splice(index, 1);
                        renderRows();
                        add.focus();
                    });
                }
            }
        });
        if (add) add.disabled = securities.length >= 12;
    };
    if (editable) {
        cover.securities = securities;
        add = node("button", "Add security", page);
        add.type = "button";
        add.className = "button-secondary";
        add.addEventListener("click", () => {
            securities.push({classTitle:"", tradingSymbol:"", exchange:""});
            renderRows();
            body.lastElementChild.querySelector("input").focus();
        });
    }
    renderRows();
}
function paperDocument(parent, document, editable = false) {
    const stack = node("div", undefined, parent);
    stack.className = "paper-stack";
    const front = node("div", undefined, stack);
    front.className = "form-paper";
    const heading = node("div", undefined, front);
    heading.className = "paper-heading";
    for (const title of ["UNITED STATES", "SECURITIES AND EXCHANGE COMMISSION", "Washington, D.C. 20549"]) {
        node("p", title, heading).className = "paper-agency";
    }
    node("p", "FORM 8-K", heading).className = "paper-form-title";
    node("p", "CURRENT REPORT", heading).className = "paper-subheading";
    node("p", "Pursuant to Section 13 or 15(d) of the Securities Exchange Act of 1934", heading);

    const {cover, item105, signature} = document;
    paperLine(front, cover, "reportDate", "Date of Report (Date of earliest event reported)", editable, true);
    paperLine(front, cover, "registrantName", "Exact name of registrant as specified in its charter", editable);
    const ids = node("div", undefined, front);
    ids.className = "paper-cover-grid";
    paperLine(ids, cover, "incorporation", "State or other jurisdiction of incorporation", editable);
    paperLine(ids, cover, "commissionFileNumber", "Commission File Number", editable);
    paperLine(ids, cover, "employerId", "IRS Employer Identification Number", editable);
    const location = node("div", undefined, front);
    location.className = "paper-address-grid";
    paperLine(location, cover, "executiveAddress", "Address of principal executive offices", editable);
    paperLine(location, cover, "zipCode", "ZIP code", editable);
    paperLine(front, cover, "phone", "Registrant’s telephone number, including area code", editable, true);
    paperLine(front, cover, "formerNameOrAddress", "Former name or former address, if changed since last report", editable);
    const rules = node("div", undefined, front);
    rules.className = "paper-rules";
    node("p", "Check any simultaneous filing obligations that apply.", rules);
    for (const [key, label] of filingCheckboxes) paperCheck(rules, cover, key, label, editable);
    securitiesTable(front, cover, editable);
    paperCheck(front, cover, "emergingGrowthCompany", "Emerging growth company", editable);
    paperCheck(front, cover, "extendedTransitionOptOut", "Emerging growth company election against the extended accounting transition period", editable);

    const narrative = node("div", undefined, stack);
    narrative.className = "form-paper";
    node("h5", "Item 1.05 Material Cybersecurity Incidents.", narrative);
    for (const [key, label] of disclosureFields) {
        const area = node("div", undefined, narrative);
        area.className = "paper-narrative";
        if (editable) bindPaperText(node("label", label, area), item105, key, label, true);
        else if (item105[key]) node("p", item105[key], area);
        else node("p", label + " — pending reviewer input.", area).className = "muted";
    }
    node("p", "SIGNATURES", narrative).className = "paper-signature-heading";
    node("p", "Under the Securities Exchange Act of 1934, the registrant authorizes the undersigned to sign on its behalf.", narrative);
    const signatureGrid = node("div", undefined, narrative);
    signatureGrid.className = "paper-signature-grid";
    paperLine(signatureGrid, signature, "date", "Signature date", editable);
    paperLine(signatureGrid, signature, "registrant", "Registrant", editable);
    const officer = node("div", undefined, narrative);
    officer.className = "paper-signature-officer";
    paperLine(officer, signature, "by", "Signature", editable);
    paperLine(officer, signature, "name", "Name of signing officer", editable);
    paperLine(officer, signature, "title", "Title of signing officer", editable);
}

function structuredDraftEditor(frame, draft, canEdit, suggestedReportDate, save) {
    const holder = node("div", undefined, frame);
    const render = (editing) => {
        holder.replaceChildren();
        if (!editing) {
            if (canEdit) {
                const actions = node("div", undefined, holder);
                actions.className = "button-row draft-note";
                const edit = node("button", "Edit form", actions);
                edit.type = "button";
                edit.className = "button-secondary";
                edit.addEventListener("click", () => {
                    render(true);
                    holder.querySelector("input").focus();
                });
            }
            paperDocument(holder, draft.document);
            return;
        }
        const working = structuredClone(draft.document);
        if (!working.cover.reportDate.trim() && suggestedReportDate) {
            working.cover.reportDate = suggestedReportDate;
        }
        const form = node("form", undefined, holder);
        paperDocument(form, working, true);
        const controls = node("div", undefined, form);
        controls.className = "draft-editor-controls";
        const reason = field(controls, "Reason for revision", "textarea");
        reason.required = true; reason.minLength = 10; reason.maxLength = 1000;
        const actions = node("div", undefined, controls);
        actions.className = "button-row";
        const commit = node("button", "Save new version", actions);
        const cancel = node("button", "Cancel editing", actions);
        cancel.type = "button";
        cancel.className = "button-secondary";
        cancel.addEventListener("click", () => {
            render(false);
            holder.querySelector("button").focus();
        });
        form.addEventListener("submit", event => {
            event.preventDefault();
            run(async () => {
                commit.disabled = true;
                const outgoing = structuredClone(working);
                outgoing.cover.securities = outgoing.cover.securities.filter(security =>
                    Object.values(security).some(value => value.trim()));
                try { await save(outgoing, reason.value); } finally { commit.disabled = false; }
            });
        });
    };
    render(false);
}

function disclosurePanel(parent, workflow, evidenceById, path, incident, reviewer, canWrite, revision) {
    const panel = section(parent, "Form 8-K Item 1.05");
    panel.id = "workflow-disclosure";
    panel.querySelector("h3").tabIndex = -1;
    const drafts = workflow.drafts || [];
    const generation = workflow.draftGeneration;
    const aiDraftsEnabled = workflow.aiDraftsEnabled ?? workflow.aiEnabled;
    const ready = incident.state === "MATERIAL_CONFIRMED" && !workflow.reviewStale;
    const suggestedReportDate = workflow.deadline?.determinedAt
        ? easternDate.format(new Date(workflow.deadline.determinedAt)) : "";
    const current = drafts.find(draft => draft.isLatest && !draft.stale);
    if (incident.state === "MATERIAL_CONFIRMED" && workflow.reviewStale) {
        node("p", "Review the new evidence and reconfirm materiality before editing the current disclosure. The original deadline continues to run.", panel);
    }
    if (generation?.status === "RUNNING") {
        node("p", "Draft generation is in progress. Refresh to check its status.", panel);
        if (generation.retryAvailableAt) node("p", "If interrupted, retry after " + eastern.format(new Date(generation.retryAvailableAt)) + " Eastern.", panel);
    } else if (generation?.status === "FAILED") {
        node("p", generation.error?.message || "Draft generation failed. The filing deadline remains active.", panel);
    }
    if (ready && canWrite && !current && generation?.status !== "RUNNING") {
        const generate = mode => async () => {
            if (mode === "AUTO" && workflow.aiProvider !== "synthetic") {
                const provider = providerNames[workflow.aiProvider] || "the configured AI provider";
                if (!confirm("Send the current evidence snapshot to " + provider + " to draft the disclosure?")) return;
            }
            notice("Preparing the disclosure draft…");
            const candidate = await api(path+"/workflow/drafts", "POST", {evidenceRevision:revision, mode});
            await show(incident.id);
            if (candidate.draftGeneration?.status === "FAILED") notice(candidate.draftGeneration.error?.message || "Draft generation failed.", true);
            else notice("Disclosure draft saved.");
        };
        if (aiDraftsEnabled) {
            workflowButton(panel, generation?.status === "FAILED" ? "Retry AI draft" : "Generate AI draft", generate("AUTO"));
        }
        if (!aiDraftsEnabled || generation?.status === "FAILED") workflowButton(panel, "Create template draft", generate("TEMPLATE"));
    }
    if (!drafts.length) {
        node("p", ready ? "No disclosure draft has been saved yet." : "Record a material decision to prepare a disclosure.", panel);
    }
    drafts.forEach((draft, index) => {
        const version = drafts.length - index;
        const frame = node(draft.isLatest ? "section" : "details", undefined, panel);
        frame.className = "version-card";
        node(draft.isLatest ? "h4" : "summary", "Draft version " + version +
            (draft.stale ? " · previous evidence" : draft.isLatest ? " · latest" : ""), frame);
        node("p", [draft.generatedAt ? eastern.format(new Date(draft.generatedAt)) + " ET" : null,
            providerNames[draft.engine] || {human:"Reviewer revision", template:"Template"}[draft.engine],
            draft.actorName].filter(Boolean).join(" · "), frame).className = "muted";
        if (draft.reason) node("p", draft.reason, frame);
        if (draft.reviewedAt) node("p", "Reviewed " + eastern.format(new Date(draft.reviewedAt)) +
            " ET" + (draft.reviewedBy ? " by " + draft.reviewedBy : ""), frame);
        if (draft.reviewNote) node("p", draft.reviewNote, frame);
        const canEdit = canWrite && ready && draft.id === current?.id;
        if (reviewer) {
            const tools = node("div", undefined, frame);
            tools.className = "button-row";
            workflowButton(tools, "Download " + (draft.document ? "PDF" : "text") + " · version " + version, async () => {
                await downloadDraft(path, draft);
                await show(incident.id);
                selectCaseSection("disclosure");
                $("workflow-disclosure")?.querySelector("h3").focus();
                notice("Draft download prepared.");
            });
        }
        const action = path+"/workflow/drafts/"+encodeURIComponent(draft.id);
        if (draft.document) {
            structuredDraftEditor(frame, draft, canEdit, suggestedReportDate, async (document, reason) => {
                await api(action+"/revisions", "POST", {evidenceRevision:revision, document, reason});
                await show(incident.id);
                selectCaseSection("disclosure");
                $("workflow-disclosure").querySelector("h3").focus();
                notice("New form version saved.");
            });
        } else {
            node("p", "Earlier text draft", frame).className = "muted";
            node("pre", draft.text, frame).className = "legacy-paper";
            if (canEdit) draftForm(frame, "Revise text draft", "Draft text", draft.text, "Reason for revision", async (text, reason) => {
                await api(action+"/revisions", "POST", {evidenceRevision:revision, text, reason});
                await show(incident.id); notice("New draft version saved.");
            });
        }
        if (draft.sourceMaterial) {
            const sources = node("details", undefined, frame);
            node("summary", "Draft evidence references and open questions", sources);
            for (const label of ["Nature", "Scope", "Timing", "Impact"]) {
                citedGroup(sources, label, draft.sourceMaterial[label.toLowerCase()], evidenceById);
            }
            textGroup(sources, "Open questions", draft.sourceMaterial.reviewQuestions);
        }
        if (canEdit && !draft.reviewedAt) draftForm(frame, "Record draft review", "Review note", "", null, async note => {
            await api(action+"/review", "POST", {evidenceRevision:revision, note});
            await show(incident.id); notice("Draft review recorded.");
        });
    });
}
function draftForm(parent, label, valueLabel, initial, reasonLabel, save) {
    const details = node("details", undefined, parent);
    node("summary", label, details);
    const form = node("form", undefined, details);
    const text = field(form, valueLabel, "textarea");
    text.value = initial;
    text.rows = reasonLabel ? 10 : 3;
    text.required = true;
    text.maxLength = reasonLabel ? 60000 : 2000;
    const reason = reasonLabel ? field(form, reasonLabel, "textarea") : null;
    if (reason) { reason.required = true; reason.minLength = 10; reason.maxLength = 1000; }
    else text.minLength = 10;
    const button = node("button", reason ? "Save new version" : "Save review", form);
    form.addEventListener("submit", event => {
        event.preventDefault();
        run(async () => {
            button.disabled = true;
            try { await save(text.value, reason?.value); } finally { button.disabled = false; }
        });
    });
}

function evidenceKind(record) {
    return {submitted_log:"Initial report", note:"Evidence note", source_report:"Imported report"}[record.kind] ||
        record.kind.replaceAll("_", " ");
}
function metadata(parent, entries) {
    const list = node("dl", undefined, parent);
    list.className = "metadata";
    for (const [label, value] of entries) {
        const row = node("div", undefined, list);
        node("dt", label, row);
        node("dd", value ?? "—", row);
    }
}
function nextCaseAction(parent, incident, workflow, reviewer) {
    if (incident.state === "CLOSED") return;
    let action;
    if (incident.state === "MATERIAL_CONFIRMED" && !workflow.reviewStale) {
        action = ["disclosure", "Open disclosure", "Prepare or review the latest Form 8-K version."];
    } else if (workflow.canReview && reviewer && (incident.state !== "NOT_MATERIAL" || workflow.reviewStale)) {
        action = ["review", "Review materiality", "Record the business team’s decision on the current evidence."];
    } else if (incident.state === "NOT_MATERIAL" && !workflow.reviewStale) {
        action = ["evidence", "View evidence", "Add new evidence if the situation changes."];
    } else if (!workflow.aiEnabled && reviewer) {
        action = ["review", "Open screening", "Screen the current evidence for a reviewer."];
    } else {
        action = ["analysis", "Open analysis", workflow.analysis?.status === "running"
            ? "Analysis of the current evidence is running."
            : "Check the evidence findings before the business decision."];
    }
    const box = node("div", undefined, parent);
    box.className = "next-action";
    node("p", action[2], box);
    const button = node("button", action[1], box);
    button.addEventListener("click", () => selectCaseSection(action[0], true));
}
function analysisPending(workflow) {
    return workflow.analysis?.status === "running" ||
        (workflow.aiAutoAnalysisEnabled && (!workflow.analysis || workflow.analysis.stale));
}
function watchAnalysis(id, path, initial, epoch) {
    clearTimeout(analysisRefresh);
    if (!analysisPending(initial)) return;
    let attempts = 0;
    const tick = async () => {
        if (!user || selected !== id || epoch !== generation || attempts++ >= 16) return;
        if (busy || !["analysis", "overview"].includes(activeSection)) {
            analysisRefresh = setTimeout(tick, 4000);
            return;
        }
        try {
            const latest = await api(path + "/workflow");
            if (selected !== id || epoch !== generation) return;
            if (busy || !["analysis", "overview"].includes(activeSection)) {
                analysisRefresh = setTimeout(tick, 4000);
                return;
            }
            if (latest.analysis?.status !== initial.analysis?.status ||
                latest.analysis?.id !== initial.analysis?.id || latest.analysis?.stale !== initial.analysis?.stale) {
                await run(async () => { await refresh(); await show(id); });
                return;
            }
        } catch {
            // A subsequent attempt or the queue refresh can pick up a finished run.
        }
        analysisRefresh = setTimeout(tick, 4000);
    };
    analysisRefresh = setTimeout(tick, 4000);
}

async function show(id) {
    const epoch = generation, path = base + "/" + encodeURIComponent(id);
    const [i, reviews, evidence, audit, workflow] = await Promise.all([
        api(path), api(path+"/reviews"), api(path+"/evidence"), api(path+"/audit"), api(path+"/workflow"),
    ]);
    const revision = Math.max(0, ...evidence.map(e=>e.revision));
    if (!user || epoch !== generation) return;
    if (selected !== id) activeSection = "overview";
    selected = id;
    incidents = incidents.map(incident => incident.id === id ? i : incident);
    renderQueue();
    const reviewer = user.roles.some(role => reviewRoles.includes(role));
    const synced = revision === workflow.evidenceRevision;
    const canWrite = reviewer && synced && i.state !== "CLOSED";
    const evidenceById = new Map(evidence.map(record => [record.id, record]));
    const d = $("detail"); d.replaceChildren();
    const heading = node("div", undefined, d);
    heading.className = "case-header";
    node("h2", i.title, heading);
    const status = node("span", stateLabels[i.state] || i.state, heading);
    status.className = "status-pill" + (i.state === "MATERIAL_CONFIRMED" ? " material" : i.state === "NOT_MATERIAL" ? " cleared" : "");
    node("p", [i.source, "Case " + i.id].filter(Boolean).join(" · "), d).className = "case-meta";
    if (!synced) node("p", "Evidence changed while this record loaded. Refresh before making a decision.", d);
    filingDeadline(d, workflow.deadline);
    const panels = tabs(d);
    selectCaseSection(activeSection);
    nextCaseAction(panels.overview, i, workflow, reviewer);
    const overview = section(panels.overview, "Incident details");
    metadata(overview, [
        ["Occurred", eastern.format(new Date(i.occurredAt)) + " ET"],
        ["Received", eastern.format(new Date(i.createdAt)) + " ET"],
        ["Evidence revision", revision],
    ]);
    const latestSummary = workflow.analysis?.stale ? null : workflow.analysis?.result?.incidentSummary?.text;
    if (latestSummary) node("p", latestSummary, section(panels.overview, "Case summary"));
    const relatedList = section(panels.overview, "Related incidents");
    if (!i.relatedIncidentIds.length) node("p", "No linked incidents.", relatedList);
    for (const relatedId of i.relatedIncidentIds) {
        const button = node("button", relatedId, node("p", undefined, relatedList));
        button.className = "button-secondary";
        button.addEventListener("click", () => run(() => show(relatedId)));
    }
    analysisPanel(panels.analysis, workflow, evidenceById, path, canWrite, id, revision);
    const screening = section(panels.analysis, "Screening result");
    if (i.assessment) {
        node("strong", i.assessment.potentiallyMaterial ? "Potentially material" : "Not flagged as material", screening);
        node("p", i.assessment.explanation, screening);
        if (i.assessment.indicators.length) node("p", "Indicators: " + i.assessment.indicators.map(value => value.replaceAll("_", " ")).join(", "), screening);
    } else node("p", "Screening is pending.", screening);

    disclosurePanel(panels.disclosure, workflow, evidenceById, path, i, reviewer, canWrite, revision);
    const ep = section(panels.evidence, "Evidence history — revision " + revision);
    const analyzedDocs = new Set((workflow.analysis?.result?.documents || []).map(document => document.evidenceId));
    for(const e of evidence){
        const item=node("section",undefined,ep);
        item.className = "evidence-entry";
        item.id = "evidence-" + e.id;
        item.tabIndex = -1;
        node("h4","Revision "+e.revision+" · "+evidenceKind(e)+(e.supersededByEvidenceId?" (superseded)":""),item);
        node("p",(e.submittedBy||"Unattributed")+" · "+eastern.format(new Date(e.submittedAt))+" ET",item).className = "muted";
        if (!e.supersededByEvidenceId && analyzedDocs.has(e.id)) {
            const link = node("button", "View document analysis", item);
            link.className = "button-secondary";
            link.addEventListener("click", () => selectCaseSection("analysis", true));
        }
        node("pre",e.content,item);
        if(e.reason) node("p","Reason: "+e.reason,item);
    }
    const auditLog = section(panels.audit, "Audit history");
    node("p", i.title + " · Case " + i.id, auditLog).className = "case-meta";
    if (!audit.length) node("p", "No audit events.", auditLog);
    for (const event of [...audit].reverse()) {
        const row = node("details", undefined, auditLog);
        row.className = "audit-entry";
        const label = event.action.replaceAll(".", " ").replaceAll("_", " ");
        node("summary", label + " · " + eastern.format(new Date(event.recordedAt)) + " ET", row);
        metadata(row, [
            ["Case ID", event.incidentId ?? i.id],
            ["Event ID", event.id],
            ["Actor", event.actor || "Unattributed"],
            ["Entity ID", event.entityId],
        ]);
        node("pre", JSON.stringify(event.detail, null, 2), row);
    }
    watchAnalysis(id, path, workflow, epoch);
    if(i.state!=="CLOSED" && user.roles.some(r=>["CONTRIBUTOR","REVIEWER","ADMINISTRATOR"].includes(r))){
        node("h3", "Add or correct evidence", ep);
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
            await api(path+"/evidence","POST",body); await show(id);
            notice(workflow.aiAutoAnalysisEnabled ? "Evidence saved. Analysis will use the latest revision." : "Evidence saved.");
        });});
    }
    const history = section(panels.review, "Human review history");
    if (!reviews.length) node("p", "No human decision recorded.", history);
    for (const record of [...reviews].reverse()) {
        const entry = node("div", undefined, history);
        entry.className = "review-entry";
        node("strong", record.decision === "MATERIAL" ? "Material" : "Not material", entry);
        node("p", record.reviewer + " · " + eastern.format(new Date(record.reviewedAt)) + " ET", entry).className = "muted";
        if (record.rationale) node("p", record.rationale, entry);
    }
    if (!canWrite) return workflow;
    const actions = section(panels.review, "Review actions");
    const action = (label, suffix, body, parent = actions) => {
        const b = node("button", label, parent);
        b.addEventListener("click", () => run(async () => {
            const payload = body ? body() : undefined;
            if (suffix === "/review") {
                const provider = providerNames[workflow.aiProvider] || "the configured AI provider";
                const draftContext = payload.decision === "MATERIAL" && (workflow.aiDraftsEnabled ?? workflow.aiEnabled) && workflow.aiProvider !== "synthetic"
                    ? " The current evidence snapshot will be sent to " + provider + " to draft the disclosure."
                    : "";
                if (!confirm("Submit this materiality decision?" + draftContext)) return;
                notice("Recording the materiality decision…");
            }
            b.disabled = true;
            try {
                await api(path+suffix,"POST",payload); await refresh();
                const updated = await show(id);
                if (suffix === "/review" && payload.decision === "MATERIAL") {
                    const status = updated?.draftGeneration?.status;
                    selectCaseSection("disclosure");
                    $("workflow-disclosure")?.querySelector("h3").focus();
                    notice(status === "FAILED" ? "Materiality recorded. The filing deadline is active. See the disclosure section to retry the draft."
                        : "Materiality recorded. See the filing deadline and disclosure section.");
                } else notice(suffix === "/assessment" ? "Screening saved." : "Saved.");
            }
            finally { b.disabled = false; }
        }));
    };
    if (i.state === "RECEIVED" || !workflow.canReview) action("Run rule-based assessment","/assessment");
    const reconfirm = i.state === "MATERIAL_CONFIRMED" && workflow.reviewStale;
    if (["POTENTIALLY_MATERIAL","UNDER_REVIEW","NOT_MATERIAL"].includes(i.state) || reconfirm) {
        if (!workflow.canReview) {
            node("p", "Analyze or assess the current evidence before recording a materiality decision.", actions);
        } else {
            const rationale = field(actions, "Review rationale", "textarea");
            const occurred = new Date(i.occurredAt);
            const occurredLocal = occurred.toLocaleString([], {dateStyle:"medium", timeStyle:"short"});
            let earlier, priorTime;
            if (!workflow.deadline) {
                node("p", "Confirm material uses the current time by default.", actions).className = "muted";
                priorTime = node("details", undefined, actions);
                node("summary", "Use an earlier decision time", priorTime);
                node("p", "Use the actual time of the earlier decision. Incident occurred " + occurredLocal + " (local time).", priorTime).className = "muted";
                earlier = field(priorTime, "Earlier decision time (local)", "datetime-local");
                earlier.step = "1";
                earlier.min = localWallTime(new Date(Math.ceil(occurred.getTime() / 1000) * 1000)).slice(0, 19);
                const updateMaximum = () => { earlier.max = localWallTime(new Date()).slice(0, 19); };
                updateMaximum();
                priorTime.addEventListener("toggle", updateMaximum);
                earlier.addEventListener("focus", updateMaximum);
            }
            const decisionBody = decision => {
                if (!rationale.value.trim()) throw Error("Enter the rationale for your decision.");
                const payload = {decision, reviewer:user.username, rationale:rationale.value, evidenceRevision:revision};
                if (decision === "MATERIAL" && priorTime?.open) {
                    if (!earlier.value) {
                        earlier.focus();
                        throw Error("Enter the earlier decision time, or close the earlier-time option to use the current time.");
                    }
                    const determinedAt = localTimestamp(earlier);
                    const timestamp = Date.parse(determinedAt);
                    if (timestamp < occurred.getTime()) {
                        earlier.focus();
                        throw Error("Enter a decision time on or after " + occurredLocal + " (local time), when the incident occurred.");
                    }
                    if (timestamp > Date.now()) {
                        earlier.focus();
                        throw Error("Enter a decision time at or before the current time.");
                    }
                    payload.determinedAt = determinedAt;
                }
                return payload;
            };
            const decisionButtons = node("div", undefined, actions);
            decisionButtons.className = "button-row decision-buttons";
            action(reconfirm ? "Reconfirm material" : "Confirm material","/review",()=>decisionBody("MATERIAL"), decisionButtons);
            if (!reconfirm && (i.state !== "NOT_MATERIAL" || workflow.reviewStale)) {
                action("Mark not material","/review",()=>decisionBody("NOT_MATERIAL"), decisionButtons);
            }
        }
    }
    if (i.state !== "CLOSED") {
        const label = node("label","Related incident ID",actions), related = node("input",undefined,label);
        action("Link incident","/related",()=>({relatedIncidentId:related.value.trim()}));
    }
    return workflow;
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
function localWallTime(date) {
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString();
}
function localTimestamp(input) {
    const chosen = new Date(input.value);
    if (!Number.isFinite(chosen.getTime())) throw Error("Enter a valid local date and time.");
    if (!localWallTime(chosen).startsWith(input.value)) throw Error("Choose a local time that exists on this date.");
    return chosen.toISOString();
}
function panel(title) {
    selected = null;
    activeSection = "overview";
    clearTimeout(analysisRefresh);
    renderQueue();
    const d = $("detail");
    d.replaceChildren();
    node("h2", title, d);
    return d;
}
$("new-incident").addEventListener("click",()=>run(async()=>{
    const d=panel("Submit incident"), f=node("form",undefined,d);
    const title=field(f,"Title"), source=field(f,"Source (optional)"), time=field(f,"Occurrence time (local)","datetime-local"), log=field(f,"Evidence","textarea");
    title.required=time.required=log.required=true; title.maxLength=200; source.maxLength=100;
    node("button","Submit",f);
    f.addEventListener("submit",e=>{e.preventDefault();run(async()=>{
        const body={title:title.value,log:log.value,occurredAt:localTimestamp(time)};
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
