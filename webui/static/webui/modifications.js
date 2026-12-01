(() => {
  const dialog = document.getElementById("modify-dialog");
  if (!dialog) return;
  const byId = id => document.getElementById(id);
  const tray = byId("move-tray");
  const menu = byId("modify-menu");
  const form = byId("modify-form");
  const fields = form.elements;
  const summary = byId("modify-summary");
  const error = byId("modify-error");
  const login = byId("modify-login");
  const close = byId("modify-close");
  const save = byId("modify-save");
  let appointment, action, opener, request, saving = false;

  function discard() {
    appointment = null;
    tray.hidden = true;
    byId("move-date").value = "";
  }
  function describe(a) {
    return a.client + " · " + a.serviceName + " · " + a.date + " " + a.time + " · " + a.stylist;
  }
  async function openMenu(tile, id = tile.dataset.appt) {
    if (!tray.hidden || saving) return;
    opener = tile;
    appointment = null;
    form.hidden = login.hidden = true;
    menu.hidden = false;
    const choices = menu.querySelectorAll("button");
    choices.forEach(button => { button.disabled = true; });
    summary.textContent = "Loading appointment…";
    error.textContent = "";
    byId("modify-title").textContent = "Modifications";
    dialog.showModal();
    function offerLogin() {
      summary.textContent = "Sign in with appointment change permission to edit, move, or cancel this booking.";
      const target = new URL(login.getAttribute("href"), location.origin);
      target.searchParams.set("next", location.pathname + location.search + "#modify-" + id);
      login.href = target.href;
      login.hidden = false;
      login.focus();
    }
    if (dialog.dataset.canEdit !== "1") {
      offerLogin();
      return;
    }
    request = new AbortController();
    try {
      const response = await fetch(dialog.dataset.url + "?id=" + encodeURIComponent(id),
        {signal: request.signal, cache: "no-store"});
      if (response.status === 403) { offerLogin(); return; }
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      appointment = data;
      summary.textContent = describe(data);
      choices.forEach(button => { button.disabled = false; });
      menu.querySelector("button").focus();
    } catch (err) {
      if (err.name === "AbortError") return;
      summary.textContent = "";
      error.textContent = err.message || "Could not load appointment.";
    }
  }
  function setOptions(select, options, value, label) {
    select.replaceChildren(...options.map(([id, name]) => new Option(name, id)));
    if (!options.some(([id]) => id === value)) select.add(new Option(label, value ?? ""));
    select.value = value ?? "";
  }
  function confirmAction(kind, date) {
    action = kind;
    byId("modify-overlap").hidden = true;
    fields.allow_overlap.checked = false;
    const a = appointment;
    const cancel = kind === "cancel";
    byId("modify-title").textContent = {move:"Confirm move", edit:"Edit appointment", cancel:"Cancel appointment?"}[kind];
    save.textContent = {move:"Confirm move", edit:"Save changes", cancel:"Confirm cancellation"}[kind];
    summary.textContent = describe(a);
    menu.hidden = true;
    form.hidden = false;
    error.textContent = "";
    byId("modify-fields").hidden = cancel;
    fields.date.value = date;
    fields.time.value = a.time;
    fields.minutes.value = a.minutes;
    setOptions(fields.staff, a.members, a.staff, a.stylist);
    setOptions(fields.service, a.services, a.service, a.serviceName);
    for (const field of byId("modify-fields").querySelectorAll("input, select")) {
      field.disabled = cancel || (kind === "move" && ["service","minutes"].includes(field.name));
    }
    if (!dialog.open) dialog.showModal();
    (cancel ? close : fields.time).focus();
  }
  function tileFor(event) {
    return event.target.closest(".appt-block[data-appt], .acard[data-appt]");
  }
  document.addEventListener("click", event => {
    const button = event.target.closest(".rail-modify");
    if (button) openMenu(button, button.closest("#detailRail").dataset.current);
  });
  function openFromEvent(event) {
    const tile = tileFor(event);
    if (!tile) return;
    event.preventDefault();
    if (dialog.open) return;
    if (!tray.hidden) { byId("move-date").focus(); return; }
    openMenu(tile);
  }
  document.addEventListener("contextmenu", openFromEvent, true);
  document.addEventListener("keydown", event => {
    if ((event.shiftKey && event.key === "F10") || event.key === "ContextMenu") {
      openFromEvent(event);
    }
    if (event.key === "Escape" && !dialog.open && !tray.hidden) discard();
  });
  const resume = /^#modify-(\d+)$/.exec(location.hash);
  if (resume && dialog.dataset.canEdit === "1") {
    const tile = document.querySelector('.appt-block[data-appt="' + resume[1] + '"], .acard[data-appt="' + resume[1] + '"]');
    history.replaceState(history.state, "", location.pathname + location.search);
    if (tile) openMenu(tile);
  }
  menu.addEventListener("click", event => {
    const choice = event.target.closest("[data-choice]")?.dataset.choice;
    if (!choice || !appointment) return;
    if (choice === "move") {
      byId("move-label").textContent = "Moving " + describe(appointment) + ". Choose a Daybook date.";
      tray.hidden = false;
      dialog.close();
      byId("move-date").focus();
    } else {
      confirmAction(choice, appointment.date);
    }
  });
  document.addEventListener("click", event => {
    if (tray.hidden || dialog.open || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const link = event.target.closest(".book-layout a[href^='?date=']");
    if (!link) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    confirmAction("move", new URL(link.href).searchParams.get("date"));
  }, true);
  byId("move-date").addEventListener("change", event => {
    if (event.target.value) confirmAction("move", event.target.value);
  });
  byId("move-discard").addEventListener("click", discard);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    request?.abort();
    if (tray.hidden) opener?.focus();
    else byId("move-date").value = "";
  });
  form.addEventListener("input", event => {
    if (event.target !== fields.allow_overlap) {
      byId("modify-overlap").hidden = true;
      fields.allow_overlap.checked = false;
    }
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving || !appointment) return;
    const data = new FormData(form);
    data.set("id", appointment.id);
    data.set("version", appointment.version);
    data.set("action", action);
    if (action === "move") data.set("minutes", appointment.minutes);
    saving = save.disabled = close.disabled = true;
    error.textContent = "";
    try {
      const response = await fetch(dialog.dataset.url, {
        method:"POST", body:data,
        headers:{"X-CSRFToken":document.querySelector(".book-layout [name=csrfmiddlewaretoken]").value}
      });
      const result = await response.json();
      if (result.overlap) byId("modify-overlap").hidden = false;
      if (!response.ok) throw new Error(result.error);
      // A full navigation clears cached fragments for both affected dates.
      window.location.assign("?date=" + encodeURIComponent(result.date));
    } catch (err) {
      error.textContent = err.message || "Could not save. Reopen the appointment to verify its current details.";
      saving = save.disabled = close.disabled = false;
    }
  });
})();
