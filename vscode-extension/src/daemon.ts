import { randomUUID } from 'crypto';
import * as path from 'path';
import * as vscode from 'vscode';

/** HTTP client for the gkeys lighting daemon. */

export type LedState = 'idle' | 'running' | 'success' | 'failed' | 'active';

/** What this window calls itself; its key states show only while it is in front. */
export const WINDOW = randomUUID();
/** The daemon matches this against the program in front, e.g. "Code - Insiders.exe". */
export const APP = path.basename(process.execPath);

export async function request(method: 'GET' | 'POST', path: string, body?: unknown): Promise<any> {
  const url = vscode.workspace.getConfiguration('gkeys').get<string>('daemonUrl', 'http://127.0.0.1:47800');
  const res = await fetch(url.replace(/\/$/, '') + path, {
    method,
    headers: body ? { 'content-type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(1500),
  });
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

export class Leds {
  /** Last request per key: states of one key must arrive in the order they were set. */
  private readonly queue = new Map<string, Promise<unknown>>();

  constructor(private readonly out: vscode.OutputChannel) {}

  set(key: string, state: LedState): Promise<unknown> {
    this.out.appendLine(`${new Date().toLocaleTimeString()} ${key} -> ${state}`);
    const sent = (this.queue.get(key) ?? Promise.resolve())
      .then(() => request('POST', '/led', { key, state, window: WINDOW }))
      .catch(e => this.out.appendLine(`  daemon unreachable: ${e}`));
    this.queue.set(key, sent);
    return sent;
  }

  /** Resolves when everything set so far has reached the daemon. */
  flush(): Promise<unknown> {
    return Promise.all(this.queue.values());
  }
}
