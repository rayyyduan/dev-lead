/**
 * Infrastructure Layer — WeCom inbound bridge discovery file lifecycle.
 *
 * Publishes `<devLeadHome>/wecom-bridge.json` (0600, atomic chmod-then-rename)
 * only when running under Antigravity host capability (or explicit test opt-in),
 * preventing standalone browser panel instances from hijacking host routing.
 * On shutdown, removes the discovery file only if both `pid` and `token` match.
 */

import { randomBytes, timingSafeEqual } from 'node:crypto';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { basename, dirname, join } from 'node:path';

export const WECOM_BRIDGE_FILENAME = 'wecom-bridge.json';
export const WECOM_INBOUND_PATH = '/_sidecar/wecom/inbound';

function constantTimeEquals(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || !a || !b) return false;
  const bufA = Buffer.from(a, 'utf-8');
  const bufB = Buffer.from(b, 'utf-8');
  if (bufA.length !== bufB.length) return false;
  return timingSafeEqual(bufA, bufB);
}

export function generateBridgeToken() {
  return randomBytes(32).toString('hex');
}

export function hasAntigravityHostCapability(env = process.env) {
  const lsAddr = String(env?.ANTIGRAVITY_LS_ADDRESS || '').trim();
  const csrf = String(env?.ANTIGRAVITY_CSRF_TOKEN || '').trim();
  return Boolean(lsAddr && csrf);
}

export function shouldPublishWecomBridge({ enabled, env = process.env } = {}) {
  if (typeof enabled === 'boolean') return enabled;
  const raw = String(env?.DEV_LEAD_WECOM_BRIDGE ?? '').trim().toLowerCase();
  if (raw === '0' || raw === 'false' || raw === 'off' || raw === 'no') return false;
  if (raw === '1' || raw === 'true' || raw === 'on' || raw === 'yes') return true;
  return hasAntigravityHostCapability(env);
}

export function getWecomBridgeFilePath(devLeadHome) {
  return join(devLeadHome, WECOM_BRIDGE_FILENAME);
}

export function writeWecomBridgeDiscovery(
  devLeadHome,
  { port, host = '127.0.0.1', token, pid = process.pid, updatedAtMs = Date.now() } = {},
) {
  if (!devLeadHome || typeof devLeadHome !== 'string') {
    throw new Error('devLeadHome is required');
  }
  const numPort = Number(port);
  if (!Number.isInteger(numPort) || numPort <= 0 || numPort > 65535) {
    throw new Error(`Invalid bridge port: ${port}`);
  }
  const cleanToken = typeof token === 'string' ? token.trim() : '';
  if (!cleanToken) {
    throw new Error('bridge token is required');
  }

  const targetPath = getWecomBridgeFilePath(devLeadHome);
  const record = {
    url: `http://${host}:${numPort}${WECOM_INBOUND_PATH}`,
    token: cleanToken,
    pid: Number(pid),
    updated_at_ms: Math.round(Number(updatedAtMs) || Date.now()),
  };

  const dir = dirname(targetPath);
  mkdirSync(dir, { recursive: true });
  const suffix = randomBytes(4).toString('hex');
  const tmpPath = join(dir, `.${basename(targetPath)}.${process.pid}.${suffix}.tmp`);
  try {
    writeFileSync(tmpPath, `${JSON.stringify(record, null, 2)}\n`, { encoding: 'utf-8', mode: 0o600 });
    try {
      chmodSync(tmpPath, 0o600);
    } catch {
      // Best-effort permission hardening on non-POSIX filesystems.
    }
    renameSync(tmpPath, targetPath);
  } catch (err) {
    try {
      if (existsSync(tmpPath)) unlinkSync(tmpPath);
    } catch {
      // Ignore secondary cleanup failure.
    }
    throw err;
  }

  return { path: targetPath, record };
}

export function readWecomBridgeDiscovery(filePath) {
  if (!filePath || !existsSync(filePath)) return null;
  try {
    const parsed = JSON.parse(readFileSync(filePath, 'utf-8'));
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    return parsed;
  } catch {
    return null;
  }
}

export function cleanupWecomBridgeDiscovery(filePath, { pid = process.pid, token = '' } = {}) {
  if (!filePath || !token) return false;
  try {
    const current = readWecomBridgeDiscovery(filePath);
    if (!current) return false;
    if (current.pid !== pid) return false;
    if (!constantTimeEquals(token, current.token)) return false;
    unlinkSync(filePath);
    return true;
  } catch {
    return false;
  }
}
