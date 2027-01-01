const $ = (id) => document.getElementById(id);
const el = (tag, className, text) => Object.assign(document.createElement(tag), { className, textContent: text });
const kg = (n) => n.toFixed(1);
const when = (t) => new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

const STATES = { waiting: "Waiting for you to step on", connecting: "Connecting to the scale", connected: "Connected, stand still" };
const SYNC = { sent: "In HealthLog", pending: "Sending to HealthLog", held: "Not sent", failed: "Not sent" };
const ESTIMATES = [["bmi", "BMI", ""], ["body_fat_pct", "Body fat (est.)", "%"], ["fat_mass_kg", "Fat mass (est.)", " kg"],
  ["muscle_mass_kg", "Muscle (est.)", " kg"], ["bone_mass_kg", "Bone (est.)", " kg"], ["visceral_fat", "Visceral fat (est.)", ""],
  ["protein_pct", "Protein (est.)", "%"], ["body_water_pct", "Body water (est.)", "%"],
  ["fat_free_mass_kg", "Fat-free mass (est.)", " kg"], ["bmr_kcal", "Resting energy (est.)", " kcal"]];

async function call(method, path, body) {
  const response = await fetch(path, {
    method, body: body && JSON.stringify(body),
    headers: { "X-Requested-With": "ble-scale", "Content-Type": "application/json" },
  });
  if (!response.ok) throw new Error(await response.text());
}
const problem = (text) => { $("problem").textContent = text; $("problem").hidden = !text; };

function row(r, connected) {
  const li = document.createElement("li");
  li.append(el("b", "", `${kg(r.weight)} kg`), el("span", "meta", SYNC[r.sync]));
  li.append(el("span", "meta", when(r.time)));
  const actions = el("span", "actions", "");
  const action = (label, method, path) => {
    const button = el("button", "", label);
    button.setAttribute("aria-label", `${label}: ${kg(r.weight)} kg, ${when(r.time)}`);
    button.onclick = () => call(method, path).catch((e) => problem(e.message));
    actions.append(button);
  };
  if (connected && (r.sync === "held" || r.sync === "failed")) action("Send", "POST", `/api/readings/${r.id}/send`);
  if (r.sync !== "sent") action("Delete", "DELETE", `/api/readings/${r.id}`);
  li.append(actions);
  const note = [r.note, r.sync_error].filter(Boolean).join(". ");
  if (note) li.append(el("span", "note", note));
  return li;
}

let shown = "", filled = false;
function render(s) {
  const live = s.live.weight !== null, last = s.readings[0];
  document.querySelector(".now").classList.toggle("live", live);
  $("state").textContent = STATES[s.live.state];
  $("weight").textContent = live ? kg(s.live.weight) : last ? kg(last.weight) : "–";
  $("when").textContent = !live && last ? when(last.time) : "";
  $("body").replaceChildren(...(live || !last ? [] : ESTIMATES.filter(([k]) => k in last.estimates).map(([k, name, unit]) => {
    const div = document.createElement("div");
    div.append(el("dt", "", name), el("dd", "", last.estimates[k] + unit));
    return div;
  })));
  problem(s.sync_error || (s.live.error && `Bluetooth problem, retrying: ${s.live.error}`));

  // Rebuild the list only when it changed, so buttons keep focus.
  const connected = s.settings.has_token, key = JSON.stringify([s.readings, connected]);
  if (key !== shown) {
    shown = key;
    $("empty").hidden = s.readings.length > 0;
    $("readings").replaceChildren(...s.readings.map((r) => row(r, connected)));
  }
  $("hl-state").textContent = connected ? "connected" : "not connected yet";
  const complete = s.settings.profile && s.settings.profile.birth_date;
  $("profile-state").textContent = complete ? "" : "needed for body fat";
  if (!filled) {  // once, so typing is never overwritten
    filled = true;
    const hl = $("hl-form").elements, profile = $("profile-form").elements;
    hl.url.value = s.settings.healthlog_url;
    hl.send_body.checked = s.settings.send_body;
    for (const [name, id] of Object.entries(s.settings.custom_metrics)) hl[name].value = id;
    if (connected) hl.token.placeholder = "Saved. Leave empty to keep it";
    else $("healthlog").open = true;
    if (s.settings.profile) {
      profile.height_cm.value = s.settings.profile.height_cm;
      profile.sex.value = s.settings.profile.sex;
      profile.birth_date.value = s.settings.profile.birth_date || "";
    }
    if (!complete) $("details").open = true;
  }
}

function form(id, path, read, done) {
  $(id).onsubmit = async (event) => {
    event.preventDefault();
    const form = event.target, out = form.querySelector("output"), button = form.querySelector("button");
    button.disabled = true;
    out.textContent = "Saving";
    try { await call("POST", path, read(form.elements)); out.textContent = done; } catch (e) { out.textContent = e.message; }
    button.disabled = false;
  };
}
form("hl-form", "/api/healthlog", (f) => {
  const token = f.token.value;
  f.token.value = "";
  return { url: f.url.value, token, send_body: f.send_body.checked, bmr_kcal: f.bmr_kcal.value, protein_pct: f.protein_pct.value };
}, "Connected. New weighings are sent automatically.");
form("profile-form", "/api/profile", (f) => ({ height_cm: f.height_cm.value, birth_date: f.birth_date.value, sex: f.sex.value }), "Saved.");

const events = new EventSource("/api/events");
events.onmessage = (e) => render(JSON.parse(e.data));
events.onerror = () => { $("state").textContent = "Lost contact with the server, reconnecting"; };
