import { execFile, spawn, type ChildProcess } from "node:child_process";
import { isAbsolute, resolve } from "node:path";
import type { Readable } from "node:stream";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import { Type } from "typebox";

const WATCH = fileURLToPath(new URL("./laptop-mailbox-watch.py", import.meta.url));
const ID = /^[a-z0-9][a-z0-9-]{0,63}$/;
const ALERT_PREFIX = "laptop-alert-";
const ROLLOUT_PREFIX = "ops-rollout-wakeup-";
const BATCH_SIZE = 25;
const WAKE_INTERVAL_MS = 250;
const MAX_FRAME = 256;
const INITIAL_RETRY_MS = 2_000;
const MAX_RETRY_MS = 30_000;

type Alert = { sender: "lead" | "ops"; id: string };
type Review = "pending" | "acking" | "acked";
type Timer = ReturnType<ExtensionContext["setTimeout"]>;

function absolutePath(value: string | undefined): value is string {
  return !!value && isAbsolute(value) && !value.includes("\0") && resolve(value) === value;
}

function alertIdentity(sender: unknown, id: unknown): Alert | undefined {
  if ((sender !== "lead" && sender !== "ops") || typeof id !== "string" || !ID.test(id)) return;
  if (id.startsWith(ALERT_PREFIX) && id.length > ALERT_PREFIX.length ||
      sender === "ops" && id.startsWith(ROLLOUT_PREFIX) && id.length > ROLLOUT_PREFIX.length) {
    return { sender, id };
  }
}

function exactRow(text: string, idKey: "id" | "handled"): Alert | undefined {
  try {
    const row: unknown = JSON.parse(text);
    if (row === null || typeof row !== "object" || Array.isArray(row) || Object.keys(row).length !== 2 ||
        !Object.hasOwn(row, "sender") || !Object.hasOwn(row, idKey)) return;
    const fields = row as Record<string, unknown>;
    return alertIdentity(fields.sender, fields[idKey]);
  } catch {
    return;
  }
}

function readAlerts(stream: Readable, receive: (alert: Alert) => void) {
  // Do not retain an arbitrarily large malformed line or accept a truncated final frame.
  let line = "";
  let drop = false;
  stream.setEncoding("utf8");
  stream.on("data", (chunk: string) => {
    for (let start = 0; start < chunk.length;) {
      const end = chunk.indexOf("\n", start);
      const stop = end === -1 ? chunk.length : end;
      if (!drop) {
        if (line.length + stop - start > MAX_FRAME) {
          line = "";
          drop = true;
        } else {
          line += chunk.slice(start, stop);
        }
      }
      if (end === -1) break;
      if (!drop) {
        const alert = exactRow(line, "id");
        if (alert) receive(alert);
      }
      line = "";
      drop = false;
      start = end + 1;
    }
  });
}

function keyOf({ sender, id }: Alert): string {
  return `${sender} ${id}`;
}

async function acknowledge(cwd: string, alert: Alert, signal: AbortSignal) {
  const { promise, resolve: done, reject: fail } = Promise.withResolvers<string>();
  execFile("python3", ["-u", "-B", WATCH, "--ack", alert.sender, alert.id], {
    cwd, encoding: "utf8", signal, timeout: 5_000, maxBuffer: 1_024,
  }, (error, output) => error ? fail(error) : done(output));
  const stdout = await promise;
  const receipt = exactRow(stdout, "handled");
  return receipt?.sender === alert.sender && receipt.id === alert.id;
}

export default function (pi: ExtensionAPI) {
  const cwd = process.env.PNP_LAPTOP_MAILBOX_CWD;
  const sessionFile = process.env.PNP_LAPTOP_MAILBOX_SESSION_FILE;
  if (!absolutePath(cwd) || !absolutePath(sessionFile)) return;
  const inheritedId = process.env.PI_SESSION_ID;
  let started = false;

  pi.on("session_start", (_event, ctx) => {
    if (started || ctx.agent.kind !== "main" || (ctx.mode !== "tui" && ctx.mode !== "rpc") ||
        ctx.cwd !== cwd || ctx.sessionManager.getSessionFile() !== sessionFile) return;
    const sessionId = ctx.sessionManager.getSessionId();
    if (!sessionId || inheritedId && inheritedId !== sessionId) return;
    started = true;
    start(ctx, cwd, sessionFile, sessionId);
  });

  function start(ctx: ExtensionContext, cwd: string, sessionFile: string, sessionId: string) {
    const review = new Map<string, Review>();
    const queue = new Set<string>();
    const lifetime = new AbortController();
    let watcher: ChildProcess | undefined;
    let wakeTimer: Timer | undefined;
    let retryTimer: Timer | undefined;
    let delay = INITIAL_RETRY_MS;
    let outage = false;

    function owns(current: ExtensionContext) {
      return !lifetime.signal.aborted && current.agent.kind === "main" && current.mode === ctx.mode && current.cwd === cwd &&
        current.sessionManager.getSessionFile() === sessionFile && current.sessionManager.getSessionId() === sessionId;
    }

    function stop() {
      if (lifetime.signal.aborted) return;
      lifetime.abort();
      if (wakeTimer !== undefined) ctx.clearTimer(wakeTimer);
      if (retryTimer !== undefined) ctx.clearTimer(retryTimer);
      watcher?.kill("SIGTERM");
      watcher = undefined;
      queue.clear();
      review.clear();
    }

    function scheduleWake() {
      if (wakeTimer !== undefined || !queue.size || lifetime.signal.aborted) return;
      wakeTimer = ctx.setTimeout(() => {
        wakeTimer = undefined;
        if (!owns(ctx)) return stop();
        if (ctx.isIdle() && queue.size) {
          const batch: string[] = [];
          for (const key of queue) {
            queue.delete(key);
            review.set(key, "pending");
            batch.push(key);
            if (batch.length === BATCH_SIZE) break;
          }
          // A failed send or an unhandled turn must not trigger the same IDs again in
          // this process. The transport replays unacknowledged IDs on a fresh launch.
          // Native aside delivery honors Omp's plan/interrupt holds. If user
          // input wins the dispatch race, Omp queues the aside at its own boundary.
          pi.sendMessage({
            customType: "pnp-laptop-mailbox",
            content: [
              "Laptop mailbox alert IDs (sender and exact ID):",
              ...batch,
              "Surface these alerts to the operator. Only after reviewing an alert, explicitly call pnp_mail_ack with its exact sender and ID to mark it handled on this laptop. This notice does not authorize other actions.",
            ].join("\n"),
            display: true,
          }, { deliverAs: "aside", triggerTurn: true });
        }
        scheduleWake();
      }, WAKE_INTERVAL_MS);
    }

    function retryWatch() {
      if (!owns(ctx)) return stop();
      if (!outage) {
        outage = true;
        const notice = "Laptop mailbox reader stopped; retrying with backoff.";
        if (ctx.hasUI) ctx.ui.notify(notice, "warning");
        else process.stderr.write(`${notice}\n`);
      }
      retryTimer = ctx.setTimeout(() => {
        retryTimer = undefined;
        watch();
      }, delay);
      delay = Math.min(delay * 2, MAX_RETRY_MS);
    }

    function watch() {
      if (!owns(ctx)) return stop();
      let child;
      try {
        child = spawn("python3", ["-u", "-B", WATCH, "--stream"], { cwd, stdio: ["ignore", "pipe", "ignore"] });
      } catch {
        retryWatch();
        return;
      }
      watcher = child;
      const startedAt = performance.now();
      child.stdout.on("error", () => { child.kill("SIGTERM"); });
      // Spawn errors are followed by close; schedule one retry from that event only.
      child.on("error", () => {});
      child.once("close", () => {
        if (watcher !== child) return;
        watcher = undefined;
        // A repeatedly crashing reader may replay valid rows on each launch.
        // Only a stable run resets the delay and clears the one-outage notice.
        if (performance.now() - startedAt >= MAX_RETRY_MS) {
          outage = false;
          delay = INITIAL_RETRY_MS;
        }
        retryWatch();
      });
      readAlerts(child.stdout, (alert) => {
        if (watcher !== child) return;
        const key = keyOf(alert);
        if (!review.has(key) && !queue.has(key)) {
          queue.add(key);
          scheduleWake();
        }
      });
    }

    // Close before Omp changes its target, including attempted/canceled switches.
    // Only starting a newly scoped process should rearm a disabled attachment.
    pi.on("session_before_switch", stop);
    pi.on("session_before_branch", stop);
    pi.on("session_switch", stop);
    pi.on("session_branch", stop);
    pi.on("session_shutdown", stop);
    pi.registerTool({
      name: "pnp_mail_ack",
      label: "Acknowledge laptop mailbox alert",
      description: "After reviewing an announced laptop mailbox alert, explicitly record its exact sender and ID as handled locally. Does not acknowledge EC2 mail.",
      parameters: Type.Object({
        sender: Type.Union([Type.Literal("lead"), Type.Literal("ops")]),
        id: Type.String({ pattern: ID.source }),
      }, { additionalProperties: false }),
      async execute(_toolCallId, params, signal, _onUpdate, current) {
        if (!owns(current)) throw new Error("Laptop mailbox is not active for this session.");
        const alert = alertIdentity(params.sender, params.id);
        if (!alert) throw new Error("Expected an exact laptop mailbox sender and alert ID.");
        const key = keyOf(alert);
        if (review.get(key) !== "pending") throw new Error("No pending review for that announced sender and ID.");
        review.set(key, "acking");
        try {
          const cancel = signal ? AbortSignal.any([signal, lifetime.signal]) : lifetime.signal;
          if (!await acknowledge(cwd, alert, cancel) || !owns(current)) {
            throw new Error("Acknowledgment not confirmed.");
          }
          review.set(key, "acked");
          return { content: [{ type: "text", text: `Marked handled locally: ${key}` }], details: alert };
        } catch {
          // Do not expose arbitrary subprocess stderr or discard an uncertain ID.
          throw new Error("Laptop mailbox acknowledgment not confirmed; the exact local acknowledgment can be retried.");
        } finally {
          if (review.get(key) === "acking") review.set(key, "pending");
        }
      },
    });
    watch();
  }
}
