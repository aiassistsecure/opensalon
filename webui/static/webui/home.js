(() => {
  const opening = document.getElementById("home-book");
  if (opening) opening.addEventListener("click", () => window.osOpenBooking(opening.dataset));
  document.querySelectorAll("[data-check-in]").forEach(button => {
    button.addEventListener("click", async () => {
      button.disabled = true;
      const error = document.getElementById("home-error");
      try {
        const response = await fetch(document.querySelector(".desk-home").dataset.statusUrl, {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-CSRFToken": document.querySelector("[name=csrfmiddlewaretoken]").value},
          body: JSON.stringify({appointment_id: Number(button.dataset.checkIn), status: "arrived"})
        });
        const result = await response.json();
        if (!result.ok) throw new Error(result.error || "Check-in failed.");
        location.reload();
      } catch (e) {
        error.textContent = e.message;
        error.hidden = false;
        button.disabled = false;
      }
    });
  });
})();
