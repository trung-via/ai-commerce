'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const observe = require('../.github/scripts/ef02-watch.cjs');

const owner = 'trung-via', repo = 'ai-commerce';
function run(overrides = {}) {
  return {id: 555, run_attempt: 1, path: '.github/workflows/ef02-batch.yml',
    event: 'workflow_dispatch', name: 'EF02 Issue #19',
    head_repository: {full_name: 'trung-via/ai-commerce'},
    display_title: 'EF02 Issue #19', status: 'completed',
    conclusion: 'cancelled', created_at: '2026-10-28T08:00:00Z',
    html_url: 'https://github.com/trung-via/ai-commerce/actions/runs/555',
    ...overrides};
}
function fake({event = 'workflow_run', result = run(), jobs = [],
  comments = [], workflowRuns = [], title = '[EF02] M0-R check',
  listError, jobsByRun = {}} = {}) {
  const posted = [], listed = [], reads = [], warnings = [], failed = [];
  const api = {
    rest: {
      issues: {
        get: async () => ({data: {title, pull_request: undefined}}),
        listComments: async () => ({data: comments}),
        createComment: async x => { posted.push(x); return {data: {}}; }
      },
      actions: {
        listJobsForWorkflowRunAttempt: async args => {
          reads.push(args);
          const rows = (jobsByRun[args.run_id] || jobs).map(j =>
            ({run_id: args.run_id, run_attempt: args.attempt_number, ...j}));
          return {data: {jobs: rows, total_count: rows.length}};
        },
        listWorkflowRuns: async args => {
          listed.push(args);
          if (listError && listError(args)) throw new Error('synthetic API failure');
          const matching = workflowRuns.filter(r =>
            r.path === '.github/workflows/' + args.workflow_id &&
            (!args.event || r.event === args.event) &&
            (r.status === args.status || r.conclusion === args.status));
          return {data: {workflow_runs: matching.slice((args.page - 1) * 100, args.page * 100)}};
        }
      }
    },
    paginate: async (_method, _args) => comments
  };
  const context = {repo: {owner, repo}, eventName: event,
    payload: {workflow_run: result}};
  return {api, context, posted, listed, reads, warnings, failed,
    core: {info: () => {}, warning: x => warnings.push(x), setFailed: x => failed.push(x)}};
}

test('bind only a numbered EF02 run in the expected repository', () => {
  assert.equal(observe.issueNumber(run(), 'trung-via/ai-commerce'), 19);
  // Actual GitHub workflow_run uses custom run-name as run.name.
  assert.equal(observe.issueNumber(run({name: 'EF02 Issue #19'}), 'trung-via/ai-commerce'), 19);
  assert.equal(observe.issueNumber(run({display_title: 'Unrelated #19'}), 'trung-via/ai-commerce'), null);
  assert.equal(observe.issueNumber(run({head_repository: {full_name: 'other/fork'}}), 'trung-via/ai-commerce'), null);
  assert.equal(observe.issueNumber(run({display_title: 'EF02 Issue #0'}), 'trung-via/ai-commerce'), null);
});

test('cancelled after possible execution is UNCERTAIN, never PASS', async () => {
  const x = fake({jobs: [{name: 'validate', conclusion: 'success'},
                         {name: 'execute', status: 'completed', conclusion: 'cancelled'}]});
  assert.equal(await observe({github: x.api, context: x.context, core: x.core}), 1);
  assert.equal(x.posted.length, 1);
  assert.match(x.posted[0].body, /WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN/);
  assert.match(x.posted[0].body, /side effects are UNKNOWN/);
  assert.match(x.posted[0].body, /does not run executors/);
  assert.doesNotMatch(x.posted[0].body, /CANDIDATE_READY/);
});

test('validation failed and Windows skipped means hosted ingress rejected', async () => {
  const x = fake({result: run({conclusion: 'failure'}), jobs: [
    {name: 'validate', conclusion: 'failure'},
    {name: 'execute', conclusion: 'skipped'}
  ]});
  assert.equal(await observe({github: x.api, context: x.context, core: x.core}), 1);
  assert.match(x.posted[0].body, /HOSTED_INGRESS_REJECTED/);
  assert.match(x.posted[0].body, /Windows execution was skipped/);
});

test('existing GitHub validation feedback prevents duplicate comments', async () => {
  const x = fake({result: run({conclusion: 'failure'}), jobs: [
    {name: 'validate', conclusion: 'failure'}, {name: 'execute', conclusion: 'skipped'}
  ], comments: [{
    user: {login: 'github-actions[bot]'},
    body: 'EF02 request REJECTED before Windows execution.\nReason: `TEST`\nWorkflow: https://github.com/trung-via/ai-commerce/actions/runs/555'
  }]});
  assert.equal(await observe({github: x.api, context: x.context, core: x.core}), 0);
  assert.equal(x.posted.length, 0);
});

test('successful workflow and unrelated workflows do not produce comments', async () => {
  const x = fake({result: run({conclusion: 'success'})});
  assert.equal(await observe({github: x.api, context: x.context, core: x.core}), 0);
  const y = fake({result: run({display_title: 'unrelated run', conclusion: 'cancelled'})});
  assert.equal(await observe({github: y.api, context: y.context, core: y.core}), 0);
});

test('queued Windows job older than threshold is WAITING, not claimed OFFLINE', async () => {
  const base = run({status: 'in_progress', conclusion: null});
  const jobs = [{name: 'validate', conclusion: 'success'}, {name: 'execute', status: 'queued'}];
  const x = fake({event: 'schedule', jobs, workflowRuns: [base]});
  assert.equal(await observe({github: x.api, context: x.context, core: x.core},
    {nowMs: Date.parse('2026-10-28T09:00:00Z')}), 1);
  assert.match(x.posted[0].body, /WINDOWS_JOB_WAITING_UNCONFIRMED/);
  assert.match(x.posted[0].body, /Runner offline is NOT established/);
  assert.doesNotMatch(x.posted[0].body, /runner is offline/i);
});

test('no false queued report before threshold or without queued execute', async () => {
  const base = run({status: 'in_progress', conclusion: null});
  const recent = fake({event: 'schedule', jobs: [
    {name: 'validate', conclusion: 'success'}, {name: 'execute', status: 'queued'}],
    workflowRuns: [base]});
  assert.equal(await observe({github: recent.api, context: recent.context,
    core: recent.core}, {nowMs: Date.parse('2026-10-28T08:40:00Z')}), 0);
  const busy = fake({event: 'schedule', jobs: [
    {name: 'validate', conclusion: 'success'}, {name: 'execute', status: 'in_progress'}],
    workflowRuns: [base]});
  assert.equal(await observe({github: busy.api, context: busy.context,
    core: busy.core}, {nowMs: Date.parse('2026-10-28T09:00:00Z')}), 0);
  assert.equal(recent.posted.length + busy.posted.length, 0);
});

test('observer marker makes repeated scheduled check idempotent', async () => {
  const waiting = run({status: 'queued', conclusion: null});
  const jobs = [{name: 'validate', conclusion: 'success'}, {name: 'execute', status: 'queued'}];
  const x = fake({event: 'schedule', jobs, workflowRuns: [waiting],
    comments: [{user: {login: 'github-actions[bot]'},
      body: 'EF02_OBSERVER run=555 code=WINDOWS_JOB_WAITING_UNCONFIRMED'}]});
  assert.equal(await observe({github: x.api, context: x.context, core: x.core},
    {nowMs: Date.parse('2026-10-28T09:00:00Z')}), 0);
  assert.equal(x.posted.length, 0);
});

test('non-EF02 source issue gets no comment', async () => {
  const x = fake({title: 'unrelated issue'});
  assert.equal(await observe({github: x.api, context: x.context, core: x.core}), 0);
  assert.equal(x.posted.length, 0);
});

test('EF02 workflow run title quotes the Issue number to avoid YAML comments', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const workflow = fs.readFileSync(path.join(__dirname, '../.github/workflows/ef02-batch.yml'), 'utf8');
  const line = workflow.split(/\r?\n/).find(x => x.startsWith('run-name: '));
  assert.ok(line, 'workflow should bind Issue number to run title');
  assert.ok(line.startsWith('run-name: "EF02 Issue #'), 'YAML # must be quoted');
  assert.ok(line.endsWith('"'), 'run-name must close its quote');
  assert.ok(line.includes('github.event.issue.number || inputs.issue_number'));
});

test('owner-hosted cancellation with skipped validate and Windows is confirmed pre-executor', async () => {
  const x = fake({jobs:[
    {name:'m0r_pre_executor_cancel', status:'completed', conclusion:'cancelled'},
    {name:'validate', status:'completed', conclusion:'skipped'},
    {name:'execute', status:'completed', conclusion:'skipped'}
  ]});
  const status = observe.classifyTerminal(x.context.payload.workflow_run, [
    {name:'m0r_pre_executor_cancel', conclusion:'cancelled'},
    {name:'validate', conclusion:'skipped'},
    {name:'execute', conclusion:'skipped'}
  ]);
  assert.equal(status.code,'WORKFLOW_CANCELLED_PRE_EXECUTOR_NO_WINDOWS');
  assert.match(status.detail,/never invoked/);
  assert.equal(await observe({github:x.api,context:x.context,core:x.core}),1);
  assert.match(x.posted[0].body,/WORKFLOW_CANCELLED_PRE_EXECUTOR_NO_WINDOWS/);
  assert.doesNotMatch(x.posted[0].body,/candidate=CLAIM_REF_VERIFIED/);
});

test('cancellation after Windows was started remains uncertain, not safe', () => {
  const status = observe.classifyTerminal(run(),[
    {name:'m0r_pre_executor_cancel', conclusion:'skipped'},
    {name:'validate', conclusion:'success'},
    {name:'execute', conclusion:'cancelled'}
  ]);
  assert.equal(status.code,'WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN');
  assert.match(status.detail,/side effects are UNKNOWN/);
});

test('retired M0-R cancellation probe cannot bypass standard EF02 hosted authorization', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const text = fs.readFileSync(path.join(__dirname, '../.github/workflows/ef02-batch.yml'), 'utf8');
  const validate = text.slice(text.indexOf('  validate:'), text.indexOf('  execute:'));
  const execute = text.slice(text.indexOf('  execute:'));
  assert.ok(!text.includes('  m0r_pre_executor_cancel:'), 'retired probe must not be runnable');
  assert.ok(!text.includes('cancelWorkflowRun('), 'no one-shot workflow cancellation');
  assert.ok(validate.includes("startsWith(github.event.issue.title, '[EF02]')"));
  // Test the full rejection branch as one semantic gate, independent of
  // harmless YAML/JavaScript line wrapping. Reject PRs, closed/non-EF02 issues,
  // and retired WP/EPWO titles before any downstream executable is reached.
  const ingressGate = validate.replace(/\s+/g, ' ');
  assert.ok(ingressGate.includes(String.raw`if (data.pull_request || data.state !== 'open' || !data.title.startsWith('[EF02]') || /\b(?:EPWO|WP0[1-6])\b/i.test(data.title)) { core.setFailed('EF02_ISSUE_NOT_APPROVED'); return; }`),
    'EF02 issuer must reject closed, PR, non-EF02, WP and EPWO entries before execution');
  assert.ok(validate.includes("core.setOutput('issuer', data.user.login)"));
  assert.ok(validate.includes('python -m ai_commerce.remote validate'));
  assert.ok(validate.includes('--issuer-login "$env:EF02_ISSUER" --owner-login "$env:EF02_OWNER"'));
  assert.ok(validate.includes("shell: pwsh"));
  assert.ok(validate.includes("$validationExit = $LASTEXITCODE"));
  assert.ok(execute.includes("needs.validate.result == 'success'"));
  assert.ok(execute.includes('runs-on: [self-hosted, Windows, ai-commerce-ef02]'));
  // Two EF02 runner instances share one Windows account, not site-packages.
  // The execute job must use the per-job isolated Python interpreter.
  assert.ok(execute.includes('EF02_ISOLATED_PYTHON_NOT_SET'));
  assert.ok(execute.includes('& $venvPython -m ai_commerce.remote run'));
  assert.ok(execute.includes('--issuer-login "$env:EF02_ISSUER" --owner-login "$env:EF02_OWNER"'));
});

test('queued warning with run URL must NOT silence subsequent cancelled terminal outcome', async () => {
  const oldWarning = [
    'EF02_OBSERVER run=555 code=WINDOWS_JOB_WAITING_UNCONFIRMED',
    'Status: \`WINDOWS_JOB_WAITING_UNCONFIRMED\`',
    'Workflow: https://github.com/trung-via/ai-commerce/actions/runs/555'
  ].join('\n\n');
  const x = fake({jobs:[
    {name:'validate',conclusion:'success'},
    {name:'execute',status:'completed',conclusion:'cancelled'}
  ],comments:[{user:{login:'github-actions[bot]'},body:oldWarning}]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core}),1);
  assert.equal(x.posted.length,1);
  assert.match(x.posted[0].body,/WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN/);
  assert.match(x.posted[0].body,/side effects are UNKNOWN/);
  assert.match(x.posted[0].body,/before any new attempt/);
  assert.match(x.posted[0].body,/GitHub ref reconciliation: UNAVAILABLE/);
});

test('queued warning must NOT silence terminal failed after executed job', async () => {
  const x = fake({result:run({conclusion:'failure'}),jobs:[
    {name:'validate',conclusion:'success'},
    {name:'execute',status:'completed',conclusion:'failure'}
  ],comments:[{user:{login:'github-actions[bot]'},
    body:'EF02_OBSERVER run=555 code=WINDOWS_JOB_WAITING_UNCONFIRMED\n\nWorkflow: https://github.com/trung-via/ai-commerce/actions/runs/555'}]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core}),1);
  assert.match(x.posted[0].body,/WORKFLOW_NONPASS_UNRECONCILED/);
});

test('terminal outcome observer marker is idempotent after queue to terminal transition', async () => {
  const x = fake({comments:[
    {user:{login:'github-actions[bot]'},
      body:'EF02_OBSERVER run=555 code=WINDOWS_JOB_WAITING_UNCONFIRMED'},
    {user:{login:'github-actions[bot]'},
      body:'EF02_OBSERVER run=555 code=WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN'}
  ]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core}),0);
  assert.equal(x.posted.length,0);
});

test('unrelated bot comment linking the workflow is not a terminal receipt', async () => {
  const x = fake({comments:[{user:{login:'github-actions[bot]'},
    body:'Administrative note: https://github.com/trung-via/ai-commerce/actions/runs/555'}]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core}),1);
  assert.match(x.posted[0].body,/WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN/);
});

test('exact worker result for same run prevents redundant terminal observer report', async () => {
  const x = fake({result:run({conclusion:'failure'}),comments:[
    {user:{login:'github-actions[bot]'},
      body:'EF02 batch batch-123: PARTIAL_OR_FAILED\nGitHub workflow run: 555\nResults: 0/1'}
  ]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core}),0);
  assert.equal(x.posted.length,0);
});


test('scheduled observer recovers missed terminal callback without a model retry', async () => {
  const cancelled = run({status:'completed',conclusion:'cancelled',
    updated_at:'2026-10-28T08:55:00Z'});
  const x = fake({event:'schedule', workflowRuns:[cancelled], jobs:[
    {name:'validate',conclusion:'success'},
    {name:'execute',conclusion:'cancelled',status:'completed'}
  ]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),1);
  assert.equal(x.posted.length,1);
  assert.match(x.posted[0].body,/WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN/);
  assert.match(x.posted[0].body,/side effects are UNKNOWN/);
  assert.match(x.posted[0].body,/does not run executors, cancel jobs, mutate claims or retry models/);
});

test('scheduled backfill upgrades queued warning into a terminal failure', async () => {
  const failed = run({status:'completed',conclusion:'failure',
    updated_at:'2026-10-28T08:55:00Z'});
  const x = fake({event:'schedule',workflowRuns:[failed],jobs:[
    {name:'validate',conclusion:'success'},
    {name:'execute',conclusion:'failure',status:'completed'}
  ],comments:[{user:{login:'github-actions[bot]'},
    body:'EF02_OBSERVER run=555 code=WINDOWS_JOB_WAITING_UNCONFIRMED\n\nWorkflow: https://github.com/trung-via/ai-commerce/actions/runs/555'}]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),1);
  assert.match(x.posted[0].body,/WORKFLOW_NONPASS_UNRECONCILED/);
});

test('scheduled terminal backfill is idempotent when workflow_run observer already posted', async () => {
  const failed = run({status:'completed',conclusion:'failure',
    updated_at:'2026-10-28T08:55:00Z'});
  const x = fake({event:'schedule',workflowRuns:[failed],jobs:[
    {name:'validate',conclusion:'success'},
    {name:'execute',conclusion:'failure'}
  ],comments:[{user:{login:'github-actions[bot]'},
    body:'EF02_OBSERVER run=555 code=WORKFLOW_NONPASS_UNRECONCILED'}]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),0);
  assert.equal(x.posted.length,0);
});

test('scheduled terminal backfill honors post-completion grace and bounded lookback', async () => {
  const recent = run({status:'completed',conclusion:'cancelled',
    updated_at:'2026-10-28T09:08:00Z'});
  const old = run({id:556,display_title:'EF02 Issue #20',
    status:'completed',conclusion:'failure',updated_at:'2026-10-26T08:00:00Z'});
  const missingTimestamp = run({id:557,display_title:'EF02 Issue #21',
    status:'completed',conclusion:'failure'});
  const future = run({id:558,display_title:'EF02 Issue #22',
    status:'completed',conclusion:'cancelled',updated_at:'2026-10-28T09:20:00Z'});
  const x = fake({event:'schedule',workflowRuns:[recent,old,missingTimestamp,future]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),0);
  assert.equal(x.posted.length,0);
});

test('scheduled recovery ignores success, unrelated issue and skipped primary workflow', async () => {
  const t = '2026-10-28T08:55:00Z';
  const x = fake({event:'schedule',workflowRuns:[
    run({id:10,status:'completed',conclusion:'success',updated_at:t}),
    run({id:11,status:'completed',conclusion:'skipped',updated_at:t}),
    run({id:12,status:'completed',conclusion:'cancelled',updated_at:t,
      display_title:'Non-EF02 probe'}),
    run({id:13,status:'completed',conclusion:'failure',updated_at:t,
      head_repository:{full_name:'other/repo'}})
  ]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),0);
  assert.equal(x.posted.length,0);
});

test('scheduled terminal recovery detects timeout and leaves provider side effects UNKNOWN', async () => {
  const timedOut = run({status:'completed',conclusion:'timed_out',
    updated_at:'2026-10-28T08:55:00Z'});
  const x = fake({event:'schedule',workflowRuns:[timedOut],jobs:[
    {name:'validate',conclusion:'success'},
    {name:'execute',conclusion:'timed_out'}
  ]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),1);
  assert.match(x.posted[0].body,/WORKFLOW_TIMED_OUT_EXECUTION_UNCERTAIN/);
  assert.match(x.posted[0].body,/side effects are UNKNOWN/);
});


test('running EF02 execute older than two hours reports uncertainty, never OFFLINE', async () => {
  const active = run({status:'in_progress', conclusion:null});
  const jobs = [{name:'validate', conclusion:'success'},
    {name:'execute',status:'in_progress',started_at:'2026-10-28T07:00:00Z'}];
  const x = fake({event:'schedule', workflowRuns:[active], jobs});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),1);
  assert.equal(x.posted.length,1);
  assert.match(x.posted[0].body,/WINDOWS_EXECUTION_LONG_RUNNING_UNCONFIRMED/);
  assert.match(x.posted[0].body,/runner offline is NOT established/);
  assert.match(x.posted[0].body,/provider side effects are UNKNOWN/);
  assert.match(x.posted[0].body,/GitHub ref reconciliation: UNAVAILABLE/);
  assert.match(x.posted[0].body,/does not run executors, cancel jobs, mutate claims or retry models/);
});

test('execution age uses real Windows job started_at; not workflow creation time', async () => {
  const active = run({status:'in_progress', conclusion:null,
    created_at:'2026-10-28T02:00:00Z'});
  for (const started_at of [undefined,'2026-10-28T08:00:00Z','nonsense',
                              '2026-10-28T09:20:00Z']) {
    const jobs = [{name:'validate',conclusion:'success'},
      {name:'execute',status:'in_progress',started_at}];
    const x = fake({event:'schedule',workflowRuns:[active],jobs});
    assert.equal(await observe({github:x.api,context:x.context,core:x.core},
      {nowMs:Date.parse('2026-10-28T09:10:00Z')}),0);
    assert.equal(x.posted.length,0);
  }
});

test('running Windows advisory needs hosted validation and active execute job', () => {
  const active = run({status:'in_progress',conclusion:null});
  const started_at = '2026-10-28T05:00:00Z';
  assert.equal(observe.classifyQueued(active,[
    {name:'validate',conclusion:'failure'},
    {name:'execute',status:'in_progress',started_at}
  ],Date.parse('2026-10-28T09:00:00Z')),null);
  assert.equal(observe.classifyQueued(active,[
    {name:'validate',conclusion:'success'},
    {name:'execute',status:'completed',started_at}
  ],Date.parse('2026-10-28T09:00:00Z')),null);
});

test('queue warning can upgrade to running warning, then terminal, and remains idempotent', async () => {
  const queueMarker = 'EF02_OBSERVER run=555 code=WINDOWS_JOB_WAITING_UNCONFIRMED';
  const activeMarker = 'EF02_OBSERVER run=555 code=WINDOWS_EXECUTION_LONG_RUNNING_UNCONFIRMED';
  const active = run({status:'in_progress',conclusion:null});
  const jobs = [{name:'validate',conclusion:'success'},
    {name:'execute',status:'in_progress',started_at:'2026-10-28T06:00:00Z'}];
  const comments = [{user:{login:'github-actions[bot]'},body:queueMarker}];
  const x = fake({event:'schedule',workflowRuns:[active],jobs,comments});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),1);
  assert.match(x.posted[0].body,/WINDOWS_EXECUTION_LONG_RUNNING_UNCONFIRMED/);
  const duplicate = fake({event:'schedule',workflowRuns:[active],jobs,
    comments:comments.concat([{user:{login:'github-actions[bot]'},body:activeMarker}])});
  assert.equal(await observe({github:duplicate.api,context:duplicate.context,
    core:duplicate.core},{nowMs:Date.parse('2026-10-28T09:10:00Z')}),0);
  const terminal = fake({event:'workflow_run',result:run({status:'completed',
    conclusion:'cancelled'}),jobs:[
      {name:'validate',conclusion:'success'},
      {name:'execute',conclusion:'cancelled',status:'completed'}],
    comments:comments.concat([{user:{login:'github-actions[bot]'},body:activeMarker}])});
  assert.equal(await observe({github:terminal.api,context:terminal.context,
    core:terminal.core}),1);
  assert.match(terminal.posted[0].body,/WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN/);
});

test('known terminal report prevents later advisory but not via arbitrary links', async () => {
  const active = run({status:'in_progress',conclusion:null});
  const x = fake({event:'schedule', workflowRuns:[active],
    jobs:[{name:'validate',conclusion:'success'},
      {name:'execute',status:'in_progress',started_at:'2026-10-28T06:00:00Z'}],
    comments:[{user:{login:'github-actions[bot]'},
      body:'EF02_OBSERVER run=555 code=WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN'}]});
  assert.equal(await observe({github:x.api,context:x.context,core:x.core},
    {nowMs:Date.parse('2026-10-28T09:10:00Z')}),0);
});


// GHA-R2A fixtures reproduce the real parent run #2190/#2192 structure;
// no live effects or executor invocation are involved.
function ingress(overrides = {}) {
  return run({id: 48233870791, path: '.github/workflows/issue-ingress.yml',
    event: 'issues', display_title: '[EF02] GHA-R1 (#2190, opened)',
    conclusion: 'failure', updated_at: '2026-10-28T08:55:00Z', ...overrides});
}
const ingressJobs = [{name: 'ef02 / validate', conclusion: 'failure'},
  {name: 'hostops-exec', conclusion: 'skipped'},
  {name: 'ef02 / execute', conclusion: 'skipped'}];
const scanNow = {nowMs: Date.parse('2026-10-28T09:10:00Z')};
const invoke = x => observe({github: x.api, context: x.context, core: x.core}, scanNow);

test('actual ingress parent and child job names recover rejection without broad workflow callback', async () => {
  const x = fake({event: 'schedule', workflowRuns: [ingress()], jobs: ingressJobs,
    title: '[EF02] GHA-R1'});
  assert.equal(await invoke(x), 1);
  assert.equal(x.posted[0].issue_number, 2190);
  assert.match(x.posted[0].body, /HOSTED_INGRESS_REJECTED/);
  assert.equal(x.reads[0].attempt_number, 1);
  assert.equal(x.reads[0].run_id, 48233870791);
  assert.ok(x.listed.some(q => q.workflow_id === 'issue-ingress.yml' &&
    q.event === 'issues' && q.status === 'failure'));
});

test('ingress success, skipped, ordinary PR comments, foreign paths, wrong action and retired WP do not report', async () => {
  const x = fake({event: 'schedule', title: '[EF02] GHA-R1', workflowRuns: [
    ingress({id: 1, conclusion: 'success'}), ingress({id: 2, conclusion: 'skipped'}),
    ingress({id: 3, event: 'issue_comment', display_title: '[EF02] GHA-R1 (#2190, created)'}),
    ingress({id: 4, display_title: 'Ordinary issue (#2190, opened)'}),
    ingress({id: 5, display_title: '[EF02] WP01 (#2190, opened)'}),
    ingress({id: 6, path: '.github/workflows/other.yml'}),
    ingress({id: 7, head_repository: {full_name: 'other/fork'}}),
    ingress({id: 8, display_title: '[EF02] GHA-R1 (#2190, edited)'})
  ]});
  assert.equal(await invoke(x), 0);
  assert.equal(x.reads.length, 0);
});

test('current Issue title must match ingress run; existing canonical feedback wins', async () => {
  const renamed = fake({event: 'schedule', workflowRuns: [ingress()], jobs: ingressJobs,
    title: '[EF02] Different request'});
  assert.equal(await invoke(renamed), 0);
  const reported = fake({event: 'schedule', workflowRuns: [ingress()], jobs: ingressJobs,
    title: '[EF02] GHA-R1', comments: [{user: {login: 'github-actions[bot]'},
      body: 'EF02 request REJECTED before Windows execution.\nReason: TEST\nWorkflow: https://github.com/trung-via/ai-commerce/actions/runs/48233870791'}]});
  assert.equal(await invoke(reported), 0);
});

test('rerun, ambiguous child jobs and incomplete attempt inventory never prove no execution', async () => {
  assert.equal(observe.classifyTerminal(ingress({run_attempt: 2}), ingressJobs).code,
    'WORKFLOW_NONPASS_UNRECONCILED');
  assert.equal(observe.classifyTerminal(ingress(), [...ingressJobs, ingressJobs[0]]).code,
    'WORKFLOW_NONPASS_UNRECONCILED');
  const x = fake({event: 'schedule', workflowRuns: [ingress()], title: '[EF02] GHA-R1',
    jobs: ingressJobs.map(j => ({...j, run_attempt: 2}))});
  assert.equal(await invoke(x), 1);
  assert.match(x.posted[0].body, /WORKFLOW_NONPASS_UNRECONCILED/);
  assert.doesNotMatch(x.posted[0].body, /HOSTED_INGRESS_REJECTED/);
});

test('API status/event filters avoid crowded first page and both source lanes progress', async () => {
  const clutter = Array.from({length: 110}, (_, i) => ingress({id: 1000 + i,
    event: 'issue_comment', conclusion: 'skipped'}));
  const direct = run({id: 888, conclusion: 'failure', updated_at: '2026-10-28T08:55:00Z'});
  const x = fake({event: 'schedule', workflowRuns: [...clutter, ingress(), direct],
    title: '[EF02] GHA-R1', jobsByRun: {48233870791: ingressJobs,
      888: [{name: 'validate', conclusion: 'failure'}, {name: 'execute', conclusion: 'skipped'}]}});
  assert.equal(await invoke(x), 2);
  assert.equal(x.reads.length, 2);
  assert.equal(x.failed.length, 0);
});

test('one list failure does not block independent lane and is visible as incomplete', async () => {
  const direct = run({id: 888, conclusion: 'failure', updated_at: '2026-10-28T08:55:00Z'});
  const x = fake({event: 'schedule', workflowRuns: [direct],
    jobs: [{name: 'validate', conclusion: 'failure'}, {name: 'execute', conclusion: 'skipped'}],
    listError: q => q.workflow_id === 'issue-ingress.yml' && q.status === 'failure'});
  assert.equal(await invoke(x), 1);
  assert.deepEqual(x.failed, ['EF02_OBSERVER_SCAN_INCOMPLETE']);
});

test('ingress active Windows advisory and cancelled outcome preserve uncertainty', async () => {
  const x = fake({event: 'schedule', title: '[EF02] GHA-R1',
    workflowRuns: [ingress({status: 'in_progress', conclusion: null})],
    jobs: [{name: 'ef02 / validate', conclusion: 'success'},
      {name: 'ef02 / execute', status: 'in_progress', started_at: '2026-10-28T06:00:00Z'}]});
  assert.equal(await invoke(x), 1);
  assert.match(x.posted[0].body, /WINDOWS_EXECUTION_LONG_RUNNING_UNCONFIRMED/);
  const y = fake({event: 'schedule', title: '[EF02] GHA-R1',
    workflowRuns: [ingress({conclusion: 'cancelled'})],
    jobs: [{name: 'ef02 / validate', conclusion: 'success'},
      {name: 'ef02 / execute', conclusion: 'cancelled'}]});
  assert.equal(await invoke(y), 1);
  assert.match(y.posted[0].body, /WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN/);
});
