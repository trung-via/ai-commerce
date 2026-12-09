'use strict';

// Hosted-only, read-only EF02 outcome observer; the only write is an Issue comment.
// Never modify claims, retry an attempt, or run Codex/Antigravity.
const AGE_MS = 45 * 60 * 1000;
// Advisory only: long-running Windows execution is NOT evidence of runner loss.
// Do not impose any new timeout or cancel a legitimate long EF01 task.
const RUNNING_ADVISORY_MS = 2 * 60 * 60 * 1000;
// After a missed workflow_run callback, scheduled polling recovers recent terminal
// failures. A grace period lets normal event delivery and worker comments win.
const TERMINAL_GRACE_MS = 5 * 60 * 1000;
const TERMINAL_LOOKBACK_MS = 24 * 60 * 60 * 1000;
// Same existing observer and cadence; issue ingress is the actual parent run.
const TARGET_FILES = ['issue-ingress.yml', 'ef02-batch.yml'];
const OBSERVED_STATUSES = ['queued', 'in_progress', 'failure', 'cancelled', 'timed_out'];
const MAX_PAGES = 2; // bounded per lane/status; saturation is reported, not silently ignored
const reconcile = require('./ef02-reconcile.cjs');

function issueNumber(run, repoFullName) {
  if (!run || run.head_repository?.full_name !== repoFullName) return null;
  const title = run.display_title || '';
  let match;
  if (run.path === '.github/workflows/issue-ingress.yml' && run.event === 'issues') {
    match = /^(\[EF02\].*) \(#([1-9]\d*), (opened|labeled)\)$/.exec(title);
    if (!match || /\b(?:EPWO|WP0[1-6])\b/i.test(match[1])) return null;
    return Number.isSafeInteger(Number(match[2])) ? Number(match[2]) : null;
  }
  if (run.path !== '.github/workflows/ef02-batch.yml' ||
      !['workflow_dispatch', 'issues'].includes(run.event)) return null;
  match = /^EF02 Issue #([1-9]\d*)$/.exec(title);
  return match && Number.isSafeInteger(Number(match[1])) ? Number(match[1]) : null;
}

function ef02Jobs(run, jobs) {
  const prefix = run.path === '.github/workflows/issue-ingress.yml' ? 'ef02 / ' : '';
  // Never use an unrelated HostOps job or pick the first ambiguous match.
  const select = name => {
    const matches = jobs.filter(j => j.name === prefix + name);
    return matches.length === 1 ? matches[0] : undefined;
  };
  return {validate: select('validate'), execute: select('execute')};
}

function classifyTerminal(run, jobs) {
  if (run.status !== 'completed' || !['failure', 'cancelled', 'timed_out'].includes(run.conclusion)) return null;
  const {validate, execute} = ef02Jobs(run, jobs);
  // A later attempt cannot prove the earlier attempt had no effect.
  if (run.run_attempt === 1 && validate?.conclusion === 'failure' && execute?.conclusion === 'skipped') {
    return {code: 'HOSTED_INGRESS_REJECTED', detail:
      'Hosted validation/ingress failed and Windows execution was skipped. ' +
      'This workflow did not invoke the Windows executor.'};
  }
  if (run.run_attempt === 1 && run.path === '.github/workflows/ef02-batch.yml' &&
      run.conclusion === 'cancelled' && validate?.conclusion === 'skipped' && execute?.conclusion === 'skipped' &&
      jobs.some(j => j.name === 'm0r_pre_executor_cancel')) {
    return {code: 'WORKFLOW_CANCELLED_PRE_EXECUTOR_NO_WINDOWS', detail:
      'Owner-authorized hosted cancellation probe. GitHub jobs confirm that both ' +
      'validation and Windows execute were SKIPPED. This workflow never invoked ' +
      'a Windows executor or a model. This does not establish safety after an ' +
      'already-started provider process in any other run.'};
  }
  if (run.conclusion === 'cancelled') {
    return {code: 'WORKFLOW_CANCELLED_EXECUTION_UNCERTAIN', detail:
      'GitHub workflow was cancelled. Executor invocation/side effects are UNKNOWN. ' +
      'Reconcile the distributed claim and candidate refs before any new attempt.'};
  }
  if (run.conclusion === 'timed_out') {
    return {code: 'WORKFLOW_TIMED_OUT_EXECUTION_UNCERTAIN', detail:
      'GitHub workflow timed out. Executor invocation/side effects are UNKNOWN. ' +
      'Reconcile the distributed claim and candidate refs before any new attempt.'};
  }
  return {code: 'WORKFLOW_NONPASS_UNRECONCILED', detail:
    'The workflow ended without a verified overall PASS. Consult job logs, ' +
    'batch_result.json and claim/candidate refs; do not infer provider outcome.'};
}

function classifyQueued(run, jobs, nowMs) {
  if (run.status !== 'queued' && run.status !== 'in_progress') return null;
  const age = nowMs - Date.parse(run.created_at || '');
  if (!Number.isFinite(age) || age < AGE_MS) return null;
  const {validate, execute} = ef02Jobs(run, jobs);
  if (validate?.conclusion !== 'success') return null;
  if (execute?.status === 'queued') {
    return {code: 'WINDOWS_JOB_WAITING_UNCONFIRMED', detail:
      'Windows execute job has remained QUEUED after hosted validation. ' +
      'Runner offline is NOT established; possible causes include busy runner or capacity. ' +
      'This is not a PASS and does not authorize any retry.'};
  }
  // A workflow may remain in_progress even after its runner becomes
  // unreachable. GitHub's job status alone cannot prove the host is online.
  // Use the EXECUTE job start timestamp, never overall workflow creation
  // time, so slow hosted validation does not count as Windows runtime.
  if (run.status !== 'in_progress' || execute?.status !== 'in_progress') return null;
  const runningAgeMs = nowMs - Date.parse(execute.started_at || '');
  if (!Number.isFinite(runningAgeMs) || runningAgeMs < RUNNING_ADVISORY_MS) return null;
  return {code: 'WINDOWS_EXECUTION_LONG_RUNNING_UNCONFIRMED', detail:
    'Windows execute job still reports IN_PROGRESS after at least two hours. ' +
    'A legitimate long EF01 job, hung provider, lost runner or stale Actions ' +
    'status are all possible; runner offline is NOT established. ' +
    'Execution and provider side effects are UNKNOWN until receipts and ' +
    'immutable claim/candidate refs are reconciled. ' +
    'Do not cancel, restart, publish or blindly replay this attempt.'};
}

async function notify({github, context, core}, run, status, issue) {
  const owner = context.repo.owner, repo = context.repo.repo;
  const {data: target} = await github.rest.issues.get({owner, repo, issue_number: issue});
  if (target.pull_request || !target.title?.startsWith('[EF02]') ||
      /\b(?:EPWO|WP0[1-6])\b/i.test(target.title) ||
      (run.path === '.github/workflows/issue-ingress.yml' &&
       !['opened', 'labeled'].some(action =>
         run.display_title === target.title + ' (#' + issue + ', ' + action + ')'))) return false;
  const marker = 'EF02_OBSERVER run=' + run.id + ' code=' + status.code;
  const comments = await github.paginate(github.rest.issues.listComments, {
    owner, repo, issue_number: issue, per_page: 100
  });
  const advisoryCodes = new Set([
    'WINDOWS_JOB_WAITING_UNCONFIRMED',
    'WINDOWS_EXECUTION_LONG_RUNNING_UNCONFIRMED',
  ]);
  const advisory = advisoryCodes.has(status.code);
  const markerPrefix = 'EF02_OBSERVER run=' + run.id + ' code=';
  const alreadyReported = comments.some(c => {
    if (c.user?.login !== 'github-actions[bot]') return false;
    const body = c.body || '';
    const firstLine = body.split('\n', 1)[0];
    if (firstLine.startsWith(markerPrefix)) {
      const priorCode = firstLine.slice(markerPrefix.length);
      if (!/^[A-Z][A-Z0-9_]*$/.test(priorCode)) return false;
      // Each advisory is once-per-run; queue -> active and advisory -> terminal
      // must still emit new information. A prior terminal report is final.
      if (priorCode === status.code) return true;
      return !advisoryCodes.has(priorCode);
    }
    if (advisory) return false;
    // Only canonical EF02 validation/worker reports may replace a terminal
    // observer comment. Unrelated links mentioning this run are not receipts.
    const runUrl = 'https://github.com/' + owner + '/' + repo +
      '/actions/runs/' + run.id;
    const validationFeedback = body.startsWith('EF02 request REJECTED before Windows execution.') &&
      body.split('\n').includes('Workflow: ' + runUrl);
    const workerFeedback = body.startsWith('EF02 batch ') &&
      body.split('\n').includes('GitHub workflow run: ' + run.id);
    return validationFeedback || workerFeedback;
  });
  if (alreadyReported) {
    core.info('EF02 outcome already reported: ' + run.id);
    return false;
  }
  const sections = [marker, 'Status: `' + status.code + '`', status.detail,
    'Workflow: ' + (run.html_url ||
      'https://github.com/' + owner + '/' + repo + '/actions/runs/' + run.id)];
  if ((run.status === 'completed' ||
       status.code === 'WINDOWS_EXECUTION_LONG_RUNNING_UNCONFIRMED') &&
      status.code !== 'HOSTED_INGRESS_REJECTED' &&
      status.code !== 'WORKFLOW_CANCELLED_PRE_EXECUTOR_NO_WINDOWS') {
    // Read-only evidence. Missing ref never proves no model side effects.
    try {
      const report = await reconcile.reconcileIssue(github, {owner, repo, issue_number: issue});
      sections.push(reconcile.summary(report));
    } catch (_) {
      sections.push('GitHub ref reconciliation: READ_UNKNOWN (observer read failed).');
    }
  }
  sections.push('This observer does not run executors, cancel jobs, mutate claims or retry models.');
  await github.rest.issues.createComment({
    owner, repo, issue_number: issue, body: sections.join('\n\n')
  });
  return true;
}

// Exact attempt readback avoids classifying a later rerun using an earlier
// listing. Unknown or incomplete job inventory is not a no-execution receipt.
async function readJobs(github, context, run) {
  if (!Number.isSafeInteger(run.id) || run.id <= 0 ||
      !Number.isSafeInteger(run.run_attempt) || run.run_attempt <= 0) return [];
  const {data} = await github.rest.actions.listJobsForWorkflowRunAttempt({
    owner: context.repo.owner, repo: context.repo.repo,
    run_id: run.id, attempt_number: run.run_attempt, per_page: 100
  });
  if (!Array.isArray(data.jobs) || data.total_count !== data.jobs.length ||
      data.jobs.length > 100 || data.jobs.some(j =>
        j.run_id !== run.id || j.run_attempt !== run.run_attempt)) return [];
  return data.jobs;
}

async function observe({github, context, core}, {nowMs = Date.now()} = {}) {
  const repoFullName = context.repo.owner + '/' + context.repo.repo;
  const event = context.eventName;
  if (event === 'workflow_run') {
    const run = context.payload?.workflow_run;
    const issue = issueNumber(run, repoFullName);
    if (!issue || run.status !== 'completed' ||
        !['failure', 'cancelled', 'timed_out'].includes(run.conclusion)) return 0;
    const status = classifyTerminal(run, await readJobs(github, context, run));
    return status && await notify({github, context, core}, run, status, issue) ? 1 : 0;
  }
  if (event !== 'schedule') return 0;
  let reported = 0;
  const seen = new Set();
  let incomplete = false;
  // Filter at the API, not after a mixed first page: ordinary comments and
  // successful/skipped runs must not crowd out pending or failed EF02.
  for (const workflow_id of TARGET_FILES) {
    for (const statusFilter of OBSERVED_STATUSES) {
      for (let page = 1; page <= MAX_PAGES; page++) {
        let rows;
        try {
          const {data} = await github.rest.actions.listWorkflowRuns({
            owner: context.repo.owner, repo: context.repo.repo, workflow_id,
            ...(workflow_id === 'issue-ingress.yml' ? {event: 'issues'} : {}),
            status: statusFilter, per_page: 100, page
          });
          if (!Array.isArray(data.workflow_runs)) throw new Error('invalid run list');
          rows = data.workflow_runs;
        } catch (_) {
          incomplete = true;
          core.warning('EF02 observer list unavailable: ' + workflow_id + ' ' + statusFilter);
          break; // independent lanes still progress
        }
        for (const run of rows) {
          if (run.path !== '.github/workflows/' + workflow_id) continue;
          const issue = issueNumber(run, repoFullName);
          if (!issue || !Number.isSafeInteger(run.id) || run.id <= 0 ||
              !Number.isSafeInteger(run.run_attempt) || run.run_attempt <= 0) continue;
          const key = run.id + ':' + run.run_attempt;
          if (seen.has(key)) continue;
          seen.add(key);
          let terminal = false;
          if (run.status === 'completed' &&
              ['failure', 'cancelled', 'timed_out'].includes(run.conclusion)) {
            const age = nowMs - Date.parse(run.updated_at || '');
            if (!Number.isFinite(age) || age < TERMINAL_GRACE_MS ||
                age > TERMINAL_LOOKBACK_MS) continue;
            terminal = true;
          } else if (run.status === 'queued' || run.status === 'in_progress') {
            const age = nowMs - Date.parse(run.created_at || '');
            if (!Number.isFinite(age) || age < AGE_MS) continue;
          } else continue;
          try {
            const jobs = await readJobs(github, context, run);
            const status = terminal ? classifyTerminal(run, jobs) : classifyQueued(run, jobs, nowMs);
            if (status && await notify({github, context, core}, run, status, issue)) reported++;
          } catch (_) {
            incomplete = true;
            core.warning('EF02 observer read/report unconfirmed: run ' + run.id);
          }
        }
        if (rows.length < 100) break;
        if (page === MAX_PAGES) {
          incomplete = true;
          core.warning('EF02 observer bounded scan saturated: ' + workflow_id + ' ' + statusFilter);
        }
      }
    }
  }
  // Make incomplete coverage visible without retrying any uncertain action.
  if (incomplete) core.setFailed('EF02_OBSERVER_SCAN_INCOMPLETE');
  return reported;
}

module.exports = Object.assign(observe, {issueNumber, classifyTerminal, classifyQueued});
