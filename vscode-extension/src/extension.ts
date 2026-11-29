import * as vscode from 'vscode';

/**
 * Bridges VS Code task/debug lifecycle events to the gkeys lighting daemon.
 *
 *   G-key -> (iCUE hotkey) -> keybinding -> gkeys.runTask {task, key}
 *     onDidStartTask       -> POST /led {key, running}
 *     onDidEndTaskProcess  -> remember exit code
 *     onDidEndTask         -> POST /led {key, success|failed}
 */

type LedState = 'idle' | 'running' | 'success' | 'failed' | 'active';

interface Tracked {
  key: string;
  processEnded: boolean;
  exitCode?: number;
  childFailed: boolean; // a dependsOn child exited non-zero (compound tasks have no process)
}

const cfg = () => vscode.workspace.getConfiguration('gkeys');
let out: vscode.OutputChannel;

/** Keys requested via gkeys.runTask, consumed when the task starts. Task name -> key. */
const pendingTaskKeys = new Map<string, string>();
/** Tasks currently running that we light up. Task name -> state. */
const runningTasks = new Map<string, Tracked>();
/** Debug sessions we light up. Session id -> key. */
const debugSessions = new Map<string, string>();
let pendingDebugKey: string | undefined;

async function request(method: 'GET' | 'POST', path: string, body?: unknown): Promise<any> {
  const base = cfg().get<string>('daemonUrl', 'http://127.0.0.1:47800').replace(/\/$/, '');
  const res = await fetch(base + path, {
    method,
    headers: body ? { 'content-type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(1500),
  });
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

function setKey(key: string, state: LedState): void {
  out.appendLine(`${new Date().toLocaleTimeString()} ${key} -> ${state}`);
  request('POST', '/led', { key, state }).catch(e => out.appendLine(`  daemon unreachable: ${e}`));
}

function keyForTask(name: string): string | undefined {
  return pendingTaskKeys.get(name) ?? cfg().get<Record<string, string>>('taskKeys', {})[name];
}

async function findTask(name: string): Promise<vscode.Task | undefined> {
  const tasks = (await vscode.tasks.fetchTasks()).filter(t => t.name === name);
  // In multi-root workspaces prefer the folder of the active editor.
  const uri = vscode.window.activeTextEditor?.document.uri;
  const folder = uri && vscode.workspace.getWorkspaceFolder(uri);
  return tasks.find(t => folder && typeof t.scope === 'object' && t.scope.uri.toString() === folder.uri.toString())
    ?? tasks[0];
}

async function runTask(args?: { task?: string; key?: string }): Promise<void> {
  let name = args?.task;
  if (!name) {
    const names = [...new Set((await vscode.tasks.fetchTasks()).map(t => t.name))];
    name = await vscode.window.showQuickPick(names, { placeHolder: 'Task to run' });
    if (!name) return;
  }
  const key = args?.key ?? cfg().get<Record<string, string>>('taskKeys', {})[name];

  if (runningTasks.has(name)) {
    vscode.window.setStatusBarMessage(`$(sync~spin) "${name}" is already running`, 3000);
    return;
  }
  const task = await findTask(name);
  if (!task) {
    if (key) setKey(key, 'failed');
    vscode.window.showWarningMessage(`G-Keys: no task named "${name}" in this workspace.`);
    return;
  }
  if (key) pendingTaskKeys.set(name, key);
  await vscode.tasks.executeTask(task);
}

async function startDebugging(args?: { key?: string; config?: string }): Promise<void> {
  pendingDebugKey = args?.key;
  if (args?.config) {
    const folder = vscode.workspace.workspaceFolders?.[0];
    const ok = await vscode.debug.startDebugging(folder, args.config);
    if (!ok && args.key) setKey(args.key, 'failed');
  } else {
    await vscode.commands.executeCommand('workbench.action.debug.start');
  }
}

export function activate(ctx: vscode.ExtensionContext): void {
  out = vscode.window.createOutputChannel('G-Key Lights');

  ctx.subscriptions.push(
    out,
    vscode.commands.registerCommand('gkeys.runTask', runTask),
    vscode.commands.registerCommand('gkeys.startDebugging', startDebugging),
    vscode.commands.registerCommand('gkeys.clear', () => request('POST', '/clear').catch(() => {})),
    vscode.commands.registerCommand('gkeys.ping', async () => {
      try {
        const h = await request('GET', '/health');
        vscode.window.showInformationMessage(
          h.connected
            ? `G-Keys daemon OK: ${h.device}, G-keys ${h.gkeys.join(', ')}`
            : `G-Keys daemon is running but not connected to iCUE (session state ${h.session}).`);
      } catch (e) {
        vscode.window.showErrorMessage(`G-Keys daemon unreachable: ${e}`);
      }
    }),

    // ---- tasks ----
    vscode.tasks.onDidStartTask(e => {
      const name = e.execution.task.name;
      const key = keyForTask(name);
      if (!key) return;
      runningTasks.set(name, { key, processEnded: false, childFailed: false });
      setKey(key, 'running');
    }),
    vscode.tasks.onDidEndTaskProcess(e => {
      const name = e.execution.task.name;
      const tr = runningTasks.get(name);
      if (tr) {
        tr.processEnded = true;
        tr.exitCode = e.exitCode;
      } else if (e.exitCode !== 0) {
        for (const other of runningTasks.values()) other.childFailed = true;
      }
    }),
    vscode.tasks.onDidEndTask(e => {
      const name = e.execution.task.name;
      const tr = runningTasks.get(name);
      if (!tr) return;
      runningTasks.delete(name);
      pendingTaskKeys.delete(name);
      const ok = tr.processEnded ? tr.exitCode === 0 : !tr.childFailed;
      setKey(tr.key, ok ? 'success' : 'failed');
      if (!ok && cfg().get<boolean>('showProblemsOnFailure', true)) {
        vscode.commands.executeCommand('workbench.actions.view.problems');
      }
    }),

    // ---- debugging ----
    vscode.debug.onDidStartDebugSession(s => {
      if (s.parentSession) return; // child sessions (e.g. JS workers) belong to the parent
      const key = pendingDebugKey ?? (cfg().get<string>('debugKey', '') || undefined);
      pendingDebugKey = undefined;
      if (!key) return;
      debugSessions.set(s.id, key);
      setKey(key, 'active');
    }),
    vscode.debug.onDidTerminateDebugSession(s => {
      const key = debugSessions.get(s.id);
      if (!key) return;
      debugSessions.delete(s.id);
      setKey(key, 'idle');
    }),
  );
}

export function deactivate(): void {}
