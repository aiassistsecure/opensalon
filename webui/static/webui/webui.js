/* OpenSalon webui behaviour: the day book's detail rail, tabs,
   team-chip column jumps, filter auto-submit and day navigation.

   The server renders one date at a time. The client fetches a
   fragment when the desk selects a date and caches it for repeat
   navigation. Every swap rebinds the book (rail, blocks, chips). */
(function () {
  "use strict";

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#x27;" }[c];
    });
  }

  var railEl = null;
  var railBody = null;
  var payloads = {};
  var selected = null;

  function pill(d) {
    return '<span class="pill pill-' + esc(d.status) + '">' + esc(d.status_label) + "</span>";
  }

  /* The card's price is a control, not a label: click it and
     it becomes an editor. An edited price carries the marker
     so the desk can see the card spoke, not the book. */
  function priceBtn(apptId, raw, label, overridden) {
    return '<button type="button" class="price-edit' + (overridden ? " overridden" : "") +
      '" data-price-edit data-appt="' + esc(apptId) + '" data-price="' + esc(raw || "") +
      '" title="Edit price' + (overridden ? " — edited from the book price" : "") +
      '">' + esc(label || "—") + (overridden ? ' <span class="price-dot" aria-hidden="true">•</span>' : "") + "</button>";
  }

  var quotePrefix = "Consultation quote · ";

  function noteBox(n, scope, apptId) {
    return '<div class="note-box"><span class="note-body">' + esc(n.body) + "</span>" +
      '<button type="button" class="note-edit" data-note-edit data-scope="' + scope +
      '" data-note-id="' + esc(n.id) + '" data-appt="' + esc(apptId) + '">Edit</button></div>';
  }

  function renderRail(d) {
    if (!railBody || !d) return;
    var contact = [d.client_email, d.client_phone].filter(Boolean).map(esc).join(" · ");
    var stack = d.stack.map(function (item) {
      return '<div class="stack-row' + (item.current ? " current" : "") + '">' +
        '<span class="stack-dot"></span>' +
        '<span class="stack-name">' + esc(item.service) + "</span>" +
        '<span class="stack-dur">' + esc(item.duration_label) + "</span>" +
        '<span class="stack-price">' + (item.primary === false ? esc(item.price_label || "—") :
          priceBtn(item.id, item.price, item.price_label, item.price_overridden)) + "</span></div>";
    }).join("");
    var apptNotes = (d.appt_notes.length ? d.appt_notes.map(function (n) {
      return noteBox(n, "appt", d.id);
    }).join("") : '<p class="rail-empty">No appointment notes.</p>') +
      '<button type="button" class="note-add" data-note-add data-scope="appt" data-appt="' +
      esc(d.id) + '">+ Add note</button> ' +
      '<button type="button" class="note-add" data-add-quote data-appt="' +
      esc(d.id) + '">Record consultation quote</button>';
    var clientNotes = (d.client_notes.length ? d.client_notes.map(function (n) {
      return noteBox(n, "client", d.id);
    }).join("") : '<p class="rail-empty">No client record notes.</p>') +
      '<button type="button" class="note-add" data-note-add data-scope="client" data-appt="' +
      esc(d.id) + '">+ Add note</button>';

    railBody.innerHTML =
      '<div class="rail-head"><div><div class="rail-time">' + esc(d.time_label) +
      '</div><div class="rail-date">' + esc(d.date_label) + "</div></div>" + pill(d) +
      '<button type="button" class="rail-close" id="railClose" aria-label="Close detail">✕</button></div>' +
      '<div class="rail-client"><div class="avatar-lg">' + esc(d.client_initials) + "</div>" +
      '<div class="rail-client-meta"><div class="rail-cname">' + esc(d.client_name) + "</div>" +
      (contact ? '<div class="rail-contact">' + contact + "</div>" : "") +
      '<div class="rail-meta">' + esc(d.client_visits) + " appointment" +
      (d.client_visits === 1 ? "" : "s") + " on file · SMS " + (d.client_sms ? "✓" : "—") +
      " · Email " + (d.client_email_opt ? "✓" : "—") + "</div></div></div>" +
      '<div class="rail-tabs" role="tablist">' +
      '<button type="button" class="rtab active" data-tab="appointment">Appointment</button>' +
      '<button type="button" class="rtab" data-tab="client">Client</button>' +
      '<button type="button" class="rtab" data-tab="history">History</button>' +
      '<button type="button" class="rtab" data-tab="notes">Notes</button></div>' +
      '<div class="rpanel" data-panel="appointment">' +
      '<div class="stack-head"><span>Service Stack</span><span class="stack-total">' +
      esc(d.stack_total_label) + "</span></div>" + stack +
      '<div class="drow"><span class="drow-k">Stylist</span><span class="drow-v">' +
      '<span class="avatar-sm">' + esc(d.stylist_initials) + "</span>" + esc(d.stylist_name) +
      (d.stylist_level ? " · " + esc(d.stylist_level) : "") + "</span></div>" +
      '<div class="drow"><span class="drow-k">Date &amp; Time</span><span class="drow-v">' +
      esc(d.date_label) + "<br>" + esc(d.time_label) + "</span></div>" +
      '<div class="drow"><span class="drow-k">Price</span><span class="drow-v">' +
      priceBtn(d.id, d.price, d.price_label, d.price_overridden) + "</span></div>" +
      '<div class="drow"><span class="drow-k">Status</span><span class="drow-v">' + pill(d) + "</span></div>" +
      '<div class="drow"><span class="drow-k">Location</span><span class="drow-v">' +
      esc(d.salon_name) + "</span></div></div>" +
      '<div class="rpanel hidden" data-panel="client">' +
      '<div class="drow"><span class="drow-k">Email</span><span class="drow-v">' + esc(d.client_email || "—") + "</span></div>" +
      '<div class="drow"><span class="drow-k">Phone</span><span class="drow-v">' + esc(d.client_phone || "—") + "</span></div>" +
      '<div class="drow"><span class="drow-k">SMS reminders</span><span class="drow-v">' + (d.client_sms ? "Opted in" : "Not opted in") + "</span></div>" +
      '<div class="drow"><span class="drow-k">Email reminders</span><span class="drow-v">' + (d.client_email_opt ? "Opted in" : "Not opted in") + "</span></div>" +
      '<div class="drow"><span class="drow-k">On file</span><span class="drow-v">' + esc(d.client_visits) +
      " appointment" + (d.client_visits === 1 ? "" : "s") + "</span></div></div>" +
      '<div class="rpanel hidden" data-panel="history" data-history-url="' +
      esc(d.history_url) + '" aria-live="polite"></div>' +
      '<div class="rpanel hidden" data-panel="notes">' +
      '<div class="notes-k">This appointment</div>' + apptNotes +
      '<div class="notes-k">Client record</div>' + clientNotes + "</div>" +
      ((d.toggles && d.toggles.length)
        ? '<div class="rail-toggles">' + d.toggles.map(function (t) {
            return '<div class="rtoggle-row"><span class="rtoggle-label">' +
              esc(t.label) + '</span><button type="button" class="tswitch t-' +
              esc(t.key) + (t.on ? " on" : "") + '" role="switch" aria-checked="' +
              (t.on ? "true" : "false") + '"' + (t.enabled ? "" : " disabled") +
              ' data-status-action="' + esc(t.target) + '" data-appt="' +
              esc(d.id) + '" aria-label="Toggle ' + esc(t.label.toLowerCase()) +
              '" title="' + (t.on
                ? esc(t.label) + ' is on — flip to undo'
                : 'Flip to mark ' + esc(t.label.toLowerCase())) +
              '"></button></div>';
          }).join("") + "</div>"
        : "") +
      ((d.actions && d.actions.length)
        ? '<div class="rail-actions">' + d.actions.map(function (a) {
            return '<button type="button" class="' +
              (a.primary ? "btn-grad grow" : "btn-ghost") +
              '" data-status-action="' + esc(a.status) + '" data-appt="' +
              esc(d.id) + '">' + esc(a.label) + "</button>";
          }).join("") + "</div>" +
          '<p class="rail-hint">Drag to move · Arrow keys nudge 5 min, ←/→ switch stylist · Ctrl+Z undoes a move.</p>'
        : "") +
      /* The till door (Mark, 2026-11-30; completed added
         2026-12-01): checkout is offered from booking on —
         after check-in, or anytime, prepay included — and
         completing a service OPENS the door wider, never
         closes it: complete is the stylist's "she's ready"
         signal, the guest is walking to the counter. The
         endpoint refuses a visit holding a no-show, and a
         visit a completed sale has already billed. */
      ((SETTLEABLE_STATUSES[d.status] && d.stack_price_label)
        ? '<div class="rail-till"><div class="stack-head"><span>Till</span></div>' +
          '<div class="rail-actions"><button type="button" class="btn-grad grow" data-checkout data-appt="' +
          esc(d.id) + '">Checkout · ' + esc(d.stack_price_label) + "</button></div></div>"
        : "");
    if (railEl) railEl.setAttribute("data-current", d.id);
  }

  /* The card, answered from the store first. A block born this
     session (or adopted from another desk) has no node payload
     yet — the payloads ride a fragment fetch. The store's doc
     already knows who, what, when and how much, so the card
     opens on exactly those facts, honestly labelled as the
     book's own word, and the node's full payload chains in
     behind it and takes over (history, notes, the record).
     Nothing the entry does not know is invented for the card:
     no visit count, no contact facts, no history. */
  var STATUS_LABELS_JS = {
    booked: "Booked", confirmed: "Confirmed", arrived: "Arrived",
    in_service: "In service", completed: "Completed",
    cancelled: "Cancelled", no_show: "No show",
  };

  /* The statuses whose visit can legally settle at the till:
     the checkout endpoint's own law. Completed is settleable
     (Mark, 2026-12-01): the service is done and the guest is
     at the counter — only a completed SALE closes a visit,
     and the endpoint refuses on that, not on the status. */
  var SETTLEABLE_STATUSES = {
    booked: true, confirmed: true, arrived: true, in_service: true,
    completed: true,
  };

  /* The till's class on a block, from the entry's sale state:
     an open sale greys the block (at checkout), a settled one
     greens it (finalized) — the color language's money half. */
  function saleClassOf(entry) {
    if (entry.sale_state === "open") return "st-checkout";
    if (entry.sale_state === "finalized") return "st-finalized";
    return "";
  }

  function initialsOf(name) {
    var parts = String(name || "").trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return "";
    var first = parts[0].charAt(0);
    var last = parts.length > 1 ? parts[parts.length - 1].charAt(0) : "";
    return (first + last).toUpperCase();
  }

  function durationLabelJs(mins) {
    var h = Math.floor(mins / 60), m = mins % 60;
    if (h && m) return h + "h " + m + "m";
    return h ? h + "h" : m + "m";
  }

  function renderRailProvisional(e) {
    if (!railBody || !e) return;
    var staff = null;
    (model.staff || []).forEach(function (s) {
      if (s.id === e.staff_id) staff = s;
    });
    var d = {
      status: e.status,
      status_label: STATUS_LABELS_JS[e.status] || e.status,
    };
    railBody.innerHTML =
      '<div class="rail-head"><div><div class="rail-time">' + esc(e.time_label) +
      '</div><div class="rail-date">' + esc(e.day || currentDate) + "</div></div>" + pill(d) +
      '<button type="button" class="rail-close" id="railClose" aria-label="Close detail">✕</button></div>' +
      '<div class="rail-client"><div class="avatar-lg">' + esc(initialsOf(e.client)) + "</div>" +
      '<div class="rail-client-meta"><div class="rail-cname">' + esc(e.client) + "</div>" +
      '<div class="rail-meta">From the book itself — the full card is chaining in from the node…</div></div></div>' +
      '<div class="rpanel" data-panel="appointment">' +
      '<div class="stack-head"><span>Service Stack</span><span class="stack-total">' +
      esc(e.price_label || "") + "</span></div>" +
      '<div class="stack-row current"><span class="stack-dot"></span>' +
      '<span class="stack-name">' + esc(e.service) + "</span>" +
      '<span class="stack-dur">' + esc(durationLabelJs(e.end_min - e.start_min)) + "</span>" +
      '<span class="stack-price">' + esc(e.price_label || "") + "</span></div>" +
      (staff
        ? '<div class="drow"><span class="drow-k">Stylist</span><span class="drow-v">' +
          '<span class="avatar-sm">' + esc(staff.initials) + "</span>" + esc(staff.name) +
          (staff.level ? " · " + esc(staff.level) : "") + "</span></div>"
        : "") +
      '<div class="drow"><span class="drow-k">Status</span><span class="drow-v">' +
      pill(d) + "</span></div></div>";
    if (railEl) railEl.setAttribute("data-current", e.id);
  }

  function choose(block, openSheet) {
    if (selected) selected.classList.remove("sel");
    selected = block;
    if (block) {
      block.classList.add("sel");
      var d = payloads[block.dataset.appt];
      if (d) {
        renderRail(d);
      } else {
        var entry = null;
        (modelDay() || []).forEach(function (e) {
          if (String(e.id) === String(block.dataset.appt)) entry = e;
        });
        if (entry) {
          renderRailProvisional(entry);
          refreshRailData(block.dataset.appt);
        }
      }
      if (openSheet && railEl && window.innerWidth <= 760) railEl.classList.add("open");
    }
  }

  /* ---- drag a visit to another chair or a new time ----
     Pointer-driven so mouse and touch behave the same. The tile
     lifts out of its column and follows the pointer; a ghost in
     the target column shows the snapped landing spot (5-minute
     increments, the visit's whole stack moving as one piece).
     On drop the move posts to the server and the day re-reads —
     the book never keeps a position the server did not save. */
  function bindDrag(onlyTile) {
    var tiles = onlyTile
      ? [onlyTile]
      : document.querySelectorAll(".db-column .appt-block");
    tiles.forEach(function (tile) {
      tile.addEventListener("pointerdown", function (event) {
        if (event.button !== undefined && event.button !== 0) return;
        if (event.target.closest(".b-resize")) return;
        /* From the first pixel: no native drag, no text
           selection, no page highlight following the gesture. */
        event.preventDefault();
        var grid = tile.closest(".gridwrap");
        var col = tile.closest(".db-column");
        var layout = tile.closest(".book-layout");
        if (!grid || !col || !layout) return;
        var startX = event.clientX, startY = event.clientY;
        var engaged = false, ghost = null;
        var tileRect = tile.getBoundingClientRect();
        var gridRect = grid.getBoundingClientRect();
        var grabDX = event.clientX - tileRect.left;
        var grabDY = event.clientY - tileRect.top;
        var winMin = 12 * 60, dayStartMin = 8 * 60;
        var startMin0 = parseInt(tile.dataset.startMin || "0", 10);
        var durMin = Math.max(5, Math.round(tileRect.height / gridRect.height * winMin));
        var originMember = col.dataset.member;
        var target = { member: originMember, startMin: startMin0 };
        var origTop = tile.style.top, origHeight = tile.style.height;

        function fmt(mins) {
          var h = Math.floor(mins / 60), m = mins % 60;
          var ap = h < 12 ? "AM" : "PM", h12 = h % 12 || 12;
          return m ? h12 + ":" + (m < 10 ? "0" : "") + m + " " + ap : h12 + " " + ap;
        }
        function engage() {
          engaged = true;
          /* The whole page locks selection for the gesture's
             life: nothing highlights, nothing reads as copied. */
          document.body.classList.add("os-dragging");
          tile.classList.add("dragging");
          tile.style.width = tileRect.width + "px";
          tile.style.height = tileRect.height + "px";
          tile.style.left = tileRect.left + "px";
          tile.style.top = tileRect.top + "px";
          document.body.appendChild(tile);
          ghost = document.createElement("div");
          ghost.className = "drop-ghost";
          ghost.innerHTML = '<span class="ghost-time"></span>';
          ghost.style.top = origTop;
          ghost.style.height = origHeight;
          col.appendChild(ghost);
          try { tile.setPointerCapture(event.pointerId); } catch (e) {}
        }
        function onMove(e) {
          if (!engaged) {
            if (Math.abs(e.clientX - startX) + Math.abs(e.clientY - startY) < 7) return;
            engage();
          }
          e.preventDefault();
          tile.style.left = (e.clientX - grabDX) + "px";
          tile.style.top = (e.clientY - grabDY) + "px";
          /* Column hit-testing is pure geometry — never
             elementFromPoint. Whatever layer sits at the pointer
             (an hour tick, the now-line, a sticky head, the ghost)
             cannot get in the way of finding the column under x. */
          var tcol = null;
          var allCols = grid.querySelectorAll(".db-column");
          for (var ci = 0; ci < allCols.length; ci++) {
            var cr = allCols[ci].getBoundingClientRect();
            if (e.clientX >= cr.left && e.clientX <= cr.right) {
              tcol = allCols[ci];
              break;
            }
          }
          if (tcol) {
            target.member = tcol.dataset.member;
            if (ghost.parentElement !== tcol) tcol.appendChild(ghost);
          }
          var mins = (e.clientY - grabDY - gridRect.top) / gridRect.height * winMin;
          var snapped = Math.round(mins / 5) * 5;
          snapped = Math.max(0, Math.min(snapped, winMin - durMin));
          target.startMin = snapped;
          ghost.style.top = (snapped / winMin * 100) + "%";
          ghost.querySelector(".ghost-time").textContent =
            fmt(dayStartMin + snapped) + " – " + fmt(dayStartMin + snapped + durMin) +
            (target.member !== originMember ? " · new stylist" : "");
          /* The flying card tells its own time, from the same
             snapped graph position, on every move: time is
             derived from the graph, so the card in the hand
             reads the hour it is hovering — never the hour it
             was recorded with when the booking was made. */
          var tileTime = tile.querySelector(".b-time");
          if (tileTime) {
            tileTime.textContent =
              fmt(dayStartMin + snapped) + " – " + fmt(dayStartMin + snapped + durMin);
          }
          /* Live stacking: the lanes make room DURING the drag,
             not after it — the column re-lanes around the tile's
             hover position on the next animation frame. */
          if (!filtersActive) {
            var previewStart = dayStartMin + target.startMin;
            if (!dragPreview || dragPreview.staff_id !== parseInt(target.member, 10) ||
                dragPreview.start_min !== previewStart) {
              dragPreview = {
                id: parseInt(tile.dataset.appt, 10),
                staff_id: parseInt(target.member, 10),
                start_min: previewStart,
              };
              if (!previewRaf) {
                previewRaf = true;
                requestAnimationFrame(function () {
                  previewRaf = false;
                  repaintDay();
                });
              }
            }
          }
        }
        function finish(commit) {
          tile.removeEventListener("pointermove", onMove);
          tile.removeEventListener("pointerup", onUp);
          tile.removeEventListener("pointercancel", onCancel);
          tile.removeEventListener("lostpointercapture", onCancel);
          document.body.classList.remove("os-dragging");
          if (!engaged) return;
          if (ghost) ghost.remove();
          dragPreview = null;
          var changed = target.member !== originMember || target.startMin !== startMin0;
          if (commit && changed && !filtersActive) {
            /* Optimistic: the model moves first and the grid
               repaints from it in this same frame; the write
               shadow-follows. The tile stays alive — repaint
               seats it in its new column. */
            var movedId = parseInt(tile.dataset.appt, 10);
            tile.classList.remove("dragging");
            if (applyMove(movedId, parseInt(target.member, 10), dayStartMin + target.startMin)) {
              queueShadow(movedId);
              return;
            }
          }
          /* The dragged element lives on <body> while it flies —
             on every non-optimistic path it must die here. A swap
             only replaces the layout; a body-level tile left
             behind is the stuck duplicate that haunted the first
             build. */
          tile.remove();
          if (commit && changed) {
            var tokenEl = layout.querySelector('input[name="csrfmiddlewaretoken"]');
            fetch(layout.dataset.move, {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": tokenEl ? tokenEl.value : "",
              },
              body: JSON.stringify({
                appointment_id: parseInt(tile.dataset.appt, 10),
                staff_member_id: parseInt(target.member, 10),
                start_minutes: dayStartMin + target.startMin,
              }),
            }).then(function () { refreshDay(); }).catch(function () { refreshDay(); });
          } else {
            /* Cancelled or unmoved: the preview lanes snap back
               from the model instantly; the re-read converges. */
            repaintDay();
            refreshDay();
          }
        }
        function onUp() { finish(true); }
        function onCancel() { finish(false); }
        tile.addEventListener("pointermove", onMove);
        tile.addEventListener("pointerup", onUp);
        tile.addEventListener("pointercancel", onCancel);
        tile.addEventListener("lostpointercapture", onCancel);
      });
    });
  }

  var resizePreview = null;
  var resizePending = new Set();

  function resizeEnd(start, end, minimum) {
    return Math.max(Math.ceil((start + minimum) / 5) * 5, Math.min(1440, Math.round(end / 5) * 5));
  }

  function paintResizeHandle(tile, start, end) {
    var handle = tile.querySelector(".b-resize");
    var duration = Number(tile.dataset.resizeMinimum) || 5;
    var enabled = Number.isFinite(start) && Number.isFinite(end) &&
      start >= 0 && start + duration <= 1440 && end > start && end <= 1440 &&
      /^[1-9]\d*$/.test(tile.dataset.appt);
    handle.hidden = !enabled;
    if (!enabled) return;
    handle.setAttribute("aria-valuemin", Math.min(end, resizeEnd(start, start, duration)));
    handle.setAttribute("aria-valuemax", "1440");
    handle.setAttribute("aria-valuenow", end);
    handle.setAttribute("aria-valuetext", fmtClock(end % 1440));
  }

  function paintResize(tile, start, end, span) {
    tile.style.height = Math.max((end - start) / span * 100, 4) + "%";
    var label = fmtClock(start % 1440) + " – " + fmtClock(end % 1440);
    tile.querySelector(".b-time").textContent = label;
    if (tile.dataset.resizeStart && tile.dataset.resizeEnd) {
      var aria = tile.getAttribute("aria-label");
      var title = tile.title;
      if (tile.dataset.resizeLabel) {
        if (aria) tile.setAttribute("aria-label", aria.replace(tile.dataset.resizeLabel, label));
        if (title) tile.title = title.replace(tile.dataset.resizeLabel, label);
      }
    }
    tile.dataset.resizeLabel = label;
    tile.querySelectorAll(".b-process[data-duration-min]").forEach(function (process) {
      var duration = end - start, offset = Number(process.dataset.offsetMin);
      process.style.top = Math.min(100, offset / duration * 100) + "%";
      process.style.height = Math.max(0, Math.min(Number(process.dataset.durationMin), duration - offset) / duration * 100) + "%";
    });
    paintResizeHandle(tile, start, end);
  }

  function bindResize(tile) {
    var handle = tile.querySelector(".b-resize");
    if (!handle) return;
    paintResizeHandle(tile, Number(tile.dataset.resizeStart), Number(tile.dataset.resizeEnd));
    handle.addEventListener("click", function (event) {
      event.stopPropagation();
    });

    function begin() {
      if (handle.hidden || resizePreview || resizePending.has(tile.dataset.appt)) return null;
      var grid = tile.closest(".gridwrap");
      var layout = tile.closest(".book-layout");
      if (!grid || !layout || !layout.dataset.resize) return null;
      var span = (Number(grid.dataset.endHour) - Number(grid.dataset.startHour)) * 60;
      var height = grid.getBoundingClientRect().height;
      if (span <= 0 || height <= 0) return null;
      return {
        id: Number(tile.dataset.appt), layout: layout, date: layout.dataset.date,
        start: Number(tile.dataset.resizeStart), before: Number(tile.dataset.resizeEnd),
        minimum: Number(tile.dataset.resizeMinimum) || 5,
        originalLabel: tile.querySelector(".b-time").textContent,
        span: span, minutesPerPixel: span / height,
      };
    }

    function preview(play, end) {
      resizePreview = { id: play.id, end_min: end };
      var entries = modelDay();
      if (!filtersActive && entries && entries.some(function (entry) { return entry.id === play.id; })) {
        repaintDay();
      } else {
        tile.dataset.resizeLabel = tile.dataset.resizeLabel || play.originalLabel;
        paintResize(tile, play.start, end, play.span);
      }
    }

    function commit(play, end) {
      resizePreview = null;
      if (end === play.before) return;
      var data = {
        date: play.date,
        end_minutes: end,
        expected_start_minutes: play.start,
        expected_end_minutes: play.before,
      };
      tile.dataset.resizeEnd = String(end);
      var entries = modelDay();
      var entry = entries && entries.find(function (item) { return item.id === play.id; });
      if (!filtersActive && entry && window.OpenSalonShadow && window.OpenSalonShadow.ready) {
        document.dispatchEvent(new CustomEvent("os:op", {
          detail: Object.assign({ kind: "resize", id: play.id }, data),
        }));
        repaintDay();
        document.addEventListener("os:drain", function () { refreshRailData(play.id); }, { once: true });
        return;
      }

      var key = String(play.id);
      resizePending.add(key);
      var token = play.layout.querySelector('input[name="csrfmiddlewaretoken"]');
      fetch(play.layout.dataset.resize, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": token ? token.value : "",
        },
        body: JSON.stringify(Object.assign({ appointment_id: play.id }, data)),
      }).then(function (response) {
        return response.json().then(function (result) {
          if (!response.ok || !result.ok) throw new Error(result.error || "Appointment resize did not save.");
          if (entry) entry.end_min = entry.resize_end_min = result.end_minutes;
          if (play.layout === layoutEl && !navigationDate) {
            tile.dataset.resizeEnd = String(result.end_minutes);
            if (!filtersActive && entry) repaintDay();
            else paintResize(tile, play.start, result.end_minutes, play.span);
            refreshRailData(key);
            scheduleStoreRefresh();
          }
        });
      }).catch(function (error) {
        tile.dataset.resizeEnd = String(play.before);
        if (play.layout === layoutEl && !navigationDate) {
          paintResize(tile, play.start, play.before, play.span);
          if (!filtersActive) repaintDay();
          showDbNotice(error.message || "Appointment resize did not save.");
          if (!filtersActive) refreshDay(key);
        }
      }).finally(function () {
        resizePending.delete(key);
      });
    }

    handle.addEventListener("pointerdown", function (event) {
      if (event.button !== 0) return;
      event.stopPropagation();
      var play = begin();
      if (!play) return;
      var pointerId = event.pointerId, initialY = event.clientY, end = play.before;
      handle.focus({ preventScroll: true });
      handle.setPointerCapture(pointerId);
      tile.classList.add("resizing");
      document.body.classList.add("os-dragging");
      if (packAbort) packAbort.abort();
      resizePreview = { id: play.id, end_min: end };

      function move(e) {
        if (e.pointerId !== pointerId) return;
        var next = resizeEnd(play.start, play.before + (e.clientY - initialY) * play.minutesPerPixel, play.minimum);
        if (next === end) return;
        end = next;
        preview(play, end);
      }

      function finish(e) {
        if (e.pointerId !== pointerId) return;
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", finish);
        handle.removeEventListener("pointercancel", finish);
        handle.removeEventListener("lostpointercapture", finish);
        tile.classList.remove("resizing");
        document.body.classList.remove("os-dragging");
        if (e.type === "pointerup" && end !== play.before) {
          commit(play, end);
        } else {
          preview(play, play.before);
          resizePreview = null;
        }
      }
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", finish);
      handle.addEventListener("pointercancel", finish);
      handle.addEventListener("lostpointercapture", finish);
    });

    handle.addEventListener("keydown", function (event) {
      var key = event.key;
      if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", " ", "Enter"].indexOf(key) === -1) return;
      event.stopPropagation();
      event.preventDefault();
      if (key === " " || key === "Enter") return;
      var play = begin();
      if (!play) return;
      var end = resizeEnd(play.start, key === "Home" ? play.start :
        key === "End" ? 1440 : play.before + (key === "ArrowUp" || key === "ArrowLeft" ? -5 : 5),
        play.minimum);
      if (end === play.before) return;
      if (packAbort) packAbort.abort();
      preview(play, end);
      commit(play, end);
    });
  }

  var pendingReselect = null;

  function refreshDay(keepId) {
    if (!currentDate || !fragmentBase) { window.location.reload(); return; }
    var date = currentDate;
    var originalLayout = layoutEl;
    delete hotCache[date];
    if (navigationDate) return;
    fetchFragment(date).then(function () {
      if (layoutEl !== originalLayout || navigationDate) return;
      pendingReselect = keepId || null;
      swapTo(date, false);
    }).catch(function () {
      if (layoutEl === originalLayout && !navigationDate) window.location.reload();
    });
  }

  function postStatus(apptId, status) {
    var layout = document.querySelector(".book-layout");
    if (!layout || !layout.dataset.status) return;
    if (window.OpenSalonShadow && window.OpenSalonShadow.ready) {
      /* Store first: the status flips in the embedded NEDB,
         the block and the switch repaint from it, the drain
         persists behind. Rail payloads re-read a beat later —
         a read, never a gate. */
      document.dispatchEvent(new CustomEvent("os:op", {
        detail: { kind: "status", id: parseInt(apptId, 10), status: status },
      }));
      repaintDay();
      var btn = railBody ? railBody.querySelector(
        '[data-status-action="' + status + '"][data-appt="' + apptId + '"]'
      ) : null;
      if (btn && btn.classList.contains("tswitch")) {
        btn.classList.toggle("on");
        btn.setAttribute(
          "aria-checked", btn.classList.contains("on") ? "true" : "false"
        );
      }
      /* The rail re-read waits for the drain's ack. Reading it
         now races the write: the fragment can land carrying the
         pre-write state and the card visibly un-flips the very
         toggle the desk just flipped. The ack is the first
         moment the server's word includes this play. */
      var onDrain = function () {
        document.removeEventListener("os:drain", onDrain);
        if (status === "arrived" && filtersActive) { window.location.reload(); return; }
        if (status === "arrived") pollPack();
        refreshRailData(apptId);
      };
      document.addEventListener("os:drain", onDrain);
      return;
    }
    var tokenEl = layout.querySelector('input[name="csrfmiddlewaretoken"]');
    fetch(layout.dataset.status, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": tokenEl ? tokenEl.value : "",
      },
      body: JSON.stringify({
        appointment_id: parseInt(apptId, 10),
        status: status,
      }),
    }).then(function () {
      if (status === "arrived" && filtersActive) { window.location.reload(); return; }
      /* The grid syncs in place from the pack; only the rail
         re-reads its payloads. No rebuild, no flicker. */
      pollPack();
      refreshRailData(apptId);
    }).catch(function () { refreshDay(apptId); });
  }

  /* ---- the card's editors: prices and notes ----
     Both write the way every play on this desk writes: store
     first when the embedded NEDB is live (journaled, queued,
     drained), the single-op endpoint when it is not. The card
     repaints from its payload at once; the server's re-read
     converges anything the local word got wrong. */

  function fmtPrice(v) {
    /* The server's label rule, mirrored: whole dollars whole. */
    if (v === "" || v == null || isNaN(parseFloat(v))) return "";
    var n = parseFloat(v);
    return n === Math.trunc(n) ? "$" + Math.trunc(n) : "$" + n.toFixed(2);
  }

  function renderRailKeepingTab(d) {
    var active = railBody
      ? railBody.querySelector(".rtab.active")
      : null;
    var tab = active ? active.dataset.tab : null;
    renderRail(d);
    if (tab && tab !== "appointment" && railBody) showRailTab(tab);
  }

  function showRailTab(tab) {
    railBody.querySelectorAll(".rtab").forEach(function (button) {
      button.classList.toggle("active", button.dataset.tab === tab);
    });
    railBody.querySelectorAll(".rpanel").forEach(function (panel) {
      panel.classList.toggle("hidden", panel.dataset.panel !== tab);
    });
    if (tab !== "history") return;
    var panel = railBody.querySelector('[data-panel="history"]');
    if (!panel || !panel.dataset.historyUrl || panel.dataset.historyState) return;
    panel.dataset.historyState = "loading";
    panel.textContent = "Loading appointment history…";
    fetch(panel.dataset.historyUrl)
      .then(function (response) {
        if (!response.ok) throw new Error("History request failed");
        return response.text();
      })
      .then(function (html) {
        panel.innerHTML = html;
        panel.dataset.historyState = "loaded";
      })
      .catch(function () {
        panel.textContent = "Appointment history couldn’t load. Select History to retry.";
        delete panel.dataset.historyState;
      });
  }

  function currentPayload() {
    return railEl ? payloads[railEl.getAttribute("data-current")] : null;
  }

  function postPrice(apptId, value) {
    var layout = document.querySelector(".book-layout");
    if (!layout) return;
    if (window.OpenSalonShadow && window.OpenSalonShadow.ready) {
      document.dispatchEvent(new CustomEvent("os:op", {
        detail: { kind: "price", id: parseInt(apptId, 10), price: value },
      }));
      return;
    }
    if (!layout.dataset.price) return;
    var tokenEl = layout.querySelector('input[name="csrfmiddlewaretoken"]');
    fetch(layout.dataset.price, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": tokenEl ? tokenEl.value : "",
      },
      body: JSON.stringify({ appointment_id: parseInt(apptId, 10), price: value }),
    }).then(function () {
      refreshRailData(apptId);
      pollPack();
    }).catch(function () { refreshRailData(apptId); });
  }

  function commitPrice(apptId, value) {
    var d = currentPayload();
    if (d) {
      var label = fmtPrice(value);
      d.stack.forEach(function (item) {
        if (String(item.id) === String(apptId)) {
          item.price = value;
          item.price_label = label;
          item.price_overridden = value !== "";
        }
      });
      if (String(d.id) === String(apptId)) {
        d.price = value;
        d.price_label = label;
        d.price_overridden = value !== "";
      }
      if (d.stack.every(function (i) { return i.price !== ""; })) {
        var total = d.stack.reduce(function (sum, i) {
          return sum + parseFloat(i.price || 0);
        }, 0);
        d.stack_price_label = fmtPrice(String(total));
      }
      renderRailKeepingTab(d);
    }
    postPrice(apptId, value);
  }

  function openPriceEditor(btn) {
    if (btn.dataset.editing) return;
    btn.dataset.editing = "1";
    var wrap = document.createElement("span");
    wrap.className = "price-editor";
    wrap.innerHTML =
      '<input class="price-input" type="text" inputmode="decimal" ' +
      'aria-label="Price" value="' + esc(btn.dataset.price || "") + '">' +
      '<span class="price-hint">Enter saves · empty clears to the book price</span>';
    btn.replaceWith(wrap);
    var input = wrap.querySelector(".price-input");
    input.focus();
    input.select();
    input.addEventListener("keydown", function (event) {
      if (event.key === "Enter") {
        event.preventDefault();
        commitPrice(btn.dataset.appt, input.value.trim());
      } else if (event.key === "Escape") {
        var d = currentPayload();
        if (d) renderRailKeepingTab(d);
      }
    });
    input.addEventListener("blur", function () {
      /* Blur commits — unless Escape already restored the card. */
      if (document.body.contains(wrap)) {
        commitPrice(btn.dataset.appt, input.value.trim());
      }
    });
  }

  function postNote(apptId, scope, noteId, body) {
    var layout = document.querySelector(".book-layout");
    if (!layout) return;
    if (window.OpenSalonShadow && window.OpenSalonShadow.ready) {
      document.dispatchEvent(new CustomEvent("os:op", {
        detail: {
          kind: "note", id: parseInt(apptId, 10), scope: scope,
          note_id: noteId, body: body,
        },
      }));
      /* The card re-reads once this drain acks — the note's
         real id and ordering are the server's word. */
      var onDrain = function () {
        document.removeEventListener("os:drain", onDrain);
        refreshRailData(apptId);
      };
      document.addEventListener("os:drain", onDrain);
      return;
    }
    if (!layout.dataset.note) return;
    var tokenEl = layout.querySelector('input[name="csrfmiddlewaretoken"]');
    fetch(layout.dataset.note, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": tokenEl ? tokenEl.value : "",
      },
      body: JSON.stringify({
        appointment_id: parseInt(apptId, 10), scope: scope,
        note_id: noteId, body: body,
      }),
    }).then(function () { refreshRailData(apptId); })
      .catch(function () { refreshRailData(apptId); });
  }

  function commitNote(scope, noteId, body, apptId) {
    var d = currentPayload();
    if (d) {
      var list = scope === "appt" ? d.appt_notes : d.client_notes;
      if (noteId != null) {
        list.forEach(function (n) {
          if (String(n.id) === String(noteId)) n.body = body;
        });
      } else {
        list.unshift({ id: 0, body: body });
      }
      renderRailKeepingTab(d);
    }
    postNote(apptId, scope, noteId, body);
  }

  function openNoteEditor(anchor, scope, noteId, apptId, currentBody) {
    if (railBody.querySelector(".note-editor")) return;
    var wrap = document.createElement("div");
    wrap.className = "note-editor";
    wrap.innerHTML =
      '<textarea class="note-input" rows="3" aria-label="Note">' +
      esc(currentBody || "") + "</textarea>" +
      '<div class="note-tools">' +
      '<button type="button" class="btn-grad" data-note-save>Save note</button>' +
      '<button type="button" class="btn-ghost" data-note-cancel>Cancel</button></div>';
    wrap.dataset.scope = scope;
    wrap.dataset.appt = apptId;
    if (noteId != null) wrap.dataset.noteId = noteId;
    anchor.closest(".note-box, .rpanel").appendChild(wrap);
    var input = wrap.querySelector(".note-input");
    if (anchor.hasAttribute("data-add-quote") ||
        (scope === "appt" && currentBody && currentBody.startsWith(quotePrefix))) {
      if (currentBody) input.value = currentBody.slice(quotePrefix.length);
      wrap.dataset.quote = "true";
      input.setAttribute("aria-label", "Consultation quote");
      input.placeholder = "Enter the quoted range or the change the guest approved.";
      wrap.querySelector("[data-note-save]").textContent = "Save quote";
    }
    input.focus();
  }

  /* Bind everything that lives inside the day-book layout. Runs
     on first load and again after every hot-range swap, because a
     swap replaces the layout node wholesale. */
  function bindBlock(block) {
    /* The card answers to deliberate acts only — a click, or
       Enter/Space on a focused block. Hover never opens it:
       the desk points at appointments all day without meaning
       to summon their cards. */
    block.addEventListener("click", function () { choose(block, true); });
    block.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        choose(block, true);
      }
    });
    bindResize(block);
  }

  /* Empty space is operable space (the roster book's gesture,
     brought to the day book): press on a column's empty span,
     drag to mark the span, and on release a small chooser asks
     what the span is — a new appointment (the booking sheet
     opens for that stylist at that time) or a break (blocked
     off, paid or unpaid, drawn on the book at once). Blocks and
     breaks keep their own gestures; this handler ignores them. */
  function bindColumn(col) {
    if (col.dataset.osBound) return;
    col.dataset.osBound = "1";
    col.addEventListener("pointerdown", function (ev) {
      if (ev.button !== 0 && ev.pointerType === "mouse") return;
      if (ev.target.closest(".appt-block, .break-block, button, a, input, select")) return;
      var wrap = col.closest(".gridwrap");
      if (!wrap) return;
      var startHour = parseInt(wrap.dataset.startHour || "8", 10);
      var endHour = parseInt(wrap.dataset.endHour || "20", 10);
      var span = (endHour - startHour) * 60;
      function minutes(clientY) {
        var r = col.getBoundingClientRect();
        var raw = startHour * 60 + ((clientY - r.top) / r.height) * span;
        return Math.max(
          startHour * 60,
          Math.min(startHour * 60 + span, Math.round(raw / 15) * 15)
        );
      }
      function hhmm(mins) {
        return String(Math.floor(mins / 60)).padStart(2, "0") + ":" +
          String(mins % 60).padStart(2, "0");
      }
      ev.preventDefault();
      var startMin = minutes(ev.clientY);
      var cur = startMin;
      var ghost = document.createElement("div");
      ghost.className = "db-ghost";
      col.appendChild(ghost);
      var lastA = startMin, lastB = startMin;
      function draw() {
        var a = Math.min(startMin, cur), b = Math.max(startMin, cur);
        lastA = a; lastB = b;
        ghost.style.top = ((a - startHour * 60) / span * 100) + "%";
        ghost.style.height = Math.max((b - a) / span * 100, 2) + "%";
        return a;
      }
      draw();
      function move(e2) { cur = minutes(e2.clientY); draw(); }
      function up(e2) {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        var at = draw();
        var spanMin = Math.max(lastB - lastA, 15);
        ghost.remove();
        openSlotPop({
          member: col.dataset.member,
          name: memberNameFor(col),
          date: currentDate,
          time: hhmm(at),
          minutes: spanMin,
          x: e2 && e2.clientX ? e2.clientX : 0,
          y: e2 && e2.clientY ? e2.clientY : 0,
        }, col);
      }
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
  }

  function memberNameFor(col) {
    var wrap = col.closest(".gridwrap");
    var section = wrap ? wrap.parentElement : null;
    if (!section) return "";
    var heads = section.querySelectorAll(".colhead .cname");
    var cols = wrap.querySelectorAll(".db-column");
    var idx = Array.prototype.indexOf.call(cols, col);
    return heads[idx] ? heads[idx].textContent.trim() : "";
  }

  /* ---- the open-slot popover and breaks ----
     One card, three faces: the chooser (appointment or break),
     the break form (length chips + the paid toggle), and a
     placed break's facts with its way out. It lives in the day
     fragment, so every lookup goes by id at call time and the
     wiring binds once per element. */
  var slotCtx = null;
  /* When the popover was born. It opens on pointerup, and the
     press that opened it still has its trailing click to fire —
     the outside-click closer must not eat the popover's own
     opening gesture, or the desk sees the card for zero frames
     and concludes the press did nothing. */
  var slotPopBornAt = 0;

  function slotPopEl() { return document.getElementById("slotPop"); }

  function fmtMin(mins) {
    var h = Math.floor(mins / 60), m = mins % 60;
    var ap = h >= 12 ? "PM" : "AM";
    var hh = h % 12 === 0 ? 12 : h % 12;
    return m ? hh + ":" + String(m).padStart(2, "0") + " " + ap : hh + " " + ap;
  }

  function slotPopShow(el, face) {
    el.querySelector("#slotPopChoices").classList.toggle("hidden", face !== "choose");
    el.querySelector("#slotPopForm").classList.toggle("hidden", face !== "break");
    el.querySelector("#slotPopInfo").classList.toggle("hidden", face !== "info");
  }

  function placeSlotPop(el, x, y) {
    el.classList.remove("hidden");
    var w = el.offsetWidth, h = el.offsetHeight;
    el.style.left = Math.max(8, Math.min(x, window.innerWidth - w - 8)) + "px";
    el.style.top = Math.max(8, Math.min(y, window.innerHeight - h - 8)) + "px";
  }

  function closeSlotPop() {
    var el = slotPopEl();
    if (el) el.classList.add("hidden");
    slotCtx = null;
  }

  function openSlotPop(ctx, anchorEl) {
    var el = slotPopEl();
    if (!el) {
      /* No popover on this page: the press means a booking. */
      if (typeof window.osOpenBooking === "function") {
        window.osOpenBooking({ member: ctx.member, date: ctx.date, time: ctx.time });
      }
      return;
    }
    bindSlotPop(el);
    slotCtx = ctx;
    el.querySelector("#slotPopTitle").textContent =
      (ctx.name ? ctx.name + " · " : "") + fmtMin(
        parseInt(ctx.time.split(":")[0], 10) * 60 + parseInt(ctx.time.split(":")[1], 10)
      );
    var err = el.querySelector("#slotPopErr");
    err.classList.add("hidden"); err.textContent = "";
    /* The dragged span picks the nearest length chip. */
    var chips = [15, 30, 45, 60, 90, 120];
    var pick = chips.reduce(function (best, c) {
      return Math.abs(c - ctx.minutes) < Math.abs(best - ctx.minutes) ? c : best;
    }, 30);
    slotCtx.minutes = pick;
    el.querySelectorAll("#slotPopChips button").forEach(function (b) {
      b.classList.toggle("on", parseInt(b.dataset.min, 10) === pick);
    });
    el.querySelectorAll("#slotPopPaid button").forEach(function (b) {
      b.classList.toggle("on", b.dataset.paid === "0");
    });
    slotCtx.paid = false;
    slotPopShow(el, "choose");
    placeSlotPop(el, ctx.x, ctx.y);
    slotPopBornAt = performance.now();
    if (anchorEl) slotCtx.anchor = anchorEl;
  }

  function openBreakInfo(blockEl, x, y) {
    var el = slotPopEl();
    if (!el) return;
    bindSlotPop(el);
    var label = blockEl.querySelector(".break-label");
    var time = blockEl.querySelector(".break-time");
    slotCtx = { breakId: blockEl.dataset.break, blockEl: blockEl };
    el.querySelector("#slotPopTitle").textContent =
      (label ? label.textContent : "Break");
    el.querySelector("#slotPopFact").textContent =
      (time ? time.textContent : "") + " — tap Remove to give the time back to the book.";
    slotPopShow(el, "info");
    placeSlotPop(el, x, y);
    slotPopBornAt = performance.now();
  }

  function paintBreak(b) {
    var col = document.querySelector(
      '.db-column[data-member="' + b.staff_id + '"]'
    );
    if (!col) return;
    var wrap = col.closest(".gridwrap");
    var startHour = parseInt(wrap.dataset.startHour || "8", 10);
    var endHour = parseInt(wrap.dataset.endHour || "20", 10);
    var span = (endHour - startHour) * 60;
    var div = document.createElement("div");
    div.className = "break-block" + (b.paid ? " paid" : "");
    div.dataset.break = b.id;
    div.setAttribute("role", "button");
    div.style.top = ((b.start_min - startHour * 60) / span * 100) + "%";
    div.style.height = Math.max(b.minutes / span * 100, 4) + "%";
    div.title = b.label + " · " + b.time_label + " — tap to remove";
    var l = document.createElement("span");
    l.className = "break-label"; l.textContent = b.label;
    var t = document.createElement("span");
    t.className = "break-time"; t.textContent = b.time_label;
    div.appendChild(l); div.appendChild(t);
    col.appendChild(div);
  }

  function bindSlotPop(el) {
    if (el.dataset.osBound) return;
    el.dataset.osBound = "1";
    var layout = document.querySelector(".book-layout");
    function csrf() {
      var t = layout ? layout.querySelector('input[name="csrfmiddlewaretoken"]') : null;
      return t ? t.value : "";
    }
    el.querySelector("#slotPopClose").addEventListener("click", closeSlotPop);
    el.querySelector("#slotPopBack").addEventListener("click", function () {
      slotPopShow(el, "choose");
    });
    el.querySelector("#slotPopKeep").addEventListener("click", closeSlotPop);
    el.querySelector("#slotPopAppt").addEventListener("click", function () {
      var ctx = slotCtx;
      closeSlotPop();
      if (ctx && typeof window.osOpenBooking === "function") {
        window.osOpenBooking({ member: ctx.member, date: ctx.date, time: ctx.time });
      }
    });
    el.querySelector("#slotPopBreak").addEventListener("click", function () {
      slotPopShow(el, "break");
    });
    el.querySelectorAll("#slotPopChips button").forEach(function (b) {
      b.addEventListener("click", function () {
        el.querySelectorAll("#slotPopChips button").forEach(function (o) {
          o.classList.toggle("on", o === b);
        });
        if (slotCtx) slotCtx.minutes = parseInt(b.dataset.min, 10);
      });
    });
    el.querySelectorAll("#slotPopPaid button").forEach(function (b) {
      b.addEventListener("click", function () {
        el.querySelectorAll("#slotPopPaid button").forEach(function (o) {
          o.classList.toggle("on", o === b);
        });
        if (slotCtx) slotCtx.paid = b.dataset.paid === "1";
      });
    });
    el.querySelector("#slotPopAdd").addEventListener("click", function () {
      if (!slotCtx || !layout || !layout.dataset.break) return;
      var err = el.querySelector("#slotPopErr");
      fetch(layout.dataset.break, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
        body: JSON.stringify({
          staff_member_id: parseInt(slotCtx.member, 10),
          date: slotCtx.date,
          time: slotCtx.time,
          minutes: slotCtx.minutes,
          paid: !!slotCtx.paid,
        }),
      }).then(function (r) { return r.json(); }).then(function (data) {
        if (data && data.ok) {
          paintBreak(data.break);
          closeSlotPop();
          scheduleStoreRefresh();
        } else {
          err.textContent = (data && data.error) || "That break did not save.";
          err.classList.remove("hidden");
        }
      }).catch(function () {
        err.textContent = "That break did not save.";
        err.classList.remove("hidden");
      });
    });
    el.querySelector("#slotPopRemove").addEventListener("click", function () {
      if (!slotCtx || !slotCtx.breakId || !layout || !layout.dataset.breakRemove) return;
      fetch(layout.dataset.breakRemove, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
        body: JSON.stringify({ break_id: parseInt(slotCtx.breakId, 10) }),
      }).then(function (r) { return r.json(); }).then(function (data) {
        if (data && data.ok) {
          if (slotCtx.blockEl) slotCtx.blockEl.remove();
          closeSlotPop();
          scheduleStoreRefresh();
        }
      }).catch(function () { closeSlotPop(); });
    });
  }

  document.addEventListener("click", function (e) {
    var bb = e.target.closest ? e.target.closest(".break-block") : null;
    if (bb) { openBreakInfo(bb, e.clientX, e.clientY); return; }
    var el = slotPopEl();
    if (el && !el.classList.contains("hidden") && !e.target.closest("#slotPop")) {
      /* The opening press's own trailing click lands a few
         milliseconds after pointerup — inside the guard window
         it is the gesture that BORNED the card, not a dismissal. */
      if (performance.now() - slotPopBornAt < 400) return;
      closeSlotPop();
    }
  });

  function bindBook() {
    sweepStrays();
    var shadowEl = document.getElementById("shadowState");
    if (shadowEl) {
      shadowEl.textContent =
        document.body.dataset.shadow === "live" ? "· Shadow journal live" : "";
    }
    railEl = document.getElementById("detailRail");
    railBody = document.getElementById("railBody");
    payloads = {};
    var dataEl = document.getElementById("rail-data");
    if (dataEl) {
      try { payloads = JSON.parse(dataEl.textContent); } catch (e) { payloads = {}; }
    }
    selected = null;

    document.querySelectorAll(".appt-block, .acard").forEach(bindBlock);
    document.querySelectorAll(".db-column").forEach(bindColumn);

    bindDrag();

    // Mark the server-rendered default appointment as selected.
    if (railEl && railEl.getAttribute("data-current")) {
      var first = document.querySelector(
        '.appt-block[data-appt="' + railEl.getAttribute("data-current") + '"]'
      );
      if (first) { selected = first; first.classList.add("sel"); }
    }

    // After a write (a drag, a status change) the day re-reads;
    // keep the appointment the desk was working on selected.
    if (pendingReselect) {
      var keepId = pendingReselect;
      pendingReselect = null;
      var keep = document.querySelector(
        '.appt-block[data-appt="' + keepId + '"], .acard[data-appt="' + keepId + '"]'
      );
      if (keep && payloads[keepId]) choose(keep, false);
    }

    if (railBody) {
      railBody.addEventListener("click", function (event) {
        var priceBtnEl = event.target.closest("[data-price-edit]");
        if (priceBtnEl) { openPriceEditor(priceBtnEl); return; }
        var noteEdit = event.target.closest("[data-note-edit]");
        if (noteEdit) {
          var box = noteEdit.closest(".note-box");
          openNoteEditor(
            noteEdit, noteEdit.dataset.scope,
            noteEdit.dataset.noteId, noteEdit.dataset.appt,
            box ? box.querySelector(".note-body").textContent : ""
          );
          return;
        }
        var quoteAdd = event.target.closest("[data-add-quote]");
        if (quoteAdd) {
          openNoteEditor(quoteAdd, "appt", null, quoteAdd.dataset.appt, "");
          return;
        }
        var noteAdd = event.target.closest("[data-note-add]");
        if (noteAdd) {
          openNoteEditor(noteAdd, noteAdd.dataset.scope, null, noteAdd.dataset.appt, "");
          return;
        }
        var noteSave = event.target.closest("[data-note-save]");
        if (noteSave) {
          var editor = noteSave.closest(".note-editor");
          var body = editor.querySelector(".note-input").value.trim();
          if (!body) { editor.querySelector(".note-input").focus(); return; }
          commitNote(
            editor.dataset.scope,
            editor.dataset.noteId ? parseInt(editor.dataset.noteId, 10) : null,
            editor.dataset.quote ? quotePrefix + body : body, editor.dataset.appt
          );
          return;
        }
        if (event.target.closest("[data-note-cancel]")) {
          var d = currentPayload();
          if (d) renderRailKeepingTab(d);
          return;
        }
        /* Only the Till's own button may open checkout — a bare
           [data-checkout] match once climbed from any rail click
           (the check-in toggle included) to the page layout,
           which carried the checkout endpoint under a lookalike
           attribute, and launched the modal with no appointment
           named. The endpoint now lives under data-checkout-url
           and this match names the button itself. */
        var coBtn = event.target.closest("button[data-checkout]");
        if (coBtn) {
          openCheckout(parseInt(coBtn.dataset.appt, 10));
          return;
        }
        var actionBtn = event.target.closest("[data-status-action]");
        if (actionBtn) {
          postStatus(actionBtn.dataset.appt, actionBtn.dataset.statusAction);
          return;
        }
        var tab = event.target.closest(".rtab");
        if (tab) {
          showRailTab(tab.dataset.tab);
          return;
        }
        if (event.target.closest("#railClose") && railEl) {
          railEl.classList.remove("open");
        }
      });
    }

    /* ---- team chips jump to a column (phone-first) ---- */
    var scroller = document.getElementById("bookscroll");
    document.querySelectorAll(".fchip").forEach(function (chip) {
      chip.addEventListener("click", function () {
        var col = document.getElementById("col-" + chip.dataset.col);
        if (!scroller || !col) return;
        var gutter = document.querySelector(".db-gutter");
        var offset = gutter ? gutter.offsetWidth : 0;
        var target = col.getBoundingClientRect().left -
          scroller.getBoundingClientRect().left + scroller.scrollLeft - offset;
        scroller.scrollTo({ left: Math.max(0, target), behavior: "smooth" });
      });
    });

    /* ---- filter selects apply immediately ---- */
    document.querySelectorAll(".filters select[name]").forEach(function (sel) {
      sel.addEventListener("change", function () { sel.form.submit(); });
    });
  }

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    var checkout = document.getElementById("checkoutModal");
    if (checkout && !checkout.classList.contains("hidden")) {
      event.preventDefault();
      closeCheckout();
    } else if (railEl) railEl.classList.remove("open");
  });

  /* ================= the hot range ================= */
  var layoutEl = document.querySelector(".book-layout");
  var filtersActive = /[?&](cat|status)=[^&]/.test(window.location.search);
  var hotCache = {};
  var currentDate = layoutEl ? layoutEl.dataset.date : null;
  var fragmentBase = null;
  var navigationDate = null;
  var navigationTicket = 0;
  var navigationAbort = null;

  function fetchFragment(iso, signal) {
    return fetch(fragmentBase + "?date=" + iso, {
      headers: { "X-Requested-With": "XMLHttpRequest" },
      signal: signal,
    }).then(function (r) {
      if (!r.ok) throw new Error("fragment " + r.status);
      return r.text();
    }).then(function (html) {
      hotCache[iso] = html;
      return html;
    });
  }

  function sweepStrays() {
    /* A dragged tile rides on <body> while it flies; if anything
       interrupted a drag, its tile can outlive the layout it came
       from. Any body-level appointment block is an orphan. */
    document.querySelectorAll("body > .appt-block").forEach(function (el) {
      el.remove();
    });
  }

  function swapTo(iso, push) {
    var html = hotCache[iso];
    if (!html || !layoutEl) { window.location.href = "?date=" + iso; return; }
    sweepStrays();
    var wrap = document.createElement("div");
    wrap.innerHTML = html;
    var fresh = wrap.querySelector(".book-layout");
    if (!fresh) { window.location.href = "?date=" + iso; return; }
    if (currentDate !== iso && packAbort) packAbort.abort();
    fresh.classList.add("synced");
    layoutEl.replaceWith(fresh);
    layoutEl = fresh;
    currentDate = iso;
    bindBook();
    pollPack();
    var title = fresh.querySelector(".day-title");
    var sub = fresh.querySelector(".day-sub");
    if (title && sub) {
      document.title = "Daybook — " + title.textContent.trim() + ", " +
        sub.textContent.trim() + " · OpenSalon";
    }
    if (push) history.pushState({ date: iso }, "", "?date=" + iso);
  }

  function goTo(iso, push) {
    if (iso === navigationDate) return;
    var ticket = ++navigationTicket;
    if (navigationAbort) navigationAbort.abort();
    navigationAbort = null;
    navigationDate = null;
    if (iso === currentDate) return;
    if (hotCache[iso]) { swapTo(iso, push); return; }
    navigationDate = iso;
    navigationAbort = new AbortController();
    fetchFragment(iso, navigationAbort.signal).then(function () {
      if (ticket !== navigationTicket) return;
      navigationAbort = null;
      navigationDate = null;
      swapTo(iso, push);
    }).catch(function () {
      if (ticket !== navigationTicket) return;
      navigationAbort = null;
      navigationDate = null;
      window.location.href = "?date=" + iso;
    });
  }

  if (layoutEl && layoutEl.dataset.date && layoutEl.dataset.fragment && !filtersActive) {
    fragmentBase = layoutEl.dataset.fragment;
    hotCache[currentDate] = layoutEl.outerHTML;
    history.replaceState({ date: currentDate }, "", window.location.href);

    document.addEventListener("click", function (event) {
      var a = event.target.closest('a[href*="?date="]');
      if (!a || !layoutEl.contains(a) || a.closest("[data-till-pending]")) return;
      var m = /date=(\d{4}-\d{2}-\d{2})/.exec(a.getAttribute("href") || "");
      if (!m) return;
      event.preventDefault();
      goTo(m[1], true);
    });

    window.addEventListener("popstate", function () {
      var m = /date=(\d{4}-\d{2}-\d{2})/.exec(window.location.search);
      var iso = m ? m[1] : currentDate;
      if (iso) goTo(iso, false);
    });

  }

  /* ---- the live model + store-first repaint ----
     The week as the client's own model, hydrated ONCE by the
     pack (HTTP is the recovery asset: page load, other desks'
     writes arriving on the poll, ribbon hygiene). From then on
     the embedded NEDB is the state machine: a gesture records
     its play in the store first, the store's doc syncs this
     model (os:record), and the repaint reads that truth in the
     same frame — lanes resize the instant a block crosses
     columns. Persistence drains behind on its own schedule and
     never gates the hand. The legacy single-POST path survives
     only for a tab whose store never woke. If the model cannot
     answer (filtered view, day not packed), the gesture falls
     back to the plain server path. */
  var model = { days: {}, staff: [], anchor: null, anchorDate: "" };
  var filtersActive = /[?&](cat|status)=[^&]/.test(window.location.search);
  var dragPreview = null;
  var previewRaf = false;
  var lastAgendaSig = "";

  /* ---- live floor: the changed-block seam ----
     The day book refreshes live without a reload: the poll
     (below) re-fetches the day's pack, and the blocks that
     changed are applied to the DOM in place — added blocks
     are built, moved or edited blocks are repainted, vanished
     blocks are removed; the layout itself is never torn down.
     diffDayEntries is the pure heart of that apply step: it
     classifies one day's entries against the previous snapshot
     into added / updated / removed, touching no DOM and no
     model, so the classification can be unit-tested on its
     own. The poll snapshots the day before buildModel runs,
     diffs after, and hands the result to syncFromModel via
     pollChange (syncFromModel's pinned no-arg shape stands). */
  var LIVE_FLOOR_POLL_MS = 25000;
  var LIVE_FLOOR_FIELDS = ["staff_id", "start_min", "end_min", "status",
    "cat", "client", "service", "price_label", "amount", "is_new"];
  var pollChange = null;

  function diffDayEntries(prevEntries, nextEntries) {
    var prev = {}, seen = {}, added = [], updated = [], removed = [];
    (prevEntries || []).forEach(function (e) { prev[e.id] = e; });
    (nextEntries || []).forEach(function (e) {
      seen[e.id] = true;
      var before = prev[e.id];
      if (!before) { added.push(e); return; }
      for (var i = 0; i < LIVE_FLOOR_FIELDS.length; i++) {
        if (before[LIVE_FLOOR_FIELDS[i]] !== e[LIVE_FLOOR_FIELDS[i]]) {
          updated.push(e);
          return;
        }
      }
    });
    (prevEntries || []).forEach(function (e) {
      if (!seen[e.id]) removed.push(e.id);
    });
    return { added: added, updated: updated, removed: removed };
  }

  /* Entries are mutated in place by the store's record events,
     so a snapshot the diff can trust must copy each entry
     before the model is touched. */
  function snapshotDayEntries(entries) {
    return (entries || []).map(function (e) {
      return Object.assign({}, e);
    });
  }

  window.OpenSalonLiveFloor = {
    diffDayEntries: diffDayEntries,
    snapshotDayEntries: snapshotDayEntries,
    pollMs: LIVE_FLOOR_POLL_MS,
  };

  function buildModel(pack, forDate) {
    if (pack && pack.days) {
      var storeLive = window.OpenSalonShadow && window.OpenSalonShadow.ready;
      model = {
        /* The chain, on reads: when the store is live the
           node's answer does NOT become the model — it
           reconciles into the store (os:adopt), and the model
           follows the store's word doc by doc via os:record /
           os:vanish. The model keeps its store-fed days; only
           the pack's metadata (staff, the anchor day's ribbon
           facts) is taken directly. A tab whose store never
           woke keeps the direct path, as it always has. */
        days: storeLive ? model.days : pack.days,
        staff: pack.staff || [],
        anchor: pack.anchor || null,
        anchorDate: pack.anchor ? (forDate || currentDate) : "",
      };
      if (storeLive) {
        document.dispatchEvent(
          new CustomEvent("os:adopt", { detail: { days: pack.days } })
        );
      } else {
        /* Feed the shadow store (embedded NEDB) the same pack. */
        document.dispatchEvent(new CustomEvent("os:pack", { detail: pack }));
      }
    }
  }
  function modelDay() {
    return (model.days && model.days[currentDate]) || null;
  }
  function fmtClock(mins) {
    var h = Math.floor(mins / 60), m = mins % 60;
    var ap = h < 12 ? "AM" : "PM", h12 = h % 12 || 12;
    return m ? h12 + ":" + (m < 10 ? "0" : "") + m + " " + ap : h12 + " " + ap;
  }

  function lanesFor(entries) {
    var sorted = entries.slice().sort(function (a, b) {
      return a.start_min - b.start_min || a.id - b.id;
    });
    var result = {}, clusters = [], current = [], currentEnd = null;
    sorted.forEach(function (e) {
      if (current.length && e.start_min >= currentEnd) {
        clusters.push(current); current = []; currentEnd = null;
      }
      current.push(e);
      currentEnd = Math.max(currentEnd === null ? e.end_min : currentEnd, e.end_min);
    });
    if (current.length) clusters.push(current);
    clusters.forEach(function (cluster) {
      var laneEnds = [];
      cluster.forEach(function (e) {
        var lane = -1;
        for (var i = 0; i < laneEnds.length; i++) {
          if (e.start_min >= laneEnds[i]) { laneEnds[i] = e.end_min; lane = i; break; }
        }
        if (lane === -1) { laneEnds.push(e.end_min); lane = laneEnds.length - 1; }
        e._lane = lane;
      });
      var lanes = laneEnds.length, width = 100 / lanes;
      cluster.forEach(function (e) {
        var probes = [e.start_min];
        cluster.forEach(function (b) {
          if (e.start_min < b.start_min && b.start_min < e.end_min) probes.push(b.start_min);
        });
        var overlap = 0;
        probes.forEach(function (t) {
          var n = 0;
          cluster.forEach(function (b) { if (b.start_min <= t && t < b.end_min) n++; });
          overlap = Math.max(overlap, n);
        });
        result[e.id] = {
          left: Math.round(e._lane * width * 100) / 100,
          width: Math.round(width * 100) / 100,
          overlap: overlap,
        };
      });
    });
    return result;
  }

  function paintBlock(el, entry, info) {
    el.style.top = ((entry.start_min - 480) / 720 * 100) + "%";
    el.style.height = Math.max((entry.end_min - entry.start_min) / 720 * 100, 4.0) + "%";
    if (info) {
      el.style.left = "calc(" + info.left + "% + 5px)";
      el.style.width = "calc(" + info.width + "% - 10px)";
    }
    el.dataset.startMin = String(entry.start_min - 480);
    el.dataset.resizeStart = String(entry.resize_start_min == null ? entry.start_min : entry.resize_start_min);
    el.dataset.resizeEnd = String(entry.resize_end_min == null ? entry.end_min : entry.resize_end_min);
    el.dataset.resizeMinimum = String(entry.resize_min_minutes || 5);
    paintResizeHandle(el, Number(el.dataset.resizeStart), Number(el.dataset.resizeEnd));
    var dur = entry.end_min - entry.start_min;
    el.classList.toggle("mini", dur < 45 || (info && info.overlap >= 3 && dur < 90));
    el.classList.toggle("micro", dur < 30);
    if (el.dataset.cat !== entry.cat) {
      if (el.dataset.cat) el.classList.remove("cat-" + el.dataset.cat);
      el.classList.add("cat-" + entry.cat);
      el.dataset.cat = entry.cat;
    }
    if (el.dataset.status !== entry.status) {
      if (el.dataset.status) {
        el.classList.remove("status-" + el.dataset.status);
        el.classList.remove("st-" + el.dataset.status);
      }
      el.classList.add("status-" + entry.status);
      el.classList.add("st-" + entry.status);
      el.dataset.status = entry.status;
    }
    var saleClass = saleClassOf(entry);
    if (el.dataset.saleClass !== saleClass) {
      if (el.dataset.saleClass) el.classList.remove(el.dataset.saleClass);
      if (saleClass) el.classList.add(saleClass);
      el.dataset.saleClass = saleClass;
    }
    el.classList.toggle("is-new", !!entry.is_new);
    var newChip = el.querySelector(".b-new");
    if (newChip) newChip.style.display = entry.is_new ? "" : "none";
    /* Time is derived from the graph, never carried as text.
       The pack entry rides a server-stamped time_label, and
       preferring it here meant a dragged block kept wearing
       the hour it left: the model had moved, the geometry had
       the new minutes, and the card still said 9:30 in its
       8 AM seat — because a stored string outranked the
       position it sat in. Deriving the label from the same
       start/end minutes that place the block makes the text
       and the seat the same fact, in real time, on every
       paint. (fmtClock and the server's _fmt_time are the
       same algorithm, so derived text matches served text
       word for word.) */
    var timeLabel =
      fmtClock(entry.start_min) + " – " + fmtClock(entry.end_min);
    var timeEl = el.querySelector(".b-time");
    if (timeEl) timeEl.textContent = timeLabel;
    if (Array.isArray(entry.processing_windows)) {
      var overlays = el.querySelectorAll(".b-process");
      entry.processing_windows.forEach(function (window, index) {
        var overlay = overlays[index];
        if (!overlay) {
          overlay = document.createElement("div");
          overlay.className = "b-process";
          overlay.setAttribute("aria-hidden", "true");
          overlay.innerHTML = '<span class="b-process-tag">Processing</span>';
          el.prepend(overlay);
        }
        overlay.dataset.offsetMin = window[0];
        overlay.dataset.durationMin = window[1];
        overlay.style.top = Math.min(100, window[0] / dur * 100) + "%";
        overlay.style.height = Math.max(0, Math.min(window[1], dur - window[0]) / dur * 100) + "%";
      });
      Array.from(overlays).slice(entry.processing_windows.length).forEach(function (overlay) { overlay.remove(); });
      el.classList.toggle("has-processing", !!entry.processing_windows.length);
    }
    var clientEl = el.querySelector(".b-client");
    if (clientEl) clientEl.textContent = entry.client;
    var svcEl = el.querySelector(".b-service");
    if (svcEl) svcEl.textContent = entry.service;
    var svcInline = el.querySelector(".b-svc-inline");
    if (svcInline) svcInline.textContent = entry.service;
    var priceEl = el.querySelector(".b-price");
    if (entry.price_label) {
      if (!priceEl) {
        priceEl = document.createElement("div");
        priceEl.className = "b-price";
        /* The price lives on the name row (.b-main): in flow,
           never drawn over the text it belongs to. */
        var mainEl = el.querySelector(".b-main");
        (mainEl || el).appendChild(priceEl);
      }
      priceEl.textContent = entry.price_label;
    } else if (priceEl) {
      priceEl.remove();
    }
    el.setAttribute("aria-label", entry.client + ", " + entry.service + ", " + timeLabel);
    el.title = entry.client + " · " + entry.service + " · " + timeLabel;
  }

  /* A block built on the client, indistinguishable from the
     server's _block.html — the factory that lets the grid absorb
     a new appointment without rebuilding the page. */
  function renderBlock(entry) {
    var el = document.createElement("article");
    var saleClass = saleClassOf(entry);
    el.className = "appt-block cat-" + entry.cat + " status-" + entry.status +
      " st-" + entry.status +
      (saleClass ? " " + saleClass : "") +
      (entry.is_new ? " is-new" : "") + (entry._born ? " b-born" : "") + (entry.provisional ? " b-prov" : "");
    /* The birth motion plays once: the flag is spent as the
       block is built, so later repaints stand still. */
    if (entry._born) entry._born = false;
    el.setAttribute("tabindex", "0");
    el.setAttribute("role", "button");
    el.dataset.appt = String(entry.id);
    el.dataset.cat = entry.cat;
    el.dataset.status = entry.status;
    el.dataset.saleClass = saleClass;
    el.innerHTML =
      '<div class="b-top"><span class="b-time"></span>' +
      '<span class="b-new" style="display:none">New</span>' +
      '<span class="b-ico" aria-hidden="true"></span></div>' +
      '<div class="b-main"><div class="b-client"></div>' +
      '<span class="b-svc-inline"></span></div>' +
      '<div class="b-services"><div class="b-service"></div></div>' +
      '<span class="b-resize" role="slider" tabindex="0" aria-label="Appointment end time" aria-orientation="vertical" hidden></span>';
    bindBlock(el);
    bindDrag(el);
    return el;
  }

  function effectiveEntries() {
    var entries = modelDay();
    if (!entries || (!dragPreview && !resizePreview)) return entries;
    return entries.map(function (e) {
      if (resizePreview && e.id === resizePreview.id) {
        return Object.assign({}, e, {
          end_min: resizePreview.end_min, resize_end_min: resizePreview.end_min,
        });
      }
      if (!dragPreview) return e;
      if (e.id !== dragPreview.id) return e;
      var dur = e.end_min - e.start_min;
      return Object.assign({}, e, {
        staff_id: dragPreview.staff_id,
        start_min: dragPreview.start_min,
        end_min: dragPreview.start_min + dur,
        resize_start_min: dragPreview.start_min,
        resize_end_min: dragPreview.start_min + dur,
      });
    });
  }

  function repaintDay() {
    var entries = effectiveEntries();
    if (!entries || !layoutEl) return false;
    var byStaff = {};
    entries.forEach(function (e) {
      (byStaff[e.staff_id] = byStaff[e.staff_id] || []).push(e);
    });
    var factors = [];
    layoutEl.querySelectorAll(".db-column").forEach(function (col) {
      var list = byStaff[col.dataset.member] || [];
      var lanes = lanesFor(list);
      var maxOverlap = 1;
      list.forEach(function (e) {
        var info = lanes[e.id];
        if (info) maxOverlap = Math.max(maxOverlap, info.overlap);
        var el = document.querySelector('.appt-block[data-appt="' + e.id + '"]');
        if (el && el.classList.contains("dragging")) return;
        if (!el) {
          /* Creation lives in the repaint now, not only in
             the poll's reconcile. A block born in the model —
             a click's provisional, a store record, a booking
             reply — used to wait here for an element that only
             syncFromModel would build, and syncFromModel runs
             when a pack fetch lands: on a slow box the paint
             inherited the fetch's seconds, which is the whole
             "paint takes ten seconds" complaint in one line.
             The repaint builds what the model holds, in the
             same frame, from the same renderBlock the
             reconcile uses — one block, born once (the birth
             flag is spent inside renderBlock), and the poll
             keeps only its reconcile duties: removals and
             foreign news. */
          el = renderBlock(e);
          col.appendChild(el);
          var openLabel = col.querySelector(".open-label");
          if (openLabel) openLabel.remove();
        } else if (el.parentElement !== col) {
          col.appendChild(el);
        }
        paintBlock(el, e, info);
      });
      factors.push(Math.min(3, maxOverlap));
    });
    var tracks = "var(--gutter) " + factors.map(function (f) {
      return "minmax(calc(var(--colunit) * " + f + "), " + f + "fr)";
    }).join(" ");
    /* Column widths freeze while a drag is in flight: lanes
       re-flow inside the columns, but the columns themselves
       hold still — nothing slides or hides mid-gesture, and the
       pointer math the drag started with stays true. Widths
       settle on drop, when the lock lifts. */
    if (!document.body.classList.contains("os-dragging")) {
      layoutEl.querySelectorAll(".colheads, .gridwrap").forEach(function (el) {
        el.style.setProperty("--tracks", tracks);
      });
    }
    return true;
  }

  /* ---- in-place reconcile: the sturdy composition ----
     The grid absorbs the model's truth by mutating what exists:
     blocks are created, seated, repainted, or removed — the
     layout itself is never torn down, scroll and selection
     survive, and nothing re-animates. A structural change the
     model cannot express (a stylist column appears or vanishes)
     returns false and the caller takes one honest rebuild. */
  function syncFromModel() {
    if (!layoutEl || filtersActive) return false;
    var entries = modelDay();
    if (!entries) return false;
    var anchor = model.anchorDate === currentDate ? model.anchor : null;
    if (anchor && anchor.columns) {
      var domMembers = Array.prototype.map.call(
        layoutEl.querySelectorAll(".db-column"),
        function (c) { return c.dataset.member; }
      );
      var want = anchor.columns.map(function (c) { return String(c.member); });
      if (domMembers.join(",") !== want.join(",")) return false;
    }
    var byStaff = {};
    entries.forEach(function (e) {
      (byStaff[e.staff_id] = byStaff[e.staff_id] || []).push(e);
    });
    /* Live floor: when the poll handed over its diff, the
       removals it classified are applied by id first — a block
       the day no longer holds leaves before anything is
       painted. The per-column scan below stays as the safety
       net, additions are built by the guarded creation loop
       (exactly the entries the document lacks), and updates
       are painted by repaintDay. */
    var change = pollChange;
    pollChange = null;
    if (change) {
      window.OpenSalonLiveFloor.lastChange = change;
      change.removed.forEach(function (id) {
        var gone = layoutEl.querySelector(
          '.appt-block[data-appt="' + id + '"]'
        );
        if (gone) gone.remove();
      });
    }
    layoutEl.querySelectorAll(".db-column").forEach(function (col) {
      var list = byStaff[col.dataset.member] || [];
      var wantIds = {};
      list.forEach(function (e) { wantIds[e.id] = true; });
      col.querySelectorAll(".appt-block").forEach(function (el) {
        if (!wantIds[el.dataset.appt]) el.remove();
      });
      list.forEach(function (e) {
        if (!document.querySelector('.appt-block[data-appt="' + e.id + '"]')) {
          var fresh = renderBlock(e);
          fresh.classList.add("fresh");
          col.appendChild(fresh);
          setTimeout(function () { fresh.classList.remove("fresh"); }, 1500);
        }
      });
      var openLabel = col.querySelector(".open-label");
      if (list.length && openLabel) openLabel.remove();
      if (!list.length && !openLabel && !col.classList.contains("offduty")) {
        var label = document.createElement("div");
        label.className = "open-label";
        label.textContent = "Open for bookings";
        col.appendChild(label);
      }
    });
    repaintDay();
    if (anchor) {
      updateRibbon(anchor);
      updateIntel(anchor);
      updateColheads(anchor);
      updateAgenda(anchor);
    }
    if (selected && !document.querySelector(
      '.appt-block[data-appt="' + selected.dataset.appt + '"]'
    )) {
      selected = null;
    }
    return true;
  }

  function setText(scope, selector, value) {
    var el = scope.querySelector(selector);
    if (el) el.textContent = value;
  }

  function updateRibbon(anchor) {
    var kpis = layoutEl.querySelectorAll(".kpis .kpi");
    var r = anchor.ribbon;
    if (kpis[0]) {
      setText(kpis[0], ".kpi-v", r.revenue_label);
      setText(kpis[0], ".kpi-s", r.unpriced ? r.unpriced + " unpriced" : "All priced");
    }
    if (kpis[1]) {
      setText(kpis[1], ".kpi-v", String(r.appointments));
      setText(kpis[1], ".kpi-s", r.visits + (r.visits === 1 ? " visit" : " visits"));
    }
    if (kpis[2]) {
      setText(kpis[2], ".kpi-v", r.utilization != null ? r.utilization + "%" : "—");
    }
    if (kpis[3]) setText(kpis[3], ".kpi-v", r.avg_ticket_label);
    if (kpis[4]) setText(kpis[4], ".kpi-v", String(r.new_clients));
  }

  function updateIntel(anchor) {
    var stats = layoutEl.querySelectorAll(".intel-stats .istat-v");
    if (stats[0]) stats[0].textContent = String(anchor.ribbon.appointments);
    if (stats[1]) stats[1].textContent = String(anchor.intel.completed);
    if (stats[2]) stats[2].textContent = String(anchor.intel.remaining);
    if (stats[3]) stats[3].textContent = anchor.intel.top_label;
    setText(layoutEl, ".nba-title", "Next Opening — " + anchor.intel.next_label);
    setText(layoutEl, ".nba-sub", anchor.intel.next_sub);
  }

  function updateColheads(anchor) {
    var heads = layoutEl.querySelectorAll(".colhead:not(.colcorner)");
    anchor.columns.forEach(function (col, i) {
      var head = heads[i];
      if (!head) return;
      var level = "";
      model.staff.forEach(function (s) { if (s.id === col.member) level = s.level; });
      setText(head, ".cutil",
        (level ? level + " · " : "") + col.day_total_label + " · " +
        col.visits_count + (col.visits_count === 1 ? " visit" : " visits"));
    });
  }

  function updateAgenda(anchor) {
    var section = layoutEl.querySelector(".agenda");
    if (!section || !anchor.agenda) return;
    var sig = anchor.agenda.map(function (a) {
      return a.appointment_id + ":" + a.time_label + ":" + a.total_label;
    }).join("|") + "#" + anchor.agenda_now_index;
    if (sig === lastAgendaSig) return;
    lastAgendaSig = sig;
    section.textContent = "";
    anchor.agenda.forEach(function (item, i) {
      if (anchor.agenda_now_index === i) {
        var now = document.createElement("div");
        now.className = "agenda-now";
        var span = document.createElement("span");
        span.textContent = "Now · " + anchor.now_label;
        now.appendChild(span);
        section.appendChild(now);
      }
      var card = document.createElement("article");
      card.className = "acard";
      card.dataset.appt = String(item.appointment_id);
      card.setAttribute("tabindex", "0");
      card.setAttribute("role", "button");
      card.setAttribute("aria-label",
        item.client_name + ", " + item.services_label + ", " + item.time_label);
      var t = document.createElement("div");
      t.className = "acard-t";
      t.textContent = item.time_label;
      var b = document.createElement("div");
      b.className = "acard-b";
      var c = document.createElement("div");
      c.className = "acard-c";
      var name = document.createElement("span");
      name.textContent = item.client_name;
      c.appendChild(name);
      if (item.total_label) {
        var total = document.createElement("b");
        total.textContent = item.total_label;
        c.appendChild(total);
      }
      var s = document.createElement("div");
      s.className = "acard-s";
      s.textContent = item.services_label;
      var st = document.createElement("div");
      st.className = "acard-st";
      var dot = document.createElement("span");
      dot.className = "adot av-" + item.staff_index;
      dot.setAttribute("aria-hidden", "true");
      st.appendChild(dot);
      st.appendChild(document.createTextNode(item.staff_name));
      b.appendChild(c); b.appendChild(s); b.appendChild(st);
      card.appendChild(t); card.appendChild(b);
      bindBlock(card);
      section.appendChild(card);
    });
    if (!anchor.agenda.length) {
      var empty = document.createElement("div");
      empty.className = "empty-card";
      empty.innerHTML = '<div class="empty-title">No appointments on the book</div>' +
        '<p class="empty-sub">Nothing is booked for this day.</p>';
      section.appendChild(empty);
    }
  }

  /* Rail data without a page rebuild: the fragment is fetched
     only for its rail payloads; the grid never sees it. */
  var railRequest = 0;
  function refreshRailData(keepId) {
    if (!layoutEl) return;
    var requestedLayout = layoutEl;
    var focused = railEl && railEl.getAttribute("data-current");
    var request = ++railRequest;
    fetch(layoutEl.dataset.fragment + "?date=" + encodeURIComponent(requestedLayout.dataset.date), {
      headers: { "X-Requested-With": "fetch" },
    })
      .then(function (r) {
        if (!r.ok) throw new Error("Could not refresh appointment details.");
        return r.text();
      })
      .then(function (html) {
        if (layoutEl !== requestedLayout || request !== railRequest) return;
        var doc = new DOMParser().parseFromString(html, "text/html");
        var dataEl = doc.getElementById("rail-data");
        if (dataEl) {
          try { payloads = JSON.parse(dataEl.textContent); } catch (e) { /* keep old */ }
        }
        var staffData = doc.getElementById("checkout-staff");
        var currentStaffData = document.getElementById("checkout-staff");
        if (staffData && currentStaffData) currentStaffData.textContent = staffData.textContent;
        if (keepId && payloads[keepId] && railEl && railEl.getAttribute("data-current") === focused) {
          renderRail(payloads[keepId]);
          var keep = document.querySelector(
            '.appt-block[data-appt="' + keepId + '"]'
          );
          if (keep) {
            if (selected) selected.classList.remove("sel");
            selected = keep;
            keep.classList.add("sel");
          }
        }
        /* An open checkout waiting on this payload re-renders
           and arms the moment the true card lands. */
        var coModal = document.getElementById("checkoutModal");
        if (
          coModal && !coModal.classList.contains("hidden") &&
          payloads[coState.appt] && !coState.pending && !coState.busy && !coState.settled
        ) {
          coRender();
          armCheckout();
        }
      })
      .catch(function () {});
  }

  function applyMove(id, staffId, startMin, via) {
    var entries = modelDay();
    if (!entries) return false;
    var found = null;
    entries.forEach(function (e) { if (e.id === id) found = e; });
    if (!found) return false;
    var before = { staff_id: found.staff_id, start_min: found.start_min };
    var dur = found.end_min - found.start_min;
    /* The founder's order of operations: the play records in
       the embedded store FIRST (its os:record syncs this very
       entry, synchronously), the repaint reads the store's
       truth, and persistence drains behind. Only when the
       engine is down does the projection move on its own and
       the legacy shadow-write carry the save. */
    var storeDriven = !!(window.OpenSalonShadow && window.OpenSalonShadow.ready);
    if (!storeDriven) {
      found.staff_id = staffId;
      found.start_min = startMin;
      found.end_min = startMin + dur;
      found.resize_start_min = startMin;
      found.resize_end_min = found.end_min;
    }
    document.dispatchEvent(new CustomEvent("os:op", {
      detail: {
        kind: "move", id: id, via: via || "",
        before: before, after: { staff_id: staffId, start_min: startMin },
      },
    }));
    return repaintDay();
  }

  /* The store's word on a record is the projection's word:
     when the embedded NEDB applies a play, its doc lands here
     and the render model follows it — one writer, one truth. */
  /* The model follows the store, doc by doc, on every day the
     store speaks for — a play on this day, an adoption from the
     node's chained answer, a doc born in a booking reply. An
     unknown doc JOINS the model (a foreign desk's new booking
     is news, not an error); a known one takes the store's
     fields. os:vanish is the other half of adoption: the node
     says this day no longer holds that appointment, the store
     deleted it, and the model lets it go. */
  document.addEventListener("os:record", function (event) {
    var doc = event.detail;
    if (!doc || !doc.day) return;
    var entries = model.days[doc.day];
    if (!entries) entries = model.days[doc.day] = [];
    var found = false;
    entries.forEach(function (e) {
      if (e.id === doc.id) {
        found = true;
        e.staff_id = doc.staff_id;
        e.start_min = doc.start_min;
        e.end_min = doc.end_min;
        e.resize_start_min = doc.resize_start_min;
        e.resize_end_min = doc.resize_end_min;
        e.resize_min_minutes = doc.resize_min_minutes;
        e.processing_windows = doc.processing_windows;
        e.status = doc.status;
        e.amount = doc.amount;
        e.price_label = doc.price_label;
      }
    });
    if (!found) {
      var inserted = Object.assign({}, doc);
      entries.push(inserted);
      entries.sort(function (a, b) {
        var byId = (typeof a.id === "number" && typeof b.id === "number")
          ? a.id - b.id : 0;
        return a.start_min - b.start_min || byId;
      });
      /* The founder's order, kept literally: a booking born
         in THIS tab paints before anything else moves — the
         modal dispatches the create, this repaint runs inside
         that same dispatch, and only then does the modal
         close. The block is never not on the board. A doc
         born elsewhere (an adoption, a foreign desk) joins
         quietly; the next scheduled repaint shows it. */
      if (doc.local && doc.day === currentDate) {
        inserted._born = true;
        repaintDay();
      }
    }
  });

  document.addEventListener("os:vanish", function (event) {
    var d = event.detail || {};
    var entries = model.days[d.day];
    if (!entries) return;
    model.days[d.day] = entries.filter(function (e) { return e.id !== d.id; });
  });

  /* A store-born booking takes its real name: the model swaps
     the provisional entry for the node's true entry under the
     real id, the paint follows, and a card open on the birth
     re-opens on the named appointment with its payload
     chaining in. */
  document.addEventListener("os:rename", function (event) {
    var d = event.detail || {};
    var entries = model.days[d.day];
    if (!entries || !d.entry) return;
    var wasSelected = !!(
      selected && String(selected.dataset.appt) === String(d.from)
    );
    for (var i = 0; i < entries.length; i++) {
      if (entries[i].id === d.from) {
        entries[i] = Object.assign({}, d.entry, { day: d.day });
        break;
      }
    }
    if (currentDate === d.day) repaintDay();
    if (wasSelected) {
      delete payloads[d.from];
      /* choose() takes the block element, never the id: the
         re-painted block carries the true id now, and choosing
         it reopens the card on the provisional facts while the
         true payload chains in behind. (This call once passed
         the bare id, which threw inside choose() and left the
         rail dead on the provisional card.) */
      var keep = document.querySelector(
        '.appt-block[data-appt="' + d.to + '"], ' +
        '.acard[data-appt="' + d.to + '"]'
      );
      if (keep) choose(keep, false);
    }
    /* A checkout opened on the unnamed card follows the name
       home: the modal's visit is this booking, so its id is
       the true one now, and the payload fetch re-arms it. */
    var coModal = document.getElementById("checkoutModal");
    if (
      coModal && !coModal.classList.contains("hidden") &&
      (!Number.isInteger(coState.appt) || !payloads[coState.appt])
    ) {
      coState.appt = d.to;
      refreshRailData(d.to);
    }
  });

  /* Store law: a clean drain changes nothing on screen — the
     store's docs ARE the book, and the server just acked the
     very plays the store journaled. What HTTP still owes the
     page is ribbon hygiene (the counts and totals the pack's
     anchor carries), so a clean drain schedules ONE background
     refresh on a debounce instead of re-reading the book in
     the gesture's own path. A rejected op is different: the
     server's book disagrees with a play the desk already saw —
     converge on the truth at once. */
  var storeRefreshTimer = null;
  function scheduleStoreRefresh() {
    if (storeRefreshTimer) clearTimeout(storeRefreshTimer);
    storeRefreshTimer = setTimeout(function () {
      storeRefreshTimer = null;
      pollPack();
    }, 2000);
  }
  document.addEventListener("os:drain", function (event) {
    var failed = (event.detail && event.detail.failed) || [];
    /* A held play is not a failure: it is waiting on the
       node's word, and the book does not rebuild itself over
       a wait. (A queue that held forever once answered every
       held round with a full rebuild — the page tore itself
       down twice a second and every click landed on an
       element mid-rebuild.) Only the node's actual refusals
       earn a rebuild; a hold takes the quiet refresh. */
    var refused = failed.filter(function (f) {
      return !f || f.held == null;
    });
    if (refused.length) {
      refreshDay(selected ? selected.dataset.appt : null);
    } else {
      scheduleStoreRefresh();
    }
  });

  /* Undo: the shadow journal still holds the move's before
     state — Ctrl+Z asks it for the restore and applies it like
     any other move (which journals the undo as its own op). */
  document.addEventListener("os:undo-move", function (event) {
    var d = event.detail || {};
    if (applyMove(d.id, d.staff_id, d.start_min, "undo")) queueShadow(d.id);
  });

  /* A booking made from the modal while the day book is open
     lands in place: the server's reply carried the new
     appointment's pack entry, and the block paints from that
     entry in the same breath as the reply — the POST was the
     persistence, and no fetch of any kind stands between the
     answer and the block. When the embedded store is live it
     also adopts the entry as a doc, so every later play on
     the block applies store-first like any other; when it is
     not, the model still takes the block from the entry (the
     pack sync converges the store's absence on its own
     schedule). Only a reply with no entry at all — a server
     too old to send one — falls back to the pack sync. */
  document.addEventListener("os:booked", function (event) {
    var d = event.detail || {};
    /* The node's word finalizes a provisional paint: the
       desk-facts block comes out of the model wherever it
       was painted, and the true entry below takes its
       place — one block, never two. */
    if (d.provisional) {
      var plist = model.days[d.date];
      if (plist) {
        var pat = plist.findIndex(function (e) {
          return e.id === d.provisional;
        });
        if (pat >= 0) plist.splice(pat, 1);
      }
    }
    if (!layoutEl || d.date !== currentDate) return;
    d.handled = true;
    var entries = d.entry ? modelDay() : null;
    if (d.entry && entries) {
      var doc = Object.assign({ day: d.date }, d.entry);
      if (window.OpenSalonShadow && window.OpenSalonShadow.ready) {
        document.dispatchEvent(new CustomEvent("os:put", { detail: doc }));
      }
      if (!entries.some(function (e) { return e.id === doc.id; })) {
        entries.push(doc);
        entries.sort(function (a, b) { return a.start_min - b.start_min; });
      }
      repaintDay();
      refreshRailData(d.id);
      scheduleStoreRefresh();
    } else {
      pollPack();
      setTimeout(function () { refreshRailData(d.id); }, 350);
    }
  });

  /* Provisional paints: on a tab whose store is not live,
     the booking modal paints a block from the desk's own
     facts in the click's frame and lets its POST finalize
     behind. The block joins the model like any other entry
     (flagged provisional, born with the same motion); the
     booked answer above swaps it for the node's entry, and
     an unbook — the node refused — takes it back off and
     says so on the book's notice line. */
  document.addEventListener("os:provisional", function (event) {
    var d = event.detail || {};
    if (!d.entry || !d.date) return;
    var list = model.days[d.date] || (model.days[d.date] = []);
    d.entry._born = true;
    list.push(d.entry);
    list.sort(function (a, b) { return a.start_min - b.start_min; });
    if (d.date === currentDate) repaintDay();
  });

  document.addEventListener("os:unbook", function (event) {
    var d = event.detail || {};
    var list = model.days[d.date];
    if (list) {
      var at = list.findIndex(function (e) { return e.id === d.ref; });
      if (at >= 0) list.splice(at, 1);
    }
    if (d.date === currentDate) repaintDay();
    if (!d.quiet) {
      showDbNotice(
        d.message || "That booking did not save — it has been taken off the book."
      );
    }
  });

  var dbNoticeTimer = null;
  function showDbNotice(message) {
    var el = document.getElementById("dbNotice");
    if (!el) return;
    el.textContent = message;
    el.classList.remove("hidden");
    if (dbNoticeTimer) clearTimeout(dbNoticeTimer);
    dbNoticeTimer = setTimeout(function () {
      el.classList.add("hidden");
    }, 7000);
  }

  var shadowPending = {};
  var shadowTimer = null;
  function queueShadow(id) {
    /* Store-driven plays already sit in the embedded outbox;
       the drainer owns their persistence. */
    if (window.OpenSalonShadow && window.OpenSalonShadow.ready) return;
    var entries = modelDay();
    if (!entries) return;
    entries.forEach(function (e) {
      if (e.id === id) {
        shadowPending[id] = { staff_member_id: e.staff_id, start_minutes: e.start_min };
      }
    });
    if (shadowTimer) clearTimeout(shadowTimer);
    shadowTimer = setTimeout(flushShadow, 320);
  }
  function flushShadow() {
    if (!layoutEl || !layoutEl.dataset.move) return;
    var tokenEl = layoutEl.querySelector('input[name="csrfmiddlewaretoken"]');
    var ids = Object.keys(shadowPending);
    var jobs = ids.map(function (id) {
      var body = shadowPending[id];
      return fetch(layoutEl.dataset.move, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": tokenEl ? tokenEl.value : "",
        },
        body: JSON.stringify({
          appointment_id: parseInt(id, 10),
          staff_member_id: body.staff_member_id,
          start_minutes: body.start_minutes,
        }),
      }).catch(function () {});
    });
    shadowPending = {};
    Promise.all(jobs).then(function (responses) {
      /* Reconcile by pack sync, never by rebuilding the page:
         the geometry already matches, so the sync is invisible.
         A failed write is the one case that earns a rebuild —
         the screen must not keep a position the server refused. */
      var failed = responses.some(function (r) { return !r || !r.ok; });
      if (failed) {
        refreshDay(ids.length ? parseInt(ids[ids.length - 1], 10) : null);
      } else if (ids.length && !document.querySelector(".appt-block.dragging")) {
        pollPack();
      }
    });
  }

  document.addEventListener("keydown", function (event) {
    if ((event.ctrlKey || event.metaKey) && !event.shiftKey &&
        (event.key === "z" || event.key === "Z")) {
      if (event.target.closest("input, textarea, select")) return;
      event.preventDefault();
      document.dispatchEvent(new CustomEvent("os:undo"));
    }
  });

  /* Arrow keys drive the selected block: up/down in 5-minute
     steps, left/right across stylists — reacting on keydown,
     auto-repeat included, one shadow-write per burst. */
  document.addEventListener("keydown", function (event) {
    if (!layoutEl || filtersActive) return;
    if (document.querySelector(".book-modal:not(.hidden)")) return;
    if (event.target.closest("input, textarea, select, .book-modal")) return;
    if (!selected || !selected.classList.contains("appt-block")) return;
    var id = parseInt(selected.dataset.appt, 10);
    var entries = modelDay();
    if (!entries) return;
    var entry = null;
    entries.forEach(function (e) { if (e.id === id) entry = e; });
    if (!entry) return;
    var dur = entry.end_min - entry.start_min;
    var staffId = entry.staff_id, startMin = entry.start_min;
    if (event.key === "ArrowDown") startMin = Math.min(startMin + 5, 1200 - dur);
    else if (event.key === "ArrowUp") startMin = Math.max(startMin - 5, 480);
    else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      var cols = Array.prototype.map.call(
        layoutEl.querySelectorAll(".db-column"),
        function (c) { return parseInt(c.dataset.member, 10); }
      );
      var idx = cols.indexOf(staffId);
      var next = event.key === "ArrowLeft" ? idx - 1 : idx + 1;
      if (next < 0 || next >= cols.length) return;
      staffId = cols[next];
    } else return;
    event.preventDefault();
    if (applyMove(id, staffId, startMin)) queueShadow(id);
  });

  /* ---- freshness poll ----
     The book is shared: another desk's booking, a check-in from
     the rail down the hall, an online reservation — an open
     screen must learn about them without being asked. The
     client polls the pack's version stamp (a one-line answer
     when nothing changed) and re-reads the day only when the
     world actually moved. Polling pauses while a drag is in
     hand: the hand outranks the mirror. */
  var packVersion = null;
  var packProof = null;
  var pollBusy = false;
  var packAbort = null;
  document.addEventListener("os:recovered", function (event) {
    /* The durable queue brought plays back from a closed tab;
       say so where the desk can see it, next to the journal's
       own state line. */
    var shadowEl = document.getElementById("shadowState");
    var n = (event.detail || {}).count || 0;
    if (shadowEl && n) {
      shadowEl.textContent =
        "· Shadow journal live · " + n + " play" + (n === 1 ? "" : "s") + " recovered";
    }
  });

  /* ---- checkout: settle the visit from its card ----
     The card's stack is the bill's service lines; the till
     adds retail from the shelf, takes a tender (cash, or the
     salon's own terminal as an external tender), and the
     server settles sale + stock + receipt in one law. On
     settle, the book re-reads the truth like after any drain. */
  var coState = {
    appt: null, tender: "cash", products: {}, servicePerformers: {}, additionalAppointments: {},
    lineDiscounts: {}, ticketDiscount: { mode: "percent", value: "" },
    tip: "",
    settled: false,
  };

  /* Till discounts (DISC-1): a mode (% or $) + value per line and
     one for the whole ticket. A percent converts against that
     line's / the ticket's subtotal; the server writes the amount
     through the existing discount fields and rejects anything
     over the amount discounted — this math only previews it. */
  function coDiscountAmount(mode, value, base) {
    var v = parseFloat(value) || 0;
    if (v <= 0 || base <= 0) return 0;
    var amount = mode === "percent" ? base * v / 100 : v;
    return Math.round(amount * 100) / 100;
  }

  function coTotals() {
    var gross = 0, discount = 0;
    coServiceLines(payloads[coState.appt]).forEach(function (item) {
      var base = parseFloat(item.price || "0") || 0;
      var spec = coState.lineDiscounts[item.id] || {};
      gross += base;
      discount += coDiscountAmount(spec.mode, spec.value, base);
    });
    Object.keys(coState.products).forEach(function (id) {
      var p = coState.products[id];
      var base = p.price * p.qty;
      gross += base;
      discount += coDiscountAmount(p.discMode, p.discValue, base);
    });
    var ticket = coState.ticketDiscount || {};
    discount += coDiscountAmount(ticket.mode, ticket.value, gross);
    var tip = Math.max(0, parseFloat(coState.tip) || 0);
    tip = Math.round(tip * 100) / 100;
    return { gross: gross, discount: discount, tip: tip, total: Math.max(0, gross - discount) + tip };
  }

  function coUpdateTotals() {
    var t = coTotals();
    if (coEl("coSubtotal")) coEl("coSubtotal").textContent = coMoney(t.gross);
    if (coEl("coDiscountTotal")) coEl("coDiscountTotal").textContent = "−" + coMoney(t.discount);
    if (coEl("coDiscountRow")) coEl("coDiscountRow").classList.toggle("hidden", !t.discount);
    if (coEl("coTipTotal")) coEl("coTipTotal").textContent = "+" + coMoney(t.tip);
    if (coEl("coTipRow")) coEl("coTipRow").classList.toggle("hidden", !t.tip);
    coEl("coTotal").textContent = coMoney(t.total);
  }
  var coTimer = null;

  function coEl(id) { return document.getElementById(id); }

  function coMoney(n) {
    return "$" + (Math.round(n * 100) / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function coServiceLines(details) {
    if (!details) return [];
    var selected = (details.additional_services || []).filter(function (item) {
      return coState.additionalAppointments[item.id];
    }).flatMap(function (item) { return item.lines || [item]; });
    return (details.stack || []).concat(selected);
  }

  function coTotal() { return coTotals().total; }

  function coDiscountControls(kind, key, spec) {
    spec = spec || {};
    var mode = spec.mode || "percent";
    return '<span class="co-discount-entry"><select data-co-' + kind + '-mode="' +
      esc(key) + '" aria-label="Discount mode"><option value="percent"' +
      (mode === "percent" ? " selected" : "") + '>%</option><option value="amount"' +
      (mode === "amount" ? " selected" : "") + '>$</option></select>' +
      '<input type="number" min="0" step="0.01" data-co-' + kind + '-value="' +
      esc(key) + '" value="' + esc(spec.value || "") +
      '" placeholder="Discount" aria-label="Discount"></span>';
  }

  function renderConsultationQuotes(lines) {
    var quotes = coEl("coQuotes");
    quotes.replaceChildren();
    lines.forEach(function (line) {
      var card = line.primary === false ? null : payloads[line.appointment_id || line.id];
      (card && card.appt_notes || []).forEach(function (note) {
        if (!note.body.startsWith(quotePrefix)) return;
        var row = document.createElement("p");
        row.textContent = line.service + " · " + note.body.slice(quotePrefix.length);
        quotes.appendChild(row);
      });
    });
    quotes.parentElement.hidden = !quotes.childElementCount;
  }

  function coRender() {
    var d = payloads[coState.appt];
    if (!d) {
      coEl("coLines").replaceChildren();
      coEl("coProducts").replaceChildren();
      coEl("coRelated").classList.add("hidden");
      coEl("coTotal").textContent = coMoney(0);
      return;
    }
    coEl("coClient").textContent = d.client_name + " · " + d.stylist_name;
    var staffData = coEl("checkout-staff");
    var staff = staffData ? JSON.parse(staffData.textContent) : [];
    coEl("coLines").innerHTML = coServiceLines(d).map(function (item) {
      var performer = coState.servicePerformers[item.id] || String(item.staff_id);
      var options = staff.map(function (member) {
        return '<option value="' + esc(member.id) + '"' +
          (String(member.id) === performer ? ' selected' : '') + '>' +
          esc(member.name) + '</option>';
      }).join("");
      return '<div class="co-line co-service-line"><span>' + esc(item.service) +
        '</span><b>' + esc(item.price_label) + '</b>' +
        coDiscountControls("disc", item.id, coState.lineDiscounts[item.id]) +
        '<label class="co-performer"><span>Performed by</span><select data-co-performer="' +
        esc(item.id) + '" aria-label="Performed by for ' + esc(item.service) + '">' +
        options + '</select></label></div>';
    }).join("");
    var additional = d.additional_services || [];
    coEl("coRelated").classList.toggle("hidden", !additional.length);
    coEl("coExtraServices").innerHTML = additional.map(function (item) {
      return '<label class="co-extra-service"><input type="checkbox" data-co-include="' +
        esc(item.id) + '"' + (coState.additionalAppointments[item.id] ? ' checked' : '') +
        '> <span>' + esc(item.service) + ' · ' + esc(item.staff_name) + ' · ' +
        esc(item.time_label) + '</span><b>' + esc(item.price_label || "Unpriced") + '</b></label>';
    }).join("");
    var selectedExtras = (d.additional_services || []).filter(function (line) {
      return coState.additionalAppointments && coState.additionalAppointments[line.id];
    });
    renderConsultationQuotes((d.stack || []).concat(selectedExtras));
    /* The receipt's address comes from the client's card,
       every time (founder, 2026-11-02): the row is here from
       the moment the modal opens, prefilled where the card
       has an email and simply waiting where it doesn't —
       editable either way, and the send reads the field's
       current value. Seeded once per open (the row starts
       hidden each open) so stepping products in and out
       never wipes an edit in progress. */
    var emailRow = coEl("coEmailRow");
    if (emailRow && emailRow.classList.contains("hidden")) {
      coEl("coEmail").value = d.client_email || "";
      emailRow.classList.remove("hidden");
    }
    coEl("coProducts").innerHTML = Object.keys(coState.products).map(function (id) {
      var p = coState.products[id];
      return '<div class="co-line"><span>' + esc(p.name) +
        ' <span class="co-qty">× ' + p.qty + "</span></span>" +
        coDiscountControls("pdisc", id, { mode: p.discMode, value: p.discValue }) +
        '<span class="co-line-r"><b>' + coMoney(p.price * p.qty) + "</b>" +
        '<button type="button" class="co-step" data-co-dec="' + id + '" aria-label="One less">−</button>' +
        '<button type="button" class="co-step" data-co-inc="' + id + '" aria-label="One more">+</button>' +
        '<button type="button" class="co-step" data-co-del="' + id + '" aria-label="Remove">✕</button></span></div>';
    }).join("");
    coUpdateTotals();
  }

  /* The sale arms only on the true payload: a server-named
     appointment whose stack the node has spoken for. A card
     still chaining in (a booking born this session, not yet
     renamed) opens the modal in its honest state — Saving…,
     Complete disabled — instead of a live sale on a $0 stack
     and a temporary ref the server can only refuse. The
     rename and the payload fetch re-arm it in place. */
  function showPendingTender() {
    var pending = coState.pending;
    var switching = coState.tender !== "godaddy";
    var tender = coState.tender === "cash" ? "cash" : "salon terminal card";
    var receipt = coEl("coReceipt");
    receipt.textContent = "Sale #" + pending.sale_id + " · Balance " + pending.key_in_amount + "\n" +
      (switching ? "Check that GoDaddy has not charged the guest. Complete only after receiving " +
        pending.key_in_amount + " by " + tender + "." :
        "Awaiting Tap to Pay in the GoDaddy app. If the guest has not paid, select Cash or Card.");
    receipt.classList.remove("hidden");
    coEl("coComplete").disabled = !switching;
    coEl("coComplete").textContent = switching ? "Complete · " + tender + " · " + pending.key_in_amount :
      "Awaiting GoDaddy payment";
    coEl("coCancel").textContent = "Close";
  }

  function armCheckout() {
    var done = coEl("coComplete");
    var ready = !!(
      Number.isInteger(coState.appt) && coState.appt > 0 &&
      payloads[coState.appt]
    );
    done.disabled = !ready;
    done.textContent = ready ? "Complete sale" : "Saving…";
    if (!ready) {
      coEl("coClient").textContent =
        "This booking is still saving — its full card lands in a moment.";
    }
  }

  /* Instant paint for checkout (founder, 2026-11-02): the
     visit turns settled on the graph — green, in the status
     language — the moment Complete is tapped, not when the
     poll next comes around. The model entries for the open
     payload's stack are remembered as they were, flipped to
     completed, and repainted; the returned restore puts them
     back exactly if the node refuses the sale. On success
     the paint simply stays: the server sync confirms the
     same state. */
  function paintSettledLocally() {
    var d = payloads[coState.appt];
    var entries = modelDay();
    if (!d || !entries) return function () {};
    var ids = {};
    coServiceLines(d).forEach(function (item) { ids[item.id] = true; });
    var painted = [];
    entries.forEach(function (e) {
      if (ids[e.id] && e.status !== "completed") {
        painted.push({ entry: e, status: e.status });
        e.status = "completed";
      }
    });
    if (painted.length) repaintDay();
    return function restoreSettledPaint() {
      painted.forEach(function (p) { p.entry.status = p.status; });
      if (painted.length) repaintDay();
    };
  }

  var submittingAppointments = new Set();
  var checkoutOpener;
  function openCheckout(apptId) {
    if (!coEl("checkoutModal")) return;
    if (submittingAppointments.has(apptId)) {
      showDbNotice("This checkout is still processing.");
      return;
    }
    checkoutOpener = document.activeElement;
    coState = {
      appt: apptId, tender: "cash", products: {}, servicePerformers: {}, additionalAppointments: {},
      lineDiscounts: {}, ticketDiscount: { mode: "percent", value: "" },
      tip: "",
      settled: false,
    };
    if (coEl("coTicketValue")) coEl("coTicketValue").value = "";
    if (coEl("coTicketMode")) coEl("coTicketMode").value = "percent";
    if (coEl("coTip")) coEl("coTip").value = "";
    coEl("coErr").classList.add("hidden");
    coEl("coReceipt").classList.add("hidden");
    var emailRow0 = coEl("coEmailRow");
    if (emailRow0) emailRow0.classList.add("hidden");
    var sendBtn0 = coEl("coSendReceipt");
    if (sendBtn0) { sendBtn0.disabled = false; sendBtn0.textContent = "Email receipt"; }
    coEl("coSearch").value = "";
    coEl("coResults").classList.add("hidden");
    var gcInput0 = coEl("coGiftCard");
    if (gcInput0) gcInput0.value = "";
    var gcInfo0 = coEl("coGiftCardInfo");
    if (gcInfo0) gcInfo0.classList.add("hidden");
    var done = coEl("coComplete");
    done.disabled = false;
    done.textContent = "Complete sale";
    coEl("coCancel").textContent = "Back";
    document.querySelectorAll(".co-tender .seg-item").forEach(function (b) {
      b.classList.toggle("active", b.dataset.tender === "cash");
    });
    renderConsultationQuotes([]);
    coEl("checkoutModal").removeAttribute("data-pending");
    coEl("checkoutModal").removeAttribute("data-recovered");
    coRender();
    armCheckout();
    coEl("checkoutModal").classList.remove("hidden");
  }

  function closeCheckout() {
    coEl("checkoutModal").classList.add("hidden");
    if (checkoutOpener && checkoutOpener.isConnected) checkoutOpener.focus();
    if (coState.busy) showDbNotice("Checkout is still processing. You can continue using the daybook.");
    if (coState.settled) {
      coState.settled = false;
      refreshRailData(coState.appt);
      pollPack();
    }
  }

  if (coEl("checkoutModal")) {
    coEl("coClose").addEventListener("click", closeCheckout);
    coEl("coCancel").addEventListener("click", closeCheckout);
    coEl("coLines").addEventListener("change", function (event) {
      var field = event.target.closest("[data-co-performer]");
      if (field) coState.servicePerformers[field.dataset.coPerformer] = field.value;
    });
    /* Discount entries update the preview totals only — a full
       re-render would steal the field being typed in. */
    function coDiscountEvent(event) {
      var mode = event.target.closest("[data-co-disc-mode]");
      var value = event.target.closest("[data-co-disc-value]");
      var pmode = event.target.closest("[data-co-pdisc-mode]");
      var pvalue = event.target.closest("[data-co-pdisc-value]");
      var key = null, spec = null;
      if (mode) { key = mode.dataset.coDiscMode; spec = coState.lineDiscounts[key] = coState.lineDiscounts[key] || {}; spec.mode = mode.value; }
      else if (value) { key = value.dataset.coDiscValue; spec = coState.lineDiscounts[key] = coState.lineDiscounts[key] || {}; spec.value = value.value; }
      else if (pmode && coState.products[pmode.dataset.coPdiscMode]) coState.products[pmode.dataset.coPdiscMode].discMode = pmode.value;
      else if (pvalue && coState.products[pvalue.dataset.coPdiscValue]) coState.products[pvalue.dataset.coPdiscValue].discValue = pvalue.value;
      else return;
      coUpdateTotals();
    }
    coEl("coLines").addEventListener("input", coDiscountEvent);
    coEl("coLines").addEventListener("change", coDiscountEvent);
    coEl("coProducts").addEventListener("input", coDiscountEvent);
    coEl("coProducts").addEventListener("change", coDiscountEvent);
    if (coEl("coTicketValue")) {
      var ticketEvent = function () {
        coState.ticketDiscount = {
          mode: coEl("coTicketMode") ? coEl("coTicketMode").value : "percent",
          value: coEl("coTicketValue").value,
        };
        coUpdateTotals();
      };
      coEl("coTicketValue").addEventListener("input", ticketEvent);
      if (coEl("coTicketMode")) coEl("coTicketMode").addEventListener("change", ticketEvent);
    }
    document.querySelectorAll("[data-tip-pct]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var pct = parseFloat(btn.getAttribute("data-tip-pct")) || 0;
        var t = coTotals();
        var tip = Math.round(Math.max(0, t.gross - t.discount) * pct) / 100;
        coState.tip = tip ? String(tip) : "";
        if (coEl("coTip")) coEl("coTip").value = coState.tip;
        coUpdateTotals();
      });
    });
    if (coEl("coTip")) {
      coEl("coTip").addEventListener("input", function () {
        coState.tip = coEl("coTip").value;
        coUpdateTotals();
      });
    }
    coEl("coExtraServices").addEventListener("change", function (event) {
      var field = event.target.closest("[data-co-include]");
      if (!field) return;
      var id = field.dataset.coInclude;
      if (field.checked) coState.additionalAppointments[id] = true;
      else {
        delete coState.additionalAppointments[id];
        var optional = (payloads[coState.appt].additional_services || []).find(function (item) {
          return String(item.id) === id;
        });
        (optional && optional.lines || [{id: id}]).forEach(function (line) {
          delete coState.servicePerformers[line.id];
          delete coState.lineDiscounts[line.id];
        });
      }
      coRender();
      var checkbox = coEl("coExtraServices").querySelector('[data-co-include="' + id + '"]');
      if (checkbox) checkbox.focus();
    });
    /* Gift card: the desk types the guest's code and sees the
       balance before settling — the lookup is read-only, the
       spend itself happens inside the checkout POST, capped
       at what's still due. */
    var gcInput = coEl("coGiftCard");
    if (gcInput) {
      gcInput.addEventListener("change", function () {
        var info = coEl("coGiftCardInfo");
        var code = gcInput.value.trim();
        if (!code) { info.classList.add("hidden"); return; }
        var layout = document.querySelector(".book-layout");
        if (!layout || !layout.dataset.giftCard) return;
        fetch(layout.dataset.giftCard + "?code=" + encodeURIComponent(code))
          .then(function (r) { return r.json(); })
          .then(function (data) {
            info.textContent = data.ok
              ? "Balance " + data.balance_label +
                (data.status !== "active" ? " · " + data.status_label : "")
              : (data.error || "Gift card not found.");
            info.classList.remove("hidden");
          })
          .catch(function () {
            info.textContent = "Could not check the gift card.";
            info.classList.remove("hidden");
          });
      });
    }
    document.querySelectorAll(".co-tender .seg-item").forEach(function (b) {
      b.addEventListener("click", function () {
        if (coState.busy || coState.settled) return;
        coState.tender = b.dataset.tender;
        if (coState.pending) showPendingTender();
        document.querySelectorAll(".co-tender .seg-item").forEach(function (x) {
          x.classList.toggle("active", x === b);
        });
      });
    });
    coEl("coSearch").addEventListener("input", function () {
      var q = coEl("coSearch").value.trim();
      if (coTimer) clearTimeout(coTimer);
      if (q.length < 2) { coEl("coResults").classList.add("hidden"); return; }
      coTimer = setTimeout(function () {
        var layout = document.querySelector(".book-layout");
        fetch(layout.dataset.products + "?q=" + encodeURIComponent(q))
          .then(function (r) { return r.json(); })
          .then(function (data) {
            var box = coEl("coResults");
            if (!data.products.length) {
              box.innerHTML = '<p class="book-noresults">Nothing on the shelf matches.</p>';
            } else {
              box.innerHTML = data.products.map(function (p) {
                return '<button type="button" class="book-result" data-id="' + p.id +
                  '" data-name="' + esc(p.name) + '" data-price="' + esc(p.price) + '">' +
                  esc(p.name) +
                  '<span>' + esc(p.price_label) + " · " + p.stock + " on hand</span></button>";
              }).join("");
            }
            box.classList.remove("hidden");
          })
          .catch(function () {});
      }, 180);
    });
    coEl("coResults").addEventListener("click", function (event) {
      var btn = event.target.closest(".book-result");
      if (!btn) return;
      var id = btn.dataset.id;
      if (coState.products[id]) coState.products[id].qty += 1;
      else coState.products[id] = { name: btn.dataset.name, price: parseFloat(btn.dataset.price) || 0, qty: 1 };
      coEl("coResults").classList.add("hidden");
      coEl("coSearch").value = "";
      coRender();
    });
    coEl("coProducts").addEventListener("click", function (event) {
      var inc = event.target.closest("[data-co-inc]");
      var dec = event.target.closest("[data-co-dec]");
      var del = event.target.closest("[data-co-del]");
      if (inc) coState.products[inc.dataset.coInc].qty += 1;
      else if (dec) {
        var p = coState.products[dec.dataset.coDec];
        p.qty -= 1;
        if (p.qty <= 0) delete coState.products[dec.dataset.coDec];
      } else if (del) delete coState.products[del.dataset.coDel];
      else return;
      coRender();
    });
    coEl("coComplete").addEventListener("click", function () {
      if (
        !Number.isInteger(coState.appt) || coState.appt <= 0 ||
        !payloads[coState.appt]
      ) {
        var err0 = coEl("coErr");
        err0.textContent =
          "This booking is still saving — give it a moment and try again.";
        err0.classList.remove("hidden");
        return;
      }
      var layout = document.querySelector(".book-layout");
      var tokenEl = layout.querySelector('input[name="csrfmiddlewaretoken"]');
      var products = Object.keys(coState.products).map(function (id) {
        var p = coState.products[id];
        var line = { product_id: parseInt(id, 10), qty: p.qty };
        if (p.discValue) line.discount = { mode: p.discMode || "percent", value: String(p.discValue) };
        return line;
      });
      var lineDiscounts = {};
      Object.keys(coState.lineDiscounts).forEach(function (id) {
        var spec = coState.lineDiscounts[id];
        if (spec.value) lineDiscounts[id] = { mode: spec.mode || "percent", value: String(spec.value) };
      });
      coEl("coErr").classList.add("hidden");
      if (coState.busy || coState.settled) return;
      var submitted = coState;
      function isDismissed() {
        return submitted !== coState || coEl("checkoutModal").classList.contains("hidden");
      }
      coState.busy = true;
      submittingAppointments.add(submitted.appt);
      coEl("coComplete").disabled = true;
      var restoreSettledPaint = paintSettledLocally();
      fetch(layout.dataset.checkoutUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": tokenEl ? tokenEl.value : "",
        },
        body: JSON.stringify({
          appointment_id: coState.appt,
          method: coState.tender,
          switch_sale_id: coState.pending ? coState.pending.sale_id : undefined,
          products: products,
          service_performers: coState.servicePerformers,
          additional_appointment_ids: Object.keys(coState.additionalAppointments),
          gift_card_code: gcInput ? gcInput.value.trim() : "",
          line_discounts: lineDiscounts,
          ticket_discount: coState.ticketDiscount && coState.ticketDiscount.value
            ? { mode: coState.ticketDiscount.mode || "percent", value: String(coState.ticketDiscount.value) }
            : null,
          tip: coState.tip ? String(coState.tip) : "",
        }),
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          submitted.busy = false;
          submittingAppointments.delete(submitted.appt);
          if (isDismissed()) {
            if (data.pending || !data.ok) restoreSettledPaint();
            showDbNotice(data.pending ? "Sale #" + data.sale_id + " awaits GoDaddy payment." :
              data.ok ? "Sale #" + data.sale_id + " settled · " + data.total_label :
              data.error || "Checkout failed.");
            pollPack();
            if (submitted === coState) refreshRailData(submitted.appt);
            return;
          }
          if (data.pending) {
            restoreSettledPaint();
            coState.pending = data;
            coEl("checkoutModal").setAttribute("data-pending", "");
            if (!data.ok) coEl("checkoutModal").setAttribute("data-recovered", "");
            showPendingTender();
            return;
          }
          if (!data.ok) {
            restoreSettledPaint();
            coEl("coComplete").disabled = false;
            var err = coEl("coErr");
            err.textContent = data.error || "Checkout failed.";
            err.classList.remove("hidden");
            return;
          }
          coState.settled = true;
          var done = coEl("coComplete");
          done.disabled = true;
          done.textContent = "Settled · Sale #" + data.sale_id + " · " + data.total_label;
          coEl("coCancel").textContent = "Close";
          if (data.receipt_text) {
            var pre = coEl("coReceipt");
            pre.textContent = data.receipt_text;
            pre.classList.remove("hidden");
          }
          coState.saleId = data.sale_id;
          var emailRow = coEl("coEmailRow");
          if (emailRow) {
            /* Fill an untouched field from the settle answer;
               never clobber an address the desk typed or
               corrected before settling — the edit is the
               address the receipt goes to. */
            var emailInput = coEl("coEmail");
            if (emailInput && !emailInput.value) {
              emailInput.value = data.client_email || "";
            }
            emailRow.classList.remove("hidden");
          }
        })
        .catch(function () {
          submitted.busy = false;
          submittingAppointments.delete(submitted.appt);
          restoreSettledPaint();
          if (isDismissed()) {
            showDbNotice("Checkout response lost. Check the ticket before retrying.");
            pollPack();
            return;
          }
          coEl("coComplete").disabled = false;
          var err = coEl("coErr");
          err.textContent = "Checkout could not reach the server.";
          err.classList.remove("hidden");
        });
    });
    var sendBtn = coEl("coSendReceipt");
    if (sendBtn) sendBtn.addEventListener("click", function () {
      var layout = document.querySelector(".book-layout");
      var tokenEl = layout.querySelector('input[name="csrfmiddlewaretoken"]');
      sendBtn.disabled = true;
      sendBtn.textContent = "Sending…";
      fetch(layout.dataset.receiptEmail, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": tokenEl ? tokenEl.value : "",
        },
        body: JSON.stringify({
          sale_id: coState.saleId,
          email: coEl("coEmail").value,
        }),
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data.ok) {
            sendBtn.textContent = "Receipt sent ✓";
          } else {
            sendBtn.disabled = false;
            sendBtn.textContent = "Email receipt";
            var err = coEl("coErr");
            err.textContent = data.error || "Could not email the receipt.";
            err.classList.remove("hidden");
          }
        })
        .catch(function () {
          sendBtn.disabled = false;
          sendBtn.textContent = "Email receipt";
          var err = coEl("coErr");
          err.textContent = "Receipt email could not reach the server.";
          err.classList.remove("hidden");
        });
    });
  }
  document.addEventListener("os:shadow-ready", function () {
    var shadowEl = document.getElementById("shadowState");
    if (shadowEl) shadowEl.textContent = "· Shadow journal live";
    /* The engine may boot after the first pack was dispatched;
       re-feed it so the mirror is seeded either way. */
    if (model.days && Object.keys(model.days).length) {
      document.dispatchEvent(
        new CustomEvent("os:pack", { detail: { days: model.days, version: packVersion || "reseeding" } })
      );
    }
  });

  function pollPack() {
    if (pollBusy || document.hidden) return;
    if (navigationDate) return;
    if (document.querySelector(".appt-block.dragging")) return;
    pollBusy = true;
    var controller = new AbortController();
    packAbort = controller;
    var requestedDate = currentDate;
    /* A switched day needs a fresh anchor even when the week's
       version stands — the anchor extras describe one day only. */
    var pendingTill = layoutEl.querySelector("[data-till-pending]");
    var staleAnchor = model.anchorDate !== requestedDate || !!pendingTill;
    var url = "/daybook/pack/?date=" + encodeURIComponent(requestedDate || "") + "&live=1" +
      (packVersion && !staleAnchor
        ? "&stamp=" + encodeURIComponent(packVersion) + "&proof=" + encodeURIComponent(packProof || "")
        : "");
    fetch(url, { signal: controller.signal })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (controller.signal.aborted || requestedDate !== currentDate || !data.version) return;
        var initial = packVersion === null;
        var moved = data.changed && (data.version !== packVersion || data.proof !== packProof);
        if (!data.days) return;
        /* Our own writes still in flight (the legacy shadow
           queue, or the embedded store's undrained outbox):
           the node's answer must not reconcile over plays it
           has not seen yet — adopting now would overwrite the
           store's docs with a state from before the drain.
           The check stands BEFORE the model is touched, and
           the drain ack's re-poll lands the sync once the
           server's word includes our own writes. */
        var storePending = window.OpenSalonShadow && window.OpenSalonShadow.ready &&
          window.OpenSalonShadow.pending();
        if (Object.keys(shadowPending).length || shadowTimer || storePending) return;
        /* Live floor: snapshot the day as painted BEFORE the
           model is touched, then classify what the pack
           changed — the reconcile below applies exactly that
           classification to the DOM in place. */
        var prevEntries = snapshotDayEntries(
          model.days && model.days[requestedDate]
        );
        if ((filtersActive || pendingTill) && data.days[requestedDate]) {
          var states = new Map(data.days[requestedDate].map(function (entry) {
            return [String(entry.id), entry.sale_state];
          }));
          layoutEl.querySelectorAll(".appt-block[data-appt]").forEach(function (block) {
            var state = states.get(block.dataset.appt);
            block.classList.toggle("st-finalized", state === "finalized");
            block.classList.toggle("st-checkout", state === "open");
            block.dataset.saleClass = saleClassOf({sale_state: state});
          });
          if (pendingTill) pendingTill.remove();
        }
        packProof = data.proof || null;
        packVersion = data.version;
        buildModel(data, requestedDate);
        pollChange = diffDayEntries(
          prevEntries, (model.days && model.days[requestedDate]) || []
        );
        if (!initial && !moved && !staleAnchor) return;
        if (!syncFromModel() && !initial && !filtersActive) {
          refreshDay(railEl ? railEl.getAttribute("data-current") : null);
        }
      })
      .catch(function () {})
      .finally(function () {
        pollBusy = false;
        packAbort = null;
        if (controller.signal.aborted || requestedDate !== currentDate) pollPack();
      });
  }
  /* Live floor polling runs only while the tab is visible:
     hiding the tab stops the timer outright (no fetches fire
     into a hidden page, and pollPack's own document.hidden
     check stands as the second guard), and showing it again
     polls at once and restarts the interval. */
  var pollTimer = null;
  function startPolling() {
    if (pollTimer !== null || document.hidden) return;
    pollTimer = setInterval(pollPack, LIVE_FLOOR_POLL_MS);
  }
  function stopPolling() {
    if (pollTimer === null) return;
    clearInterval(pollTimer);
    pollTimer = null;
  }
  window.OpenSalonLiveFloor.startPolling = startPolling;
  window.OpenSalonLiveFloor.stopPolling = stopPolling;
  if (layoutEl) {
    pollPack();
    startPolling();
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        stopPolling();
      } else {
        pollPack();
        startPolling();
      }
    });
  }

  bindBook();
})();

/* ---------- collapsible sidebar (every page) ---------- */
(function () {
  var KEY = "os-side-collapsed";
  try {
    if (localStorage.getItem(KEY) === "1") {
      document.body.classList.add("side-collapsed");
    }
  } catch (e) {}
  var btn = document.getElementById("sideToggle");
  if (!btn) return;
  function sync() {
    var collapsed = document.body.classList.contains("side-collapsed");
    btn.textContent = collapsed ? "»" : "«";
    btn.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
    btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  }
  btn.addEventListener("click", function () {
    var collapsed = document.body.classList.toggle("side-collapsed");
    try { localStorage.setItem(KEY, collapsed ? "1" : "0"); } catch (e) {}
    sync();
  });
  sync();
})();

/* ---------- new appointment (every page) ---------- */
(function () {
  var modal = document.getElementById("bookModal");
  var openBtn = document.getElementById("newApptBtn");
  if (!modal || !openBtn) return;
  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  var pickedClient = null;
  var pickedServices = [];
  var servicesCache = [];
  var memberLevels = {};
  var salonToday = "";
  var returnFocus;
  var optionsLoaded = false;
  var searchTimer = null;

  /* A prefill from the graph: the day book's empty-space gesture
     names the stylist, the day and the start time before the
     sheet opens. The member applies once the options land. */
  var pendingPrefill = null;
  function applyPrefill() {
    if (!pendingPrefill) return;
    var p = pendingPrefill;
    if (p.date) $("bkDate").value = p.date;
    if (p.time) $("bkTime").value = p.time;
    if (p.member && optionsLoaded) {
      var sel = $("bkMember");
      for (var i = 0; i < sel.options.length; i++) {
        if (sel.options[i].value === String(p.member)) {
          sel.selectedIndex = i;
          renderPickedServices();
          break;
        }
      }
    }
    if (!p.member || optionsLoaded) pendingPrefill = null;
    renderReview();
  }
  window.osOpenBooking = function (prefill) {
    show();
    pendingPrefill = prefill || null;
    applyPrefill();
  };

  function show() {
    returnFocus = document.activeElement;
    var book = document.querySelector(".book-layout");
    $("bkDate").value = book ? book.dataset.date : salonToday;
    modal.classList.remove("hidden");
    if (!optionsLoaded) loadOptions();
    $("bkSearch").focus();
  }
  function hide() {
    modal.classList.add("hidden");
    pendingPrefill = null;
    clearTimeout(searchTimer);
    setPicked(null);
    ["bkSearch", "bkFirst", "bkLast", "bkPhone", "bkTime", "bkServiceSearch"].forEach(function (id) {
      $(id).value = "";
    });
    ["bkNew", "bkResults", "bkServiceResults", "bkErr"].forEach(function (id) {
      $(id).classList.add("hidden");
    });
    $("bkMember").selectedIndex = 0;
    pickedServices = [];
    if (returnFocus && returnFocus.isConnected) returnFocus.focus({ preventScroll: true });
    renderPickedServices();
  }

  function loadOptions() {
    fetch("/daybook/book/options/")
      .then(function (r) { return r.json(); })
      .then(function (data) {
        optionsLoaded = true;
        $("bkMember").innerHTML = data.members.map(function (m) {
          memberLevels[m.id] = m.level_id;
          return '<option value="' + m.id + '">' + esc(m.name) + "</option>";
        }).join("");
        servicesCache = data.services || [];
        renderPickedServices();
        if ($("bkServiceSearch").value.trim()) renderServiceResults();
        salonToday = data.today || "";
        if (!$("bkDate").value) $("bkDate").value = salonToday;
        applyPrefill();
      })
      .catch(function () {});
  }

  function setPicked(client) {
    pickedClient = client;
    var box = $("bkPicked");
    if (client) {
      box.innerHTML = "<span>" + esc(client.name) +
        (client.phone ? " · " + esc(client.phone) : "") +
        '</span><button type="button" id="bkUnpick" aria-label="Clear client">✕</button>';
      box.classList.remove("hidden");
      $("bkResults").classList.add("hidden");
      $("bkNew").classList.add("hidden");
      $("bkUnpick").addEventListener("click", function () { setPicked(null); });
      /* The flow folds forward: client chosen, the service
         search is the next step — put the cursor there. */
      if (!pickedServices.length) $("bkServiceSearch").focus();
    } else {
      box.classList.add("hidden");
      box.innerHTML = "";
    }
    renderReview();
  }

  $("bkSearch").addEventListener("input", function () {
    var q = $("bkSearch").value.trim();
    setPicked(null);
    if (searchTimer) clearTimeout(searchTimer);
    if (q.length < 2) { $("bkResults").classList.add("hidden"); return; }
    searchTimer = setTimeout(function () {
      fetch("/daybook/clients/search/?q=" + encodeURIComponent(q))
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (modal.classList.contains("hidden") || $("bkSearch").value.trim() !== q || pickedClient || !$("bkNew").classList.contains("hidden")) return;
          var box = $("bkResults");
          if (!data.clients.length) {
            box.innerHTML = '<p class="book-noresults">No match — add them as a new client below.</p>';
          } else {
            box.innerHTML = data.clients.map(function (c) {
              return '<button type="button" class="book-result" data-id="' + c.id +
                '" data-name="' + esc(c.name) + '" data-phone="' + esc(c.phone) + '">' +
                esc(c.name) + (c.phone ? '<span>' + esc(c.phone) + "</span>" : "") + "</button>";
            }).join("");
          }
          box.classList.remove("hidden");
        })
        .catch(function () {});
    }, 180);
  });
  $("bkResults").addEventListener("click", function (event) {
    var btn = event.target.closest(".book-result");
    if (!btn) return;
    setPicked({ id: parseInt(btn.dataset.id, 10), name: btn.dataset.name, phone: btn.dataset.phone });
    $("bkSearch").value = btn.dataset.name;
  });
  $("bkNewToggle").addEventListener("click", function () {
    setPicked(null);
    $("bkNew").classList.toggle("hidden");
    $("bkResults").classList.add("hidden");
    if (!$("bkNew").classList.contains("hidden")) $("bkFirst").focus();
    renderReview();
  });

  /* Services are searched, not scrolled: the menu is already on
     the box (the options payload), so matching is local and
     instant — every token must land in the name or the category. */
  function serviceMinutes(service) {
    var level = memberLevels[$("bkMember").value];
    var override = service.minutes_by_level && service.minutes_by_level[level];
    return Number(override || service.minutes) || 60;
  }

  function totalServiceMinutes() {
    return pickedServices.reduce(function (total, service) {
      return total + serviceMinutes(service);
    }, 0);
  }

  function bookingClock(mins) {
    var h = Math.floor(mins / 60) % 24, m = mins % 60;
    var ap = h >= 12 ? "PM" : "AM", h12 = h % 12 || 12;
    return m
      ? h12 + ":" + String(m).padStart(2, "0") + " " + ap
        : h12 + " " + ap;
  }

  function renderReview() {
    var minutes = totalServiceMinutes();
    $("bkReview").hidden = !pickedServices.length;
    if (!pickedServices.length) return;
    var date = $("bkDate").value;
    var time = $("bkTime").value;
    var when = date ? new Date(date + "T12:00:00").toLocaleDateString(undefined, {
      weekday: "short", month: "short", day: "numeric", year: "numeric"
    }) : "";
    if (time) {
      var parts = time.split(":");
      var start = Number(parts[0]) * 60 + Number(parts[1]);
      var end = start + minutes;
      when += (when ? " · " : "") + bookingClock(start) + " – " + bookingClock(end);
      if (end >= 1440) when += " (+" + Math.floor(end / 1440) + "d)";
    }
    $("bkReviewWhen").textContent = when;
    var guest = pickedClient ? pickedClient.name : "";
    if (!$("bkNew").classList.contains("hidden")) {
      guest = ($("bkFirst").value + " " + $("bkLast").value).trim();
    }
    var stylist = $("bkMember").selectedOptions[0];
    $("bkReviewWho").textContent = [guest, stylist && stylist.text].filter(Boolean).join(" with ");
  }

  ["bkDate", "bkTime", "bkFirst", "bkLast"].forEach(function (id) {
    $(id).addEventListener("input", renderReview);
  });
  function renderPickedServices() {
    renderReview();
    var box = $("bkServicePicked");
    box.innerHTML = pickedServices.map(function (service, index) {
      return '<li><div class="book-picked"><span>' + esc(service.name) +
        " · " + serviceMinutes(service) + " min" +
        '</span><button type="button" data-service-index="' + index +
        '" aria-label="Remove ' + esc(service.name) + '">Remove</button></div></li>';
    }).join("");
    box.classList.toggle("hidden", !pickedServices.length);
    $("bkServiceTotal").textContent = pickedServices.length
      ? pickedServices.length + (pickedServices.length === 1 ? " service" : " services") +
        " · " + totalServiceMinutes() + " min total"
      : "";
  }

  function renderServiceResults() {
    var box = $("bkServiceResults");
    var q = $("bkServiceSearch").value.trim().toLowerCase();
    if (!q) { box.classList.add("hidden"); return; }
    var tokens = q.split(/\s+/);
    var hits = servicesCache.filter(function (s) {
      if (pickedServices.some(function (picked) { return picked.id === s.id; })) return false;
      var hay = (s.name + " " + (s.category || "")).toLowerCase();
      return tokens.every(function (t) { return hay.indexOf(t) !== -1; });
    }).slice(0, 10);
    if (!hits.length) {
      box.innerHTML = '<p class="book-noresults">No matching services to add.</p>';
    } else {
      box.innerHTML = hits.map(function (s) {
        return '<button type="button" class="book-result" data-id="' + s.id + '">' +
          esc(s.name) + "<span>" + esc(s.category || "") +
          " · " + serviceMinutes(s) + " min</span></button>";
      }).join("");
    }
    box.classList.remove("hidden");
  }

  $("bkServiceSearch").addEventListener("input", renderServiceResults);
  $("bkServiceSearch").addEventListener("focus", renderServiceResults);
  $("bkMember").addEventListener("change", function () {
    renderPickedServices();
    renderServiceResults();
  });
  $("bkServiceSearch").addEventListener("keydown", function (event) {
    if (event.key !== "ArrowDown") return;
    var results = $("bkServiceResults");
    var first = results.querySelector("button");
    if (first && !results.classList.contains("hidden")) {
      event.preventDefault();
      first.focus();
    }
  });
  $("bkServiceResults").addEventListener("click", function (event) {
    var btn = event.target.closest(".book-result");
    if (!btn) return;
    var service = servicesCache.find(function (s) { return String(s.id) === btn.dataset.id; });
    if (!service || pickedServices.some(function (picked) { return picked.id === service.id; })) return;
    pickedServices.push(service);
    $("bkServiceSearch").value = "";
    renderPickedServices();
    renderServiceResults();
    $("bkServiceSearch").focus();
  });
  $("bkServicePicked").addEventListener("click", function (event) {
    var button = event.target.closest("button[data-service-index]");
    if (!button) return;
    var index = Number(button.dataset.serviceIndex);
    pickedServices.splice(index, 1);
    renderPickedServices();
    renderServiceResults();
    var buttons = $("bkServicePicked").querySelectorAll("button");
    var remaining = buttons[Math.min(index, buttons.length - 1)];
    (remaining || $("bkServiceSearch")).focus();
  });

  function fail(message) {
    var err = $("bkErr");
    err.textContent = message;
    err.classList.remove("hidden");
  }

  $("bookSave").addEventListener("click", function () {
    $("bkErr").classList.add("hidden");
    var selectedServiceIds = pickedServices.map(function (service) { return service.id; });
    var payload = {
      staff_member_id: parseInt($("bkMember").value, 10),
      service_id: selectedServiceIds[0],
      service_ids: selectedServiceIds,
      date: $("bkDate").value,
      time: $("bkTime").value,
    };
    if (pickedClient) {
      payload.client_id = pickedClient.id;
    } else if (!$("bkNew").classList.contains("hidden")) {
      payload.new_client = {
        first_name: $("bkFirst").value.trim(),
        last_name: $("bkLast").value.trim(),
        phone: $("bkPhone").value.trim(),
      };
      if (!payload.new_client.first_name && !payload.new_client.last_name) {
        fail("Enter the new client's name, or pick an existing client.");
        return;
      }
    } else {
      fail("Pick a client from the search, or add a new client.");
      return;
    }
    if (!pickedServices.length) { fail("Add at least one service."); return; }
    if (!payload.staff_member_id) { fail("Choose a stylist."); return; }
    if (!payload.date || !payload.time) { fail("Pick a date and a start time."); return; }
    /* The founder's law, on the last write that still waited:
       a booking is a store play first. On the day book with
       the store live, the block is born in the embedded NEDB
       in this same frame — no HTTP in the click path — and
       the create drains to the node behind, whose answer
       renames the doc to its real id. The provisional doc
       carries only what the desk itself knows (who, what,
       when); the price and the visit chain are the node's to
       stamp, and its entry replaces the doc whole at the
       rename. The POST below remains for pages and tabs
       without a store. */
    /* The desk's own facts about the booking — who, what,
       when — computed once. The store's birth and the
       provisional paint below are built from this same doc:
       the price and the visit chain are the node's to stamp,
       and its entry replaces the doc whole when it lands. */
    var tp = payload.time.split(":");
    var startMin = (parseInt(tp[0], 10) || 0) * 60 + (parseInt(tp[1], 10) || 0);
    var endMin = startMin + totalServiceMinutes();
    if (pickedServices.length > 1 && endMin >= 24 * 60) {
      fail("Choose an earlier start so all services finish before midnight.");
      return;
    }
    var docFacts = {
      client: pickedClient
        ? pickedClient.name
        : (payload.new_client.first_name + " " +
           payload.new_client.last_name).trim(),
      service: pickedServices.map(function (service) { return service.name; }).join(" + "),
      cat: (pickedServices[0].category || "")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-+|-+$/g, "") || "misc",
      is_new: !pickedClient,
      start_min: startMin,
      end_min: endMin,
      amount: null,
      price_label: "",
      time_label: bookingClock(startMin) + " – " + bookingClock(endMin),
    };
    if (window.OpenSalonShadow && window.OpenSalonShadow.ready &&
        document.querySelector(".book-layout")) {
      /* PAINT BEFORE EVERYTHING. The block goes on the board
         from the desk's own facts in this frame — a pure model
         push, no engine call and no network ahead of it — and
         only then is the store asked to birth the doc under
         the very ref the paint already wears. The store's
         record finds the block standing and adopts it in
         place; the node's rename later swaps it for the true
         entry, one block throughout. Whatever the engine or
         the machine costs, the click's paint no longer pays
         it. */
      var paintRef = "tmp_" + Date.now() + "_" +
        Math.random().toString(36).slice(2, 8);
      document.dispatchEvent(new CustomEvent("os:provisional", {
        detail: {
          ref: paintRef,
          date: payload.date,
          entry: Object.assign({}, docFacts, {
            id: paintRef, staff_id: payload.staff_member_id,
            status: "booked", visit: paintRef, provisional: true,
          }),
        },
      }));
      var createEv = new CustomEvent("os:create", {
        detail: {
          payload: payload, handled: false, doc: docFacts,
          ref: paintRef,
        },
      });
      document.dispatchEvent(createEv);
      /* The store's birth adopted the painted block inside
         the dispatch. Only now does the modal close: paint
         first, close second, never a moment where the
         booking exists nowhere. */
      if (createEv.detail.handled) { hide(); return; }
      /* The store was live for the click but would not take
         the birth: the pre-paint comes off quietly and the
         POST path below paints its own provisional. */
      document.dispatchEvent(new CustomEvent("os:unbook", {
        detail: { ref: paintRef, date: payload.date, quiet: true },
      }));
    }
    /* No live store in this tab — the paint STILL does not
       wait. The founder's fallback law: mimic the data on
       click. A provisional block is painted from the desk's
       own facts in this same frame and the modal closes on
       it; the POST below is now pure finalization. The
       node's answer swaps the provisional for its true
       entry; a refusal takes the block back off the book
       and says so where the desk can see it. The dual store
       speeds the book up — it never gates it. */
    var provRef = null;
    if (document.querySelector(".book-layout")) {
      provRef = "prov_" + Date.now() + "_" +
        Math.random().toString(36).slice(2, 8);
      document.dispatchEvent(new CustomEvent("os:provisional", {
        detail: {
          ref: provRef,
          date: payload.date,
          entry: Object.assign({}, docFacts, {
            id: provRef, staff_id: payload.staff_member_id,
            status: "booked", visit: provRef, provisional: true,
          }),
        },
      }));
      hide();
    }
    var tokenEl = modal.querySelector('input[name="csrfmiddlewaretoken"]');
    $("bookSave").disabled = true;
    fetch("/daybook/book/", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": tokenEl ? tokenEl.value : "",
      },
      body: JSON.stringify(payload),
    }).then(function (r) {
      return r.json().then(function (data) { return { ok: r.ok, data: data }; });
    }).then(function (res) {
      if (res.ok && res.data.ok) {
        /* On the day book itself, the new block should simply
           appear — a full page load to show one booking is the
           old world's manners. The daybook claims the event;
           anywhere else, navigate as before. */
        var ev = new CustomEvent("os:booked", {
          detail: {
            id: res.data.appointment_id, date: res.data.date,
            entry: res.data.entry || null, handled: false,
            provisional: provRef,
          },
        });
        document.dispatchEvent(ev);
        if (ev.detail.handled) {
          hide();
        } else {
          window.location.href = "/?date=" + res.data.date;
        }
      } else {
        var message = (res.data && res.data.error) ||
          "That booking did not save — try again.";
        if (provRef) {
          document.dispatchEvent(new CustomEvent("os:unbook", {
            detail: { ref: provRef, date: payload.date, message: message },
          }));
        } else {
          fail(message);
        }
      }
    }).catch(function () {
      if (provRef) {
        document.dispatchEvent(new CustomEvent("os:unbook", {
          detail: {
            ref: provRef, date: payload.date,
            message: "That booking did not save — it has been taken off the book.",
          },
        }));
      } else {
        fail("That booking did not save — try again.");
      }
    }).finally(function () {
      $("bookSave").disabled = false;
    });
  });

  openBtn.addEventListener("click", function () {
    pendingPrefill = null;
    show();
  });
  $("bookClose").addEventListener("click", hide);
  $("bookCancel").addEventListener("click", hide);
  modal.addEventListener("click", function (event) {
    if (event.target === modal) hide();
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && !modal.classList.contains("hidden")) hide();
  });

  /* ---- roster book: the grid is the editor ----
     Drag on a column's empty space to lay hours down; drag a
     block to move it. Both post the book's own actions (place /
     move) as plain forms — the server stays the one law. New
     hours take the scope of the column's Every-week switch; a
     moved block keeps its own scope. Times snap to 15 minutes;
     a plain click loads a two-hour suggestion into the column's
     place form instead of posting anything. */
  var rbBook = document.querySelector(".rb-book");
  if (rbBook) {
    var RB_START = 8 * 60, RB_SPAN = 12 * 60;
    function rbSnap(mins) {
      return Math.max(RB_START, Math.min(RB_START + RB_SPAN, Math.round(mins / 15) * 15));
    }
    function rbMinutes(body, clientY) {
      var r = body.getBoundingClientRect();
      return RB_START + ((clientY - r.top) / r.height) * RB_SPAN;
    }
    function rbHHMM(mins) {
      return String(Math.floor(mins / 60)).padStart(2, "0") + ":" + String(mins % 60).padStart(2, "0");
    }
    function rbLabel(mins) {
      var h = Math.floor(mins / 60), m = mins % 60;
      var ap = h >= 12 ? "PM" : "AM", h12 = h % 12 || 12;
      return m ? h12 + ":" + String(m).padStart(2, "0") + " " + ap : h12 + " " + ap;
    }
    function rbHeadForm(member) {
      return rbBook.querySelector(
        '.rb-colhead-cell[data-member="' + member + '"] form.rb-place'
      );
    }
    function rbParse(hhmm) {
      var p = String(hhmm || "").split(":");
      return (parseInt(p[0], 10) || 0) * 60 + (parseInt(p[1], 10) || 0);
    }
    function rbDuration(mins) {
      var h = Math.floor(mins / 60), m = mins % 60;
      if (h && m) return h + "h " + m + "m";
      return h ? h + "h" : m + "m";
    }
    /* The chain, on the roster book: when the roster store is
       live, a gesture's play records there first (os:rplay) —
       the store repaints the column from its own word and the
       drain carries the play to the node behind. The form
       post below survives only for a tab whose store never
       woke, exactly as the day book keeps its server path. */
    function rbPlay(fields) {
      var op = {
        kind: fields.action,
        member: parseInt(fields.member, 10),
        weekly: fields.weekly === "on",
      };
      if (fields.pattern) op.pattern = fields.pattern;
      if (fields.start) op.start_min = rbParse(fields.start);
      if (fields.end) op.end_min = rbParse(fields.end);
      document.dispatchEvent(new CustomEvent("os:rplay", { detail: op }));
    }
    function rbStoreLive() {
      return !!(window.OpenSalonRoster && window.OpenSalonRoster.ready);
    }
    function rbPost(fields, csrfForm) {
      if (rbStoreLive()) { rbPlay(fields); return; }
      var form = document.createElement("form");
      form.method = "post";
      form.action = window.location.pathname;
      var token = csrfForm
        ? csrfForm.querySelector('input[name="csrfmiddlewaretoken"]')
        : rbBook.querySelector('input[name="csrfmiddlewaretoken"]');
      if (token) {
        var t = document.createElement("input");
        t.type = "hidden";
        t.name = "csrfmiddlewaretoken";
        t.value = token.value;
        form.appendChild(t);
      }
      Object.keys(fields).forEach(function (name) {
        if (fields[name] === "" || fields[name] == null) return;
        var input = document.createElement("input");
        input.type = "hidden";
        input.name = name;
        input.value = fields[name];
        form.appendChild(input);
      });
      document.body.appendChild(form);
      form.submit();
    }

    rbBook.querySelectorAll(".rb-body").forEach(function (body) {
      body.addEventListener("pointerdown", function (ev) {
        if (ev.target.closest("form, button, .rb-shift, .rb-off")) return;
        ev.preventDefault();
        var startMin = rbSnap(rbMinutes(body, ev.clientY));
        var cur = startMin;
        var ghost = document.createElement("div");
        ghost.className = "rb-ghost";
        body.appendChild(ghost);
        function draw() {
          var a = Math.min(startMin, cur), b = Math.max(startMin, cur);
          ghost.style.top = ((a - RB_START) / RB_SPAN * 100) + "%";
          ghost.style.height = Math.max((b - a) / RB_SPAN * 100, 2) + "%";
          ghost.textContent = rbLabel(a) + " – " + rbLabel(b);
          return [a, b];
        }
        draw();
        function move(e2) { cur = rbSnap(rbMinutes(body, e2.clientY)); draw(); }
        function up() {
          window.removeEventListener("pointermove", move);
          window.removeEventListener("pointerup", up);
          var range = draw();
          ghost.remove();
          var member = body.dataset.member;
          var headForm = rbHeadForm(member);
          if (range[1] - range[0] >= 30) {
            var sw = headForm
              ? headForm.querySelector("[data-weekly-switch]")
              : null;
            rbPost({
              action: "place", member: member, date: rbBook.dataset.date,
              start: rbHHMM(range[0]), end: rbHHMM(range[1]),
              weekly: sw && sw.checked ? "on" : "",
            }, headForm);
          } else if (headForm) {
            headForm.querySelector('input[name="start"]').value = rbHHMM(range[0]);
            headForm.querySelector('input[name="end"]').value =
              rbHHMM(Math.min(range[0] + 120, RB_START + RB_SPAN));
            headForm.classList.add("rb-flash");
            setTimeout(function () { headForm.classList.remove("rb-flash"); }, 1200);
          }
        }
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", up);
      });
    });

    function rbBindShift(block) {
      block.addEventListener("pointerdown", function (ev) {
        if (ev.target.closest("form, button, label, input")) return;
        ev.preventDefault();
        var body = block.closest(".rb-body");
        var sp = block.dataset.start.split(":"), ep = block.dataset.end.split(":");
        var startMin = (+sp[0]) * 60 + (+sp[1]);
        var dur = ((+ep[0]) * 60 + (+ep[1])) - startMin;
        var grabOffset = rbMinutes(body, ev.clientY) - startMin;
        var origTop = block.style.top;
        var cur = startMin;
        block.classList.add("rb-moving");
        function move(e2) {
          cur = rbSnap(rbMinutes(body, e2.clientY) - grabOffset);
          cur = Math.max(RB_START, Math.min(RB_START + RB_SPAN - dur, cur));
          block.style.top = ((cur - RB_START) / RB_SPAN * 100) + "%";
        }
        function up() {
          window.removeEventListener("pointermove", move);
          window.removeEventListener("pointerup", up);
          block.classList.remove("rb-moving");
          if (cur === startMin) { block.style.top = origTop; return; }
          var fields = {
            action: "move", member: body.dataset.member,
            date: rbBook.dataset.date,
            start: rbHHMM(cur), end: rbHHMM(cur + dur),
          };
          if (block.dataset.source === "weekly") {
            fields.weekly = "on";
            fields.pattern = block.dataset.pattern;
          }
          rbPost(fields, rbHeadForm(body.dataset.member));
        }
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", up);
      });
    }
    rbBook.querySelectorAll(".rb-shift").forEach(rbBindShift);

    /* The block controls and the head place form ride the
       same chain when the store is live: their fields become
       a play instead of a page reload. The switch in a weekly
       block's Remove form keeps its law — off posts an
       instance ruling, on removes the pattern everywhere. */
    rbBook.addEventListener("submit", function (ev) {
      if (!rbStoreLive()) return;
      var fd = new FormData(ev.target);
      var action = fd.get("action");
      if (!action) return;
      ev.preventDefault();
      var fields = {
        action: action,
        member: fd.get("member"),
        weekly: fd.get("weekly") != null ? "on" : "",
      };
      if (fd.get("pattern")) fields.pattern = fd.get("pattern");
      if (fd.get("start")) fields.start = fd.get("start");
      if (fd.get("end")) fields.end = fd.get("end");
      rbPlay(fields);
    });

    function rbCsrf() {
      var t = rbBook.querySelector('input[name="csrfmiddlewaretoken"]');
      return t ? t.value : "";
    }
    function rbHidden(name, value) {
      return '<input type="hidden" name="' + name + '" value="' + value + '">';
    }
    function rbBlockEl(member, date, band) {
      var el = document.createElement("div");
      el.className = "rb-shift src-" + band.source;
      el.style.top = ((band.start_min - RB_START) / RB_SPAN * 100) + "%";
      el.style.height = ((band.end_min - band.start_min) / RB_SPAN * 100) + "%";
      el.dataset.start = rbHHMM(band.start_min);
      el.dataset.end = rbHHMM(band.end_min);
      el.dataset.source = band.source;
      var html = '<div class="rb-shift-top"><span class="rb-shift-t">' +
        rbLabel(band.start_min) + " \u2013 " + rbLabel(band.end_min) + "</span></div>";
      if (band.source === "weekly") {
        if (band.pattern != null) el.dataset.pattern = band.pattern;
        html += '<form method="post" class="rb-ctl">' +
          rbHidden("csrfmiddlewaretoken", rbCsrf()) +
          '<span class="rb-chip">Every week</span>' +
          rbHidden("action", "off") + rbHidden("member", member) +
          rbHidden("date", date) +
          (band.pattern != null ? rbHidden("pattern", band.pattern) : "") +
          '<label class="rb-switch sm" title="On: remove from every week. Off: remove just this day.">' +
          '<input type="checkbox" name="weekly" checked><span></span></label>' +
          '<button class="rb-mini danger" type="submit">Remove</button></form>';
      } else {
        html += '<div class="rb-ctl"><span class="rb-chip">This day</span>' +
          '<form method="post" class="rb-inline">' +
          rbHidden("csrfmiddlewaretoken", rbCsrf()) +
          rbHidden("action", "clear") + rbHidden("member", member) +
          rbHidden("date", date) +
          '<button class="rb-mini" type="submit">Undo</button></form>' +
          '<form method="post" class="rb-inline">' +
          rbHidden("csrfmiddlewaretoken", rbCsrf()) +
          rbHidden("action", "off") + rbHidden("member", member) +
          rbHidden("date", date) +
          '<button class="rb-mini danger" type="submit">Day off</button></form></div>';
      }
      el.innerHTML = html;
      return el;
    }
    /* Repaint one column from the store's word: the resolved
       bands (or the day's off ruling) replace the body's
       blocks wholesale, fresh blocks take the drag binding,
       and the head's hours label follows. A column with a
       drag in flight keeps its block — the drop's own play
       repaints it. */
    function rbPaintColumn(state) {
      var body = rbBook.querySelector(
        '.rb-body[data-member="' + state.member + '"]'
      );
      if (!body || body.querySelector(".rb-moving")) return;
      body.querySelectorAll(".rb-shift, .rb-off, .rb-empty")
        .forEach(function (el) { el.remove(); });
      var date = rbBook.dataset.date;
      if (state.off) {
        var off = document.createElement("div");
        off.className = "rb-off";
        off.innerHTML = "Off \u2014 this day only " +
          '<form method="post" class="rb-inline">' +
          rbHidden("csrfmiddlewaretoken", rbCsrf()) +
          rbHidden("action", "clear") + rbHidden("member", state.member) +
          rbHidden("date", date) +
          '<button class="rb-mini" type="submit">Undo</button></form>';
        body.appendChild(off);
      } else if (state.bands.length) {
        state.bands.forEach(function (band) {
          var el = rbBlockEl(state.member, date, band);
          body.appendChild(el);
          rbBindShift(el);
        });
      } else {
        var empty = document.createElement("div");
        empty.className = "rb-empty";
        empty.innerHTML = "No hours<br><span>drag to add</span>";
        body.appendChild(empty);
      }
      var cell = rbBook.querySelector(
        '.rb-colhead-cell[data-member="' + state.member + '"]'
      );
      var util = cell ? cell.querySelector(".cutil") : null;
      if (util) {
        if (util.dataset.levelPart == null) {
          var parts = util.textContent.split(" \u00b7 ");
          if (parts.length > 1 &&
              /^\d+h( \d+m)?$|^\d+m$/.test(parts[parts.length - 1].trim())) {
            parts.pop();
          }
          util.dataset.levelPart = parts.join(" \u00b7 ");
        }
        util.textContent = (util.dataset.levelPart
          ? util.dataset.levelPart + " \u00b7 " : "") +
          (state.total_minutes ? rbDuration(state.total_minutes) : "");
      }
    }
    document.addEventListener("os:rstate", function (event) {
      if (event.detail && event.detail.member != null) {
        rbPaintColumn(event.detail);
      }
    });
  }
})();

/* ---- Time clock: the sidebar clock + PIN popover ----
   One PIN entry unlocks one person's standing: clocked in (since
   when) or clocked out, with the single opposite action offered.
   Status lives on the server's AttendanceRecord event log; this
   only asks and shows. */
(function () {
  /* The dual store, made visible. The sidebar chip says
     where this tab's book lives — the embedded store in
     this tab, or the server — so nobody ever has to guess
     (or open a console) which world a screen is in. Pages
     without a store module are honestly in server mode;
     the day book's shadow and the roster book's store each
     declare themselves on the body when they boot. */
  (function () {
    var chipEl = document.getElementById("storeChip");
    if (!chipEl) return;
    var textEl = document.getElementById("storeChipText");
    var hasStore = !!document.querySelector(
      'script[type="module"][src*="shadow"], ' +
      'script[type="module"][src*="roster-store"]'
    );
    function paintChip() {
      var live = document.body.dataset.shadow === "live" ||
        document.body.dataset.rosterStore === "live";
      chipEl.classList.toggle("is-live", live);
      chipEl.classList.toggle("is-server", !live);
      if (textEl) {
        textEl.textContent = live
          ? "Local store live"
          : hasStore ? "Local store…" : "Server mode";
      }
    }
    document.addEventListener("os:shadow-ready", paintChip);
    document.addEventListener("os:restored", paintChip);
    paintChip();
    if (hasStore) {
      var tries = 0;
      var iv = setInterval(function () {
        paintChip();
        tries += 1;
        if (document.body.dataset.shadow ||
            document.body.dataset.rosterStore || tries > 12) {
          clearInterval(iv);
        }
      }, 600);
    }
  })();

  var card = document.getElementById("clockCard");
  var modal = document.getElementById("clockModal");
  if (!card || !modal) return;
  var timeEl = document.getElementById("clockTime");
  var tz = card.getAttribute("data-tz") || undefined;
  function tick() {
    try {
      timeEl.textContent = new Intl.DateTimeFormat("en-US", {
        timeZone: tz, hour: "numeric", minute: "2-digit", second: "2-digit",
      }).format(new Date());
    } catch (e) {
      timeEl.textContent = new Date().toLocaleTimeString();
    }
  }
  tick();
  setInterval(tick, 1000);

  var pinInput = document.getElementById("clockPin");
  var pinStage = document.getElementById("clockPinStage");
  var statusStage = document.getElementById("clockStatusStage");
  var errEl = document.getElementById("clockErr");
  var err2El = document.getElementById("clockErr2");
  var nameEl = document.getElementById("clockName");
  var avatarEl = document.getElementById("clockAvatar");
  var lineEl = document.getElementById("clockStatusLine");
  var actionBtn = document.getElementById("clockAction");
  var currentPin = "";
  var current = null;
  var justDone = false;

  function showErr(el, msg) {
    el.textContent = msg || "";
    el.classList.toggle("hidden", !msg);
  }
  function csrf() {
    var t = modal.querySelector('input[name="csrfmiddlewaretoken"]');
    return t ? t.value : "";
  }
  function post(url, pin) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: JSON.stringify({ pin: pin }),
    }).then(function (r) {
      return r.json().then(function (data) { return { status: r.status, data: data }; });
    });
  }
  function showStatus(data, note) {
    current = data;
    pinStage.classList.add("hidden");
    statusStage.classList.remove("hidden");
    avatarEl.textContent = data.initials || "--";
    nameEl.textContent = data.member || "";
    if (note) {
      lineEl.textContent = note;
    } else if (data.clocked_in) {
      lineEl.textContent = "Clocked in since " + (data.since || "");
    } else {
      lineEl.textContent = "Clocked out";
    }
    actionBtn.textContent = data.action || "Clock in";
    showErr(err2El, "");
  }
  function reset() {
    currentPin = "";
    current = null;
    justDone = false;
    pinInput.value = "";
    showErr(errEl, "");
    showErr(err2El, "");
    statusStage.classList.add("hidden");
    pinStage.classList.remove("hidden");
  }
  function open() {
    reset();
    modal.classList.remove("hidden");
    setTimeout(function () { pinInput.focus(); }, 30);
  }
  function close() {
    modal.classList.add("hidden");
    reset();
  }
  function submitPin() {
    var pin = pinInput.value.trim();
    if (!pin) { showErr(errEl, "Type your PIN first."); return; }
    showErr(errEl, "");
    post(modal.getAttribute("data-status-url"), pin).then(function (res) {
      if (!res.data || !res.data.ok) {
        showErr(errEl, (res.data && res.data.error) || "That PIN didn't work.");
        pinInput.select();
        return;
      }
      currentPin = pin;
      showStatus(res.data);
    }).catch(function () { showErr(errEl, "The clock didn't answer — try again."); });
  }
  function doToggle() {
    if (!currentPin) return;
    actionBtn.disabled = true;
    post(modal.getAttribute("data-toggle-url"), currentPin).then(function (res) {
      actionBtn.disabled = false;
      if (!res.data || !res.data.ok) {
        showErr(err2El, (res.data && res.data.error) || "That didn't go through.");
        return;
      }
      var when = "";
      try {
        when = new Intl.DateTimeFormat("en-US", {
          timeZone: tz, hour: "numeric", minute: "2-digit",
        }).format(new Date());
      } catch (e) { when = new Date().toLocaleTimeString(); }
      var note = res.data.just === "in"
        ? "Clocked in at " + when + " — have a good shift."
        : "Clocked out at " + when + " — see you next time.";
      showStatus(res.data, note);
      actionBtn.textContent = "Done";
      currentPin = "";
      justDone = true;
    }).catch(function () {
      actionBtn.disabled = false;
      showErr(err2El, "The clock didn't answer — try again.");
    });
  }

  card.addEventListener("click", open);
  document.getElementById("clockClose").addEventListener("click", close);
  document.getElementById("clockCancel").addEventListener("click", close);
  document.getElementById("clockEnter").addEventListener("click", submitPin);
  document.getElementById("clockBack").addEventListener("click", reset);
  actionBtn.addEventListener("click", function () {
    if (justDone) { close(); return; }
    if (currentPin) doToggle();
  });
  pinInput.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter") { ev.preventDefault(); submitPin(); }
  });
  pinInput.addEventListener("input", function () {
    pinInput.value = pinInput.value.replace(/[^0-9]/g, "").slice(0, 8);
  });
  document.getElementById("clockPad").addEventListener("click", function (ev) {
    var btn = ev.target.closest("button");
    if (!btn) return;
    if (btn.getAttribute("data-digit")) {
      if (pinInput.value.length < 8) pinInput.value += btn.getAttribute("data-digit");
    } else if (btn.getAttribute("data-act") === "clear") {
      pinInput.value = "";
    } else if (btn.getAttribute("data-act") === "back") {
      pinInput.value = pinInput.value.slice(0, -1);
    }
    pinInput.focus();
  });
  modal.addEventListener("click", function (ev) {
    if (ev.target === modal) close();
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && !modal.classList.contains("hidden")) close();
  });

  /* Capability modals (price book + team page): who performs
     what. One delegated ear under the app modal law — .hidden
     off to open, back on to close; a click on the backdrop
     itself closes too. The category All/None buttons in a
     stylist's services modal tick or clear just their own
     group. Inert on pages without the triggers. */
  document.addEventListener("click", function (event) {
    var opener = event.target.closest("[data-cap-open]");
    if (opener) {
      var modal = document.getElementById(
        opener.getAttribute("data-cap-open")
      );
      if (modal) modal.classList.remove("hidden");
      return;
    }
    var closer = event.target.closest("[data-cap-close]");
    if (closer) {
      var own = closer.closest(".book-modal");
      if (own) own.classList.add("hidden");
      return;
    }
    if (
      event.target.classList &&
      event.target.classList.contains("book-modal") &&
      event.target.id.indexOf("cap") === 0
    ) {
      event.target.classList.add("hidden");
      return;
    }
    var bulk = event.target.closest("[data-cap-all],[data-cap-none]");
    if (bulk) {
      var group = bulk.closest("[data-cap-group]");
      if (group) {
        var on = bulk.hasAttribute("data-cap-all");
        group.querySelectorAll("input[type=checkbox]").forEach(
          function (box) { box.checked = on; }
        );
      }
    }
  });
})();

/* ---- Stylist sign-in: the sidebar link opens a glass modal ----
   PIN only (founder, 2026-11-30): the salon is implied by the
   desk you are standing at and the PIN is unique on the team, so
   the PIN alone names the account — the clock's own rule, reused
   through /signin/pin/. The old door was a full-page chain
   (page -> sign-in page -> redirect -> My day); the modal ends
   it: success dismisses the modal and refreshes the page where
   it stands, and a wrong PIN answers inside the modal. The
   standalone /signin/ page remains for direct visits; without
   JS this link simply goes there, as it always did. */
(function () {
  var modal = document.getElementById("signInModal");
  if (!modal) return;
  var link = document.getElementById("signInLink");
  var pinInput = document.getElementById("siPin");
  var errEl = document.getElementById("siErr");
  var enterBtn = document.getElementById("siEnter");

  function showErr(msg) {
    errEl.textContent = msg || "";
    errEl.classList.toggle("hidden", !msg);
  }
  function csrf() {
    var t = modal.querySelector('input[name="csrfmiddlewaretoken"]');
    return t ? t.value : "";
  }
  function reset() {
    pinInput.value = "";
    showErr("");
    enterBtn.disabled = false;
  }
  function open(ev) {
    if (ev) ev.preventDefault();
    reset();
    modal.classList.remove("hidden");
    setTimeout(function () { pinInput.focus(); }, 30);
  }
  function close() {
    modal.classList.add("hidden");
    reset();
  }
  function submit() {
    var pin = pinInput.value.trim();
    if (!pin) { showErr("Type your PIN first."); return; }
    showErr("");
    enterBtn.disabled = true;
    fetch(modal.getAttribute("data-signin-url"), {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: JSON.stringify({ pin: pin }),
    }).then(function (r) {
      return r.json().then(function (data) { return { status: r.status, data: data }; });
    }).then(function (res) {
      enterBtn.disabled = false;
      if (!res.data || !res.data.ok) {
        showErr((res.data && res.data.error) || "That PIN didn't work.");
        pinInput.select();
        return;
      }
      /* Signed in: the session is set. Dismiss and refresh the
         page where it stands — its own reload, no chain. */
      close();
      window.location.reload();
    }).catch(function () {
      enterBtn.disabled = false;
      showErr("Sign-in didn't answer — try again.");
    });
  }

  if (link) link.addEventListener("click", open);
  document.getElementById("siClose").addEventListener("click", close);
  document.getElementById("siCancel").addEventListener("click", close);
  enterBtn.addEventListener("click", submit);
  pinInput.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter") { ev.preventDefault(); submit(); }
  });
  pinInput.addEventListener("input", function () {
    pinInput.value = pinInput.value.replace(/[^0-9]/g, "").slice(0, 8);
  });
  document.getElementById("siPad").addEventListener("click", function (ev) {
    var btn = ev.target.closest("button");
    if (!btn) return;
    if (btn.getAttribute("data-digit")) {
      if (pinInput.value.length < 8) pinInput.value += btn.getAttribute("data-digit");
    } else if (btn.getAttribute("data-act") === "clear") {
      pinInput.value = "";
    } else if (btn.getAttribute("data-act") === "back") {
      pinInput.value = pinInput.value.slice(0, -1);
    }
    pinInput.focus();
  });
  modal.addEventListener("click", function (ev) {
    if (ev.target === modal) close();
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && !modal.classList.contains("hidden")) close();
  });
})();

/* Shared desk navigation and client search. */
(function () {
  var menu = document.getElementById("workspace-menu");
  if (!menu) return;
  var opener = document.querySelector(".workspace-menu-toggle");
  opener.addEventListener("click", function () { menu.showModal(); });
  menu.addEventListener("click", function (event) {
    if (event.target !== menu) return;
    var bounds = menu.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right ||
        event.clientY < bounds.top || event.clientY > bounds.bottom) menu.close();
  });
  var hint = document.getElementById("client-search-shortcut");
  hint.textContent = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K";
  hint.hidden = false;
  document.addEventListener("keydown", function (event) {
    if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k" ||
        document.querySelector("dialog[open], .book-modal:not(.hidden)")) return;
    event.preventDefault();
    var search = document.querySelector(".command input");
    search.focus();
    search.select();
  });
})();
