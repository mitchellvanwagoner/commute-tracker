/* The Notifications card: which routes send a push, which pushes, and when.
 *
 * These are the same route fields the route editor writes, gathered in one place
 * so every route can be read and changed side by side. Where the pushes are
 * delivered is set in .env, so the card only reports that.
 */

const Notifications = (() => {
  const el = (id) => document.getElementById(id);
  let channels = null; // names of the configured services, or null while unknown

  const CHANNEL_LABEL = { ntfy: "ntfy", pushover: "Pushover" };
  const channelNames = (names) => names.map((name) => CHANNEL_LABEL[name] ?? name).join(" and ");

  const sortDays = (days) =>
    [...days].sort((a, b) => DAY_ORDER.indexOf(a) - DAY_ORDER.indexOf(b));

  /** "HH:MM" moved later by some minutes, stopping at the end of the day. */
  function later(clock, minutes) {
    const [hour, minute] = clock.split(":").map(Number);
    const total = Math.min(hour * 60 + minute + minutes, 23 * 60 + 59);
    return [Math.floor(total / 60), total % 60].map((n) => String(n).padStart(2, "0")).join(":");
  }

  function setMessage(form, text, tone = "") {
    const node = form.querySelector(".test-result");
    node.textContent = text;
    node.className = `test-result ${tone}`;
  }

  /** What the form says, in the API's terms. */
  function readForm(form, route) {
    const fields = form.elements;
    const days = sortDays(
      [...form.querySelectorAll("[name=notify_days]:checked")].map((box) => box.value)
    );
    const followsTracking = days.join() === sortDays(route.days).join();
    return {
      notify_at: (fields.report_on.checked && fields.notify_at.value) || null,
      leave_notify_at: (fields.leave_on.checked && fields.leave_notify_at.value) || null,
      // Kept when the push is off: the dashboard's leave-by line uses it too.
      arrive_by: fields.arrive_by.value || null,
      // Null follows the tracked days, including when those change later.
      notify_days: followsTracking ? null : days,
    };
  }

  function problem(form) {
    const fields = form.elements;
    if (fields.report_on.checked && !fields.notify_at.value) {
      return "Set a time for the daily report.";
    }
    if (fields.leave_on.checked && !fields.leave_notify_at.value) {
      return "Set a time to send the leave time.";
    }
    if (fields.leave_on.checked && !fields.arrive_by.value) {
      return "Set an arrival time to be told when to leave.";
    }
    if (!form.querySelector("[name=notify_days]:checked")) {
      return "Pick at least one day, or turn both notifications off.";
    }
    return "";
  }

  /** Enable the inputs that apply, and note whether anything is unsaved. */
  function sync(form, route) {
    const fields = form.elements;
    fields.notify_at.disabled = !fields.report_on.checked;
    fields.leave_notify_at.disabled = !fields.leave_on.checked;
    fields.arrive_by.disabled = !fields.leave_on.checked;
    const dirty =
      JSON.stringify([fields.report_on.checked, fields.leave_on.checked, readForm(form, route)]) !==
      form.dataset.saved;
    form.classList.toggle("dirty", dirty);
    form.querySelector("[type=submit]").disabled = !dirty;

    const early =
      fields.report_on.checked &&
      fields.notify_at.value &&
      fields.notify_at.value <= route.window_end;
    form.querySelector(".report-hint").textContent = early
      ? `Tracking runs until ${route.window_end}, so this report will cover part of the day.`
      : "";
  }

  function build(route) {
    const form = document.createElement("form");
    form.className = "notify-route";
    form.noValidate = true;
    form.dataset.route = route.id;
    const boxes = DAY_ORDER.map(
      (day) =>
        `<label><input type="checkbox" name="notify_days" value="${day}"> ${DAY_LABEL[day]}</label>`
    ).join("");
    form.innerHTML = `
      <div class="notify-head">
        <h3 class="route-name"></h3>
        <p class="sub"></p>
      </div>
      <div class="notify-options">
        <div class="notify-option">
          <label class="checkbox"><input type="checkbox" name="report_on"> <span>Daily report</span></label>
          <div class="notify-times">
            <label class="row-field"><span>Send at</span><input type="time" name="notify_at"></label>
          </div>
          <p class="sub report-hint"></p>
          <button type="button" class="button ghost" data-test="report"
                  aria-label="Send a test daily report">Send test</button>
        </div>
        <div class="notify-option">
          <label class="checkbox"><input type="checkbox" name="leave_on"> <span>When to leave</span></label>
          <div class="notify-times">
            <label class="row-field"><span>Send at</span><input type="time" name="leave_notify_at"></label>
            <label class="row-field"><span>Arrive by</span><input type="time" name="arrive_by"></label>
          </div>
          <button type="button" class="button ghost" data-test="leave"
                  aria-label="Send a test leave time">Send test</button>
        </div>
      </div>
      <fieldset class="days"><legend>Send on</legend>${boxes}</fieldset>
      <div class="notify-actions">
        <p class="test-result" role="status"></p>
        <button type="submit" class="button primary">Save</button>
      </div>`;

    form.setAttribute("aria-label", `Notifications for ${route.name}`);
    form.querySelector("h3").textContent = route.name;
    form.querySelector(".notify-head .sub").textContent =
      `Times are in ${route.timezone}.` +
      (route.enabled ? "" : " This route is paused, so nothing is sent until you resume it.");

    const fields = form.elements;
    fields.report_on.checked = Boolean(route.notify_at);
    fields.leave_on.checked = Boolean(route.leave_notify_at);
    for (const name of ["notify_at", "leave_notify_at", "arrive_by"]) {
      fields[name].value = route[name] ?? "";
    }
    const selected = new Set(route.notify_days ?? route.days);
    form.querySelectorAll("[name=notify_days]").forEach((box) => {
      box.checked = selected.has(box.value);
    });
    const initial = readForm(form, route);
    form.dataset.saved = JSON.stringify([
      fields.report_on.checked,
      fields.leave_on.checked,
      initial,
    ]);
    if (route.leave_notify_at && !route.arrive_by) {
      setMessage(form, "The leave time is not being sent: it needs an arrival time.", "bad");
    }

    fields.report_on.addEventListener("change", () => {
      // After the window closes, so the report covers all of it.
      if (!fields.notify_at.value) fields.notify_at.value = later(route.window_end, 5);
    });
    fields.leave_on.addEventListener("change", () => {
      // The first sample is taken as the window opens, just before the push.
      if (!fields.leave_notify_at.value) fields.leave_notify_at.value = route.window_start;
    });
    for (const type of ["input", "change"]) {
      form.addEventListener(type, () => {
        setMessage(form, "");
        sync(form, route);
      });
    }
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      save(form, route, initial);
    });
    form.querySelectorAll("[data-test]").forEach((button) => {
      button.addEventListener("click", () => sendTest(form, route, button));
    });
    sync(form, route);
    return form;
  }

  async function save(form, route, initial) {
    const invalid = problem(form);
    if (invalid) return setMessage(form, invalid, "bad");
    // Only what was changed here, so a value edited elsewhere on the page since
    // this form was drawn is not put back.
    const payload = Object.fromEntries(
      Object.entries(readForm(form, route)).filter(
        ([key, value]) => JSON.stringify(value) !== JSON.stringify(initial[key])
      )
    );
    form.querySelector("[type=submit]").disabled = true;
    try {
      await Routes.api(`/api/routes/${encodeURIComponent(route.id)}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
    } catch (error) {
      sync(form, route);
      return setMessage(form, `Could not save: ${error.message}`, "bad");
    }
    form.classList.remove("dirty"); // lets the reload redraw it from the server
    await Dashboard.reload();
    const redrawn = [...el("notify-routes").children].find((f) => f.dataset.route === route.id);
    if (redrawn) setMessage(redrawn, "Saved.", "good");
  }

  /** Send one notification now, whether or not it is turned on. */
  async function sendTest(form, route, button) {
    const kind = button.dataset.test;
    // The server works the leave time out from the saved arrival time.
    if (kind === "leave" && (form.elements.arrive_by.value || null) !== route.arrive_by) {
      return setMessage(form, "Save the arrival time first, then send the test.", "bad");
    }
    button.disabled = true;
    setMessage(form, "Sending…");
    try {
      const { delivery, report } = await Routes.api(
        `/api/notify/test?kind=${kind}&route=${encodeURIComponent(route.id)}`,
        { method: "POST" }
      );
      const failed = Object.entries(delivery).filter(([, result]) => result !== "sent");
      if (failed.length) {
        setMessage(
          form,
          failed.map(([name, result]) => `${channelNames([name])} ${result}`).join(" "),
          "bad"
        );
      } else {
        setMessage(
          form,
          `Test sent through ${channelNames(Object.keys(delivery))}.` +
            // Grey reports go out at low priority, which looks like a failed test.
            (report?.severity === "grey"
              ? " There is too little data to score today, so it may arrive without a sound."
              : ""),
          "good"
        );
      }
    } catch (error) {
      setMessage(form, error.message, "bad");
    } finally {
      button.disabled = false;
    }
  }

  function renderChannels() {
    const node = el("notify-channels");
    const missing = channels !== null && !channels.length;
    node.className = missing ? "notify-channels warn" : "notify-channels";
    if (channels === null) node.textContent = "";
    else if (missing) {
      node.textContent =
        "No notification service is connected, so nothing will be sent. Set NTFY_TOPIC, or " +
        "PUSHOVER_TOKEN and PUSHOVER_USER, in the container’s settings and recreate it.";
    } else node.textContent = `Sending through ${channelNames(channels)}.`;
    document.querySelectorAll("#notify-routes [data-test]").forEach((button) => {
      button.disabled = missing;
    });
  }

  /** Redraw every route's settings, keeping any form with unsaved changes. */
  function render(routes) {
    const unsaved = new Map(
      [...el("notify-routes").querySelectorAll("form.dirty")].map((f) => [f.dataset.route, f])
    );
    const configured = routes.filter((route) => route.configured);
    el("notify-routes").replaceChildren(
      ...configured.map((route) => unsaved.get(route.id) ?? build(route))
    );
    if (!configured.length) {
      el("notify-routes").innerHTML =
        '<p class="empty">Add a route to choose its notifications.</p>';
    }
    renderChannels();
  }

  async function init() {
    try {
      channels = (await Routes.api("/api/notify")).channels;
    } catch {
      channels = null; // the settings still work without knowing
    }
    renderChannels();
  }

  return { init, render };
})();
