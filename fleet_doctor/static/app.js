const byId = (id) => document.getElementById(id);
const mode = byId("mode");
const target = byId("target");
const form = byId("fault-form");
const states = ["healthy", "degraded", "offline", "unauthorized", "pending"];
const nameOf = (status) => status[0].toUpperCase() + status.slice(1);
const localTime = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });
const faultNames = {
  none: "None", disconnect: "Disconnect", timeout: "Screenshot timeout",
  malformed: "Malformed screenshot", unauthorized: "Unauthorized",
};
let lastFleet;
let lastEventId;

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function time(iso) {
  const node = element("time", localTime.format(new Date(iso)));
  node.dateTime = iso;
  node.title = iso;
  return node;
}

function showActiveFault() {
  const device = lastFleet?.devices.find((item) => item.id === target.value);
  byId("active-fault").textContent = device ? `Active fault: ${faultNames[device.fault]}` : "";
}

function render(fleet) {
  lastFleet = fleet;
  const simulated = fleet.mode === "simulation";
  mode.textContent = simulated ? "Simulation · synthetic devices" : "Live ADB · Android devices";
  mode.dataset.mode = fleet.mode;
  byId("cadence").textContent = `Poll gap ${fleet.interval_seconds}s · Probe timeout ${fleet.timeout_seconds}s · ${fleet.retry_limit} retries per incident`;
  byId("simulation").hidden = !simulated;

  const totals = states.map((status) => {
    const number = fleet.devices.filter((device) => device.status === status).length;
    const group = element("div", "", number ? "" : "zero");
    const count = element("dd", number);
    if (number) count.dataset.status = status;
    group.append(element("dt", nameOf(status)), count);
    return group;
  });
  byId("summary").replaceChildren(...totals);

  const rows = fleet.devices.map((device) => {
    const row = element("tr", "");
    const id = element("th", device.id);
    id.scope = "row";
    const status = element("td", "");
    const label = element("span", nameOf(device.status), "status");
    label.dataset.status = device.status;
    status.append(label, element("small", device.detail, "detail"));
    const battery = element("td", device.battery_percent === null ? "—" : `${device.battery_percent}%`, "num");
    if (device.telemetry_note) battery.title = device.telemetry_note;
    const checked = element("td", device.checked_at ? "" : "—", "num");
    if (device.checked_at) checked.append(time(device.checked_at));
    row.append(
      id, status, element("td", device.latency_ms === null ? "—" : `${device.latency_ms} ms`, "num"),
      battery, element("td", device.temperature_c === null ? "—" : `${device.temperature_c.toFixed(1)} °C`, "num"),
      element("td", device.screenshot_px?.join(" × ") ?? "—", "num"), checked,
    );
    return row;
  });
  byId("devices").replaceChildren(...rows);

  const newest = fleet.events[0] ? `${fleet.events[0].id}:${fleet.events[0].at}` : "";
  if (newest !== lastEventId) {
    lastEventId = newest;
    const events = fleet.events.map((event) => {
      const item = element("li", "");
      const message = element("span", "", "message");
      if (event.status) {
        const recovered = event.kind === "recovered" ? " · Recovery verified" : "";
        const change = element("span", `${nameOf(event.previous)} → ${nameOf(event.status)}${recovered}`, "change");
        change.dataset.status = event.status;
        message.append(change, " ");
      }
      message.append(element("span", event.detail, "note"));
      item.append(time(event.at), element("span", event.device_id, "device"), message);
      return item;
    });
    byId("events").replaceChildren(...(events.length ? events : [element("li", "No events yet.", "empty")]));
  }

  if (simulated && !target.options.length) {
    for (const device of fleet.devices) target.add(new Option(device.id, device.id));
  }
  showActiveFault();
}

async function poll() {
  const connection = byId("connection");
  try {
    const response = await fetch("/api/fleet", { cache: "no-store", signal: AbortSignal.timeout(4000) });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
    connection.hidden = true;
    delete document.body.dataset.stale;
  } catch {
    connection.textContent = "Fleet updates interrupted. Readings below are out of date. Retrying…";
    connection.hidden = false;
    document.body.dataset.stale = "";
  } finally {
    setTimeout(poll, 1000);
  }
}

target.addEventListener("change", showActiveFault);
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const result = byId("action-result");
  const deviceId = target.value;
  const fault = event.submitter?.value === "restore" ? "none" : byId("fault").value;
  const buttons = form.querySelectorAll("button");
  for (const button of buttons) button.disabled = true;
  result.textContent = "";
  try {
    const response = await fetch(`/api/simulation/${encodeURIComponent(deviceId)}/fault`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ fault }),
      signal: AbortSignal.timeout(4000),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    result.textContent = fault === "none" ? `Restore requested for ${deviceId}. Checking recovery…` : `${faultNames[fault]} requested for ${deviceId}.`;
  } catch (error) {
    result.textContent = `Fault request failed (${error.message}).`;
  } finally {
    for (const button of buttons) button.disabled = false;
  }
});

poll();
