/**
 * One presentation contract for the fixture and the read-only replay projection.
 * @typedef {'FIXTURE'|'REPLAY'} SourceMode
 * @typedef {{id:string, version:number, status:string, severity:string, source:string,
 *   instanceId:string|null, groupId:string|null, orderId:string|null, firstAt:string, lastAt?:string,
 *   resolutionEventId:string|null, requiresAck:boolean}} Incident
 * @typedef {{id:string, type:string, at:string, source:string, instanceId:string|null, groupId:string|null,
 *   orderId:string|null, details?:{reconciled?:boolean, orderIds?:string[]}}} TimelineEvent
 */
export const scenarios = Object.freeze({
  unpaired: "双腿未配平与撤单未知", normal: "正常巡视", recovered: "重启后对账恢复",
  missing: "部分数据缺失", stale: "行情与账户快照过期", many: "35 个以上实例", empty: "空工作区", error: "本机接口不可用",
});

export function routeFor(hash) {
  try {
    const [name = "overview", id = null, tab = null, listQuery, version] = hash.replace(/^#/, "").split("/").map(decodeURIComponent);
    return { name: !name || name === "monitor" ? "overview" : name, id, tab,
      ...(name === "account-detail" && tab === "credential" && /^ak-[a-f0-9]{32}$/.test(listQuery ?? "") ? {credentialId:listQuery} : {}),
      ...(name === "live-strategies" && tab === "edit" && listQuery === "risk" ? {editSection:"risk"} : {}),
      ...(name==="live-strategies" && id==="new" && tab==="watch" && /^m-[a-f0-9]{32}$/.test(listQuery??"") &&
        /^[1-9][0-9]{0,14}$/.test(version??"") ? {monitorOrigin:{kind:"MONITOR",id:listQuery,version:Number(version)}} : {}),
      ...((name === "opportunity-detail" || name === "trade-position" && tab === "close") && listQuery ? { listQuery } : {}) };
  } catch {
    return { name: "unavailable", id: null, tab: null };
  }
}

/** @param {Incident} incident @param {TimelineEvent[]} events */
export function isResolved(incident, events) {
  if (incident.status !== "RESOLVED" || !incident.resolutionEventId) return false;
  const proof = events.find(event => event.id === incident.resolutionEventId);
  return Boolean(proof && ["RECOVERY_RECONCILED", "RISK_CLEARED"].includes(proof.type)
    && typeof proof.source === "string" && proof.source.trim()
    && proof.details?.reconciled === true
    && Date.parse(proof.at) >= Date.parse(incident.firstAt)
    && Date.parse(proof.at) >= Date.parse(incident.lastAt ?? incident.firstAt)
    && ["instanceId", "groupId"].every(key => !incident[key] || incident[key] === proof[key])
    && (!incident.orderId || incident.orderId === proof.orderId
      || (Array.isArray(proof.details.orderIds) && proof.details.orderIds.includes(incident.orderId))));
}

function keyed(rows, field) {
  if (!Array.isArray(rows)) throw new Error("快照缺少 " + field + " 数据");
  const records = new Map();
  for (const row of rows) {
    if (!row || typeof row.id !== "string" || !row.id) throw new Error(field + " 数据缺少稳定标识");
    const previous = records.get(row.id);
    if (previous && JSON.stringify(previous) !== JSON.stringify(row)) throw new Error(field + " 出现冲突标识");
    records.set(row.id, row);
  }
  return Array.from(records.values());
}

export function normalizeSnapshot(raw, requestedMode) {
  if (!raw || raw.schemaVersion !== 1 || raw.mode !== requestedMode || raw.health?.liveEnabled !== false
      || raw.health.activeLimit !== 1 || raw.health.readiness !== "NOT READY" || typeof raw.source !== "string"
      || !raw.summary || typeof raw.summary !== "object") {
    throw new Error("离线模式、数据版本或安全边界无法核对");
  }
  const data = { ...raw };
  for (const field of ["strategies", "accounts", "incidents", "groups", "intents", "orders", "fills", "events"]) {
    data[field] = keyed(raw[field], field);
  }
  if (!Array.isArray(raw.definitions) || !raw.monitoringSchemas || typeof raw.monitoringSchemas !== "object") {
    throw new Error("缺少策略定义或监控描述");
  }
  data.incidents = data.incidents.map(row => ({ ...row, status: isResolved(row, data.events) ? "RESOLVED" : "OPEN" }));
  return data;
}

export const pendingIncidents = snapshot => snapshot.incidents.filter(row =>
  row.status === "OPEN" && (row.priority === "P2" || row.severity !== "INFO" || row.requiresAck));
export const ackKey = (mode, event) => mode + ":" + event.version + ":" + event.id;
