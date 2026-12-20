// The Update Firmware dialog: the go-ahead, the update's progress as the
// core reports it, and its result.

import { api, store, subscribe } from "./state.js";
import { esc } from "./dom.js";

const STEPS = {
  entry: "Asking the board for its bootloader",
  bootloader: "Opening the bootloader",
  write: "Writing",
  confirm: "Waiting for the board to report its identity",
};
const thin = (num) => num.toLocaleString("en-US").replaceAll(",", " ");

// [impl->app~views_030~1]
export function openUpdateDialog() {
  if (document.querySelector(".update-scrim")) return;
  const { elf, connection } = store;
  const scrim = document.createElement("div");
  scrim.className = "reject-scrim update-scrim";
  scrim.innerHTML = `
    <div class="reject-dialog" role="dialog" aria-modal="true">
      <h2 class="reject-title display">Update firmware</h2>
      <p class="reject-body">
        Write build <code data-image>${esc(elf.buildId)}</code> (${thin(elf.imageBytes)} bytes)
        ${connection.buildId ? `over the board's <code>${esc(connection.buildId)}</code>` : "to the board in its bootloader"}.
      </p>
      <div class="update-progress" hidden>
        <span class="update-step" data-step></span>
        <div class="update-bar"><div class="update-bar-fill" data-fill></div></div>
        <span class="update-bytes mono" data-bytes></span>
      </div>
      <div class="reject-reason" data-result hidden>
        <span class="reject-reason-label" data-result-label></span>
        <span class="mono" data-result-text></span>
      </div>
      <div class="reject-actions">
        <button class="btn btn-primary" data-go>Update</button>
        <button class="btn btn-secondary" data-dismiss>Cancel</button>
      </div>
    </div>`;
  const q = (sel) => scrim.querySelector(sel);
  let running = false;

  const unsubscribe = subscribe("firmware-update", (p) => {
    q("[data-step]").textContent = STEPS[p.step] ?? p.step;
    q("[data-fill]").style.width = `${p.total ? (100 * p.written) / p.total : 0}%`;
    q("[data-bytes]").textContent = `${thin(p.written)} / ${thin(p.total)} bytes`;
  });
  const close = () => {
    if (running) return; // the update has no cancel: the dialog stays with it
    unsubscribe();
    window.removeEventListener("keydown", onKey, true);
    scrim.remove();
  };
  const onKey = (ev) => {
    if (ev.key !== "Escape") return;
    ev.stopImmediatePropagation();
    close();
  };
  const showResult = (label, text, failed) => {
    q(".update-progress").hidden = true;
    q("[data-result]").hidden = false;
    q("[data-result]").classList.toggle("update-result--ok", !failed);
    q("[data-result-label]").textContent = label;
    q("[data-result-text]").textContent = text; // verbatim
    q("[data-dismiss]").hidden = false;
    q("[data-dismiss]").textContent = "Close";
    q("[data-dismiss]").focus();
  };
  const go = async () => {
    running = true;
    q("[data-go]").hidden = true;
    q("[data-dismiss]").hidden = true;
    q(".update-progress").hidden = false;
    try {
      const outcome = await api.updateFirmware();
      running = false;
      if (outcome.result === "confirmed") showResult("the board reports", outcome.build_id, false);
      else showResult("written, not confirmed — no serial port to ask", outcome.build_id, false);
    } catch (cause) {
      running = false;
      showResult("update failed", String(cause), true);
    }
  };

  window.addEventListener("keydown", onKey, true);
  scrim.addEventListener("click", (ev) => {
    if (ev.target.dataset.go !== undefined) go();
    else if (ev.target.dataset.dismiss !== undefined) close();
  });
  document.body.appendChild(scrim);
  q("[data-dismiss]").focus();
}
