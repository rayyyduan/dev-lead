/**
 * Linear-Style Overview Tree Model — Pure data helpers for building cross-instance
 * task forests, status/instance grouping, auto-expanding alert paths, filtering,
 * and keyboard row navigation. Zero DOM dependencies; directly unit-testable in Node.
 */

export const STATUS_GROUPS = Object.freeze([
  { key: 'needs_you', label: '待拍板', tone: 'amber', rank: 0 },
  { key: 'working', label: '进行中', tone: 'active', rank: 1 },
  { key: 'waiting', label: '等待中', tone: 'amber', rank: 2 },
  { key: 'planned', label: '待办', tone: 'muted', rank: 3 },
  { key: 'done', label: '已完成', tone: 'done', rank: 4 },
  { key: 'canceled', label: '已取消', tone: 'muted', rank: 5 },
]);

const STATUS_META_MAP = Object.freeze(
  Object.fromEntries(STATUS_GROUPS.map((g) => [g.key, g])),
);

export function resolveOverviewTaskState(task) {
  const raw = String(task?.state || task?.displayStatus || 'working').trim().toLowerCase();
  return Object.prototype.hasOwnProperty.call(STATUS_META_MAP, raw) ? raw : 'working';
}

export function getStatusMeta(stateKey) {
  return STATUS_META_MAP[stateKey] || STATUS_META_MAP.working;
}

export function hasTaskException(task) {
  const sig = task?.signals && typeof task.signals === 'object' ? task.signals : {};
  const runSt = String(sig.latestRunStatus || '').toLowerCase();
  const runHealth = String(sig.runHealth || task?.runHealth || '').toLowerCase();
  const consecErr = Number(sig.consecutiveErrors ?? task?.consecutiveErrors ?? 0);
  return Boolean(
    runSt === 'failed'
    || consecErr >= 2
    || sig.isStalled
    || task?.isStalled
    || runHealth === 'overdue'
    || runHealth === 'unreachable',
  );
}

export function formatChildProgress(childStats) {
  if (!childStats || Number(childStats.total || 0) <= 0) return null;
  const total = Number(childStats.total || 0);
  const done = Number(childStats.done || 0);
  const canceled = Number(childStats.canceled || 0);
  const effTotal = Math.max(0, total - canceled);
  if (effTotal === 0) return { done: 0, total: 0, pct: 100, label: '0/0 已取消', allDone: true };
  const pct = Math.min(100, Math.round((done / effTotal) * 100));
  return { done, total: effTotal, pct, label: `${done}/${effTotal}`, allDone: done >= effTotal };
}

export function buildSubtreeBubblePills(task) {
  const alerts = task?.subtreeAlerts;
  const pills = [];
  if (alerts && typeof alerts === 'object') {
    const needsYou = Number(alerts.needsYou || 0);
    const exc = Number(alerts.failed || 0) + Number(alerts.stalled || 0);
    const ready = Number(alerts.readyToCollect || 0);
    if (needsYou > 0) {
      pills.push({
        kind: 'needs_you',
        tone: 'amber',
        label: `⚡ ${needsYou} 待拍板`,
        targetTaskId: alerts.deepestNeedsYouTaskId || alerts.deepestAlertTaskId || '',
      });
    }
    if (exc > 0) {
      pills.push({
        kind: 'exception',
        tone: 'danger',
        label: `⚠ ${exc} 异常`,
        targetTaskId: alerts.deepestAlertTaskId || '',
      });
    }
    if (pills.length < 2 && ready > 0) {
      pills.push({
        kind: 'ready',
        tone: 'ready',
        label: `✓ ${ready} 待核收`,
        targetTaskId: alerts.deepestAlertTaskId || '',
      });
    }
  }
  return pills.slice(0, 2);
}

function sortNodes(list) {
  return [...list].sort((a, b) => {
    const sa = Number(a.sortOrder || 0);
    const sb = Number(b.sortOrder || 0);
    if (sa !== sb) return sa - sb;
    const ra = getStatusMeta(resolveOverviewTaskState(a)).rank;
    const rb = getStatusMeta(resolveOverviewTaskState(b)).rank;
    if (ra !== rb) return ra - rb;
    const ua = Number(b.updatedAtMs || 0) - Number(a.updatedAtMs || 0);
    if (ua !== 0) return ua;
    return String(a.id || '').localeCompare(String(b.id || ''));
  });
}

function sortRootNodes(list) {
  return [...list].sort((a, b) => {
    const ra = getStatusMeta(resolveOverviewTaskState(a)).rank;
    const rb = getStatusMeta(resolveOverviewTaskState(b)).rank;
    if (ra !== rb) return ra - rb;
    const aAlert = (Number(a.subtreeAlerts?.needsYou || 0) > 0 ? 0 : 1);
    const bAlert = (Number(b.subtreeAlerts?.needsYou || 0) > 0 ? 0 : 1);
    if (aAlert !== bAlert) return aAlert - bAlert;
    const ua = Number(b.updatedAtMs || 0) - Number(a.updatedAtMs || 0);
    if (ua !== 0) return ua;
    return String(a.id || '').localeCompare(String(b.id || ''));
  });
}

/**
 * Collect all tasks across scoped instances into a unified forest index so
 * cross-instance parent -> child relationships render seamlessly in one tree.
 */
export function buildOverviewForest(overviewData, { instanceFilter = '' } = {}) {
  const instances = Array.isArray(overviewData?.instances) ? overviewData.instances : [];
  const instByName = new Map();
  const byId = new Map();
  const allTasks = [];

  for (const inst of instances) {
    if (!inst?.name) continue;
    instByName.set(inst.name, inst);
    const list = Array.isArray(inst.tasks) ? inst.tasks : [];
    for (const raw of list) {
      const id = String(raw?.id || raw?.taskId || '').trim();
      if (!id) continue;
      const node = {
        ...raw,
        id,
        leadName: String(raw.leadName || inst.name),
        owner: inst.owner || '',
        harness: inst.harness || '',
        instanceRole: inst.role || 'lead',
      };
      byId.set(id, node);
      allTasks.push(node);
    }
  }

  const childrenById = new Map();
  for (const node of allTasks) {
    const pid = String(node.parentId || '').trim();
    if (pid && pid !== node.id && byId.has(pid)) {
      if (!childrenById.has(pid)) childrenById.set(pid, []);
      childrenById.get(pid).push(node);
    }
  }
  for (const [pid, kids] of childrenById.entries()) {
    childrenById.set(pid, sortNodes(kids));
  }

  // Filter visibility if a single instance is chosen in the toolbar.
  const filterLead = String(instanceFilter || '').trim();
  const allowedIds = new Set();
  if (!filterLead) {
    for (const n of allTasks) allowedIds.add(n.id);
  } else {
    for (const n of allTasks) {
      if (n.leadName !== filterLead) continue;
      allowedIds.add(n.id);
      // Keep ancestors visible so cross-lead child keeps tree context when parent is loaded.
      let cur = n.parentId;
      const seen = new Set([n.id]);
      while (cur && byId.has(cur) && !seen.has(cur)) {
        seen.add(cur);
        allowedIds.add(cur);
        cur = byId.get(cur).parentId;
      }
      // Keep descendants of matching parent visible too.
      const stack = [...(childrenById.get(n.id) || [])];
      while (stack.length > 0) {
        const ch = stack.pop();
        if (!allowedIds.has(ch.id)) {
          allowedIds.add(ch.id);
          for (const gch of childrenById.get(ch.id) || []) stack.push(gch);
        }
      }
    }
  }

  const roots = [];
  for (const node of allTasks) {
    if (!allowedIds.has(node.id)) continue;
    const pid = String(node.parentId || '').trim();
    if (!pid || !allowedIds.has(pid)) roots.push(node);
  }

  return { instances, instByName, byId, childrenById, allowedIds, roots: sortRootNodes(roots), allTasks };
}

export function subtreeMatchesStatusFilter(node, forest, statusFilter) {
  const mode = String(statusFilter || 'active').trim().toLowerCase();
  const st = resolveOverviewTaskState(node);
  const selfMatch = (() => {
    if (mode === 'all') return true;
    if (mode === 'active') return st !== 'done' && st !== 'canceled';
    if (mode === 'needs_you') return st === 'needs_you';
    if (mode === 'exception') return hasTaskException(node);
    if (mode === 'done') return st === 'done' || st === 'canceled';
    return true;
  })();
  if (selfMatch) return true;
  const kids = (forest.childrenById.get(node.id) || []).filter((k) => forest.allowedIds.has(k.id));
  return kids.some((k) => subtreeMatchesStatusFilter(k, forest, mode));
}

export function isNodeExpanded(node, forest, { expandedNodes, collapsedNodes, statusFilter = 'active' } = {}) {
  const kids = (forest.childrenById.get(node.id) || []).filter((k) => forest.allowedIds.has(k.id));
  if (kids.length === 0) return false;
  if (expandedNodes?.has(node.id)) return true;
  if (collapsedNodes?.has(node.id)) return false;
  // Auto-expand branches containing deep needs_you or exceptions so critical alerts never hide.
  if (statusFilter === 'needs_you' || statusFilter === 'exception') return true;
  const alerts = node.subtreeAlerts || {};
  return Number(alerts.needsYou || 0) > 0 || Number(alerts.failed || 0) > 0 || Number(alerts.stalled || 0) > 0;
}

export function collectAncestorIds(taskId, byId) {
  const out = [];
  const seen = new Set([taskId]);
  let cur = byId.get(taskId)?.parentId || null;
  while (cur && byId.has(cur) && !seen.has(cur)) {
    seen.add(cur);
    out.push(cur);
    cur = byId.get(cur).parentId || null;
  }
  return out;
}

/**
 * Produce grouped Linear sections with flattened visible rows (preserving tree depth & guides).
 */
export function buildLinearOverviewGroups(
  forest,
  {
    groupBy = 'status',
    statusFilter = 'active',
    expandedNodes = new Set(),
    collapsedNodes = new Set(),
  } = {},
) {
  const filteredRoots = forest.roots.filter((r) => subtreeMatchesStatusFilter(r, forest, statusFilter));
  const groups = [];
  const visibleRows = [];

  function appendTreeRows(targetRows, node, depth, rootId, parentExpanded) {
    const allKids = (forest.childrenById.get(node.id) || []).filter((k) => forest.allowedIds.has(k.id));
    const kids = (statusFilter === 'needs_you' || statusFilter === 'exception')
      ? allKids.filter((k) => subtreeMatchesStatusFilter(k, forest, statusFilter))
      : allKids;
    const hasChildren = kids.length > 0;
    const expanded = hasChildren && isNodeExpanded(node, forest, { expandedNodes, collapsedNodes, statusFilter });
    const row = {
      node,
      depth,
      rootId,
      hasChildren,
      childCount: kids.length,
      expanded,
      parentExpanded,
    };
    targetRows.push(row);
    visibleRows.push(row);
    if (expanded) {
      for (const child of kids) {
        appendTreeRows(targetRows, child, depth + 1, rootId, true);
      }
    }
  }

  if (groupBy === 'instance') {
    const buckets = new Map();
    for (const inst of forest.instances) buckets.set(inst.name, []);
    for (const root of filteredRoots) {
      if (!buckets.has(root.leadName)) buckets.set(root.leadName, []);
      buckets.get(root.leadName).push(root);
    }
    for (const [leadName, roots] of buckets.entries()) {
      const inst = forest.instByName.get(leadName) || { name: leadName };
      const rows = [];
      for (const root of sortRootNodes(roots)) {
        appendTreeRows(rows, root, 0, root.id, true);
      }
      if (rows.length === 0 && (statusFilter !== 'active' && statusFilter !== 'all')) continue;
      groups.push({
        key: `inst::${leadName}`,
        kind: 'instance',
        label: leadName,
        tone: inst.health?.needsAttention ? 'amber' : 'muted',
        instance: inst,
        rootCount: roots.length,
        rows,
      });
    }
  } else {
    const byStatus = new Map(STATUS_GROUPS.map((g) => [g.key, []]));
    for (const root of filteredRoots) {
      const st = resolveOverviewTaskState(root);
      byStatus.get(st)?.push(root);
    }
    for (const spec of STATUS_GROUPS) {
      const roots = byStatus.get(spec.key) || [];
      if (roots.length === 0) continue;
      const rows = [];
      for (const root of sortRootNodes(roots)) {
        appendTreeRows(rows, root, 0, root.id, true);
      }
      groups.push({
        key: `status::${spec.key}`,
        kind: 'status',
        stateKey: spec.key,
        label: spec.label,
        tone: spec.tone,
        rootCount: roots.length,
        rows,
      });
    }
  }

  return { groups, visibleRows };
}
