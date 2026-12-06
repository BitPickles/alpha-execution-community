export const sampleWindow = 10 * 60000;

export function browserStorage() {
  try { return globalThis.localStorage; } catch { return null; }
}

// An observation gets its own key so concurrent tabs can append independently.
export function visitStored({storage,scope},prefix,now,visit,{keepAnchor=false,anchorParts}={}) {
  const keys = Array.from({length:storage.length},(_,i) => storage.key(i)).filter(k => k?.startsWith(prefix));
  const anchors = new Map(), older = [];
  for (const key of keys) {
    const separator = key.indexOf(":",prefix.length);
    const at = Number(key.slice(prefix.length,separator));
    const owner = key.slice(separator+1).split("\0",1)[0];
    if (separator < 0 || !Number.isSafeInteger(at) || at <= now-(keepAnchor ? 86400000 : sampleWindow)) storage.removeItem(key);
    else if (at <= now-sampleWindow) {
      older.push(key);
      for (const part of anchorParts ? anchorParts(storage.getItem(key)) : [""]) {
        const id = owner+"\0"+part;
        if (!anchors.has(id) || at > anchors.get(id).at) anchors.set(id,{key,at,owner});
      }
    } else if (visit && at <= now && owner === scope) visit(key,at);
  }
  const kept = new Set([...anchors.values()].map(row=>row.key));
  for (const key of older) if (!kept.has(key)) storage.removeItem(key);
  if (visit) {
    for (const {key,at,owner} of anchors.values()) {
      if (owner === scope && kept.delete(key)) visit(key,at);
    }
  }
}
