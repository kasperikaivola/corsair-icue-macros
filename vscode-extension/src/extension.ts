import * as vscode from 'vscode';
import { describe, Planner, Project } from './actions';
import { Availability } from './availability';
import { Leds, LedState, request } from './daemon';
import { commitAndPush, stageAndGenerateMessages } from './git';
import { Run, Runner } from './runner';

/**
 * Carries out G-key presses in VS Code and shows their status on the key.
 *
 *   G-key -> daemon sends a key combo -> keybinding -> gkeys.press {key}
 *     gkeys.keys:    key -> action name
 *     gkeys.actions: action name -> steps (optional, see actions.ts)
 *
 * Keys show the focused window: its states, and off where it has nothing to do
 * (availability.ts).
 */

/** Presses being carried out, by key. */
const runs = new Map<string, Run>();
let leds: Leds | undefined;
let availability: Availability | undefined;

export function activate(ctx: vscode.ExtensionContext): void {
  const out = vscode.window.createOutputChannel('G-Key Lights');
  const lights = leds = new Leds(out);
  const planner = new Planner(ctx.workspaceState);
  const runner = new Runner(lights, key => runs.has(key));
  const usable = availability = new Availability(planner,
    key => key ? runs.has(key) : runs.size > 0);

  async function press(args?: { key?: string }): Promise<void> {
    const key = args?.key;
    if (!key) return configure();
    // a second press stops what the first one started
    const current = runs.get(key);
    if (current) return stop(current);
    if (runner.stopExternal(key)) return;

    const project = Project.active();
    const action = project.setting<string>('keys')[key];
    if (!action) {
      vscode.window.setStatusBarMessage(`G-Keys: ${key} has no action here (gkeys.keys)`, 5000);
      return;
    }
    if (action === 'stop' && !project.setting('actions')[action]) return stopAll();

    const run = new Run(key);
    runs.set(key, run);
    usable.refresh();
    // a stopped run may finish late, when the key already belongs to a newer one
    const show = (state: LedState) => {
      if (runs.get(key) === run) void lights.set(key, state);
    };
    try {
      show('running'); // detecting tasks can take a moment
      const steps = await planner.plan(project, action, run.token);
      if (!steps) return show('idle');
      out.appendLine(`${key} ${action}: ${describe(steps)}`);
      const { result, program } = await runner.execute(run, project, steps);
      // a program that ended well just goes out; a job shows that it succeeded
      show(result === 'failed' ? 'failed' : result === 'ok' && !program ? 'success' : 'idle');
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      out.appendLine(`${key} ${action}: ${message}`);
      if (run.cancelled) return;
      show('failed');
      vscode.window.showWarningMessage(`G-Keys: ${action}: ${message}`);
    } finally {
      if (runs.get(key) === run) runs.delete(key);
      usable.refresh(); // an answer may have been remembered
    }
  }

  function stop(run: Run): void {
    runs.delete(run.key);
    run.stop();
    void lights.set(run.key, 'idle');
    usable.refresh();
  }

  function stopAll(): void {
    for (const run of [...runs.values()]) stop(run);
  }

  /** Lists what each key does here and changes the remembered choices. */
  async function configure(): Promise<void> {
    const project = Project.active();
    const keys = project.setting<string>('keys');
    const defined = project.setting('actions');
    const number = (k: string) => Number(k.slice(1));
    const items = await Promise.all(Object.keys(keys).filter(k => keys[k])
      .sort((a, b) => number(a) - number(b))
      .map(async key => {
        const action = keys[key];
        const builtInStop = action === 'stop' && !(action in defined);
        let detail = 'stops what the keys started';
        if (!builtInStop) {
          try {
            const steps = await planner.plan(project, action);
            detail = steps ? describe(steps) : 'asks on first use';
          } catch (e) {
            detail = e instanceof Error ? e.message : String(e);
          }
        }
        return {
          label: `${key}  ${action}`, detail, action: builtInStop ? '' : action,
          description: action in defined ? 'from settings' : '',
        };
      }));
    const edit = { label: '$(edit) Edit this project\'s settings', detail: 'gkeys.keys, gkeys.actions', action: '' };
    const picked = await vscode.window.showQuickPick([...items, edit],
      { placeHolder: 'Choose a key to change what it does in this project' });
    if (!picked) return;
    if (!picked.action || picked.action in defined) {
      await vscode.commands.executeCommand('workbench.action.openWorkspaceSettingsFile');
      return;
    }
    // choosing again replaces the earlier answer; Escape returns to the automatic one
    await planner.forget(project, picked.action);
    await planner.choose(project, picked.action);
    usable.refresh();
  }

  ctx.subscriptions.push(
    out,
    ...runner.register(),
    ...usable.register(),
    vscode.commands.registerCommand('gkeys.press', press),
    vscode.commands.registerCommand('gkeys.stop', stopAll),
    vscode.commands.registerCommand('gkeys.configure', configure),
    vscode.commands.registerCommand('gkeys.clear', () => request('POST', '/clear').catch(() => {})),
    vscode.commands.registerCommand('gkeys.gitStageAndGenerate',
      (token?: vscode.CancellationToken) => stageAndGenerateMessages(Project.active(), token)),
    vscode.commands.registerCommand('gkeys.gitCommitAndPush',
      (token?: vscode.CancellationToken) => commitAndPush(Project.active(), token)),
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
  );
}

export async function deactivate(): Promise<void> {
  await leds?.flush(); // a state arriving later would outlive the window's report
  await availability?.close();
}
