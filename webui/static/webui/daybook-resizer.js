/* Each day fragment carries a new handle. Keep the preference on the document
   so a grid swap or a refresh starts at the same height. */
(() => {
  function revealWaitlist() {
    if (location.hash === "#daybook-waitlist") {
      const panel = document.getElementById("daybook-waitlist");
      if (panel) panel.open = true;
    }
  }
  revealWaitlist();
  window.addEventListener("hashchange", revealWaitlist);
  const storageKey = "opensalon.daybook.height";
  const min = 320;
  let preferred;
  try {
    const saved = Number(localStorage.getItem(storageKey));
    if (Number.isFinite(saved) && saved >= min && saved <= 1600) preferred = saved;
  } catch { /* Storage may be disabled on a kiosk. */ }

  class DaybookResizer extends HTMLElement {
    connectedCallback() {
      const pane = this.previousElementSibling;
      const rootStyle = document.documentElement.style;
      if (preferred) rootStyle.setProperty("--daybook-height", preferred + "px");

      const height = () => Math.round(pane.getBoundingClientRect().height);
      const max = () => Math.min(1600, Math.max(min,
        pane.scrollHeight + pane.offsetHeight - pane.clientHeight));
      const setHeight = value => {
        preferred = Math.max(min, Math.min(max(), Math.round(value)));
        rootStyle.setProperty("--daybook-height", preferred + "px");
        this.setAttribute("aria-valuenow", preferred);
        this.setAttribute("aria-valuetext", preferred + " pixels");
      };
      const remember = () => {
        try { localStorage.setItem(storageKey, String(preferred)); } catch { /* Private kiosk. */ }
      };
      let drag;
      this.onpointerdown = event => {
        if (!event.isPrimary || event.button !== 0) return;
        this.setPointerCapture(event.pointerId);
        this.focus({preventScroll: true});
        drag = {id: event.pointerId, y: event.clientY, height: height()};
        event.preventDefault();
      };
      this.onpointermove = event => {
        if (drag && drag.id === event.pointerId) setHeight(drag.height + event.clientY - drag.y);
      };
      this.onlostpointercapture = () => {
        if (drag && preferred) remember();
        drag = null;
      };
      this.onkeydown = event => {
        const targets = {
          ArrowUp: height() - 32, ArrowDown: height() + 32, Home: min, End: max()
        };
        if (!Object.hasOwn(targets, event.key)) return;
        event.preventDefault();
        setHeight(targets[event.key]);
        remember();
      };
      this.observer = new ResizeObserver(() => {
        if (!height()) return; // Mobile uses the agenda.
        this.setAttribute("aria-valuemax", max());
        this.setAttribute("aria-valuenow", height());
        this.setAttribute("aria-valuetext", height() + " pixels");
      });
      this.observer.observe(pane);
    }
    disconnectedCallback() {
      this.observer.disconnect();
    }
  }
  customElements.define("daybook-resizer", DaybookResizer);
})();
