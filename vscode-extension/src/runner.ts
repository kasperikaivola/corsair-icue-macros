import * as vscode from 'vscode';
import { isDefaultBuild, Project, Step, taskLabel } from './actions';
import { Leds } from './daemon';

/** Runs steps and follows tasks and debug sessions until they end. */

export type Result = 'ok' | 'failed' | 'stopped';

/** One key press that is being carried out. */
export class Run {
  private readonly cancel = new vscode.CancellationTokenSource();
  private readonly hooks: (() => void)[] = [];
  private resolveStopped!: (r: 'stopped') => void;
  readonly stopped = new Promise<'stopped'>(r => { this.resolveStopped = r; });

  constructor(readonly key: string) {}

  get token(): vscode.CancellationToken { return this.cancel.token; }
  get cancelled(): boolean { return this.cancel.token.isCancellationRequested; }

  onStop(hook: () => void): void {
    if (this.cancelled) hook();
    else this.hooks.push(hook);
  }

  stop(): void {
    if (this.cancelled) return;
    this.cancel.cancel();
    this.resolveStopped('stopped');
    for (const hook of this.hooks.splice(0)) hook();
  }
}

const taskId = (t: vscode.Task) =>
  [t.source, t.name, typeof t.scope === 'object' ? t.scope.uri.toString() : ''].join('\n');

const settle = () => new Promise(r => setTimeout(r, 100)); // for events that trail the end event
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));

/**
 * Where a failed task's error is: the Problems view if its problem matchers found an error,
 * else its terminal. An empty Problems view would only hide the terminal's output.
 */
function showFailure(task: vscode.Task): void {
  const errors = task.problemMatchers.length > 0 && vscode.languages.getDiagnostics()
    .some(([, list]) => list.some(d => d.severity === vscode.DiagnosticSeverity.Error));
  if (errors) {
    void vscode.commands.executeCommand('workbench.actions.view.problems');
    return;
  }
  const terminal = vscode.window.terminals.find(t =>
    t.name === task.name || t.name === `Task - ${task.name}`);
  if (terminal) terminal.show(true);
  else void vscode.commands.executeCommand('workbench.action.terminal.focus');
}

interface TaskState {
  processEnded: boolean;
  exitCode?: number;
  childFailed: boolean; // a dependsOn child exited non-zero (compound tasks have no process)
}

class TaskWatch {
  private readonly states = new Map<string, TaskState>();
  private readonly waiters = new Map<string, ((r: Result) => void)[]>();
  /** Tasks started outside gkeys that light a key (gkeys.taskKeys). */
  private readonly external = new Map<string, { key: string; execution: vscode.TaskExecution }>();

  constructor(private readonly leds: Leds, private readonly busy: (key: string) => boolean) {}

  register(): vscode.Disposable[] {
    return [
      vscode.tasks.onDidStartTask(e => this.started(e.execution)),
      vscode.tasks.onDidEndTaskProcess(e => {
        const id = taskId(e.execution.task);
        const state = this.state(id);
        state.processEnded = true;
        state.exitCode = e.exitCode;
        if (e.exitCode) {
          for (const other of this.states.values()) if (other !== state) other.childFailed = true;
        }
      }),
      vscode.tasks.onDidEndTask(e => void this.ended(e.execution.task)),
    ];
  }

  private state(id: string): TaskState {
    let s = this.states.get(id);
    if (!s) this.states.set(id, s = { processEnded: false, childFailed: false });
    return s;
  }

  private started(execution: vscode.TaskExecution): void {
    const id = taskId(execution.task);
    this.states.set(id, { processEnded: false, childFailed: false });
    if (this.waiters.has(id)) return; // part of a run, which lights its own key
    const key = new Project(undefined).setting<string>('taskKeys')[execution.task.name];
    if (!key || this.busy(key)) return;
    this.external.set(id, { key, execution });
    void this.leds.set(key, 'running');
  }

  private async ended(task: vscode.Task): Promise<void> {
    const id = taskId(task);
    const state = this.state(id);
    const waiting = this.waiters.get(id) ?? [];
    const external = this.external.get(id);
    this.waiters.delete(id);
    this.external.delete(id);
    await settle();
    if (this.states.get(id) === state) this.states.delete(id);
    const result: Result = !state.processEnded ? (state.childFailed ? 'failed' : 'ok')
      : state.exitCode === 0 ? 'ok'
      : state.exitCode === undefined ? 'stopped' : 'failed';
    if (result === 'failed' && (waiting.length || external)
        && vscode.workspace.getConfiguration('gkeys').get<boolean>('showProblemsOnFailure', true)) {
      showFailure(task);
    }
    for (const resolve of waiting) resolve(result);
    if (external && !this.busy(external.key)) {
      void this.leds.set(external.key,
        result === 'ok' ? 'success' : result === 'failed' ? 'failed' : 'idle');
    }
  }

  /** Runs a task and waits for it. One that is already running is joined, not restarted. */
  async execute(run: Run, task: vscode.Task): Promise<Result> {
    const id = taskId(task);
    const running = vscode.tasks.taskExecutions.some(x => taskId(x.task) === id);
    let resolve!: (r: Result) => void;
    const done = new Promise<Result>(r => { resolve = r; });
    // registered first: a quick task can end before executeTask returns
    this.waiters.set(id, [...this.waiters.get(id) ?? [], resolve]);
    if (!running) {
      try {
        const execution = await vscode.tasks.executeTask(task);
        run.onStop(() => execution.terminate()); // only the run that started it ends it
      } catch (e) {
        this.waiters.delete(id);
        throw e;
      }
    }
    return done;
  }

  stopExternal(key: string): boolean {
    const mine = [...this.external.values()].filter(x => x.key === key);
    for (const x of mine) x.execution.terminate();
    return mine.length > 0;
  }
}

interface Capture {
  /** Session names to expect; undefined accepts any (F5 / Ctrl+F5). */
  names: string[] | undefined;
  claimed: string[];
  live: Map<string, vscode.DebugSession>;
  /** Other sessions that started meanwhile: some debuggers rename their session. */
  others: vscode.DebugSession[];
  /** Those of `others` that have already ended, and how. */
  ended: Map<string, Result>;
  started: boolean;
  launched: boolean;
  cancelled: boolean;
  result: Result;
  onStarted: () => void;
  resolve: (r: Result) => void;
}

const rootOf = (s: vscode.DebugSession): vscode.DebugSession =>
  s.parentSession ? rootOf(s.parentSession) : s;

class DebugWatch {
  private readonly claiming = new Set<Capture>();
  private readonly captures = new Set<Capture>();
  /** What the debug adapters reported, by root session id. */
  private readonly outcomes = new Map<string, { crashed?: boolean; stoppedByUser?: boolean }>();
  /** Sessions started outside gkeys that light gkeys.debugKey. */
  private readonly external = new Map<string, { key: string; session: vscode.DebugSession }>();

  constructor(private readonly leds: Leds, private readonly busy: (key: string) => boolean) {}

  register(): vscode.Disposable[] {
    return [
      vscode.debug.onDidStartDebugSession(s => this.started(s)),
      vscode.debug.onDidTerminateDebugSession(s => void this.terminated(s)),
      vscode.debug.registerDebugAdapterTrackerFactory('*', {
        createDebugAdapterTracker: session => {
          const id = rootOf(session).id;
          let outcome = this.outcomes.get(id);
          if (!outcome) this.outcomes.set(id, outcome = {});
          let over = false;
          return {
            onWillReceiveMessage: (m: any) => {
              // these also follow a normal end, as clean-up
              if (!over && ['terminate', 'disconnect', 'restart'].includes(m?.command)) {
                outcome.stoppedByUser = true;
              }
            },
            onDidSendMessage: (m: any) => {
              if (m?.type !== 'event') return;
              if (m.event === 'exited' && m.body?.exitCode) outcome.crashed = true;
              if (m.event === 'exited' || m.event === 'terminated') over = true;
            },
          };
        },
      }),
    ];
  }

  private started(session: vscode.DebugSession): void {
    if (session.parentSession) return; // child sessions (e.g. JS workers) belong to the parent
    const name = session.configuration.name;
    // a stopped launch that is still starting must not take a newer one's session
    const waiting = [...this.claiming].sort((a, b) => Number(a.cancelled) - Number(b.cancelled));
    const capture = waiting.find(c => c.names?.includes(name) && !c.claimed.includes(name))
      ?? waiting.find(c => !c.names);
    if (capture) {
      this.attach(capture, session);
      return;
    }
    for (const c of waiting) c.others.push(session);
    const key = vscode.workspace.getConfiguration('gkeys').get<string>('debugKey', '');
    if (!key || this.busy(key)) return;
    this.external.set(session.id, { key, session });
    void this.leds.set(key, 'active');
  }

  private attach(capture: Capture, session: vscode.DebugSession): void {
    if (capture.cancelled) {
      void vscode.debug.stopDebugging(session);
      return;
    }
    capture.claimed.push(session.configuration.name);
    capture.live.set(session.id, session);
    capture.started = true;
    capture.onStarted();
  }

  private async terminated(session: vscode.DebugSession): Promise<void> {
    const external = this.external.get(session.id);
    if (external) {
      this.external.delete(session.id);
      if (!this.busy(external.key) && ![...this.external.values()].some(x => x.key === external.key)) {
        void this.leds.set(external.key, 'idle');
      }
    }
    if (session.parentSession) return;
    await settle();
    const outcome = this.outcomes.get(session.id);
    this.outcomes.delete(session.id);
    // stopping a program often gives it a non-zero exit code; that is not a failure
    const result: Result = outcome?.stoppedByUser ? 'stopped' : outcome?.crashed ? 'failed' : 'ok';
    for (const c of this.captures) {
      if (c.live.has(session.id)) this.remove(c, session.id, result);
      else if (c.others.includes(session)) c.ended.set(session.id, result);
    }
  }

  private remove(c: Capture, id: string, result: Result): void {
    c.live.delete(id);
    if (result === 'failed' || c.result === 'ok') c.result = result;
    this.finishIfDone(c);
  }

  private finishIfDone(c: Capture): void {
    if (c.launched && c.started && !c.live.size) c.resolve(c.result);
  }

  async launch(run: Run, project: Project, name: string, noDebug: boolean,
               onStarted: () => void): Promise<Result> {
    const launch = project.launches().find(l => l.name === name);
    if (name && !launch) throw new Error(`no launch configuration named "${name}"`);
    let resolve!: (r: Result) => void;
    const done = new Promise<Result>(r => { resolve = r; });
    const capture: Capture = {
      names: launch?.sessionNames, claimed: [], live: new Map(), others: [], ended: new Map(),
      started: false, launched: false, cancelled: false, result: 'ok', onStarted, resolve,
    };
    this.claiming.add(capture);
    this.captures.add(capture);
    run.onStop(() => {
      capture.cancelled = true;
      for (const s of capture.live.values()) void vscode.debug.stopDebugging(s);
      if (!capture.started) this.stopPreLaunch(launch?.preLaunchTasks ?? []);
    });
    try {
      if (launch) {
        const ok = await vscode.debug.startDebugging(launch.folder, name, { noDebug });
        if (!ok && !capture.started) return run.cancelled ? 'stopped' : 'failed';
      } else {
        await vscode.commands.executeCommand(
          noDebug ? 'workbench.action.debug.run' : 'workbench.action.debug.start');
      }
      await this.awaitSession(capture);
      this.claiming.delete(capture);
      if (!capture.started) return 'stopped';
      capture.launched = true;
      this.finishIfDone(capture);
      return await Promise.race([done, run.stopped]);
    } finally {
      this.claiming.delete(capture);
      this.captures.delete(capture);
    }
  }

  /** Gives up when no session appears and no task is running that could precede one. */
  private async awaitSession(c: Capture): Promise<void> {
    for (let waited = 0, idle = 0; !c.started && !c.cancelled && idle < 15000; waited += 250) {
      await sleep(250);
      idle = vscode.tasks.taskExecutions.length ? 0 : idle + 250;
      if (!c.started && waited >= 500) {
        for (const s of c.others.splice(0)) {
          const lit = this.external.get(s.id);
          if (lit) {
            this.external.delete(s.id);
            void this.leds.set(lit.key, 'idle');
          }
          this.attach(c, s);
          const result = c.ended.get(s.id);
          if (result) this.remove(c, s.id, result);
        }
      }
    }
  }

  private stopPreLaunch(labels: string[]): void {
    for (const x of vscode.tasks.taskExecutions) {
      if (labels.includes(x.task.name) || labels.includes(taskLabel(x.task))
          || (labels.includes('${defaultBuildTask}') && isDefaultBuild(x.task))) {
        x.terminate();
      }
    }
  }

  stopExternal(key: string): boolean {
    const mine = [...this.external.values()].filter(x => x.key === key);
    for (const x of mine) void vscode.debug.stopDebugging(x.session);
    return mine.length > 0;
  }
}

export class Runner {
  private readonly tasks: TaskWatch;
  private readonly debug: DebugWatch;

  constructor(private readonly leds: Leds, busy: (key: string) => boolean) {
    this.tasks = new TaskWatch(leds, busy);
    this.debug = new DebugWatch(leds, busy);
  }

  register(): vscode.Disposable[] {
    return [...this.tasks.register(), ...this.debug.register()];
  }

  /** Stops what a key shows but gkeys didn't start (gkeys.taskKeys, gkeys.debugKey). */
  stopExternal(key: string): boolean {
    const task = this.tasks.stopExternal(key);
    return this.debug.stopExternal(key) || task;
  }

  /**
   * Runs the steps in order until one fails. The key breathes while a job runs and is
   * solid while a program does. Returns whether the last step was a program.
   */
  async execute(run: Run, project: Project, steps: Step[])
    : Promise<{ result: Result; program: boolean }> {
    let program = false;
    for (const step of steps) {
      if (run.cancelled) return { result: 'stopped', program };
      program = 'run' in step || 'debug' in step || ('task' in step && !!step.keepsRunning);
      void this.leds.set(run.key, 'task' in step && step.keepsRunning ? 'active' : 'running');
      const result = await Promise.race([this.step(run, project, step), run.stopped]);
      if (result !== 'ok') return { result, program };
    }
    return { result: 'ok', program };
  }

  private async step(run: Run, project: Project, step: Step): Promise<Result> {
    if ('task' in step) {
      const task = await project.findTask(step.task);
      if (!task) throw new Error(`no task named "${step.task}" in this project`);
      return run.cancelled ? 'stopped' : this.tasks.execute(run, task);
    }
    if ('run' in step || 'debug' in step) {
      const noDebug = 'run' in step;
      return this.debug.launch(run, project, 'run' in step ? step.run : step.debug, noDebug,
        () => { if (!run.cancelled) void this.leds.set(run.key, 'active'); });
    }
    if ('command' in step) {
      // internal git commands take the cancellation token and may return 'stopped'
      const args = step.args ?? (step.command === 'gkeys.gitStageAndGenerate'
        || step.command === 'gkeys.gitCommitAndPush' ? [run.token] : []);
      const res = await vscode.commands.executeCommand(step.command, ...args);
      if (res === 'stopped') return 'stopped';
      return typeof res === 'number' && res !== 0 ? 'failed' : 'ok';
    }
    throw new Error('action references are expanded before running');
  }
}
