import { empty, esc, fmt, panel, time } from "./ui.mjs";
import { balanceBars } from "./visuals.mjs";

const directions = { "bitget->gate": "Bitget 买 → Gate 卖", "gate->bitget": "Gate 买 → Bitget 卖" };
const phases = { market: "采样", candidate: "候选", recheck: "复核", pre_intent: "意图前", sign: "签名前", entry: "执行入口" };
const reasons = {
  PAIR_UNSYNCHRONIZED: "两地行情不同步", BITGET_SNAPSHOT_TOO_OLD: "Bitget 快照过期",
  GATE_SYNCING: "Gate 盘口同步中", GATE_SEQUENCE_GAP: "Gate 序号缺口",
  DEPTH_INSUFFICIENT: "深度不足", INVENTORY_INSUFFICIENT: "库存不足",
  USDT_INSUFFICIENT: "账户 USDT 不足", QUOTE_POOL_LIMIT: "资金池额度不足",
  TOTAL_CAPITAL_LIMIT: "总资金超限", PRODUCTION_EXPOSURE_LIMIT: "敞口超限",
  ROUND_LOSS_LIMIT: "单轮损失超限", DAILY_LOSS_LIMIT: "单日损失超限",
  PRODUCTION_COOLDOWN_ACTIVE: "轮次冷却中", DYNAMIC_BP_NOT_MET: "净 BP 未过门槛",
  PRODUCTION_WRITE_DISABLED: "生产写入关闭", PRODUCTION_REALIZED_LOSS_PAUSE: "亏损暂停复核",
  MINIMUM_TRADE_NOT_MET: "未达到最小订单规格", LIMIT_PRICE_CHANGED: "可成交价格超出限价",
};

function row(name, data, readOnly) {
  const { counts, native, latest } = data;
  const stages = [
    ["候选机会", counts.candidate ?? 0], ["达到动态 BP", counts.aboveBp ?? 0],
    ["通过风控", readOnly ? null : counts.riskPassed ?? 0],
    ["进入签名前复核", readOnly ? null : counts.beforeSign ?? 0],
    ["生成交易意图", native?.intent], ["尝试派单", native?.attempt],
    ["交易所确认", native?.confirmed], ["至少一腿成交", native?.filled], ["完成配平", native?.paired],
  ];
  const blocks = Object.entries(data.rejections).sort((a, b) => b[1] - a[1]).slice(0, 6).map(([key, count]) => {
    const [phase, code] = key.split(":");
    return { label: `${phases[phase] ?? phase} · ${reasons[code] ?? code}`, value: count, tone: "loss" };
  });
  return `<section><h3>${esc(directions[name])}</h3>
    <p class="data-meta">有效行情 ${fmt(counts.marketValid ?? 0, "轮")} · 跳过行情 ${fmt(counts.marketSkipped ?? 0, "轮")}
      · 深度不足 ${fmt(counts.depthSkipped ?? 0, "轮")}</p>
    <p class="data-meta">最近评估 ${esc(time(latest?.atMs))} · 净价差 ${fmt(latest?.terms?.netBp, "BP", 2)}
      · 动态门槛 ${fmt(latest?.terms?.thresholdBp, "BP", 2)} · 拟成交 ${fmt(latest?.terms?.quantity)}</p>
    ${balanceBars(stages.map(([label, value]) => ({ label, value })), "轮", "机会和订单各阶段")}
    ${blocks.length ? '<h4>主要拦截原因</h4>' + balanceBars(blocks, "次", "主要拦截原因") : ""}
  </section>`;
}

function windowView(data) {
  const readOnly = data.source === "READ_ONLY";
  return `<p class="data-meta">${readOnly ? "只读账户估算 · 执行阶段未评估" : "正式执行链路 · 订单来自原生账本"}
    · ${esc(time(data.sinceAtMs))} 至 ${esc(time(data.lastAtMs))}（北京时间）
    · 版本 ${esc(data.revision?.slice(0, 12))}</p>
    <div class="monitor-lower">${Object.entries(data.directions).filter(([key]) => Object.hasOwn(directions, key))
      .map(([key, value]) => row(key, value, readOnly)).join("")}</div>`;
}

export function opportunityFunnel(data) {
  return panel("交易机会漏斗", data ? windowView(data) +
    (data.previousExecution ? '<h3>本版本的执行历史</h3>' + windowView(data.previousExecution) : "") +
    '<p class="data-meta">行情按采样轮计。连续相同经济条件的候选按一次计。订单阶段按原生交易轮次计。</p>' :
    empty("机会统计暂无记录", "从支持漏斗的版本开始记录，早期机会无法追溯。"),
  { className: "m4-market-sampling", eyebrow: "双向 · 扣费净 BP" });
}
