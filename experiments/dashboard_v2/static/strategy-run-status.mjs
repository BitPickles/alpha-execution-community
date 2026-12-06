import {esc} from "./ui.mjs";

const indicators = new Set(["running","checking","paused","stopped","attention","unknown"]);
const intents = new Set(["RUN","PAUSED","STOPPED","UNKNOWN"]);
const stored = {DRAFT:"草稿",SUBMITTING:"正在提交",PENDING:"正在核对开启回执",BLOCKED:"开启受阻"};
const defaultLabels = {running:"运行中",checking:"正在核对",paused:"已暂停",stopped:"已停止",attention:"需要你处理",unknown:"当前状态待核对"};
const unbound = {UNBOUND:"本机执行服务尚未绑定已开启的策略",OTHER_STRATEGY:"本机当前绑定另一份策略"};
const unknown = {indicator:"unknown",intent:"UNKNOWN",label:defaultLabels.unknown,progress:null};

export function strategyRunState(item, {now=Date.now(),online=globalThis.navigator?.onLine!==false,readError=null}={}) {
  if (item.archivedAt!=null) return {...unknown,indicator:"stopped",label:"已归档"};
  if (Object.hasOwn(stored,item.status)) return {...unknown,indicator:item.status==="BLOCKED"?"attention":"stopped",label:stored[item.status]};
  const execution=item.execution, progress=execution?.progress;
  if (!online || readError==="offline") return {...unknown,label:"工作台连接中断",detail:"策略状态待核对，连接恢复后自动更新。"};
  if (readError==="denied") return {...unknown,label:"无法读取策略状态",detail:"当前工作台没有这份策略的读取权限。"};
  if (readError==="missing") return {...unknown,detail:"这份策略的记录已变化，正在重新读取。"};
  const expired={...unknown,detail:readError ? "暂未收到工作台响应，正在重连。" : "尚未收到有效的最新执行状态，正在重新读取。"};
  if (item.status!=="ACTIVE" || !Number.isSafeInteger(execution?.observedAtMs) ||
      !Number.isSafeInteger(execution.validUntilMs) || execution.observedAtMs<=0 ||
      now<execution.observedAtMs ||
      execution.strategyId!=null && execution.strategyId!==item.id ||
      execution.strategyRevision!=null && execution.strategyRevision!==item.revision) {
    return expired;
  }
  if (now>=execution.validUntilMs) {
    const activity=progress?.activity;
    if (progress?.strategyId===item.id && progress.strategyRevision===item.revision &&
        progress.intent==="RUN" && (activity?.indicator==="running" && progress.indicator==="running" ||
          activity?.indicator==="checking" && ["checking","attention"].includes(progress.indicator)) &&
        Number.isSafeInteger(activity?.observedAtMs) && 0<activity.observedAtMs && activity.observedAtMs<=now &&
        Number.isSafeInteger(activity.validUntilMs) && now<activity.validUntilMs) {
      return {indicator:activity.indicator,intent:"RUN",label:activity.label,displayLabel:activity.displayLabel,detail:activity.summary,
              stage:activity.stage,progress:null,validUntilMs:activity.validUntilMs};
    }
    return expired;
  }
  if (!progress && Object.hasOwn(unbound,execution.state)) {
    return {...unknown,label:execution.displayLabel || unbound[execution.state],validUntilMs:execution.validUntilMs};
  }
  if (!progress || progress.strategyId!==item.id || progress.strategyRevision!==item.revision) {
    return {...unknown,detail:execution.state==="UNKNOWN" ? execution.displayReason : null};
  }
  const indicator=indicators.has(progress.indicator) ? progress.indicator : "unknown";
  const intent=intents.has(progress.intent) ? progress.intent : "UNKNOWN";
  const label=(indicators.has(progress.indicator) && progress.label) || defaultLabels[indicator];
  const stoppedEntry=!execution.lifecycle && Boolean(progress.group?.group) && (intent==="PAUSED" || intent==="STOPPED") &&
    !["PAUSED","STOPPED","COMPLETED"].includes(progress.stage);
  const displayLabel=indicator==="unknown" ? label : (progress.displayLabel || (indicator==="running" ? "运行中 · "+label : label));
  const reason=indicator!=="running" && progress.summary!==label ? progress.summary : "";
  return {indicator,intent,label,displayLabel,detail:progress.entryNote || (stoppedEntry && !label.includes("新开仓") ? "已暂停新开仓" : reason || ""),
          progress,validUntilMs:execution.validUntilMs};
}

export const strategyRunOrbit='<i class="strategy-run-orbit" aria-hidden="true"></i>';
export function strategyRunStatus(state) {
  return `<span class="strategy-run-status" data-run-indicator="${state.indicator}" data-run-intent="${state.intent}">${strategyRunOrbit}<span class="strategy-run-copy"><strong>${esc(state.displayLabel ?? state.label)}</strong>${state.detail ? `<small>${esc(state.detail)}</small>` : ""}</span></span>`;
}

// Renew partway through the shortest remaining observation, including time already
// spent getting it to the browser. Rendering and owner controls keep the actual expiry.
export function nextRunRead(items,now=Date.now()) {
  const active=(items ?? []).filter(item=>item.status==="ACTIVE" && item.archivedAt==null);
  if (!active.length) return 5000;
  let delay=2000;
  for (const item of active) {
    const deadline=item.execution?.validUntilMs;
    const remaining=Number.isSafeInteger(deadline) ? deadline-now : 0;
    delay=Math.min(delay,remaining>0 ? Math.max(350,Math.floor(remaining/2)) : 1000);
  }
  return delay;
}

export function runReadError(error) {
  if ([401,403].includes(error?.httpStatus)) return "denied";
  return error?.httpStatus===404 ? "missing" : "retrying";
}

export function nextRunExpiry(items, callback) {
  const now=Date.now();
  const deadlines=(items ?? []).map(item=>strategyRunState(item,{now}).validUntilMs).filter(Number.isSafeInteger);
  return deadlines.length ? setTimeout(callback,Math.min(2147483647,Math.min(...deadlines)-now+1)) : null;
}
