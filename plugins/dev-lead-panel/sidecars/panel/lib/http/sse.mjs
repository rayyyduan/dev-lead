/**
 * HTTP Layer — Server-Sent Events (SSE) client hub with periodic keepalive.
 */

export function createSseHub({ keepaliveMs = 15_000 } = {}) {
  const clients = new Set();

  const keepaliveTimer = setInterval(() => {
    if (clients.size === 0) return;
    for (const client of [...clients]) {
      try {
        client.write(': keepalive\n\n');
      } catch {
        clients.delete(client);
      }
    }
  }, keepaliveMs);
  keepaliveTimer.unref();

  return {
    get size() {
      return clients.size;
    },

    addClient(req, res, onConnect) {
      if (typeof onConnect === 'function') onConnect();
      res.writeHead(200, {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache, no-transform',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
        'X-Content-Type-Options': 'nosniff',
      });
      res.write(`event: connected\ndata: ${JSON.stringify({ ok: true, ts: Date.now(), pid: process.pid })}\n\n`);
      clients.add(res);
      req.on('close', () => {
        clients.delete(res);
      });
    },

    broadcast(eventName, payload) {
      if (clients.size === 0) return;
      const frame = `event: ${eventName}\ndata: ${JSON.stringify(payload)}\n\n`;
      for (const client of [...clients]) {
        try {
          client.write(frame);
        } catch {
          clients.delete(client);
        }
      }
    },

    closeAll() {
      clearInterval(keepaliveTimer);
      for (const client of [...clients]) {
        try {
          client.end();
        } catch {
          // Ignore already-closed SSE responses.
        }
      }
      clients.clear();
    },
  };
}
