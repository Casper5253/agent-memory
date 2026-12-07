// OpenCode has no session-end hook; turn idle events let the worker capture after the settle window.
// `opencode export --pure` keeps this plugin out of the capture process, preventing recursion.

import { spawn } from "node:child_process";

const PYTHON = "__PYTHON__";
const RUNNER = "__RUNNER__";
const TRANSFORM = "experimental.chat.system.transform";
const START_TIMEOUT_MS = 15000;
const childSessions = new Set();

export function parseHookOutput(stdout) {
  try {
    const text = JSON.parse(stdout)?.hookSpecificOutput?.additionalContext;
    return typeof text === "string" ? text : "";
  } catch {
    return "";
  }
}

export function runStartHook(sessionID, directory) {
  return new Promise((resolve, reject) => {
    const child = spawn(PYTHON, ["-I", RUNNER, "hook", "opencode"], { stdio: ["pipe", "pipe", "ignore"], windowsHide: true });
    let out = "";
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error("agentmem startup timed out"));
    }, START_TIMEOUT_MS);
    child.stdout.on("data", (chunk) => {
      out += chunk;
    });
    child.on("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
    child.on("close", () => {
      clearTimeout(timer);
      resolve(parseHookOutput(out));
    });
    child.stdin.end(JSON.stringify({ hook_event_name: "SessionStart", session_id: sessionID, cwd: directory || process.cwd() }));
  });
}

function enqueue(sessionID, directory) {
  if (process.env.AGENTMEM_CAPTURE) return;
  try {
    const child = spawn(
      PYTHON,
      ["-I", RUNNER, "enqueue", "--agent", "opencode", "--session", sessionID, "--event", "turn", "--cwd", directory || process.cwd()],
      { detached: true, stdio: "ignore", windowsHide: true },
    );
    child.on("error", () => {});
    child.unref();
  } catch {
    // Capture must never disturb the agent.
  }
}

export function createPlugin(run = runStartHook) {
  return async ({ directory } = {}) => {
    const startup = new Map();
    return {
      event: async ({ event }) => {
        const props = event?.properties ?? {};
        const info = props.info;
        if (info?.id && info.parentID) childSessions.add(info.id);
        if (event?.type !== "session.idle" && event?.type !== "session.compacted") return;
        const sessionID = props.sessionID;
        if (typeof sessionID !== "string" || !sessionID || childSessions.has(sessionID)) return;
        enqueue(sessionID, directory);
      },
      [TRANSFORM]: async (input, output) => {
        if (process.env.AGENTMEM_CAPTURE) return;
        const sessionID = input?.sessionID;
        if (typeof sessionID !== "string" || !sessionID || childSessions.has(sessionID)) return;
        if (!Array.isArray(output?.system)) return;
        if (!startup.has(sessionID)) {
          startup.set(sessionID, Promise.resolve().then(() => run(sessionID, directory)).catch(() => ""));
        }
        const text = await startup.get(sessionID);
        if (text) output.system.push(text);
      },
    };
  };
}

export const AgentMemPlugin = createPlugin();

export default {
  id: "agentmem.capture",
  server: AgentMemPlugin,
  setup() {},
};
