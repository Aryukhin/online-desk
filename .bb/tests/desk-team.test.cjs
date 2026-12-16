// Test the actual BB workflow body locally without using a model subscription.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const source = fs.readFileSync(__dirname + "/../workflows/desk-team.js", "utf8");
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const run = new AsyncFunction("args", "agent", "parallel", source.replace(/^export /, ""));

async function simulate(args, outcomes = {}) {
  const calls = [];
  async function agent(prompt, opts) {
    calls.push({ ...opts, prompt });
    const result = outcomes[opts.phase + opts.label];
    if (result instanceof Error) throw result;
    if (result) return result;
    if (opts.label === "Architect") return { ready: true, design: "brief", tasks: [{}, {}] };
    if (opts.label === "Developer") return { completed: true, summary: "done" };
    return { status: "pass", evidence: "checked" };
  }
  // BB turns a failed parallel branch into a null result.
  const parallel = jobs => Promise.all(jobs.map(job => job().catch(() => null)));
  const result = await run({ goal: "demo", ...args }, agent, parallel);
  for (const call of calls) {
    assert.ok(["low", "medium", "high"].includes(call.reasoningLevel));
    assert.equal(call.model.includes("astra"), call.label === "Architect");
    if (call.label === "Reviewer") assert.equal(call.model, "gpt-6.2-sol");
  }
  return { result, calls };
}

test("default is plan only, including for previous callers", async () => {
  for (const args of [{}, { execute: false }]) {
    const { result, calls } = await simulate(args);
    assert.equal(result.status, "planned");
    assert.deepEqual(calls.map(c => c.label), ["Architect"]);
  }
});

test("standalone review spends one Sol call", async () => {
  const { calls } = await simulate({ action: "review" });
  assert.deepEqual(calls.map(c => c.label), ["Reviewer"]);
});

test("a mixed feature uses one architect and one writer for multiple tasks", async () => {
  const { calls, result } = await simulate({ action: "feature", team: "mixed" });
  assert.deepEqual(calls.map(c => [c.provider, c.model, c.reasoningLevel]), [
    ["codex", "gpt-6.3-astra", "high"], ["acp-antigravity", "gemini-4-neon", "high"],
    ["codex", "gpt-6.2-sol", "medium"], ["acp-antigravity", "gemini-4-hydrogen", "medium"]
  ]);
  assert.equal(result.status, "ready_for_human_review");
});

test("a scoped fix skips planning and defaults to auto-compatible workers", async () => {
  const { calls } = await simulate({ action: "fix" });
  assert.deepEqual(calls.map(c => c.model), ["gpt-6.2-sol", "gpt-6.2-sol", "gpt-6-luna"]);
  assert.ok(calls.every(c => c.provider === "codex"));
});

test("unclear design or blocked developer stops before checks", async () => {
  const unclear = await simulate({ execute: true }, { PlanArchitect: { ready: false, tasks: [] } });
  assert.equal(unclear.result.status, "needs_design");
  assert.equal(unclear.calls.length, 1);
  const dirty = await simulate({ action: "feature" }, { BuildDeveloper: { completed: false } });
  assert.equal(dirty.result.status, "blocked");
  assert.equal(dirty.calls.length, 2);
  assert.match(dirty.calls[1].prompt, /git status --porcelain/);
});

test("blocked or missing checks cannot approve or start repairs", async () => {
  for (const outcome of [{ status: "blocked" }, new Error("provider unavailable")]) {
    const { calls, result } = await simulate({ action: "fix" }, { CheckQA: outcome });
    assert.equal(result.status, "needs_attention");
    assert.equal(calls.length, 3);
  }
});

test("only one repair and one recheck, even for repeated failures", async () => {
  const failure = { status: "fail", evidence: "regression" };
  for (const repeat of [true, false]) {
    const { calls, result } = await simulate({ action: "feature", team: "mixed" }, {
      CheckReviewer: failure, RecheckQA: repeat ? failure : undefined
    });
    assert.deepEqual(calls.map(c => c.phase), ["Plan","Build","Check","Check","Repair","Recheck","Recheck"]);
    assert.match(calls[4].prompt, /regression/);
    assert.equal(result.status, repeat ? "needs_attention" : "ready_for_human_review");
  }
});

test("ambiguous or blank input is rejected before dispatch", async () => {
  await assert.rejects(simulate({ goal: " " }), /goal/);
  await assert.rejects(simulate({ execute: true, action: "review" }), /action or execute/);
});
