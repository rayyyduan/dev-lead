/**
 * Domain Service — Orchestrates decision scanning, scope resolution,
 * snooze filtering, persistent pending-ack reconciliation, and sorting.
 */

import { isValidInstanceName, scanDevLeadHome } from './parser.mjs';
import { reconcileInstanceHealth } from './watchdog.mjs';
import { readRecentAuditEvents } from '../infra/audit-log.mjs';
import {
  loadSnoozeMap,
  readInstanceOwnerMeta,
  readInstanceSummaryList,
  readScratchBoundInstance,
  reconcilePendingAckMap,
} from '../infra/fs-store.mjs';

function enrichScannedInstancesWithOwnerMeta(devLeadHome, scanned) {
  return scanned.map((inst) => {
    const ownerMeta = readInstanceOwnerMeta(devLeadHome, inst.name);
    const owner = ownerMeta.conversationId || inst.owner || '';
    const harness = ownerMeta.harness || 'antigravity';
    return {
      ...inst,
      owner,
      harness,
    };
  });
}

export function resolveCurrentLead(instances, conversationId, readScratch = readScratchBoundInstance) {
  if (!conversationId) return { name: null, source: null };
  const byOwner = instances.find((inst) => inst.owner === conversationId);
  if (byOwner) return { name: byOwner.name, source: 'owner' };
  const scratchName = readScratch(conversationId);
  if (scratchName && instances.some((inst) => inst.name === scratchName)) {
    return { name: scratchName, source: 'scratch' };
  }
  return { name: null, source: null };
}

function sortDecisionsOldestFirst(list) {
  return list.sort((a, b) => {
    if (a.sinceMs !== b.sinceMs) return a.sinceMs - b.sinceMs;
    if (a.leadName !== b.leadName) return a.leadName.localeCompare(b.leadName);
    return a.decisionId.localeCompare(b.decisionId);
  });
}

function resolveScope({ currentLead, scopeParam, leadParam }) {
  let scope = 'all';
  if (scopeParam === 'current' || scopeParam === 'all') {
    scope = scopeParam;
  } else if (leadParam && isValidInstanceName(leadParam)) {
    scope = 'lead';
  } else if (currentLead) {
    scope = 'current';
  }

  let activeLeadFilter = null;
  let matchesLead = () => true;
  if (leadParam && isValidInstanceName(leadParam)) {
    activeLeadFilter = leadParam;
    matchesLead = (leadName) => leadName === leadParam;
  } else if (scope === 'current') {
    activeLeadFilter = currentLead;
    matchesLead = (leadName) => Boolean(currentLead && leadName === currentLead);
  }

  return { scope, activeLeadFilter, matchesLead };
}

function collectLiveKeys(scanned) {
  const liveKeys = new Set();
  for (const inst of scanned) {
    for (const dec of inst.parsed.decisions) {
      liveKeys.add(dec.key);
    }
  }
  return liveKeys;
}

function reconcileInstance(inst, nowMs) {
  const overview = inst.parsed.overview || { workspace: '', monitors: [], inProgress: [] };
  const pendingDecisionIds = inst.parsed.decisions.map((d) => d.decisionId);
  return reconcileInstanceHealth({
    leadName: inst.name,
    instDir: inst.dir,
    stateMtimeMs: inst.stateMtimeMs,
    inProgress: overview.inProgress,
    summaryFiles: overview.inProgress.length > 0 ? undefined : [],
    pendingDecisionIds,
    nowMs,
  });
}

function countInstanceDecisionBuckets(inst, snoozeMap, pendingAckMap, nowMs) {
  let pendingCount = 0;
  let snoozedCount = 0;
  let inFlightCount = 0;
  let oldestSinceMs = null;
  const enrichedDecisions = [];
  const instHarness = inst.harness || 'antigravity';

  for (const dec of inst.parsed.decisions) {
    const snoozeEntry = snoozeMap[dec.key] || null;
    const isSnoozed = Boolean(snoozeEntry && snoozeEntry.untilMs > nowMs);
    const ackEntry = pendingAckMap[dec.key] || null;
    const isInFlight = Boolean(ackEntry && ackEntry.expiresAtMs > nowMs);

    enrichedDecisions.push({
      ...dec,
      owner: inst.owner || dec.owner || '',
      harness: instHarness,
      snoozedUntilMs: isSnoozed ? snoozeEntry.untilMs : null,
      pendingAck: isInFlight
        ? {
            sentAtMs: ackEntry.sentAtMs,
            expiresAtMs: ackEntry.expiresAtMs,
            delivery: ackEntry.delivery || '',
            selectedOption: ackEntry.selectedOption || '',
            note: ackEntry.note || '',
          }
        : null,
    });

    if (isInFlight) {
      inFlightCount += 1;
    } else if (isSnoozed) {
      snoozedCount += 1;
    } else {
      pendingCount += 1;
      if (oldestSinceMs === null || dec.sinceMs < oldestSinceMs) {
        oldestSinceMs = dec.sinceMs;
      }
    }
  }

  return { pendingCount, snoozedCount, inFlightCount, oldestSinceMs, enrichedDecisions };
}

export function buildDecisionsResponse(
  devLeadHome,
  { conversationId, scopeParam, leadParam, includeSnoozed = false, includeInFlight = false, panelUrl = '', nowMs = Date.now() },
) {
  const scanned = enrichScannedInstancesWithOwnerMeta(devLeadHome, scanDevLeadHome(devLeadHome, { nowMs }));
  const { name: currentLead, source: matchSource } = resolveCurrentLead(scanned, conversationId);
  const snoozeMap = loadSnoozeMap(devLeadHome, nowMs);
  const pendingAckMap = reconcilePendingAckMap(devLeadHome, collectLiveKeys(scanned), nowMs);
  const { scope, activeLeadFilter, matchesLead } = resolveScope({ currentLead, scopeParam, leadParam });

  const allDecisions = [];
  const instancesMeta = [];

  for (const inst of scanned) {
    const counts = countInstanceDecisionBuckets(inst, snoozeMap, pendingAckMap, nowMs);
    allDecisions.push(...counts.enrichedDecisions);

    const overview = inst.parsed.overview || { workspace: '', monitors: [], inProgress: [] };
    const healthRes = reconcileInstance(inst, nowMs);
    const alertCount = healthRes.readyToCollectCount + healthRes.stalledCount;

    instancesMeta.push({
      name: inst.name,
      owner: inst.owner,
      harness: inst.harness,
      header: inst.header,
      updatedAt: inst.updatedAt,
      scope: inst.scope || '',
      role: inst.role || 'lead',
      isCurrent: Boolean(currentLead && inst.name === currentLead),
      pendingCount: counts.pendingCount,
      snoozedCount: counts.snoozedCount,
      inFlightCount: counts.inFlightCount,
      oldestSinceMs: counts.oldestSinceMs,
      inProgressCount: overview.inProgress.length,
      monitorCount: overview.monitors.length,
      alertCount,
    });
  }

  // Filter by scope
  const scopedDecisions = allDecisions.filter((d) => matchesLead(d.leadName));
  const totalInProgressAll = instancesMeta.reduce((sum, inst) => sum + inst.inProgressCount, 0);
  const totalInProgress = instancesMeta
    .filter((inst) => matchesLead(inst.name))
    .reduce((sum, inst) => sum + inst.inProgressCount, 0);
  const totalAlertsAll = instancesMeta.reduce((sum, inst) => sum + inst.alertCount, 0);
  const totalAlerts = instancesMeta
    .filter((inst) => matchesLead(inst.name))
    .reduce((sum, inst) => sum + inst.alertCount, 0);

  const activeInScope = [];
  const snoozedInScope = [];
  const inFlightInScope = [];

  for (const dec of scopedDecisions) {
    if (dec.pendingAck) {
      inFlightInScope.push(dec);
    } else if (dec.snoozedUntilMs && dec.snoozedUntilMs > nowMs) {
      snoozedInScope.push(dec);
    } else {
      activeInScope.push(dec);
    }
  }

  sortDecisionsOldestFirst(activeInScope);
  snoozedInScope.sort((a, b) => (a.snoozedUntilMs || 0) - (b.snoozedUntilMs || 0));
  inFlightInScope.sort((a, b) => (a.pendingAck?.sentAtMs || 0) - (b.pendingAck?.sentAtMs || 0));

  const visiblePool = [...activeInScope];
  if (includeSnoozed) visiblePool.push(...snoozedInScope);
  if (includeInFlight) visiblePool.push(...inFlightInScope);
  const visibleDecisions = includeSnoozed || includeInFlight ? sortDecisionsOldestFirst(visiblePool) : activeInScope;

  const isActionable = (d) => !d.pendingAck && !(d.snoozedUntilMs && d.snoozedUntilMs > nowMs);
  const totalPendingAll = allDecisions.filter(isActionable).length;
  const otherInstancesPendingCount =
    (scope === 'current' || scope === 'lead') && activeLeadFilter
      ? allDecisions.filter((d) => d.leadName !== activeLeadFilter && isActionable(d)).length
      : 0;

  return {
    ok: true,
    nowMs,
    conversationId: conversationId || null,
    currentLead,
    matchSource,
    scope,
    activeLeadFilter,
    panelUrl: panelUrl || null,
    instances: instancesMeta,
    decisions: visibleDecisions,
    snoozedCount: snoozedInScope.length,
    snoozedItems: snoozedInScope.map((d) => ({
      key: d.key,
      leadName: d.leadName,
      decisionId: d.decisionId,
      title: d.title,
      harness: d.harness,
      sinceMs: d.sinceMs,
      untilMs: d.snoozedUntilMs,
    })),
    nextSnoozeUntilMs: snoozedInScope.length > 0 ? snoozedInScope[0].snoozedUntilMs : null,
    inFlightCount: inFlightInScope.length,
    inFlightItems: inFlightInScope.map((d) => ({
      key: d.key,
      leadName: d.leadName,
      decisionId: d.decisionId,
      title: d.title,
      owner: d.owner,
      harness: d.harness,
      delivery: d.pendingAck.delivery || '',
      sentAtMs: d.pendingAck.sentAtMs,
      expiresAtMs: d.pendingAck.expiresAtMs,
      selectedOption: d.pendingAck.selectedOption,
      note: d.pendingAck.note,
    })),
    totalPendingAll,
    otherInstancesPendingCount,
    totalInProgress,
    totalInProgressAll,
    totalAlerts,
    totalAlertsAll,
  };
}

export function buildOverviewResponse(
  devLeadHome,
  { conversationId, scopeParam, leadParam, nowMs = Date.now() } = {},
) {
  const scanned = enrichScannedInstancesWithOwnerMeta(devLeadHome, scanDevLeadHome(devLeadHome, { nowMs }));
  const { name: currentLead, source: matchSource } = resolveCurrentLead(scanned, conversationId);
  const snoozeMap = loadSnoozeMap(devLeadHome, nowMs);
  const pendingAckMap = reconcilePendingAckMap(devLeadHome, collectLiveKeys(scanned), nowMs);
  const { scope, activeLeadFilter, matchesLead } = resolveScope({ currentLead, scopeParam, leadParam });

  let totalInProgress = 0;
  let totalInProgressAll = 0;
  let totalMonitors = 0;
  let totalMonitorsAll = 0;
  let totalAlerts = 0;
  let totalAlertsAll = 0;
  const scopedInstances = [];

  for (const inst of scanned) {
    const overview = inst.parsed.overview || { workspace: '', monitors: [], inProgress: [] };
    const inProgressCount = overview.inProgress.length;
    const monitorCount = overview.monitors.length;
    const healthRes = reconcileInstance(inst, nowMs);
    const alertCount = healthRes.readyToCollectCount + healthRes.stalledCount;

    totalInProgressAll += inProgressCount;
    totalMonitorsAll += monitorCount;
    totalAlertsAll += alertCount;

    if (!matchesLead(inst.name)) continue;

    totalInProgress += inProgressCount;
    totalMonitors += monitorCount;
    totalAlerts += alertCount;

    const counts = countInstanceDecisionBuckets(inst, snoozeMap, pendingAckMap, nowMs);
    scopedInstances.push({
      name: inst.name,
      owner: inst.owner,
      harness: inst.harness,
      header: inst.header,
      updatedAt: inst.updatedAt,
      scope: inst.scope || '',
      role: inst.role || 'lead',
      stateMtimeMs: inst.stateMtimeMs,
      isCurrent: Boolean(currentLead && inst.name === currentLead),
      pendingCount: counts.pendingCount,
      inFlightCount: counts.inFlightCount,
      snoozedCount: counts.snoozedCount,
      workspace: overview.workspace,
      monitors: overview.monitors,
      inProgress: healthRes.tasks,
      recentSummaries: readInstanceSummaryList(devLeadHome, inst.name, 4),
      health: {
        readyToCollectCount: healthRes.readyToCollectCount,
        stalledCount: healthRes.stalledCount,
        blockedCount: healthRes.blockedCount,
        nextReadyCount: healthRes.nextReadyCount,
        activeCount: healthRes.activeCount,
        needsAttention: healthRes.needsAttention,
        alerts: healthRes.alerts,
      },
      recentEvents: readRecentAuditEvents(devLeadHome, inst.name, { limit: 6 }),
    });
  }

  scopedInstances.sort((a, b) => {
    if (a.isCurrent !== b.isCurrent) return a.isCurrent ? -1 : 1;
    return a.name.localeCompare(b.name);
  });

  return {
    ok: true,
    nowMs,
    conversationId: conversationId || null,
    currentLead,
    matchSource,
    scope,
    activeLeadFilter,
    instances: scopedInstances,
    totalInProgress,
    totalInProgressAll,
    totalMonitors,
    totalMonitorsAll,
    totalAlerts,
    totalAlertsAll,
  };
}

export function loadDevLeadState(devLeadHome, conversationId, requestedInstance) {
  const scanned = enrichScannedInstancesWithOwnerMeta(devLeadHome, scanDevLeadHome(devLeadHome));
  const instances = scanned.map((inst) => ({
    name: inst.name,
    owner: inst.owner,
    harness: inst.harness,
    header: inst.header,
    updatedAt: inst.updatedAt,
    scope: inst.scope || '',
    role: inst.role || 'lead',
    pendingCount: inst.parsed.pendingDecisions.length,
    isBound: Boolean(conversationId && inst.owner === conversationId),
    _inst: inst,
  }));

  let matched = null;
  let matchSource = null;

  if (requestedInstance && isValidInstanceName(requestedInstance)) {
    matched = instances.find((item) => item.name === requestedInstance) || null;
    if (matched) matchSource = 'explicit';
  }
  if (!matched && conversationId) {
    matched = instances.find((item) => item.owner === conversationId) || null;
    if (matched) matchSource = 'owner';
  }
  if (!matched && conversationId) {
    const scratchName = readScratchBoundInstance(conversationId);
    if (scratchName) {
      matched = instances.find((item) => item.name === scratchName) || null;
      if (matched) matchSource = 'scratch';
    }
  }

  const publicInstances = instances.map(({ _inst, ...rest }) => rest);
  const state = matched
    ? {
        name: matched.name,
        owner: matched.owner,
        harness: matched.harness,
        header: matched.header,
        updatedAt: matched.updatedAt,
        scope: matched.scope,
        role: matched.role,
        raw: matched._inst.raw,
        sections: matched._inst.parsed.sections,
        pendingDecisions: matched._inst.parsed.pendingDecisions,
        decisions: matched._inst.parsed.decisions.map((d) => ({
          ...d,
          owner: matched.owner || d.owner || '',
          harness: matched.harness,
        })),
        recentSummaries: readInstanceSummaryList(devLeadHome, matched.name),
      }
    : null;

  return {
    ok: true,
    conversationId: conversationId || null,
    devLeadHome,
    matchedInstance: matched ? matched.name : null,
    matchSource,
    instances: publicInstances,
    state,
  };
}
