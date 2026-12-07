import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { Evaluator, Lexer, Parser, data } from '@actions/expressions';
import { parse } from 'yaml';

const workflow = parse(readFileSync(new URL('../workflows/quality.yml', import.meta.url), 'utf8'));
const { jobs } = workflow;
const readyNames = ['validate', 'S0 Python', 'S0 Web', 'S0 Compose', 'Eureka Quality Gate'];
const statusFunctions = new Map(['always', 'cancelled'].map(name => [
  name, { name, minArgs: 0, maxArgs: 0, call: () => new data.BooleanData(name === 'always') },
]));

// Evaluate the checked-in expressions with the Actions language library.
// Job scheduling and GitHub's check-run publication are verified on the PR.
function evaluateValue(expression, context) {
  const tokens = new Lexer(expression).lex().tokens;
  const ast = new Parser(tokens, Object.keys(context), [...statusFunctions.values()]).parse();
  const values = JSON.parse(JSON.stringify(context), data.reviver);
  return new Evaluator(ast, values, statusFunctions).evaluate();
}

function evaluate(expression, context) {
  return evaluateValue(expression, context).coerceString();
}

function render(template, context) {
  return template.replace(/\$\{\{([\s\S]*?)\}\}/g, (_, expression) => evaluate(expression, context));
}

function exercise({ action, draft, label, labels = [], run = 123, planFailure = false }) {
  const manual = !action;
  const pr = { number: 42, draft, labels: labels.map(name => ({ name })), head: { sha: 'head' } };
  const github = {
    workflow: workflow.name, run_id: run, ref: manual ? 'refs/heads/main' : 'refs/pull/42/merge',
    sha: manual ? 'main' : 'merge', event_name: manual ? 'workflow_dispatch' : 'pull_request',
    event: manual ? {} : { action, pull_request: pr, ...(label && { label: { name: label } }) },
  };
  const context = { github };
  if (!manual) assert.ok(workflow.on.pull_request.types.includes(action));
  const active = evaluate(jobs.plan.if, context) === 'true';
  const result = !active ? 'skipped' : planFailure ? 'failure' : 'success';
  const outputs = result === 'success' ? {
    run_acceptance: render(jobs.plan.outputs.run_acceptance, context),
    run_components: 'true', distributed_write: 'true', run_l2: 'true',
  } : {};
  context.needs = { plan: { result, outputs }, components: { result: 'success' } };
  const names = ['contracts', 'python', 'web', 'compose', 'gate'].map(id => render(jobs[id].name, context));
  const enabled = id => (jobs[id].if.includes('${{') ? render : evaluate)(jobs[id].if, context) === 'true';
  const components = enabled('components');
  const full = enabled('compose_full');
  outputs.distributed_write = 'false';
  return {
    active, names, group: render(workflow.concurrency.group, context),
    cancel: render(workflow.concurrency['cancel-in-progress'], context),
    heavy: [components, full, enabled('compose_parts')],
    joins: [enabled('compose'), enabled('gate')],
    release: render(jobs.plan.steps.find(step => step.id === 'plan').env.RELEASE_CANDIDATE, context),
  };
}

function assertRoute(route, { active = true, heavy, final = false, joins = heavy }) {
  assert.equal(route.active, active);
  assert.deepEqual(route.heavy, [heavy, heavy, heavy]);
  assert.deepEqual(route.joins, [joins, joins]);
  if (final) assert.deepEqual(route.names, readyNames);
  else assert.ok(route.names.every(name => !readyNames.includes(name)));
}

test('normal PR events and Ready promotion on the same source and merge SHA', () => {
  for (const action of ['opened', 'synchronize', 'reopened']) {
    assertRoute(exercise({ action, draft: true }), { heavy: false });
    assertRoute(exercise({ action, draft: false }), { heavy: true, final: true });
  }
  const ready = exercise({ action: 'ready_for_review', draft: false });
  assertRoute(ready, { heavy: true, final: true });
  assert.notEqual(ready.group, exercise({ action: 'synchronize', draft: true }).group);
  assert.equal(ready.group, exercise({ action: 'synchronize', draft: false }).group);
  assert.equal(ready.cancel, 'true');
});

test('formal CI runs on Ready events without requesting a review or writing to the PR', () => {
  const mainContracts = parse(readFileSync(new URL('../workflows/contracts.yml', import.meta.url), 'utf8'));
  for (const ci of [workflow, mainContracts]) {
    assert.deepEqual(ci.permissions, { contents: 'read' });
    for (const job of Object.values(ci.jobs)) assert.equal(job.permissions, undefined);
  }
  assert.deepEqual(mainContracts.on.push.branches, ['main']);
  assert.ok('workflow_dispatch' in mainContracts.on);
  assert.equal(mainContracts.on.pull_request, undefined);
});

test('ordinary label churn cannot replace a pending run or publish required contexts', () => {
  for (const draft of [true, false]) {
    const active = exercise({ action: 'synchronize', draft, labels: ['release-candidate'] });
    const groups = new Set([active.group]);
    for (const [i, action] of ['labeled', 'unlabeled'].entries()) {
      const idle = exercise({ action, draft, label: 'documentation', labels: ['release-candidate'], run: i });
      assertRoute(idle, { active: false, heavy: false });
      groups.add(idle.group);
    }
    assert.equal(groups.size, 3);
  }
  assertRoute(exercise({ action: 'labeled', draft: false, label: 'ci-risk' }), { active: false, heavy: false });
});

test('release changes recalculate from the remaining labels, risk preflight follows draft pushes', () => {
  for (const draft of [true, false]) {
    const source = exercise({ action: 'synchronize', draft });
    for (const [action, labels] of [['labeled', ['release-candidate']], ['unlabeled', []]]) {
      const route = exercise({ action, draft, label: 'release-candidate', labels });
      assertRoute(route, { heavy: !draft || labels.length > 0, final: !draft });
      assert.equal(route.release, String(labels.length > 0));
      assert.equal(route.group, source.group);
    }
  }
  for (const action of ['labeled', 'synchronize']) {
    const risk = exercise({ action, draft: true, label: action === 'labeled' ? 'ci-risk' : undefined, labels: ['ci-risk'] });
    assertRoute(risk, { heavy: true });
    assert.equal(risk.release, 'false');
  }
  assertRoute(exercise({ action: 'unlabeled', draft: true, label: 'ci-risk' }), { heavy: false });
});

test('failed Ready plan reaches both joins and manual verification stays separate', () => {
  assertRoute(exercise({ action: 'ready_for_review', draft: false, planFailure: true }), {
    heavy: false, joins: true, final: true,
  });
  const manual = exercise({});
  assertRoute(manual, { heavy: true });
  assert.equal(manual.cancel, 'false');
  assert.notEqual(manual.group, exercise({ action: 'opened', draft: false }).group);
});

test('inapplicable S0 contexts require the Ready verdict for this plan', () => {
  const report = jobs.inapplicable_l0;
  assert.deepEqual(report.needs, ['plan', 'gate']);
  const na = ['S0 Python', 'S0 Web'];
  const context = {
    github: { event: { pull_request: { draft: false } } },
    needs: { plan: { result: 'success', outputs: { na_checks: JSON.stringify(na) } }, gate: {} },
  };
  for (const result of ['skipped', 'failure', 'cancelled', 'success']) {
    context.needs.gate.result = result;
    assert.equal(evaluate(report.if, context), String(result === 'success'));
  }
  const matrix = evaluateValue(report.strategy.matrix.check.slice(3, -2), context);
  assert.deepEqual(matrix.values().map(value => render(report.name, {
    matrix: { check: value.coerceString() },
  })), na);
  context.github.event.pull_request.draft = true;
  assert.equal(evaluate(report.if, context), 'false');
  context.github.event.pull_request.draft = false;
  context.needs.plan.outputs.na_checks = '[]';
  assert.equal(evaluate(report.if, context), 'false');
});
