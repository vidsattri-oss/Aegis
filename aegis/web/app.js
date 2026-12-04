"use strict";

const $ = (selector) => document.querySelector(selector);
const stages = [["research", "Research"], ["architecture", "Architecture"], ["design", "Design"],
  ["development", "Development"], ["qa", "Testing"], ["deploy", "Release"]];
const names = { ...Object.fromEntries(stages), lead: "Lead Agent", development: "Developer",
  qa: "QA Engineer", deploy: "Release Engineer", review: "Reviewers", specialist: "Specialists" };
const labels = { queued: "Queued", running: "Running", retrying: "Retried", completed: "Completed",
  failed: "Failed", cancelled: "Cancelled", budget_paused: "Budget paused", blocked: "Blocked", paused: "Paused",
  passed: "Passed", ready: "Ready", pending: "Pending" };
const state = { workspace: null, project: null, session: null, route: "", tab: "map",
  engine: null, csrf: "", refreshing: false, toast: null, scope: {}, telemetry: null, signature: "" };
const tabNames = [["map", "Workflow"], ["summary", "Session Summary"], ["output", "Release"]];
const helpTerms = {
  "workspace": ["Workspace", "Shows all projects, recent sessions, and running agents for your account."],
  project: ["Project", "Groups a repository, budget, and session history."],
  session: ["Session", "Tracks one request from the plan through implementation, testing, and release."],
  "demo": ["Demo", "A built-in demo that builds the Fieldwork app using bundled responses. It needs Docker and works without a model API key."],
  crew: ["Agents", "The group of specialist agents that plans, builds, tests, and reviews your software."],
  "lead-agent": ["Lead Agent", "The lead agent. It turns your request into a plan and coordinates the specialist agents."],
  reviewers: ["Reviewers", "Independent reviewers who check the work and the test evidence before each stage can pass."],
  "workflow": ["Workflow", "Select a development stage or agent to see its progress and execution log."],
  debrief: ["Session Summary", "A report with the original request, the plan, the acceptance criteria, and the decisions made during the run."],
  "release": ["Release", "Where you download the approved build or launch its sandbox preview after the required checks pass."],
  telemetry: ["Telemetry", "The event log for a build run, including tool calls, test results, and approvals."],
  "lead-chat": ["Lead Chat", "Chat with the lead agent about the current build run."],
  "model-provider": ["Model Provider", "Settings for the AI model provider and the models assigned to each agent."],
  "execution": ["Execution", "Settings for Docker resources, how many runs can work in parallel, and local readiness checks."],
  toolbox: ["Skills & Tools", "Where you configure the Skills and MCP tools that agents can use."],
  "memory": ["Memory", "Saved decisions, fixes, and verified patterns the agents can reuse on later runs."],
  "release-stage": ["Release", "The stage that packages the tested source and makes the approved build available."],
};
const number = new Intl.NumberFormat();
const money = (value) => "$" + Number(value || 0).toLocaleString(undefined, { maximumFractionDigits: 5, minimumFractionDigits: 2 });
const timestamp = (value) => value ? new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
const val = (value) => JSON.stringify(value, null, 2);
const limit = (text, count = 92) => text.length > count ? text.slice(0, count - 1) + "…" : text;

function node(tag, attributes = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value == null || value === false) continue;
    if (key.startsWith("on")) element.addEventListener(key.slice(2), value);
    else element.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false) continue;
    element.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return element;
}

const button = (text, handler, style = "", term) => node("button",
  { ...(term && termHint(term)), type: "button", class: "button " + style, onclick: handler }, text);
const anchor = (text, href, style = "") => node("a", { href, class: "button " + style }, text);
const muted = (...items) => node("small", {}, items);
const actions = (...items) => node("div", { class: "actions" }, items);
const code = (text) => node("code", {}, text);
const sectionHeading = (name, action, term) => node("div", { class: "section-heading" },
  term ? node("div", { class: "term-label" }, node("h2", {}, name), termHelp(term)) : node("h2", {}, name), action);
const list = (items) => node("ul", { class: "criteria" }, items.map((item) => node("li", {}, item)));
const facts = (pairs) => node("dl", { class: "facts" }, pairs.map(([name, value]) =>
  [node("dt", {}, name), node("dd", {}, value ?? "—")]));

const termHint = (term) => ({ "data-help-term": term, "aria-describedby": "help-term-" + term });

function termHelp(term) {
  return node("button", { ...termHint(term), type: "button", class: "term-help",
    "aria-label": "About " + helpTerms[term][0] }, node("span", { "aria-hidden": "true" }, "?"));
}

function setupTermHelp() {
  const tooltip = node("div", { class: "term-tooltip", "aria-hidden": "true", hidden: true });
  document.body.append(tooltip, node("div", { hidden: true }, Object.entries(helpTerms).map(([term, [, definition]]) =>
    node("span", { id: "help-term-" + term }, definition))));
  let target;
  let pinned = false;
  let timer;

  function dismiss() {
    clearTimeout(timer);
    tooltip.hidden = true;
    target = null;
    pinned = false;
  }

  function position() {
    if (!target?.isConnected) return dismiss();
    const anchor = target.getBoundingClientRect();
    if (anchor.bottom < 0 || anchor.top > window.innerHeight) return dismiss();
    const { offsetWidth: width, offsetHeight: height } = tooltip;
    const gap = 6;
    const inset = 8;
    const left = Math.max(inset, Math.min(anchor.left, document.documentElement.clientWidth - width - inset));
    const below = anchor.bottom + gap;
    const top = below + height <= window.innerHeight - inset ? below : anchor.top - height - gap;
    tooltip.style.left = left + "px";
    tooltip.style.top = Math.max(inset, top) + "px";
  }

  function show(trigger, stick = false) {
    clearTimeout(timer);
    target = trigger;
    pinned = stick;
    tooltip.textContent = helpTerms[trigger.dataset.helpTerm][1];
    tooltip.hidden = false;
    position();
  }

  function scheduleDismiss() {
    if (pinned) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (!target?.matches(":hover, :focus-visible") && !tooltip.matches(":hover")) dismiss();
    }, 150);
  }

  const triggerFor = (event) => event.target.closest("[data-help-term]");
  document.addEventListener("pointerover", (event) => {
    const trigger = triggerFor(event);
    if (trigger && event.pointerType !== "touch" && (!pinned || target === trigger)) {
      if (target === trigger) clearTimeout(timer);
      else show(trigger);
    }
  });
  document.addEventListener("pointerout", (event) => {
    if (target && target === triggerFor(event) && !target.contains(event.relatedTarget)) scheduleDismiss();
  });
  tooltip.addEventListener("pointerenter", () => clearTimeout(timer));
  tooltip.addEventListener("pointerleave", scheduleDismiss);
  document.addEventListener("focusin", (event) => {
    const trigger = triggerFor(event);
    if (trigger?.matches(":focus-visible") && (!pinned || target !== trigger)) show(trigger);
  });
  document.addEventListener("focusout", (event) => {
    if (target && target === triggerFor(event)) dismiss();
  });
  document.addEventListener("click", (event) => {
    const trigger = triggerFor(event);
    if (trigger?.classList.contains("term-help") && (!pinned || target !== trigger)) show(trigger, true);
    else if (!tooltip.contains(event.target)) dismiss();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && target) {
      event.preventDefault();
      dismiss();
    }
  });
  window.addEventListener("resize", () => { if (target) position(); });
  document.addEventListener("scroll", () => { if (target) position(); }, true);
  const observer = new MutationObserver(() => { if (target && !target.isConnected) dismiss(); });
  observer.observe(document.body, { childList: true, subtree: true });
}

function badge(value, text) {
  const normalized = String(value || "pending").toLowerCase();
  const type = ["success", "completed", "passed", "ready"].includes(normalized) ? "good"
    : normalized === "failed" ? "error" : ["retrying", "retried", "cancelled", "budget_paused", "blocked", "paused"].includes(normalized) ? "warn"
      : ["running", "queued"].includes(normalized) ? "active" : "";
  return node("span", { class: "badge " + type }, text || labels[normalized] || value || "Idle");
}

function duration(start, end) {
  if (!start || !end) return "—";
  const seconds = Math.max(0, (new Date(end) - new Date(start)) / 1000);
  return seconds < 60 ? seconds.toFixed(seconds < 10 ? 1 : 0) + " s" : Math.floor(seconds / 60) + "m " + Math.floor(seconds % 60) + "s";
}

function notify(text) {
  const toast = $("#toast");
  toast.textContent = text;
  toast.hidden = false;
  clearTimeout(state.toast);
  state.toast = setTimeout(() => { toast.hidden = true; }, 5300);
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json", "X-Aegis-Token": state.csrf },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Workspace request failed");
  return result;
}

function route() {
  const fragments = location.hash.slice(1).split("/");
  return { project: fragments[0] === "project" && fragments[1], session: fragments[2] === "session" && fragments[3] };
}

const projectURL = (id) => "#project/" + id;
const sessionURL = (project, session) => projectURL(project) + "/session/" + session;

function heading(title, description, controls, className = "") {
  return node("div", { class: "page-heading " + className },
    node("div", {}, node("h1", {}, title), description && node("p", {}, description)), controls);
}

function renderSidebar(current) {
  if (!state.workspace) return;
  const link = (label, icon, href, selected, term) => node("a",
    { ...(term && termHint(term)), href, class: "nav-link" + (selected ? " selected" : ""),
      "aria-current": selected ? "location" : null },
    node("span", { class: "nav-icon", "aria-hidden": "true" }, icon), label);
  $("#navigation").replaceChildren(link("Workspace", "⌂", "#workspace", !current.project, "workspace"),
    node("span", { class: "nav-title" }, "Projects"),
    ...state.workspace.projects.map((project) => link(project.name, "◇", projectURL(project.id), current.project === project.id)));
  const crumbs = [node("a", { href: "#workspace" }, "Workspace")];
  if (state.project) {
    crumbs.push(node("span", { class: "separator", "aria-hidden": "true" }, "/"));
    crumbs.push(current.session ? node("a", { href: projectURL(current.project) }, state.project.project.name)
      : node("span", { class: "breadcrumb-current", "aria-current": "page" }, state.project.project.name));
  }
  if (state.session) crumbs.push(node("span", { class: "separator", "aria-hidden": "true" }, "/"),
    node("span", { class: "breadcrumb-current", "aria-current": "page" }, "Session " + state.session.id.slice(0, 8)));
  $("#breadcrumbs").replaceChildren(...crumbs);
}

function metric(label, value, addition, term) {
  return node("div", { class: "metric" },
    node("span", { class: "metric-label" + (term ? " term-label" : "") }, label, term && termHelp(term)),
    node("strong", { class: "metric-value" }, value), addition && muted(addition));
}

function openDialog(title, content, wide = false) {
  const dialog = $("#dialog");
  dialog.className = wide ? "wide" : "";
  const close = node("button", { class: "close", type: "button", "aria-label": "Close dialog",
    onclick: () => dialog.close() }, "×");
  $("#dialog-content").replaceChildren(node("header", { class: "dialog-header" }, node("h2", { id: "dialog-title" }, title), close),
    node("div", { class: "dialog-body" }, content));
  if (!dialog.open) dialog.showModal();
  return dialog;
}

function field(label, element) {
  return node("label", {}, label, element);
}

function formDialog(title, fields, submitText, submit, wide = false, saveDraft = null) {
  const error = node("p", { class: "error-text", role: "alert", hidden: true });
  const submitButton = node("button", { class: "button primary", type: "submit" }, submitText);
  const draftButton = saveDraft && node("button", { class: "button quiet", type: "submit" }, "Save draft");
  const submitButtons = draftButton ? [submitButton, draftButton] : [submitButton];
  const form = node("form", { class: "fields" }, fields, error, actions(...submitButtons,
    button("Cancel", () => $("#dialog").close(), "quiet")));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const handler = draftButton && event.submitter === draftButton ? saveDraft : submit;
    submitButtons.forEach((control) => { control.disabled = true; });
    error.hidden = true;
    try {
      await handler(Object.fromEntries(new FormData(form)));
      $("#dialog").close();
    } catch (failure) {
      error.textContent = failure.message;
      error.hidden = false;
    } finally {
      submitButtons.forEach((control) => { control.disabled = false; });
    }
  });
  openDialog(title, form, wide);
  return form;
}

function newProject() {
  const source = node("select", { name: "source" },
    node("option", { value: "workspace" }, "Aegis workspace"),
    node("option", { value: "local" }, "Local folder"),
    node("option", { value: "github" }, "GitHub repository"));
  const repository = node("input", { name: "github_url", type: "url", placeholder: "https://github.com/owner/repo",
    maxlength: 240, disabled: true });
  const branch = node("input", { name: "github_branch", placeholder: "Repository default branch", maxlength: 200, disabled: true });
  const github = node("div", { class: "fields", hidden: true }, field("GitHub repository", repository),
    field("GitHub branch (optional)", branch),
    muted("Aegis reads relevant source from this repository using your configured model provider."));
  const folderPath = node("small", { role: "status", hidden: true });
  let folderSelection = null;
  const local = node("div", { class: "fields", hidden: true },
    actions(button("Choose or create folder…", (event) => perform(async () => {
      const selected = await api("/api/projects/select-folder", {});
      if (!selected.folder) return;
      folderSelection = selected.selection;
      folderPath.textContent = selected.folder;
      folderPath.hidden = false;
    }, event))), folderPath,
    muted("Aegis imports editable files into the workspace. Sessions use the imported copy."));
  source.addEventListener("change", () => {
    local.hidden = source.value !== "local";
    github.hidden = source.value !== "github";
    repository.disabled = branch.disabled = github.hidden;
    repository.required = !github.hidden;
  });
  formDialog("New Project", [
    field("Project name", node("input", { name: "name", placeholder: "Customer portal", required: true, maxlength: 100 })),
    field("Description", node("textarea", { name: "description", rows: 3, maxlength: 1000 })),
    field("Project source", source), local, github,
  ], "Create Project", async ({ name, description, source, github_url, github_branch }) => {
    const data = { name, description };
    if (source === "local") {
      if (!folderSelection) throw new Error("Choose a local folder for this Project.");
      data.folder_selection = folderSelection;
    } else if (source === "github") {
      if (!(state.workspace.capabilities?.github_projects ?? state.workspace.capabilities?.github_racedays)) {
        throw new Error("Restart the Workspace server to connect a GitHub repository.");
      }
      if (!github_url.trim()) throw new Error("Enter a GitHub repository URL.");
      Object.assign(data, { github_url, github_branch });
    }
    const project = await api("/api/projects", data);
    location.hash = projectURL(project.id);
  });
}

function settings() {
  if (!state.workspace) return;
  const provider = state.workspace.provider;
  const cliProviders = ["claude-code", "github-copilot"];
  const type = node("select", { name: "kind" },
    [["demo", "Built-in demo"], ["foundry", "Microsoft Foundry"], ["azure-gateway", "Azure AI Gateway for Foundry"],
      ["compatible", "Compatible Chat Completions"], ["local", "Local model"],
      ["claude-code", "Claude Code"], ["github-copilot", "GitHub Copilot CLI"]].map(([id, name]) =>
      node("option", { value: id, selected: provider.kind === id }, name)));
  const endpoint = node("input", { name: "endpoint", type: "url", placeholder: "https://resource.services.ai.azure.com/openai/v1",
    value: provider.endpoint || "" });
  const endpointName = document.createTextNode("");
  const foundryExample = "https://my-resource.services.ai.azure.com/api/projects/my-project";
  const foundryGuide = node("div", { class: "provider-guide", hidden: true },
    node("p", {}, "Select your project in Microsoft Foundry. On its ", node("strong", {}, "Home"),
      " page, copy ", node("strong", {}, "Project endpoint"), " and ", node("strong", {}, "API key"), "."),
    node("a", { href: "https://ai.azure.com/", target: "_blank", rel: "noopener noreferrer" }, "Open Microsoft Foundry ↗"));
  const endpointExample = node("small", { id: "foundry-endpoint-example", class: "provider-hint", hidden: true },
    "Example ", code(foundryExample));
  const resourceHint = node("small", { id: "foundry-resource-hint", class: "provider-hint provider-warning", role: "status", hidden: true },
    "This URL identifies the resource. Copy the project endpoint from the project’s Home page to load deployments. " +
    "You can also keep this URL and enter a deployment name manually.");
  const model = node("input", { name: "model", placeholder: "Deployment or model", value: provider.model || "" });
  const credential = node("input", { name: "api_key", type: "password", autocomplete: "new-password" });
  const credentialName = document.createTextNode("");
  const remember = node("input", { type: "checkbox", name: "remember_key", disabled: !provider.keyring_available });
  const credentialStatus = muted();
  const forget = node("input", { type: "checkbox", name: "forget_key" });
  const forgetLabel = node("label", { class: "checkbox" }, forget, " Forget saved credential");
  const clear = node("input", { type: "checkbox", name: "clear_key" });
  const clearLabel = node("label", { class: "checkbox" }, clear, " Clear session credential");
  const modelStatus = node("small", { role: "status", hidden: true });
  const deploymentHint = node("small", { id: "foundry-deployment-hint", hidden: true },
    "Save settings to load the project’s deployments and assign models automatically. Load deployments previews the list.");
  const poolTitle = node("summary");
  const deploymentList = node("ul", { class: "criteria provider-deployments" });
  const assignments = Object.entries(names).map(([role, name]) => ({ role, name, select: node("select") }));
  const pool = node("details", { class: "provider-advanced", hidden: true }, poolTitle, deploymentList,
    muted("Automatic assignments prefer deployments that report Chat Completions support."),
    node("div", { class: "provider-assignments" }, assignments.map(({ name, select }) => field(name, select))));
  const roleModels = () => Object.fromEntries(assignments.filter(({ select }) => select.value)
    .map(({ role, select }) => [role, select.value]));
  const showPool = (deployments, preferred = {}) => {
    pool.hidden = !deployments.length;
    const eligible = deployments.filter(({ chat }) => chat !== false);
    poolTitle.textContent = `${number.format(deployments.length)} Foundry deployments · agent assignments`;
    deploymentList.replaceChildren(...deployments.map(({ id, chat }) => node("li", {}, id,
      chat === false ? " · Chat Completions unavailable" : chat == null ? " · Chat support unreported" : "")));
    for (const { role, select } of assignments) {
      const alias = preferred[role] || "";
      const missing = alias && !eligible.some(({ id }) => id === alias);
      select.replaceChildren(node("option", { value: "" }, "Automatic"),
        ...eligible.map(({ id }) => node("option", { value: id }, id)),
        missing && node("option", { value: alias }, alias + " (unavailable)"));
      select.value = alias;
    }
  };
  const choices = node("select", { onchange: () => { if (choices.value) model.value = choices.value; } });
  const choiceName = document.createTextNode("");
  const choicesLabel = node("label", { hidden: true }, choiceName, choices);
  const modelName = document.createTextNode("");
  const catalog = node("a", { href: "https://learn.microsoft.com/en-us/azure/foundry/concepts/foundry-models-overview",
    target: "_blank", rel: "noopener noreferrer", class: "button quiet" }, "Foundry model catalog");
  const loadModels = button("Load models", (event) => perform(async () => {
    if (!endpoint.reportValidity()) return;
    const kind = type.value;
    const url = endpoint.value;
    const foundry = kind === "foundry";
    modelStatus.textContent = foundry ? "Loading deployments…" : "Loading model IDs…";
    modelStatus.hidden = false;
    try {
      const { models } = await api("/api/provider/models", { kind, endpoint: url, api_key: credential.value });
      if (kind !== type.value || url !== endpoint.value) return;
      if (foundry) {
        showPool(models, roleModels());
        pool.open = models.length > 0;
      } else {
        choices.replaceChildren(node("option", { value: "" }, "Choose a listed ID"),
          ...models.map(({ id }) => node("option", { value: id }, id)));
        choices.value = models.some(({ id }) => id === model.value) ? model.value : "";
        choicesLabel.hidden = !models.length;
      }
      const count = models.length;
      modelStatus.textContent = foundry ? (count ? `${number.format(count)} ${count === 1 ? "deployment" : "deployments"} found.`
        : "This project has no deployments. Deploy a chat model in Foundry, then load deployments again.")
        : (count ? `${number.format(count)} model IDs returned.` : "The endpoint returned no model IDs.");
    } catch (error) {
      if (kind !== type.value || url !== endpoint.value) return;
      choicesLabel.hidden = true;
      modelStatus.textContent = error.message;
    }
  }, event), "quiet");
  const manualModel = field(modelName, model);
  const connected = node("div", { class: "fields" }, foundryGuide,
    node("div", { class: "provider-field" }, field(endpointName, endpoint), endpointExample, resourceHint),
    field(credentialName, credential), node("label", { class: "checkbox" }, remember, " Remember in the system keyring"),
    credentialStatus, forgetLabel, clearLabel, actions(loadModels, catalog), deploymentHint, modelStatus, choicesLabel,
    pool, manualModel);
  const cliModel = node("input", { name: "model", placeholder: "Use the CLI default",
    value: cliProviders.includes(provider.kind) ? provider.model : "" });
  const cliSettings = node("div", { class: "fields", hidden: true },
    muted("Install and sign in to the selected CLI on the machine running Aegis. Use /setup in the terminal for guidance."),
    field("Model ID (optional)", cliModel));
  const configure = () => {
    const kind = type.value;
    const foundry = kind === "foundry";
    const cli = cliProviders.includes(kind);
    const httpProvider = kind !== "demo" && !cli;
    connected.hidden = endpoint.disabled = credential.disabled = forget.disabled = clear.disabled = !httpProvider;
    cliSettings.hidden = cliModel.disabled = !cli;
    remember.disabled = !httpProvider || !provider.keyring_available;
    endpoint.required = httpProvider;
    endpointName.textContent = foundry ? "Foundry project endpoint" : "API endpoint";
    endpoint.placeholder = foundry ? "Paste your project endpoint here"
      : kind === "azure-gateway" ? "https://gateway.region.ai.gateway.azure.com/default/models/openai/v1/chat/completions"
        : kind === "local" ? "http://127.0.0.1:11434/v1" : "https://provider.example/v1";
    credentialName.textContent = foundry ? "Foundry API key or Microsoft Entra access token" : "Provider credential";
    foundryGuide.hidden = endpointExample.hidden = !foundry;
    loadModels.textContent = foundry ? "Load deployments" : "Load models";
    if (foundry) loadModels.setAttribute("aria-describedby", deploymentHint.id);
    else loadModels.removeAttribute("aria-describedby");
    choiceName.textContent = foundry ? "Project deployments" : "Model IDs from endpoint";
    modelName.textContent = foundry ? "Deployment name" : "Deployment or model alias";
    model.placeholder = kind === "azure-gateway" ? "Callable model alias from the gateway" : "";
    const url = endpoint.value.replace(/\/+$/, "");
    const resourceOnly = /^https:\/\/[^/?#]+\.(?:services\.ai|openai)\.azure\.com(?::\d+)?(?:\/openai\/v1)?$/i.test(url);
    const automatic = foundry && !resourceOnly;
    manualModel.hidden = model.disabled = automatic || !httpProvider;
    model.required = !model.disabled;
    loadModels.hidden = foundry && resourceOnly;
    deploymentHint.hidden = !automatic;
    resourceHint.hidden = !(foundry && resourceOnly);
    if (foundry) endpoint.setAttribute("aria-describedby", resourceOnly ? `${endpointExample.id} ${resourceHint.id}` : endpointExample.id);
    else endpoint.removeAttribute("aria-describedby");
    const normalized = type.value === "azure-gateway" ? url.replace(/\/chat\/completions$/, "") : url;
    const sameEndpoint = type.value === provider.kind && (normalized === provider.endpoint
      || (type.value === "foundry" && normalized + "/openai/v1" === provider.endpoint));
    showPool(automatic && sameEndpoint ? provider.deployments || [] : [], automatic && sameEndpoint ? provider.role_models : {});
    const saved = sameEndpoint && provider.credential_saved;
    const loaded = sameEndpoint && (provider.credential_loaded ?? (provider.has_key && !saved));
    credential.placeholder = loaded ? "Leave blank to reuse the current credential" : "Enter a credential if required";
    forgetLabel.hidden = !saved || !provider.keyring_available;
    clearLabel.hidden = !loaded;
    if (!saved) forget.checked = false;
    if (!loaded) clear.checked = false;
    credentialStatus.hidden = !saved && !loaded && provider.keyring_available;
    if (provider.keyring_available) {
      credentialStatus.textContent = saved ? "A credential is saved in your system keyring."
        : "Credential is active in memory for this Aegis run.";
    } else if (saved && loaded) {
      credentialStatus.textContent = "Using the credential entered for this run. The older saved key cannot be read or removed here. " +
        "Install python3-gi and gir1.2-secret-1 to use the saved key.";
    } else if (saved) {
      credentialStatus.hidden = false;
      credentialStatus.textContent = "A saved credential exists, but Aegis cannot read it here. Enter it below for this run, " +
        "or install python3-gi and gir1.2-secret-1.";
    } else if (loaded) {
      credentialStatus.textContent = "Credential is active in memory for this run; it clears when Aegis exits.";
    } else {
      credentialStatus.hidden = false;
      credentialStatus.textContent = "Secret Service is unavailable. You can still enter a credential for this run; it won't persist after restart.";
    }
    catalog.hidden = kind !== "azure-gateway";
    choicesLabel.hidden = modelStatus.hidden = true;
  };
  configure();
  type.addEventListener("change", configure);
  endpoint.addEventListener("input", configure);
  const rate = (name, label) => field(label, node("input",
    { name, type: "number", value: provider[name] || 0, min: 0, max: 10000, step: "any" }));
  const advanced = node("details", { class: "provider-advanced" }, node("summary", {}, "Cost rates and connection test"),
    node("div", { class: "rates" }, rate("input_rate", "USD per 1M input tokens"),
      rate("output_rate", "USD per 1M output tokens"), rate("compute_rate", "USD per CPU hour")),
    button("Test saved provider", (event) => perform(async () => {
      const result = await api("/api/provider/test", {});
      notify("Model responded · " + result.model);
    }, event), "quiet"));
  const form = formDialog("Model Provider", [field("Provider", type), connected, cliSettings, advanced], "Save settings", async (data) => {
    for (const field of ["input_rate", "output_rate", "compute_rate"]) data[field] = Number(data[field]);
    for (const field of ["remember_key", "forget_key", "clear_key"]) data[field] = Boolean(data[field]);
    if (type.value === "foundry" && model.disabled) data.role_models = roleModels();
    state.workspace.provider = await api("/api/provider", data);
    notify(state.workspace.provider.deployments ? "Foundry deployments saved for workspace agents." : "Model Provider settings saved.");
    await refresh(true);
  });
  form.classList.add("provider-settings-form");
}

function livePressure() {
  const body = node("div", { class: "fields" }, muted("Reading Docker usage…"));
  const panel = node("details", { class: "provider-advanced" }, node("summary", {}, "Live Docker pressure"), body);
  let timer;
  let reading = false;
  const update = async () => {
    if (!panel.open || !panel.isConnected || !$("#dialog").open || reading) return;
    reading = true;
    try {
      const { budget, reserved, holds, external } = await api("/api/execution/pressure");
      const resources = ({ cpu, ram }) => `${number.format(cpu)} CPU cores · ${number.format(ram)} MiB`;
      body.replaceChildren(facts([
        ["Scheduler budget", budget.cpu === null ? "Unavailable" : resources(budget)],
        ["Reserved here", resources(reserved)],
        ["Other Docker containers", external ? `${external.containers} running · ${resources(external)}` : "Usage unavailable"],
      ]), holds.length ? list(holds.map((hold) =>
        `Session ${hold.session_id.slice(0, 8)} · ${stageNames[hold.stage] || hold.stage} · ${hold.tasks.join(", ")} · ${resources(hold)}`))
        : muted("No tasks hold capacity in this workspace."));
    } catch (error) {
      body.replaceChildren(node("p", { class: "error-text" }, error.message));
    } finally {
      reading = false;
      if (panel.open && panel.isConnected && $("#dialog").open) timer = setTimeout(update, 5000);
    }
  };
  panel.addEventListener("toggle", () => {
    clearTimeout(timer);
    if (panel.open) update();
  });
  return panel;
}

function localPreflight() {
  const model = node("input", { type: "checkbox" });
  const result = node("div", { class: "fields", "aria-live": "polite" });
  const run = (event) => perform(async () => {
    result.replaceChildren(muted("Checking local readiness…"));
    try {
      const { ready, checks } = await api("/api/doctor/full", { models: model.checked });
      result.replaceChildren(node("strong", {}, ready ? "Preflight passed" : "Preflight found issues"), list(checks.map((check) =>
        [badge(check.status, { info: "Info", skipped: "Skipped" }[check.status]), " ", node("strong", {}, check.name), " · ", check.detail])));
    } catch (error) {
      result.replaceChildren(node("p", { class: "error-text" }, error.message));
    }
  }, event);
  return node("details", { class: "provider-advanced" }, node("summary", {}, "Local preflight"),
    node("div", { class: "fields" }, node("label", { class: "checkbox" }, model, " Include a small model request"),
      actions(button("Run preflight", run, "secondary")), result));
}

async function executionSettings(event) {
  return perform(async () => {
    const policy = await api("/api/execution");
    const capacity = policy.capacity;
    const labels = { ...names, qa: "QA planning", deploy: "Release planning", build: "Development build",
      qa_browser: "Browser QA", qa_artifact: "Artifact QA", release: "Release build", preview: "Live preview", mcp: "MCP server" };
    const columns = [["cpu", "CPU cores", 0.1, 64], ["ram", "Memory (MiB)", 64, 262144], ["pids", "Processes", 16, 4096]];
    const rows = Object.entries(policy.limits).map(([task, limits]) => {
      const previous = policy.overrides[task] || {};
      const wasCustom = Object.keys(previous).length > 0;
      const fields = columns.map(([key, label, min, max]) => [key, node("input", {
        type: "number", value: limits[key], required: true, readonly: !wasCustom,
        "aria-label": `${labels[task]} ${label}`, min, max, step: key === "cpu" ? "any" : "1",
      })]);
      const sizing = document.createTextNode(wasCustom ? "Custom" : "Automatic");
      const custom = node("input", { type: "checkbox", checked: wasCustom, "aria-label": `Custom limits for ${labels[task]}` });
      custom.addEventListener("change", () => {
        sizing.textContent = custom.checked ? "Custom" : "Automatic";
        for (const [, input] of fields) input.readOnly = !custom.checked;
      });
      const row = node("tr", {}, node("th", { scope: "row" }, labels[task]),
        node("td", {}, node("label", { class: "checkbox execution-mode" }, custom, sizing)),
        fields.map(([, input]) => node("td", {}, input)));
      return { task, limits, previous, wasCustom, fields, custom, row };
    });
    const table = node("div", { class: "execution-table" }, node("table", {},
      node("thead", {}, node("tr", {}, ["Task", "Sizing", ...columns.map((column) => column[1])]
        .map((label) => node("th", { scope: "col" }, label)))),
      node("tbody", {}, rows.map(({ row }) => row))));
    formDialog("Execution", [
      muted(capacity ? `Docker engine capacity · ${number.format(capacity.cpu)} CPU cores · ${number.format(capacity.ram)} MiB`
        : "Docker is unavailable. The table shows reference sizes."),
      localPreflight(), livePressure(),
      field("Concurrent sessions across Projects", node("input", { name: "sessions", type: "number", required: true,
        min: 1, max: 8, value: policy.sessions })),
      Object.hasOwn(policy, "adaptive_sessions") && node("label", { class: "checkbox" },
        node("input", { name: "adaptive_sessions", type: "checkbox", checked: policy.adaptive_sessions }),
        ` Adapt concurrent sessions to Docker capacity · current limit ${policy.effective_sessions}`),
      Object.hasOwn(policy, "deep_research") && node("label", { class: "checkbox" },
        node("input", { name: "deep_research", type: "checkbox", checked: policy.deep_research }),
        " Deep Research · up to six evidence rounds per attempt"),
      Object.hasOwn(policy, "model_slots") && field("Maximum simultaneous model requests", node("input",
        { name: "model_slots", type: "number", required: true, min: 1, max: 8, value: policy.model_slots })),
      node("label", { class: "checkbox" }, node("input", { name: "parallel_reviews", type: "checkbox", checked: policy.parallel_reviews }),
        " Run two independent reviewers per gate"),
      muted("Both reviewers must approve before the next stage starts."),
      muted("Automatic sizing uses Docker’s CPU and memory. Check a task’s sizing box to set custom limits. Changes apply on the next run or retry."),
      table,
    ], "Save execution settings", async (data) => {
      const overrides = Object.fromEntries(rows.filter(({custom}) => custom.checked)
        .map(({ task, limits, previous, wasCustom, fields }) => [task, Object.fromEntries(fields
          .filter(([key, input]) => !wasCustom || key in previous || Number(input.value) !== limits[key])
          .map(([key, input]) => [key, Number(input.value)]))]));
      const settings = { sessions: Number(data.sessions), parallel_reviews: Boolean(data.parallel_reviews), overrides };
      for (const option of ["adaptive_sessions", "deep_research"]) {
        if (Object.hasOwn(policy, option)) settings[option] = Boolean(data[option]);
      }
      if (Object.hasOwn(policy, "model_slots")) settings.model_slots = Number(data.model_slots);
      await api("/api/execution", settings);
      notify("Execution settings saved.");
    }, true);
  }, event);
}

function startSession(project, sample = false) {
  const create = async ({ verification, ...data }) => {
    if (verification === "build" && !state.workspace.capabilities?.verify_build) {
      throw new Error("Restart Aegis to use build verification.");
    }
    const result = await api("/api/projects/" + project + "/sessions", { ...data, verify_build: verification === "build" });
    location.hash = sessionURL(project, result.id);
  };
  if (sample) return perform(() => create({ sample: true }));
  if (state.workspace.provider.kind === "demo") {
    notify("Configure a model provider for your own request or run the built-in demo.");
    settings();
    return;
  }
  formDialog("New session", [
    field("Brief for the lead agent", node("textarea", { rows: 7, name: "prompt", required: true, maxlength: 16000,
      placeholder: "Describe the software, constraints, and what should work when it’s ready." })),
    field("Verification scope", node("select", { name: "verification" },
      node("option", { value: "request" }, "All requested checks"),
      node("option", { value: "build" }, "Built deliverable"))),
  ], "Start session", create);
}

async function openBuildDraft(session) {
  if (!state.workspace.capabilities?.build_draft) {
    throw new Error("Restart Aegis to use build drafts.");
  }
  const endpoint = "/api/sessions/" + session.id + "/build-draft";
  const { prompt } = await api(endpoint);
  const brief = node("textarea", { rows: 7, name: "prompt", required: true, maxlength: 16000 });
  brief.value = prompt;
  const save = (data) => api(endpoint, { prompt: data.prompt });

  formDialog("Verify a new build", [
    muted("Built deliverable · External checks stay pending"),
    field("Build brief", brief),
    node("details", {}, node("summary", {}, "Original request for reference"), node("p", {}, session.prompt)),
  ], "Start build", async (data) => {
    const draft = await save(data);
    const result = await api("/api/projects/" + session.project_id + "/sessions",
      { prompt: draft.prompt, verify_build: true });
    location.hash = sessionURL(session.project_id, result.id);
  }, false, async (data) => {
    await save(data);
    notify("Build draft saved.");
  });
}

async function perform(operation, event) {
  const control = event?.currentTarget;
  if (control) control.disabled = true;
  try { await operation(); } catch (error) { notify(error.message); }
  finally { if (control) control.disabled = false; }
}

function workspacePage() {
  const { projects, memory, provider } = state.workspace;
  const deployments = provider.deployments?.filter(({ chat }) => chat !== false) || [];
  const sum = (key) => projects.reduce((total, project) => total + project[key], 0);
  const projectCards = projects.map((project) => node("a", { class: "project-card", href: projectURL(project.id) },
    node("div", { class: "card-heading" }, node("strong", {}, project.name), badge(project.health, project.health ? null : "No sessions")),
    project.description && node("p", { class: "muted" }, limit(project.description)),
    node("div", { class: "row-meta" }, muted(number.format(project.session_count) + (project.session_count === 1 ? " session" : " sessions")), muted(money(project.model_cost + project.compute_cost)))));
  return [heading("Workspace", "Manage Projects and follow each build from session brief to approval.",
    actions(button("+ New Project", newProject, "primary"))),
    node("div", { class: "metric-grid" }, metric("Projects", number.format(projects.length), null, "project"),
      metric("Sessions", number.format(sum("session_count")), null, "session"), metric("Active agents", number.format(sum("active_agents")),
        number.format(sum("failed_agents")) + " failed attempts"), metric("Estimated spend", money(sum("model_cost") + sum("compute_cost")),
        number.format(sum("tokens")) + " provider tokens")),
    deployments.length > 0 && node("section", { class: "panel card-heading workspace-models" },
      node("div", {}, node("h2", {}, "Power units"),
        muted(`${number.format(deployments.length)} Foundry ${deployments.length === 1 ? "deployment" : "deployments"} available to agents`)),
      button("Manage models", settings, "quiet")),
    sectionHeading("Projects"),
    projects.length ? node("div", { class: "project-grid" }, projectCards)
      : node("div", { class: "empty" }, node("h3", {}, "Create your first Project"),
        node("p", { class: "muted" }, "Send the lead agent a brief or try the Fieldwork demo."),
        button("Create Project", newProject)),
    node("section", { class: "panel" }, sectionHeading("Memory", button("Open setup book", showDreaming, "quiet")),
    node("div", { class: "hive" }, [[memory.nodes, "Knowledge nodes"], [memory.links, "Graph links"],
      [memory.applications, "Successful applications"], [memory.agent_playbooks ?? 0, "Agent playbooks"]].map(([value, text]) =>
      node("div", {}, node("strong", {}, number.format(value)), muted(text)))),
    muted(memory.last_dream ? "Last consolidated " + timestamp(memory.last_dream.at) : "Aegis consolidates notes between sessions."))];
}

function editBudget(project, budget) {
  formDialog("Model budget", [
    field("Project limit in USD", node("input", { name: "budget_usd", type: "number", min: 0, max: 1000000, step: 0.01,
      value: budget.budget_usd ?? "" })),
    muted("Leave blank for unlimited spending. Set zero to stop new model requests. Work already sent to the provider can still incur a charge."),
  ], "Save budget", async ({ budget_usd }) => {
    await api(`/api/projects/${project.id}/budget`, { budget_usd: budget_usd === "" ? null : Number(budget_usd) });
    await refresh(true);
  });
}

function editAzureRates(provider) {
  const deployments = (provider.deployments || []).filter(({ chat }) => chat !== false).map(({ id }) => id);
  const models = [...new Set([provider.model, ...deployments].filter(Boolean))];
  const model = node("select", { name: "model", required: true }, models.map((name) => node("option", { value: name }, name)));
  const current = muted();
  const show = () => {
    const rates = provider.model_rates?.[model.value];
    current.textContent = rates ? `${money(rates.input_rate)} input / ${money(rates.output_rate)} output per 1M tokens · ${rates.region}`
      : "No Azure retail rates imported for this deployment.";
  };
  model.addEventListener("change", show);
  show();
  formDialog("Azure model rates", [
    field("Deployment or model alias", model), current,
    field("Azure region code", node("input", { name: "region", placeholder: "eastus" })),
    field("Uncached input token meter ID", node("input", { name: "input_meter" })),
    field("Output token meter ID", node("input", { name: "output_meter" })),
    muted("Choose meters for the deployed model and SKU. Aegis reads public Azure retail prices in USD."),
    node("label", { class: "checkbox" }, node("input", { name: "clear", type: "checkbox" }), " Clear saved rates for this deployment"),
  ], "Save pricing", async ({ model, region, input_meter, output_meter, clear }) => {
    const { rates } = await api("/api/provider/azure-prices", {
      model, region: region.trim().toLowerCase(), input_meter: input_meter.trim(), output_meter: output_meter.trim(), clear: Boolean(clear),
    });
    notify(rates ? `Azure rates saved for ${model}.` : `Imported rates cleared for ${model}.`);
    await refresh(true);
  });
}

function projectPage() {
  const { project, sessions, budget } = state.project;
  const vitals = state.workspace.projects.find((item) => item.id === project.id);
  const provider = state.workspace.provider;
  const azurePrices = budget && ["foundry", "azure-gateway"].includes(provider.kind)
    && (provider.model || provider.deployments?.length);
  return [heading(project.name, project.description, actions(!project.github_url && !project.local_folder &&
    button("Start demo", () => startSession(project.id, true), "quiet", "demo"),
    button("+ New session", () => startSession(project.id), "primary"))),
    project.github_url && node("p", { class: "muted" }, "GitHub repository · ",
      node("a", { href: project.github_url, target: "_blank", rel: "noopener noreferrer" }, project.github_url.replace(/\.git$/, "")),
      project.github_branch && " · " + project.github_branch),
    project.local_folder && node("p", { class: "muted" }, "Imported local folder · ", project.local_folder),
    state.engine && !state.engine.ready && node("p", { class: "notice" }, state.engine.detail),
    sectionHeading("Project overview", actions(budget && button("Model budget", () => editBudget(project, budget), "quiet"),
      azurePrices && button("Azure model rates", () => editAzureRates(provider), "quiet"))),
    node("div", { class: "metric-grid" },
      metric("Sessions", number.format(vitals.session_count)),
      metric("Estimated spend", money(vitals.model_cost + vitals.compute_cost),
        money(vitals.model_cost) + " model · " + money(vitals.compute_cost) + " compute"),
      metric("Active agents", number.format(vitals.active_agents), number.format(vitals.failed_agents) + " failed attempts"),
      metric("Build health", labels[vitals.health] || "Idle", number.format(vitals.tokens) + " total tokens")),
    budget && node("section", { class: "panel", "aria-label": "Project model budget" },
      facts([
        ["Model spend", money(budget.model_cost)],
        ["Vendor charges", money(budget.vendor_cost)],
        ["Vendor estimates", money(budget.vendor_estimate_cost)],
        ["Estimated from token rates", money(Math.max(0, budget.model_cost - budget.vendor_cost - budget.vendor_estimate_cost))],
        ["Budget", budget.budget_usd === null ? "Unlimited" : money(budget.budget_usd)],
        ["Remaining", budget.remaining_usd === null ? "—" : money(budget.remaining_usd)],
      ]),
      budget.unpriced_calls > 0 && muted(`${number.format(budget.unpriced_calls)} model calls lacked complete pricing data.`),
      (budget.reached || budget.budget_hold) && node("p", { class: "notice" }, budget.budget_hold ||
        "Model budget reached. Update the budget before resuming a paused Session.")),
    sectionHeading("Sessions", null, "session"),
    sessions.length ? node("div", { class: "session-list" }, sessions.map((session) =>
      node("a", { class: "session-row", href: sessionURL(project.id, session.id) },
        node("div", {}, node("strong", {}, limit(session.prompt)),
          muted(timestamp(session.created) + " · " + (stageNames[session.stage] || session.stage))),
        badge(session.state))))
      : node("div", { class: "empty" }, node("h3", {}, "No sessions yet"),
        node("p", { class: "muted" }, "Start a session to send the lead agent your brief."))];
}

function targetChecks(session) {
  const checks = session.plan?.target_checks || [];
  return checks.length > 0 && [node("h3", {}, "External checks · Not run"),
    list(checks.map(({ id, description }) => id + " · " + description))];
}

function summaryPanel(session) {
  const decisions = session.gates.flatMap((gate) => (gate.artifact?.decisions || []).map((item) => stageNames[gate.stage] + " · " + item));
  return [facts([["Branch", code(session.branch)], ["Status", badge(session.state)],
    ["Estimated cost", money(session.cost)], ["Provider tokens", number.format(session.tokens)]]),
    session.error && node("p", { class: "error-text" }, session.error),
    node("h3", {}, "Session brief"), node("p", {}, session.prompt),
    session.plan && [node("h3", {}, "Planning"), node("p", { class: "muted" }, session.plan.summary),
      list(stages.map(([id, name]) => name + " · " + session.plan.stages[id])),
      node("h3", {}, session.verify_build ? "Build acceptance criteria" : "Acceptance criteria"),
      list(session.plan.criteria.map((item) => item.id + " · " + item.description))],
    targetChecks(session), decisions.length > 0 && [node("h3", {}, "Decisions"), list(decisions)]];
}

function localPreviewURL(value) {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === "http:" && url.hostname === "127.0.0.1" && url.port &&
      !url.username && !url.password && url.origin !== location.origin ? url.href : null;
  } catch {
    return null;
  }
}

function previewPanel(session) {
  const endpoint = "/api/sessions/" + session.id + "/preview";
  const preview = localPreviewURL(session.preview);
  const launch = (event) => perform(async () => {
    const tab = window.open("about:blank", "_blank");
    try {
      if (tab) {
        tab.opener = null;
        tab.document.title = "Starting sandbox preview";
        tab.document.body.textContent = "Starting sandbox preview…";
      }
      const result = await api(endpoint, { start: true });
      const url = localPreviewURL(result.url);
      if (!url) throw new Error("The workspace did not return a local preview address.");
      if (tab && !tab.closed) tab.location.replace(url);
      else notify("Preview is running. Select Launch preview to open it.");
      await refresh(true);
    } catch (error) {
      if (tab) tab.close();
      throw error;
    }
  }, event);
  const stop = (event) => perform(async () => {
    await api(endpoint, { start: false });
    await refresh(true);
  }, event);
  const launchControl = preview
    ? node("a", { class: "button primary", href: preview, target: "_blank", rel: "noopener noreferrer" }, "Launch preview ↗")
    : button("Launch preview ↗", launch, "primary");
  return node("section", { class: "preview-card", "aria-label": "Sandbox preview" },
    node("div", { class: "preview-card-header" }, node("h3", {}, "Sandbox preview"),
      badge(preview ? "ready" : "pending", preview ? "Running locally" : "Stopped")),
    node("p", { class: "muted" }, "Open the verified app in a separate browser tab."),
    actions(launchControl, preview && button("Stop preview", stop, "quiet")));
}

function outputPanel(session) {
  if (session.state !== "completed") return node("div", { class: "empty" }, node("h3", {}, "Build pending"),
    node("p", { class: "muted" }, "Release opens after the agents clears every check."));
  const isWeb = session.gates.find((gate) => gate.stage === "architecture")?.artifact?.mode === "web";
  const release = session.gates.find((gate) => gate.stage === "deploy");
  const security = release?.details?.evidence?.security_review;
  const inspections = (release?.details?.reviews || []).map(({ review }) => review.security).filter(Boolean);
  const securityPanel = security && node("section", { class: "preview-card", "aria-label": "Release security review" },
    node("h3", {}, "Security review"),
    muted((security.mode === "practice" ? "Demo verdict" : "Reviewed " + timestamp(security.checked_at)) + " · " +
      (security.dependencies.scanned ? number.format(security.dependencies.scanned) + " pinned dependencies checked" :
        "No pinned dependencies")),
    list(inspections.flatMap(({ checks }) => checks)),
    inspections.some(({ residual_risks }) => residual_risks.length) && [node("h4", {}, "Residual risks"),
      list(inspections.flatMap(({ residual_risks }) => residual_risks))],
    ...security.guidance.map(({ url, status }) => muted(
      (status === "fetched" ? "Guidance checked · " : status === "reference" ? "Reference · " : "Guidance unavailable · ") + url)));
  const remote = state.project?.project.github_url?.replace(/\.git$/, "");
  const publish = (event) => perform(async () => {
    const result = await api("/api/sessions/" + session.id + "/publish", {});
    notify("Published " + result.branch);
    await refresh(true);
  }, event);
  return [isWeb && previewPanel(session),
    remote && session.github_commit && node("div", { class: "panel" },
      node("h3", {}, "GitHub commit"), code(session.github_commit),
      actions(session.github_published
        ? node("a", { class: "button quiet", href: remote + "/tree/" + session.github_published,
          target: "_blank", rel: "noopener noreferrer" }, "Open session branch")
        : button("Push session branch to GitHub", publish, "quiet"))),
    node("div", { class: "term-label" }, node("h3", {}, "Approved build"), termHelp("release")),
    session.bundle && anchor("Download build", "/api/sessions/" + session.id + "/build"),
    session.bundle && node("code", { class: "output-path" }, session.bundle),
    list(release?.artifact?.instructions || []), targetChecks(session), securityPanel];
}

async function refresh(force = false) {
  if (state.refreshing) return;
  state.refreshing = true;
  const path = location.hash;
  const current = route();
  try {
    const [workspace, project, session] = await Promise.all([
      api("/api/workspace"), current.project ? api("/api/projects/" + current.project + "/sessions") : null,
      current.session ? api("/api/sessions/" + current.session) : null,
    ]);
    if (path !== location.hash) return;
    state.csrf = workspace.csrf;
    if (state.route !== path) {
      state.route = path;
      state.tab = "map";
      state.scope = {};
      state.telemetry = null;
    }
    if (session && session.project_id !== current.project) {
      location.hash = sessionURL(session.project_id, session.id);
      return;
    }
    const signature = JSON.stringify([path, workspace, project, session, state.engine]);
    if (force || signature !== state.signature) {
      state.workspace = workspace;
      state.project = project;
      state.session = session;
      state.signature = signature;
      renderWorkspace();
    } else if (session) syncLeadChat(session);
  } catch (error) {
    if (!state.workspace) $("#content").replaceChildren(node("p", { class: "error-text", role: "alert" }, error.message));
    else if (force) notify(error.message);
  } finally {
    state.refreshing = false;
    if (path !== location.hash) queueMicrotask(() => refresh(true));
  }
}

async function engineStatus() {
  try { state.engine = await api("/api/doctor"); }
  catch (error) { state.engine = { ready: false, detail: error.message }; }
  const engine = $("#engine");
  engine.className = "engine " + (state.engine.ready ? "ready" : "issue");
  engine.title = state.engine.detail || "All local container images are ready";
  engine.querySelector("span").textContent = state.engine.ready ? "Docker ready" : "Docker unavailable";
  refresh();
}

document.addEventListener("DOMContentLoaded", () => {
  if (location.protocol === "file:") {
    $(".skip").remove();
    $(".shell").replaceWith(node("main", {},
      node("section", { class: "empty" },
        node("h1", {}, "Open Workspace"),
        node("p", { class: "muted" }, "Start the local server with ", code("make run"), ", then open the dashboard."),
        node("a", { class: "button primary", href: "http://127.0.0.1:8765/" }, "Open dashboard"))));
    return;
  }
  setupTermHelp();
  $(".skip").addEventListener("click", (event) => {
    event.preventDefault();
    $("#content").focus();
  });
  $("#settings-button").addEventListener("click", settings);
  $("#execution-button").addEventListener("click", executionSettings);
  $("#extensions-button").addEventListener("click", showExtensions);
  $("#dreaming-button").addEventListener("click", showDreaming);
  window.addEventListener("hashchange", () => {
    if (location.hash === "#extensions") showExtensions();
    refresh(true);
  });
  if (location.hash === "#extensions") showExtensions();
  refresh(true);
  engineStatus();
  setInterval(() => { if (!document.hidden) refresh(); }, 1800);
  setInterval(() => { if (!document.hidden) engineStatus(); }, 20000);
});
