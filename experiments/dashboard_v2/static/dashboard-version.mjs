export const dashboardVersion = "1.3.19";

export function pageVersionLabel(revision) {
  const version = "v" + dashboardVersion;
  return /^[a-f0-9]{40}$/.test(revision ?? "") ? version + " · " + revision.slice(0,8) : version;
}
