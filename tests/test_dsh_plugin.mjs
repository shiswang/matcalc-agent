import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  apply, bindWorkflow, deriveSessionScope, drainInbox,
  listAgentCoreTasks, normalizeTransportText, sessionTaskFocused,
} from "../dsh-plugin/index.js";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const python = path.join(root, ".venv", "Scripts", "python.exe");

function isolatedConfig() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "matcalc-dsh-"));
  return {
    matcalcRoot: root,
    python,
    env: {
      MATCALC_OUTPUTS_DIR: path.join(dir, "outputs"),
      MATCALC_SESSION_BINDINGS: path.join(dir, "session_bindings.json"),
      MATCALC_WORKFLOW_EVENTS: path.join(dir, "workflow_events.jsonl"),
      MATCALC_INBOX_CURSORS: path.join(dir, "inbox_cursors.json"),
    },
    _dir: dir,
  };
}

// 测试不再依赖真实 server/outputs 中可能已被归档/清理的历史工作流，统一在临时沙箱播种活动态。
function seedActiveWorkflow(config, project, wfId) {
  const dir = path.join(config.env.MATCALC_OUTPUTS_DIR, project, "workflows", wfId);
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, "state.json"), JSON.stringify({
    schema_version: 1, wf_id: wfId, project, template: "relax_dos_standard",
    status: "running", revision: 1, created: "2026-10-01 10:00:00", params: {},
    current: 0,
    steps: [{ name: "relax", type: "vasp_relax", status: "waiting_submit", key_results: {}, note: "" }],
  }), "utf8");
}

function fakeContext() {
  const handlers = new Map();
  return {
    handlers,
    logger: { warn() {} },
    on(event, handler) { handlers.set(event, handler); },
  };
}

function user(id, text) {
  return { id, role: "user", source: { kind: "user" },
    content: [{ type: "text", text }] };
}

function decision() {
  return { kind: "enter", messages: [user("old", "历史消息")] };
}

test("transport mojibake is repaired only when it round-trips to CJK", () => {
  const mojibake = Buffer.from("继续处理", "utf8").toString("latin1");
  assert.equal(normalizeTransportText(mojibake), "继续处理");
  assert.equal(normalizeTransportText("plain ASCII"), "plain ASCII");
  assert.equal(normalizeTransportText("café"), "café");
});

test("session scope is rebuilt from durable tool events", () => {
  const scope = deriveSessionScope([
    { type: "tool/call", data: { name: "start_workflow", arguments: "{}" } },
    { type: "tool/result", data: { message: { role: "user", content: [
      { type: "text", text: "工作流 ID: relax_dos_standard_42" },
    ] } } },
  ], { project: "NaCl_demo" });
  assert.deepEqual(scope, {
    project: "NaCl_demo", wfId: "relax_dos_standard_42",
    workflowIds: ["relax_dos_standard_42"],
  });
});

test("unrelated conversation is passed through without recovery injection", async () => {
  const ctx = fakeContext();
  const config = isolatedConfig();
  apply(ctx, config);
  const handler = ctx.handlers.get("agent/pre-step");
  const original = decision();
  const result = await handler({
    agent: { session: { events: [] } }, messages: [user("u1", "帮我写会议纪要")],
    step: 1,
  }, async () => original);
  assert.strictEqual(result, original);
});

test("bare control after an unrelated turn is not routed to an old task", async () => {
  const ctx = fakeContext();
  const config = isolatedConfig();
  apply(ctx, config);
  const handler = ctx.handlers.get("agent/pre-step");
  const events = [{ type: "user/message", data: user("old", "帮我写会议纪要") }];
  assert.equal(sessionTaskFocused(events), false);
  const original = decision();
  const result = await handler({
    agent: { session: { events } }, messages: [user("u3", "继续")], step: 1,
  }, async () => original);
  assert.strictEqual(result, original);
});

test("focused continue receives only its task routing context", async () => {
  const ctx = fakeContext();
  const config = isolatedConfig();
  seedActiveWorkflow(config, "NaCl_demo", "relax_dos_standard_1788074143");
  apply(ctx, config);
  const handler = ctx.handlers.get("agent/pre-step");
  const events = [
    { type: "user/message", data: user("old-task", "NaCl VASP relax_dos_standard") },
    { type: "tool/call", data: {
      name: "mcp__matcalc__start_workflow",
      arguments: JSON.stringify({ project: "NaCl_demo", wf_id: "relax_dos_standard_1788074143" }),
    } },
  ];
  assert.equal(sessionTaskFocused(events), true);
  const result = await handler({
    agent: { session: { events } }, messages: [user("u4", "继续")], step: 1,
  }, async () => decision());
  assert.equal(result.kind, "enter");
  assert.equal(result.messages.length, 2);
  assert.match(result.messages[1].content[0].text, /relax_dos_standard_1788074143/);
});

test("mojibake continue is normalized before routing", async () => {
  const ctx = fakeContext();
  const config = isolatedConfig();
  seedActiveWorkflow(config, "NaCl_demo", "relax_dos_standard_1788074143");
  apply(ctx, config);
  const handler = ctx.handlers.get("agent/pre-step");
  const events = [
    { type: "user/message", data: user("old-task", "NaCl VASP relax_dos_standard") },
    { type: "tool/call", data: {
      name: "mcp__matcalc__start_workflow",
      arguments: JSON.stringify({ project: "NaCl_demo", wf_id: "relax_dos_standard_1788074143" }),
    } },
  ];
  const result = await handler({
    agent: { session: { events } }, messages: [user("u5", "ç»§ç»­")], step: 1,
  }, async () => decision());
  assert.equal(result.messages.length, 2);
  assert.match(result.messages[1].content[0].text, /advance_workflow/);
});

test("explicit new task is passed to the existing MCP tool chain unchanged", async () => {
  const ctx = fakeContext();
  const config = isolatedConfig();
  apply(ctx, config);
  const handler = ctx.handlers.get("agent/pre-step");
  const original = decision();
  const result = await handler({
    agent: { session: { events: [] } },
    messages: [user("u2", "NaCl VASP relax_dos_standard")], step: 1,
  }, async () => original);
  assert.strictEqual(result, original);
});

test("bindWorkflow and drainInbox talk to isolated bridge paths", async () => {
  const config = isolatedConfig();
  const bound = await bindWorkflow(config, undefined, "sess-plugin", "wf_demo", "P");
  assert.equal(bound?.ok, true);
  const raw = JSON.parse(fs.readFileSync(config.env.MATCALC_SESSION_BINDINGS, "utf8"));
  assert.ok(raw.sessions["sess-plugin"].workflows.wf_demo);

  // emit via python bridge
  const { spawnSync } = await import("node:child_process");
  const emit = spawnSync(python, ["-c",
    "from server.matcalc import workflow_events as e; print(e.emit_event('workflow.advanced','wf_demo','P')['ok'])",
  ], { cwd: root, env: { ...process.env, ...config.env }, encoding: "utf8" });
  assert.match(emit.stdout, /True/);

  const events = await drainInbox(config, undefined, "sess-plugin", ["wf_demo"], 5);
  assert.equal(events.length, 1);
  assert.equal(events[0].wf_id, "wf_demo");
  const after = await drainInbox(config, undefined, "sess-plugin", ["wf_demo"], 5);
  assert.equal(after.length, 0);
});

function seedAgentCoreGatedRun(config, project, taskId, runId) {
  const dir = path.join(config.env.MATCALC_OUTPUTS_DIR, project, "tasks", taskId, "runs", runId);
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, "ledger.json"), JSON.stringify({
    schema_version: 1, dir_layout_version: 2, project, task_id: taskId, run_id: runId,
    node: "hzw", status: "paused_gate", simulated: false, contract_hash: "abcdef1234567890",
    branch_order: ["b1"],
    branches: {
      b1: { id: "b1", stage: "static", status: "waiting_human", gate_id: "submit_approval:1111" },
    },
    gates: {
      "submit_approval:1111": {
        gate_id: "submit_approval:1111", kind: "submit_approval", branch_id: "b1",
        question: "确认提交作业？", options: [{ choice: "approve", label: "批准提交" }, { choice: "abort", label: "放弃" }],
      },
    },
    updated_at: 1798000000,
  }), "utf8");
}

test("listAgentCoreTasks reads gated AgentCore runs without mutating ledgers", async () => {
  const config = isolatedConfig();
  seedAgentCoreGatedRun(config, "proj_ac", "t_vac", "r001");
  const ac = await listAgentCoreTasks(config, undefined, "proj_ac", true);
  assert.equal(ac.ok, true);
  assert.equal(ac.count, 1);
  assert.equal(ac.open_gates_count, 1);
  assert.match(ac.open_gates[0].approve_cmd, /--task t_vac --run r001/);
});

test("explicit gate query surfaces AgentCore pending gates while normal chat stays silent", async () => {
  const ctx = fakeContext();
  const config = isolatedConfig();
  seedAgentCoreGatedRun(config, "proj_ac", "t_vac", "r001");
  apply(ctx, config);
  const handler = ctx.handlers.get("agent/pre-step");

  // 普通话题仍然零注入
  const orig = decision();
  const rNormal = await handler({
    agent: { session: { events: [] } }, messages: [user("u_norm", "帮我写段周报")], step: 1,
  }, async () => orig);
  assert.strictEqual(rNormal, orig);

  // 显式查询闸门/任务状态则注入只读 AgentCore 闸门提示
  const rGate = await handler({
    agent: { session: { events: [] } }, messages: [user("u_gate", "查看任务闸门状态")], step: 1,
  }, async () => decision());
  assert.equal(rGate.messages.length, 2);
  assert.match(rGate.messages[1].content[0].text, /AgentCore/);
  assert.match(rGate.messages[1].content[0].text, /submit_approval:1111/);
});
