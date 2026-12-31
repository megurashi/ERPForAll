/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
import { registerFieldWidget, type WidgetEnvironment, type WidgetHandle } from "@erpforall/client";

const POLL_MS = 3000;
const LABELS: Record<string, string> = {
  disconnected: "Disconnected",
  connecting: "Connecting...",
  qr: "Waiting QR Scan",
  connected: "Connected",
  error: "Error",
};

function waSessionPollWidget(env: WidgetEnvironment): WidgetHandle {
  const root = document.createElement("span");
  const current = typeof env.value === "string" ? env.value : "disconnected";
  root.className = `sultan-wa-state sultan-wa-state--${current}`;

  const label = document.createElement("span");
  label.textContent = LABELS[current] ?? current;
  root.appendChild(label);

  const polling = current === "connecting" || current === "qr";
  const note = document.createElement("span");
  note.className = "sultan-wa-poll-note";
  if (polling) {
    note.textContent = "Auto-refresh 3s";
    root.appendChild(note);
  }

  let timer: number | undefined;
  let stopped = false;

  const stop = (): void => {
    stopped = true;
    if (timer !== undefined) {
      window.clearInterval(timer);
      timer = undefined;
    }
  };

  const recordId = typeof env.values?.["id"] === "number" ? (env.values["id"] as number) : null;
  if (polling && recordId !== null && env.changeValues) {
    let inflight = false;
    const tick = async (): Promise<void> => {
      if (stopped || inflight || env.signal?.aborted) return;
      inflight = true;
      try {
        const res = await env.rpc.call("sultan.whatsapp.session", "read", {
          ids: [recordId],
          fields: ["state", "phone_number", "qr_image", "last_error"],
          context: env.context,
        });
        if (stopped || env.signal?.aborted || !Array.isArray(res) || res.length === 0) return;
        const row = res[0] as Record<string, unknown>;
        const nextState = typeof row["state"] === "string" ? row["state"] : current;
        const prevQr = env.values?.["qr_image"];
        const prevPhone = env.values?.["phone_number"];
        const prevErr = env.values?.["last_error"];
        const changed =
          nextState !== current ||
          row["qr_image"] !== prevQr ||
          row["phone_number"] !== prevPhone ||
          row["last_error"] !== prevErr;
        if (changed) {
          env.changeValues?.({
            state: nextState,
            phone_number: row["phone_number"] ?? false,
            qr_image: row["qr_image"] ?? false,
            last_error: row["last_error"] ?? false,
          });
        }
        if (nextState !== "connecting" && nextState !== "qr") {
          stop();
        }
      } catch {
        // Keep silent during transient network blips; user can click Refresh Status.
      } finally {
        inflight = false;
      }
    };
    timer = window.setInterval(() => {
      void tick();
    }, POLL_MS);
  }

  env.signal?.addEventListener("abort", stop, { once: true });

  return {
    node: root,
    dispose: stop,
  };
}

registerFieldWidget("sultan_extensions.wa_session_poll", {
  kinds: ["selection"],
  render: waSessionPollWidget,
});
