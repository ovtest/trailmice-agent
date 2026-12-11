// Live view: while the agent works, refresh the trace every second; reload once it has finished.
(function () {
  const box = document.querySelector("[data-live-trace]");
  if (box) {
    const id = box.dataset.liveTrace;
    const tick = async () => {
      try {
        const r = await fetch(`/api/inquiries/${id}`); const j = await r.json();
        const t = await fetch(`/inquiries/${id}/trace`); box.innerHTML = await t.text();
        if (!j.active) { location.reload(); return; }
      } catch (e) { /* server restarting: keep trying */ }
      setTimeout(tick, 1000);
    };
    setTimeout(tick, 800);
  }
  const auto = document.querySelector("[data-autorefresh]");
  if (auto) setTimeout(() => location.reload(), Number(auto.dataset.autorefresh) * 1000);
  document.querySelectorAll("tr[data-href]").forEach(tr => tr.addEventListener("click", () => location.href = tr.dataset.href));
  const copy = document.querySelector("[data-copy]");
  if (copy) copy.addEventListener("click", async () => {
    const el = document.getElementById(copy.dataset.copy);
    await navigator.clipboard.writeText(el.innerText || el.value); copy.textContent = "Copied";
  });
})();
