/**
 * Cloudflare Worker: 期货工作台 GitHub Pages 外部定时触发器
 *
 * 作用：绕开 GitHub Actions schedule 的全局排队延迟，准点 POST workflow_dispatch。
 * 触发后由 deploy.yml 的 dedup job 自动去重，不与 GitHub 内置 cron / 批量 push 重复跑。
 *
 * Cloudflare Cron 只接受 UTC：
 *   0 1 * * *         = 北京 09:00 -> opinion 主跑（每日）
 *   0 3 * * *         = 北京 11:00 -> opinion 补跑（每日，补抓晚发观点）
 *   13 10 * * MON-FRI = 北京 18:13 -> data（工作日 Mon-Fri）
 * ⚠ Cloudflare 星期编号 1=周日、7=周六，旧写法 1-5 = 周日到周四，漏掉周五。
 * 两次 opinion 都只抓观点，不抓 K线/持仓/资金；相隔 2h 远超 dedup 的 30 分钟窗口。
 *
 * 必设 Secret：
 *   GH_TOKEN       GitHub Token（futures-workbench 仓库 Actions: Read and write）
 *   TRIGGER_SECRET 手动 HTTP 触发口令（仅 fetch 入口用，Cron 不需要）
 */

const OWNER = 'cockroach-workbody';
const REPO = 'futures-workbench';
const WORKFLOW = 'deploy.yml';
const DISPATCH_URL = `https://api.github.com/repos/${OWNER}/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;

const CRON_MODES = {
  '0 1 * * *': 'opinion',
  '0 3 * * *': 'opinion',
  '13 10 * * MON-FRI': 'data',
  // 兼容旧写法（若云端 Cron 尚未更新，仍能正确识别，避免触发后被判未知而跳过）
  '17 0 * * *': 'opinion',
  '13 10 * * 1-5': 'data',
  '13 10 * * 2-6': 'data',
};

function decideMode(cronExpr) {
  const expr = String(cronExpr || '').trim();
  if (CRON_MODES[expr]) return CRON_MODES[expr];
  // 兜底：按「小时+分钟」识别，避免 Cloudflare 回传大小写/写法差异导致漏跑
  const parts = expr.split(/\s+/);
  if (parts.length === 5 && parts[0] === '13' && parts[1] === '10') return 'data';
  // 分钟在前、小时在后：0 1 = UTC 01:00 = 京 09:00；0 3 = UTC 03:00 = 京 11:00
  if (parts.length === 5 && parts[0] === '0' && (parts[1] === '1' || parts[1] === '3')) return 'opinion';
  if (parts.length === 5 && parts[0] === '17' && parts[1] === '0') return 'opinion';
  return null;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function dispatchOnce(mode, token) {
  const body = {
    ref: 'main',
    inputs: { mode },
  };

  const resp = await fetch(DISPATCH_URL, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'application/vnd.github+json',
      'Content-Type': 'application/json',
      'User-Agent': 'wb-futures-cron',
      'X-GitHub-Api-Version': '2022-11-28',
    },
    body: JSON.stringify(body),
  });

  const text = resp.ok ? '' : await resp.text();
  return { status: resp.status, ok: resp.ok, text };
}

// GitHub API 偶发 5xx / 429 时重试；4xx 参数或鉴权错误不重试。
async function dispatchWithRetry(mode, token) {
  let last = null;
  for (let i = 0; i < 3; i += 1) {
    last = await dispatchOnce(mode, token);
    if (last.ok) return last;
    if (last.status < 500 && last.status !== 429) break;
    if (i < 2) await sleep(2000 * (i + 1));
  }
  return last;
}

async function runScheduled(controller, env) {
  const token = env.GH_TOKEN;
  if (!token) {
    console.error('GH_TOKEN 未配置');
    return;
  }

  const cronExpr = controller.cron || '';
  const mode = decideMode(cronExpr);
  if (!mode) {
    console.log(`未知 cron [${cronExpr}] @ ${new Date().toISOString()}，跳过`);
    return;
  }

  console.log(`cron [${cronExpr}] -> ${mode} @ ${new Date().toISOString()}`);
  try {
    const r = await dispatchWithRetry(mode, token);
    console.log(`dispatch ${mode}: ${r.status} ${r.ok ? 'OK' : r.text.slice(0, 300)}`);
  } catch (e) {
    console.error(`dispatch ${mode} 失败: ${e && e.message ? e.message : e}`);
  }
}

function jsonResponse(obj, status) {
  return new Response(JSON.stringify(obj, null, 2), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
}

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(runScheduled(controller, env));
  },

  // 手动验证入口：需要 Header X-Trigger-Token: <TRIGGER_SECRET>
  // 用法：/?mode=opinion  或  /?mode=data  或  /?mode=both
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === '/health') {
      return jsonResponse({
        ok: true,
        has_github_token: Boolean(env.GH_TOKEN),
        has_trigger_secret: Boolean(env.TRIGGER_SECRET),
      }, 200);
    }

    const expected = env.TRIGGER_SECRET;
    if (!expected || request.headers.get('X-Trigger-Token') !== expected) {
      return jsonResponse({ ok: false, error: 'unauthorized' }, 401);
    }

    const mode = url.searchParams.get('mode');
    if (!mode || !['opinion', 'data', 'both'].includes(mode)) {
      return jsonResponse({ ok: false, error: 'mode must be opinion|data|both' }, 400);
    }

    const token = env.GH_TOKEN;
    if (!token) {
      return jsonResponse({ ok: false, error: 'GH_TOKEN not set' }, 500);
    }

    const r = await dispatchWithRetry(mode, token);
    return jsonResponse({
      ok: r.ok,
      mode,
      status: r.status,
      detail: r.ok ? 'workflow_dispatch accepted' : r.text.slice(0, 300),
    }, r.ok ? 200 : 502);
  },
};
