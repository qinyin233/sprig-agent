// Pi's SDK owns the prompt, tool selection, stream parsing, edits and conversation.
// The harness owns HTTP, workspace access, approvals and the one fixed check.
import { createInterface } from "node:readline";
import path from "node:path";
import { pathToFileURL } from "node:url";

const send = (value) => process.stdout.write(JSON.stringify(value) + "\n");
const inbox = createInterface({ input: process.stdin, crlfDelay: Infinity });
const pending = new Map();
let sequence = 0;
let stage = "startup";

inbox.on("line", (line) => {
  const { id, result, error } = JSON.parse(line);
  const waiter = pending.get(id);
  if (!waiter) process.exit(1);
  pending.delete(id);
  if (error) waiter.reject(new Error("Operation refused or unavailable in this benchmark"));
  else waiter.resolve(result);
});
inbox.on("close", () => process.exit(0));
const rpc = (operation, payload = {}) => new Promise((resolve, reject) => {
  const id = ++sequence;
  pending.set(id, { resolve, reject });
  send({ id, operation, ...payload });
});

// No credentials or real endpoint in this process. Relay only the completion body.
const baseUrl = "https://model.invalid/v1";
globalThis.fetch = async (input, options) => {
  const request = new Request(input, options);
  if (request.method !== "POST" || request.url !== baseUrl + "/chat/completions") {
    throw new Error("Unexpected SDK endpoint");
  }
  const result = await rpc("completion", { body: await request.text() });
  return new Response(result, { status: 200, headers: { "Content-Type": "text/event-stream" } });
};

const cwd = path.resolve(path.parse(process.cwd()).root, "workspace");
function workspaceName(absolute, root = cwd) {
  const relative = path.relative(root, absolute);
  if (relative === ".." || relative.startsWith(".." + path.sep) || path.isAbsolute(relative)) {
    throw new Error("Outside the benchmark workspace");
  }
  return relative.split(path.sep).join("/") || ".";
}

function definitions(sdk, paths) {
  const files = new Set(paths);
  const dirs = new Map([[".", new Set()]]);
  for (const file of paths) {
    let parent = ".";
    for (const component of file.split("/")) {
      dirs.get(parent).add(component);
      parent = path.posix.join(parent, component);
      if (parent !== file && !dirs.has(parent)) dirs.set(parent, new Set());
    }
  }
  const fileOperations = (root) => ({
    access: async (p) => {
      if (!files.has(workspaceName(p, root))) throw new Error("Not a fixture file");
    },
    mkdir: async (p) => {
      if (!dirs.has(workspaceName(p, root))) throw new Error("Only existing source files may change");
    },
    readFile: async (p) => Buffer.from(await rpc("read", { path: workspaceName(p, root) }), "utf8"),
    writeFile: async (p, text) => rpc("write", { path: workspaceName(p, root), text }),
  });
  const operations = {
    ...fileOperations(cwd),
    exists: (p) => dirs.has(workspaceName(p)) || files.has(workspaceName(p)),
    stat: (p) => {
      if (!operations.exists(p)) throw new Error("Not found");
      return { isDirectory: () => dirs.has(workspaceName(p)) };
    },
    readdir: (p) => Array.from(dirs.get(workspaceName(p))),
    glob: (pattern, directory, { limit }) => {
      if (pattern.length > 512) throw new Error("Pattern too long");
      const root = workspaceName(directory);
      const prefix = root === "." ? "" : root + "/";
      return paths.filter((p) => p.startsWith(prefix) && path.posix.matchesGlob(p.slice(prefix.length), pattern))
        .sort().slice(0, limit).map((p) => path.resolve(cwd, p));
    },
  };
  // Pi calls realpath for its mutation queue before invoking custom operations.
  // Keep those keys inside the private worker. The session sees only the virtual
  // cwd and all file contents still go through the parent's approval broker.
  function mutationTool(create) {
    const root = path.join(process.cwd(), "workspace");
    const tool = create(root, { operations: fileOperations(root) });
    return {
      ...tool,
      execute(id, args, signal, update, ctx) {
        const file = workspaceName(path.resolve(cwd, args.path.replace(/^@/, "")));
        if (!files.has(file)) throw new Error("Not a fixture file");
        return tool.execute(id, { ...args, path: file }, signal, update, { ...ctx, cwd: root });
      },
    };
  }
  const opts = { operations };
  const textResult = (text) => ({ content: [{ type: "text", text }] });
  const grep = sdk.createGrepToolDefinition(cwd);
  // Stock grep launches rg even when the SDK is given custom file operations.
  // Keep its public schema but run the search within the parent's bounded reader.
  return [
    sdk.createReadToolDefinition(cwd, opts),
    mutationTool(sdk.createEditToolDefinition),
    mutationTool(sdk.createWriteToolDefinition),
    sdk.createLsToolDefinition(cwd, opts),
    sdk.createFindToolDefinition(cwd, opts),
    {
      ...grep, description: "Search the fixture using RE2. Returns matching lines, paths and line numbers.",
      execute: async (_, args) => textResult(await rpc("grep", {
        args: { ...args, path: workspaceName(path.resolve(cwd, args.path || ".")) },
      })),
    },
    {
      name: "run_check", label: "Run fixed check",
      description: "Run the configured fixed check for acceptance. Requires fresh user approval.",
      promptSnippet: "Run the configured fixed check for acceptance",
      parameters: { type: "object", properties: {}, additionalProperties: false },
      execute: async () => textResult(await rpc("run_check")),
    },
  ];
}

async function main() {
  const input = await rpc("start");
  stage = "sdk";
  const sdk = await import(pathToFileURL(process.argv[2]).href);
  const agentDir = process.env.PI_CODING_AGENT_DIR;
  const modelRuntime = await sdk.ModelRuntime.create({
    authPath: path.join(agentDir, "auth.json"), modelsPath: path.join(agentDir, "models.json"),
  });
  stage = "model";
  modelRuntime.registerProvider("benchmark", {
    baseUrl, api: "openai-completions", apiKey: "unused",
    models: [{
      id: input.model, name: input.model, reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: 131072, maxTokens: input.maxTokens,
      compat: { supportsStore: false, supportsDeveloperRole: false,
                supportsUsageInStreaming: false, maxTokensField: "max_tokens" },
    }],
  });
  await modelRuntime.setRuntimeApiKey("benchmark", "unused");
  const model = modelRuntime.getModel("benchmark", input.model);
  if (!model) throw new Error("Missing registered model");

  const empty = (name) => () => ({ [name]: [], diagnostics: [] });
  const resourceLoader = {
    getExtensions: () => ({ extensions: [], errors: [], runtime: sdk.createExtensionRuntime() }),
    getSkills: empty("skills"), getPrompts: empty("prompts"), getThemes: empty("themes"),
    getAgentsFiles: empty("agentsFiles"), getSystemPrompt: () => undefined,
    getSystemPromptSource: () => undefined, getAppendSystemPrompt: () => [],
    getAppendSystemPromptSources: () => [], extendResources: () => {}, reload: async () => {},
  };
  const customTools = definitions(sdk, input.paths);
  const tools = customTools.map((tool) => tool.name);
  stage = "session";
  const { session } = await sdk.createAgentSession({
    cwd, agentDir, model, modelRuntime, resourceLoader, customTools, tools, thinkingLevel: "off",
    sessionManager: sdk.SessionManager.inMemory(cwd),
    settingsManager: sdk.SettingsManager.inMemory({
      compaction: { enabled: false }, retry: { enabled: false }, blockImages: true,
    }),
  });
  try {
    const active = session.getActiveToolNames();
    if (tools.length !== active.length || !active.every((name) => tools.includes(name))) {
      throw new Error("Unexpected active tools");
    }
    const counts = Object.fromEntries(tools.map((name) => [name, 0]));
    let failed = false;
    session.subscribe((event) => {
      if (event.type === "tool_execution_start" && Object.hasOwn(counts, event.toolName)) {
        counts[event.toolName]++;
      }
      if (event.type === "message_end" && event.message.role === "assistant") {
        failed = ["error", "aborted"].includes(event.message.stopReason);
      }
    });
    stage = "prompt";
    await rpc("ready");
    await session.prompt(input.task);
    send({ operation: "done", counts, failed });
  } finally {
    session.dispose();
  }
}

main().catch(() => send({ operation: "failed", stage }));
