// GENERATED from client.ts by stripping types (node:module stripTypeScriptTypes). Do not edit;
// edit client.ts and regenerate. Shipped so the npm/extension install runs on any Node 18+.
/**
 * Station/phone initiator side of Subway Tunnel (copied from mobile/src/api/tunnel.ts; keep the two in step)
 * Noise_IK initiator over a relay WebSocket; JSON requests are sealed one per Noise message.
 */
import { Handshake, generateKeypair, open, seal } from '../noise/noise.js';
                                                

const PROLOGUE = new TextEncoder().encode('subway-tunnel/1');
const te = new TextEncoder();
const td = new TextDecoder();
/** Raw request body cap: base64 + JSON + tag must stay under the 65535-byte Noise message limit. */
export const MAX_REQUEST_BODY = 32 * 1024;
export const BACKOFF_MIN_MS = 1000;
export const BACKOFF_MAX_MS = 30_000;
export const REQUEST_TIMEOUT_MS = 60_000;

                            
                      
                                        
                                              
                                          
                                                      
                                           
                                           
  
                                                          

                             
                                        
              
                                                 
                                
                                                            
                    
                        
                        
                     
  

                                                                                                   
                                                                                                                  

export class TunnelError extends Error {
  reason                                                          ;
  constructor(message        , reason                       ) {
    super(message);
    this.name = 'TunnelError';
    this.reason = reason;
  }
}

export function toB64(u8            )         {
  let s = '';
  for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode(...u8.subarray(i, i + 0x8000));
  return btoa(s);
}
export function fromB64(s        )             {
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

                
                                                                   
                                      
                                 
  

export class TunnelClient {
          opts               ;
          keypair         ;
          ws                      = null;
          hs                   = null;
          ready = false;
          connecting = false;
          closed = false;
          nextId = 1;
          handlers = new Map                 ();
          waiters                                                        = [];
          retryTimer                                       = null;
          attempts = 0;

  constructor(opts               ) {
    this.opts = opts;
    this.keypair = opts.keypair ?? generateKeypair();
  }

  /** Resolves once the Noise handshake is done. */
          ensure()                {
    if (this.closed) return Promise.reject(new TunnelError('tunnel closed', 'closed'));
    if (this.ready) return Promise.resolve();
    return new Promise      ((resolve, reject) => {
      this.waiters.push({ resolve, reject });
      if (!this.connecting && !this.retryTimer) this.connect();
    });
  }

          connect()       {
    this.connecting = true;
    const factory                =
      this.opts.socketFactory ?? ((u) => new (globalThis                                                             ).WebSocket(u));
    const base = this.opts.url.replace(/\/+$/, '');
    const ws = factory(`${base}/v1/client/${this.opts.sid}`);
    this.ws = ws;
    try { ws.binaryType = 'arraybuffer'; } catch { /* fake sockets */ }
    const hs = new Handshake({
      initiator: true,
      s: this.keypair,
      rs: fromB64(this.opts.stationKey),
      prologue: PROLOGUE,
    });
    this.hs = hs;
    ws.onopen = () => {
      if (this.ws !== ws) return;
      try { ws.send(hs.writeMessage()); } catch { this.fail(ws, new TunnelError('send failed', 'closed'), true); }
    };
    ws.onmessage = (ev) => { if (this.ws === ws) this.onMessage(ws, hs, ev.data); };
    ws.onclose = () => this.fail(ws, new TunnelError('tunnel closed', 'closed'), false);
    ws.onerror = () => this.fail(ws, new TunnelError('tunnel socket error', 'closed'), false);
  }

          onMessage(ws              , hs           , data         )       {
    if (typeof data === 'string') {
      let m                        = null;
      try { m = JSON.parse(data); } catch { return; }
      if (m?.t === 'station-offline') this.fail(ws, new TunnelError('station offline', 'offline'), true);
      else if (m?.t === 'close') this.fail(ws, new TunnelError('tunnel channel closed', 'closed'), false);
      return;
    }
    const bytes = data instanceof Uint8Array ? data : new Uint8Array(data               );
    try {
      if (!hs.complete) {
        hs.readMessage(bytes);
        this.ready = true;
        this.connecting = false;
        this.attempts = 0;
        const ws2 = this.waiters;
        this.waiters = [];
        for (const w of ws2) w.resolve();
        return;
      }
      const msg = JSON.parse(td.decode(open(hs.recv , bytes)));
      const h = this.handlers.get(msg.id);
      if (!h) return;
      if (msg.t === 'res') h.onRes(msg.status, msg.headers || {});
      else if (msg.t === 'chunk') h.onChunk(fromB64(msg.data));
      else if (msg.t === 'end') {
        this.handlers.delete(msg.id);
        h.onEnd(msg.error ? new TunnelError(String(msg.error), 'protocol') : undefined);
      }
    } catch {
      this.fail(ws, new TunnelError('tunnel decrypt failed', 'crypto'), false);
    }
  }

  /** Tears the connection down, rejects everything waiting, optionally schedules a reconnect. */
          fail(ws              , err             , retry         )       {
    if (this.ws !== ws) return;
    this.ws = null;
    this.hs = null;
    this.ready = false;
    this.connecting = false;
    try { ws.close(); } catch { /* already gone */ }
    const waiters = this.waiters;
    this.waiters = [];
    for (const w of waiters) w.reject(err);
    const handlers = [...this.handlers.values()];
    this.handlers.clear();
    for (const h of handlers) h.onEnd(err);
    if (retry && !this.closed && !this.retryTimer) {
      const min = this.opts.backoffMinMs ?? BACKOFF_MIN_MS;
      const max = this.opts.backoffMaxMs ?? BACKOFF_MAX_MS;
      const delay = Math.min(max, min * 2 ** this.attempts++);
      this.retryTimer = setTimeout(() => {
        this.retryTimer = null;
        if (!this.closed && !this.ws) this.connect();
      }, delay);
      (this.retryTimer                                     ).unref?.();
    }
  }

          sendSealed(obj         )       {
    if (!this.ws || !this.hs?.complete) throw new TunnelError('tunnel not ready', 'closed');
    this.ws.send(seal(this.hs.send , te.encode(JSON.stringify(obj))));
  }

          async begin(path        , init            , handler         )                  {
    const body = init.body == null || init.body === '' ? undefined : typeof init.body === 'string' ? te.encode(init.body) : init.body;
    if (body && body.length > MAX_REQUEST_BODY) throw new TunnelError('request body too large for tunnel', 'protocol');
    await this.ensure();
    const id = this.nextId++;
    this.handlers.set(id, handler);
    try {
      this.sendSealed({
        t: 'req', id, method: (init.method || 'GET').toUpperCase(), path,
        headers: init.headers || {}, body: body ? toB64(body) : '',
      });
    } catch (e) {
      this.handlers.delete(id);
      throw e;
    }
    return id;
  }

          cancel(id        )       {
    if (!this.handlers.delete(id)) return;
    try { this.sendSealed({ t: 'cancel', id }); } catch { /* connection already gone */ }
  }

  request(path        , init             = {})                          {
    return new Promise                ((resolve, reject) => {
      let status = 0;
      let headers                         = {};
      const chunks               = [];
      let timer                                       = null;
      let id = 0;
      const done = (fn            ) => { if (timer) clearTimeout(timer); fn(); };
      const handler          = {
        onRes: (s, h) => { status = s; headers = h; },
        onChunk: (d) => chunks.push(d),
        onEnd: (err) => done(() => {
          if (err) return reject(err);
          let n = 0;
          for (const c of chunks) n += c.length;
          const body = new Uint8Array(n);
          let o = 0;
          for (const c of chunks) { body.set(c, o); o += c.length; }
          resolve({ status, headers, body });
        }),
      };
      this.begin(path, init, handler).then((i) => {
        id = i;
        if (!this.handlers.has(id)) return; // already finished
        timer = setTimeout(() => {
          this.cancel(id);
          reject(new TunnelError(`${path} timed out`, 'timeout'));
        }, this.opts.timeoutMs ?? REQUEST_TIMEOUT_MS);
        (timer                                     ).unref?.();
      }, reject);
    });
  }

  /** Long-lived response (SSE). `onChunk` gets raw bytes; `onEnd` fires once when the stream ends or breaks. */
  stream(
    path        ,
    headers                        ,
    onChunk                            ,
    onEnd                                         ,
  )                    {
    let id = 0;
    let closed = false;
    let status = 0;
    let finished = false;
    const finish = (err        ) => { if (!finished) { finished = true; onEnd?.(err, status); } };
    const handler          = {
      onRes: (s) => { status = s; },
      onChunk: (d) => { if (!closed) onChunk(d); },
      onEnd: (err) => finish(err),
    };
    this.begin(path, { method: 'GET', headers }, handler).then(
      (i) => {
        id = i;
        if (closed) this.cancel(id);
      },
      (e) => finish(e instanceof Error ? e : new Error(String(e))),
    );
    return {
      close: () => {
        closed = true;
        if (id) this.cancel(id);
      },
    };
  }

  close()       {
    this.closed = true;
    if (this.retryTimer) { clearTimeout(this.retryTimer); this.retryTimer = null; }
    const ws = this.ws;
    if (ws) this.fail(ws, new TunnelError('tunnel closed', 'closed'), false);
    else {
      const waiters = this.waiters;
      this.waiters = [];
      for (const w of waiters) w.reject(new TunnelError('tunnel closed', 'closed'));
    }
  }
}
