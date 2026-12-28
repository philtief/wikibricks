// Fills in the remote job after the page is there, so a slow or missing connection never holds the page up.
"use strict";
const box = document.querySelector("[data-remote]");
async function load() {
  try {
    // Offline, the Databricks SDK retries for minutes before it gives up.
    const response = await fetch(box.dataset.remote, { signal: AbortSignal.timeout(20000) });
    if (!response.ok) throw new Error(response.status);
    const html = await response.text();
    if (html !== box.innerHTML) box.innerHTML = html;
  } catch {
    box.textContent = "Remote curation: Databricks did not answer. Check your connection and reload the page.";
  }
}
load();
document.addEventListener("visibilitychange", () => document.hidden || load());
