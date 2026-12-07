/**
 * Cloudflare Worker - 币安跟单交易记录定时触发器
 *
 * 作用：每 15 分钟调用 GitHub Actions 的 workflow_dispatch 接口，
 *       让云端一次性抓取全部交易员并汇总推送微信。
 *
 * 为什么用 Cloudflare Workers：
 *   - Cron Triggers 是平台原生定时器，不依赖第三方轮询服务
 *   - 海外节点直连 api.github.com，没有国内到 GitHub 的网络波动
 *   - 免费额度（每天 10 万次请求）远超本项目每天 96 次的需求
 *
 * 配置方式：
 *   - token 通过 `wrangler secret put TW_GITHUB_TOKEN` 设置，绝不写进代码
 *   - 交易员列表每轮从 GitHub 仓库的 cloud_traders.json 实时读取，
 *     本地 exe 增删改后自动写回该文件，下一轮即生效，无需改代码或重部署
 */

// GitHub 仓库与文件路径：唯一数据源，本地 exe 与 Worker 都读写它
const TRADERS_URL =
  "https://raw.githubusercontent.com/davie-boop/binance-trader-watch/main/cloud_traders.json";

// 云端抓取开关：enabled=false 时整轮跳过，不触发 Actions、不消耗 Kopyon 额度
const CONTROL_URL =
  "https://raw.githubusercontent.com/davie-boop/binance-trader-watch/main/cloud_fetch_control.json";

// GitHub Actions 触发接口（成功时返回 204）
const DISPATCH_URL =
  "https://api.github.com/repos/davie-boop/binance-trader-watch/actions/workflows/fetch.yml/dispatches";

// 兜底列表：仅在云端文件读取失败时使用，避免一次网络抖动导致整轮漏抓
const FALLBACK_TRADER_IDS = [
  "5075281354358777856",
  "5261429206216458753",
].join(",");

const FALLBACK_TRADER_LABELS = {
  "5075281354358777856": "熬鹰资本",
  "5261429206216458753": "爽翻翻",
};

/**
 * 从 GitHub 实时读取交易员列表。
 *
 * 加 `?t=Date.now()` 绕过 CDN 缓存——本地刚改完必须立刻生效，
 * 否则 raw.githubusercontent.com 的缓存会让新列表延迟数分钟才可见。
 *
 * @returns {Promise<{ids: string, labels: object, source: string}>} 列表与来源标记
 */
async function fetchTraders() {
  try {
    const resp = await fetch(`${TRADERS_URL}?t=${Date.now()}`, {
      headers: { "User-Agent": "binance-trader-watch-cf-worker/1.0" },
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const traders = Array.isArray(data.traders) ? data.traders : [];
    if (!traders.length) throw new Error("云端列表为空");

    const ids = traders.map((t) => String(t.id || "").trim()).filter(Boolean);
    if (!ids.length) throw new Error("云端列表无有效 ID");
    const labels = {};
    for (const t of traders) {
      const id = String(t.id || "").trim();
      if (id) labels[id] = String(t.name || id);
    }
    return { ids: ids.join(","), labels, source: "github" };
  } catch (err) {
    console.error("读取云端交易员列表失败，使用兜底列表：", err);
    return {
      ids: FALLBACK_TRADER_IDS,
      labels: FALLBACK_TRADER_LABELS,
      source: "fallback",
    };
  }
}

/**
 * 读取云端抓取开关。读取失败时默认继续抓取（避免网络抖动导致永久停摆）。
 *
 * @returns {Promise<boolean>} true=允许抓取
 */
async function isFetchEnabled() {
  try {
    const resp = await fetch(`${CONTROL_URL}?t=${Date.now()}`, {
      headers: { "User-Agent": "binance-trader-watch-cf-worker/1.0" },
    });
    if (!resp.ok) return true;
    const data = await resp.json();
    return data.enabled !== false;
  } catch (err) {
    console.error("读取抓取开关失败，按开启处理：", err);
    return true;
  }
}

/**
 * 触发一次云端抓取。
 *
 * @param {object} env Worker 环境变量（含 secret）
 * @returns {Promise<object>} 触发结果，便于日志与手动测试查看
 */
async function dispatch(env) {
  // 暂停检查放在最前面：连 token 校验都不做，完全无副作用
  if (!(await isFetchEnabled())) {
    console.log("云端抓取已暂停，本轮跳过");
    return { ok: true, paused: true, status: 0, trader_count: 0, source: "paused" };
  }

  const token = env.TW_GITHUB_TOKEN;
  if (!token) {
    return { ok: false, status: 0, error: "未设置 TW_GITHUB_TOKEN，请执行 wrangler secret put TW_GITHUB_TOKEN" };
  }

  // secret 显式设置时优先（应急覆盖）；否则每轮实时读 GitHub 唯一数据源
  let traderIds = (env.TRADER_IDS || "").trim();
  let traderLabels = null;
  let source = "secret";
  if (env.TRADER_LABELS) {
    try {
      traderLabels = JSON.parse(env.TRADER_LABELS);
    } catch (err) {
      console.error("TRADER_LABELS 不是合法 JSON，忽略：", err);
    }
  }
  if (!traderIds || !traderLabels) {
    const remote = await fetchTraders();
    traderIds = traderIds || remote.ids;
    traderLabels = traderLabels || remote.labels;
    source = remote.source;
  }
  console.log("本轮交易员来源：", source, "数量：", traderIds.split(",").length);

  const body = {
    ref: "main",
    inputs: {
      trader_ids: traderIds,
      trader_labels: JSON.stringify(traderLabels),
    },
  };

  const response = await fetch(DISPATCH_URL, {
    method: "POST",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
      "User-Agent": "binance-trader-watch-cf-worker/1.0",
    },
    body: JSON.stringify(body),
  });

  const text = await response.text();
  return {
    ok: response.status === 204,
    status: response.status,
    trader_count: traderIds.split(",").filter(Boolean).length,
    source,
    response: text.slice(0, 500),
    time: new Date().toISOString(),
  };
}

export default {
  /**
   * Cron Trigger 入口：由 wrangler.toml 的 crons 配置驱动。
   * 用 ctx.waitUntil 确保异步请求在 Worker 终止前完成。
   */
  async scheduled(controller, env, ctx) {
    console.log("Cron 触发时间：", controller.scheduledTime);
    ctx.waitUntil(
      dispatch(env).then((result) => {
        console.log("触发结果：", JSON.stringify(result));
      })
    );
  },

  /**
   * HTTP 入口：用于手动测试（浏览器访问 /trigger 即可触发一次）。
   * 正常运行时不会用到，仅方便验证 token 与网络是否通畅。
   */
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/trigger") {
      const result = await dispatch(env);
      return new Response(JSON.stringify(result, null, 2), {
        status: result.ok ? 200 : 502,
        headers: { "Content-Type": "application/json; charset=utf-8" },
      });
    }
    return new Response("OK - use /trigger to dispatch manually", {
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  },
};
