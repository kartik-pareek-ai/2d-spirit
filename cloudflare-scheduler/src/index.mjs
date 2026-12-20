const API_ROOT = "https://api.github.com";
const API_VERSION = "2022-11-28";

// Primary slot: 20:30 UTC = 02:00 IST next day.
const PRIMARY_HOUR_UTC = 20;
const PRIMARY_MINUTE_UTC = 30;
const FALLBACK_DELAY_MINUTES = 5;
const FALLBACK_END_HOUR_UTC = 23;
const MAX_RUNS_PER_DAY = 3;
const WORKFLOW_INPUTS = { source: "auto", dry_run: "false" };

function headers(token) {
  if (!token) {
    throw new Error("Missing Cloudflare secret: GITHUB_TOKEN");
  }
  return {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
    "User-Agent": "moksh-daily-dispatch",
    "X-GitHub-Api-Version": API_VERSION,
  };
}

async function githubRequest(url, token, fetchImpl, init = {}) {
  const response = await fetchImpl(url, {
    ...init,
    headers: { ...headers(token), ...(init.headers || {}) },
  });
  if (!response.ok) {
    const body = (await response.text()).slice(0, 500);
    throw new Error(`GitHub API returned ${response.status}: ${body}`);
  }
  return response;
}

function utcMinute(day, hour, minute) {
  return Date.UTC(
    day.getUTCFullYear(),
    day.getUTCMonth(),
    day.getUTCDate(),
    hour,
    minute,
  );
}

export async function handleScheduled(scheduledTime, env, fetchImpl = fetch) {
  const scheduledAt = new Date(scheduledTime);
  const dailyRunAt = utcMinute(
    scheduledAt,
    PRIMARY_HOUR_UTC,
    PRIMARY_MINUTE_UTC,
  );
  const fallbackStartsAt = dailyRunAt + FALLBACK_DELAY_MINUTES * 60_000;
  const fallbackEndsAt = utcMinute(
    scheduledAt,
    FALLBACK_END_HOUR_UTC,
    0,
  );

  if (
    scheduledAt.getTime() < fallbackStartsAt ||
    scheduledAt.getTime() >= fallbackEndsAt
  ) {
    return { action: "outside_window" };
  }

  const token = env.GITHUB_TOKEN;
  const repo = `${env.GITHUB_OWNER}/${env.GITHUB_REPO}`;
  const workflow = encodeURIComponent(env.GITHUB_WORKFLOW);
  const branch = encodeURIComponent(env.GITHUB_REF);
  const runsUrl =
    `${API_ROOT}/repos/${repo}/actions/workflows/${workflow}/runs` +
    `?branch=${branch}&per_page=100`;

  const runsResponse = await githubRequest(
    runsUrl,
    token,
    fetchImpl,
  );
  const data = await runsResponse.json();
  const runs = data.workflow_runs || [];
  const todaysRuns = runs.filter(
    (run) => Date.parse(run.created_at) >= dailyRunAt,
  );
  const liveOrSuccessfulRun = todaysRuns.find(
    (run) => run.status !== "completed" || run.conclusion === "success",
  );

  if (liveOrSuccessfulRun) {
    console.log(
      `Daily video already has run ${liveOrSuccessfulRun.id} ` +
        `(${liveOrSuccessfulRun.status}/${liveOrSuccessfulRun.conclusion})`,
    );
    return {
      action: "skip",
      reason: "live_or_successful",
      runId: liveOrSuccessfulRun.id,
    };
  }

  const failedRuns = todaysRuns.filter(
    (run) => run.status === "completed" && run.conclusion !== "success",
  );
  if (failedRuns.length >= MAX_RUNS_PER_DAY) {
    console.error(
      `Daily video has failed ${failedRuns.length} times; stopping retries`,
    );
    return { action: "skip", reason: "max_retries", failed: failedRuns.length };
  }

  const dispatchUrl =
    `${API_ROOT}/repos/${repo}/actions/workflows/${workflow}/dispatches`;
  await githubRequest(dispatchUrl, token, fetchImpl, {
    method: "POST",
    body: JSON.stringify({
      ref: env.GITHUB_REF,
      inputs: WORKFLOW_INPUTS,
    }),
  });

  console.log(
    `Dispatched ${env.GITHUB_WORKFLOW} fallback for ` +
      `${scheduledAt.toISOString().slice(0, 10)} at ` +
      `${scheduledAt.toISOString()}`,
  );
  return { action: "dispatch" };
}

export default {
  async scheduled(controller, env) {
    return handleScheduled(controller.scheduledTime, env);
  },
};
