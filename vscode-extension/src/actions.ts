import * as vscode from 'vscode';
import { GENERATE_COMMIT_COMMAND, hasRepositories } from './git';

/**
 * What an action ("build", "run", "installer"...) means in the open project.
 *
 * `gkeys.actions` in the settings is the authority. An action not defined there is worked
 * out from tasks.json and launch.json, and asked once if that leaves a choice.
 */

export type Step =
  | { task: string; keepsRunning?: boolean }
  | { run: string }    // launch configuration without the debugger; '' = what Ctrl+F5 does
  | { debug: string }  // launch configuration with the debugger; '' = what F5 does
  | { command: string; args?: unknown[] }
  | { action: string };

const STEP_KINDS = ['task', 'run', 'debug', 'command', 'action'] as const;

export interface Launch {
  name: string;
  /** Folder to pass to startDebugging; undefined for one defined in a .code-workspace file. */
  folder: vscode.WorkspaceFolder | undefined;
  /** Names its debug sessions will have (a compound has one per member). */
  sessionNames: string[];
  preLaunchTasks: string[];
}

export function taskLabel(t: vscode.Task): string {
  return t.source === 'Workspace' ? t.name : `${t.source}: ${t.name}`;
}

const isBuild = (t: vscode.Task) => t.group?.id === vscode.TaskGroup.Build.id;

export function isDefaultBuild(t: vscode.Task): boolean {
  return isBuild(t) && !!t.group?.isDefault;
}

/**
 * Detected task types that extensions offer in any folder, with the files that make them
 * this project's own. CMake Tools gives every folder "CMake: build" once it is active
 * (fetching tasks activates it); the C/C++ extension's tasks build the active file.
 */
const NEEDS_FILES: Record<string, { files: string[]; setting?: [string, string] }> = {
  cmake: { files: ['CMakeLists.txt', 'CMakePresets.json', 'CMakeUserPresets.json'],
           setting: ['cmake', 'sourceDirectory'] },
  cppbuild: { files: [] },
};

async function commandExists(id: string): Promise<boolean> {
  // getCommands misses those of extensions that haven't been activated yet
  return (await vscode.commands.getCommands(true)).includes(id)
    || vscode.extensions.all.some(e =>
      e.packageJSON?.contributes?.commands?.some((c: any) => c.command === id));
}

/** The workspace folder a key press is about, with its tasks and launch configurations. */
export class Project {
  private fetched?: Thenable<vscode.Task[]>;
  private own?: Promise<vscode.Task[]>;

  constructor(readonly folder: vscode.WorkspaceFolder | undefined) {}

  /** In multi-root workspaces: the folder of the active editor, else the first. */
  static active(): Project {
    const uri = vscode.window.activeTextEditor?.document.uri;
    return new Project((uri && vscode.workspace.getWorkspaceFolder(uri))
      ?? vscode.workspace.workspaceFolders?.[0]);
  }

  /** An object setting, merged entry by entry so a project only states what differs. */
  setting<T>(name: string): Record<string, T> {
    const i = vscode.workspace.getConfiguration('gkeys', this.folder?.uri)
      .inspect<Record<string, T>>(name);
    return { ...i?.defaultValue, ...i?.globalValue, ...i?.workspaceValue, ...i?.workspaceFolderValue };
  }

  async tasks(): Promise<vscode.Task[]> {
    this.fetched ??= vscode.tasks.fetchTasks();
    const own = this.folder?.uri.toString();
    return (await this.fetched).filter(t =>
      typeof t.scope !== 'object' || t.scope.uri.toString() === own);
  }

  /**
   * The tasks that are this project's setup: tasks.json, and detected tasks unless their
   * type is one offered everywhere (NEEDS_FILES) and the project lacks its files. Only
   * these are chosen without asking or light a key; a pick may still choose any task.
   */
  ownTasks(): Promise<vscode.Task[]> {
    this.own ??= (async () => {
      const tasks = await this.tasks();
      const keep = await Promise.all(tasks.map(t => this.isOwn(t)));
      return tasks.filter((_, i) => keep[i]);
    })();
    return this.own;
  }

  private async isOwn(t: vscode.Task): Promise<boolean> {
    const type = t.definition?.type;
    const needs = t.source === 'Workspace' ? undefined : NEEDS_FILES[type];
    if (!needs) return true;
    // a tasks.json entry of this type (customizing a detected task) is setup too
    const configured = vscode.workspace.getConfiguration('tasks', this.folder?.uri).get<any[]>('tasks');
    if (Array.isArray(configured) && configured.some(c => c?.type === type)) return true;
    if (needs.setting) {
      const i = vscode.workspace.getConfiguration(needs.setting[0], this.folder?.uri)
        .inspect(needs.setting[1]);
      if (i?.workspaceValue !== undefined || i?.workspaceFolderValue !== undefined) return true;
    }
    const folder = this.folder;
    if (!folder) return false;
    const found = await Promise.all(needs.files.map(f =>
      Promise.resolve(vscode.workspace.fs.stat(vscode.Uri.joinPath(folder.uri, f)))
        .then(() => true, () => false)));
    return found.some(Boolean);
  }

  /** By label ("build installer") or, for detected tasks, "source: name" ("npm: dev"). */
  async findTask(label: string): Promise<vscode.Task | undefined> {
    const tasks = await this.tasks();
    return tasks.find(t => t.name === label && t.source === 'Workspace')
      ?? tasks.find(t => taskLabel(t) === label)
      ?? tasks.find(t => t.name === label);
  }

  launches(): Launch[] {
    const cfg = vscode.workspace.getConfiguration('launch', this.folder?.uri);
    const read = (key: string): { value: any; folder: vscode.WorkspaceFolder | undefined }[] => {
      const i = cfg.inspect<any[]>(key);
      if (!vscode.workspace.workspaceFile) {
        return (cfg.get<any[]>(key) ?? []).map(value => ({ value, folder: this.folder }));
      }
      return [
        ...(i?.workspaceFolderValue ?? []).map(value => ({ value, folder: this.folder })),
        ...(i?.workspaceValue ?? []).map(value => ({ value, folder: undefined })),
      ];
    };
    const configs = read('configurations').filter(c => typeof c.value?.name === 'string');
    const preLaunch = (...values: any[]): string[] =>
      values.map(v => v?.preLaunchTask).filter(t => typeof t === 'string');
    const out: Launch[] = configs.map(({ value, folder }) => ({
      name: value.name, folder, sessionNames: [value.name], preLaunchTasks: preLaunch(value),
    }));
    for (const { value, folder } of read('compounds')) {
      if (typeof value?.name !== 'string' || !Array.isArray(value.configurations)) continue;
      const names: string[] = value.configurations.map((c: any) => typeof c === 'string' ? c : c?.name);
      const members = configs.map(c => c.value).filter(c => names.includes(c.name));
      out.push({
        name: value.name, folder, sessionNames: names,
        preLaunchTasks: preLaunch(value, ...members),
      });
    }
    return out;
  }
}

function toSteps(action: string, definition: unknown): Step[] {
  const steps = Array.isArray(definition) ? definition : [definition];
  for (const s of steps) {
    const kinds = STEP_KINDS.filter(k => s && typeof s === 'object' && k in s);
    if (kinds.length !== 1 || typeof (s as any)[kinds[0]] !== 'string') {
      throw new Error(`gkeys.actions.${action}: each step needs exactly one of `
        + `${STEP_KINDS.join(', ')}, with a text value.`);
    }
  }
  return steps as Step[];
}

export class Planner {
  constructor(private readonly memory: vscode.Memento) {}

  /**
   * The steps of an action, with references to other actions expanded.
   * With `ask` it prompts when needed; undefined means there is no answer (yet).
   */
  async plan(project: Project, action: string, ask?: vscode.CancellationToken,
             seen: string[] = []): Promise<Step[] | undefined> {
    if (seen.includes(action)) {
      throw new Error(`gkeys.actions: ${[...seen, action].join(' -> ')} refers to itself.`);
    }
    const definition = project.setting<unknown>('actions')[action];
    if (definition !== undefined) {
      const out: Step[] = [];
      for (const step of toSteps(action, definition)) {
        if (!('action' in step)) {
          out.push(step);
          continue;
        }
        const inner = await this.plan(project, step.action, ask, [...seen, action]);
        if (!inner) return undefined;
        out.push(...inner);
      }
      return out;
    }

    if (action === 'stageAndMessage') return [{ command: 'gkeys.gitStageAndGenerate' }];
    if (action === 'commitAndPush') return [{ command: 'gkeys.gitCommitAndPush' }];

    const target = this.remembered(project, action, await this.validTargets(project, action))
      ?? await this.automatic(project, action)
      ?? (ask ? await this.choose(project, action, ask) : undefined);
    if (!target) return undefined;
    if (action !== 'run' && action !== 'debug') return [target];
    return [...await this.buildBefore(project, target, [...seen, action]), target];
  }

  /**
   * Whether this project is set up for an action, without asking anything. A choice still
   * to be made counts only between things that clearly fit the action. VS Code's own F5
   * for the open file is not setup, unless chosen in the settings or a pick.
   */
  async available(project: Project, action: string, seen: string[] = []): Promise<boolean> {
    if (seen.includes(action)) return false;
    const definition = project.setting<unknown>('actions')[action];
    if (definition !== undefined) {
      let steps: Step[];
      try {
        steps = toSteps(action, definition);
      } catch {
        return false;
      }
      for (const step of steps) {
        const ok = 'action' in step
          ? await this.available(project, step.action, [...seen, action])
          : 'task' in step ? !!await project.findTask(step.task)
          : 'command' in step ? await commandExists(step.command)
          : this.canLaunch(project, 'run' in step ? step.run : step.debug);
        if (!ok) return false;
      }
      return true;
    }

    if (action === 'stageAndMessage') {
      return hasRepositories(project) && await commandExists(GENERATE_COMMIT_COMMAND);
    }
    if (action === 'commitAndPush') return hasRepositories(project);

    if (this.remembered(project, action, await this.validTargets(project, action))) return true;
    const found = await this.automatic(project, action);
    // an empty name is the fallback for a project that has nothing to launch
    if (found && !('run' in found && !found.run) && !('debug' in found && !found.debug)) {
      return true;
    }
    if (action === 'build') return (await project.ownTasks()).some(isBuild);
    return (action === 'run' || action === 'debug') && project.launches().length > 0;
  }

  /** An empty name leaves the choice to VS Code (F5), so there is nothing to look up. */
  private canLaunch(project: Project, name: string): boolean {
    return !name || project.launches().some(l => l.name === name);
  }

  /**
   * The build that automatic "run" and "debug" start with. Explicit definitions get none:
   * they say what runs. Never asks; a project without a known build just runs.
   */
  private async buildBefore(project: Project, program: Step, seen: string[]): Promise<Step[]> {
    const name = 'run' in program ? program.run : 'debug' in program ? program.debug : undefined;
    if (name !== undefined) {
      // VS Code's own choice, or a configuration that already builds
      const launch = project.launches().find(l => l.name === name);
      if (!launch || launch.preLaunchTasks.length) return [];
    }
    const build = await this.plan(project, 'build', undefined, seen) ?? [];
    return build.some(s => 'task' in s && 'task' in program && s.task === program.task) ? [] : build;
  }

  /** What follows from the project's files without asking. */
  private async automatic(project: Project, action: string): Promise<Step | undefined> {
    const tasks = await project.ownTasks();
    const named = tasks.find(t => t.name.toLowerCase() === action.toLowerCase());
    const launches = project.launches();
    if (action === 'build') {
      const builds = tasks.filter(isBuild);
      const task = tasks.find(isDefaultBuild) ?? named ?? (builds.length === 1 ? builds[0] : undefined);
      return task && { task: taskLabel(task) };
    }
    if (action === 'run') {
      if (named) return { task: taskLabel(named), keepsRunning: true };
      if (launches.length === 1) return { run: launches[0].name };
      return !launches.length && !tasks.length ? { run: '' } : undefined;
    }
    if (action === 'debug') {
      if (launches.length === 1) return { debug: launches[0].name };
      return launches.length ? undefined : { debug: '' };
    }
    if (named) return { task: taskLabel(named) };
    const launch = launches.find(l => l.name.toLowerCase() === action.toLowerCase());
    return launch && { run: launch.name };
  }

  /** Everything that can be picked for an action. */
  private async validTargets(project: Project, action: string)
    : Promise<(vscode.QuickPickItem & { step: Step })[]> {
    const tasks = [...await project.tasks()];
    if (action === 'build') tasks.sort((a, b) => Number(isBuild(b)) - Number(isBuild(a)));
    const taskItems = action === 'debug' ? [] : tasks.map(t => ({
      label: `$(tools) ${taskLabel(t)}`,
      description: isBuild(t) ? 'build task' : 'task',
      step: (action === 'run' ? { task: taskLabel(t), keepsRunning: true }
        : { task: taskLabel(t) }) as Step,
    }));
    if (action === 'build') return taskItems;

    const launchItems = project.launches().map(l => ({
      label: `$(${action === 'debug' ? 'debug-alt' : 'play'}) ${l.name}`,
      description: 'launch configuration',
      step: (action === 'debug' ? { debug: l.name } : { run: l.name }) as Step,
    }));
    if (action === 'run') {
      return [...launchItems, ...taskItems,
        { label: '$(play) What Ctrl+F5 does', description: 'VS Code decides', step: { run: '' } }];
    }
    if (action === 'debug') {
      return [...launchItems,
        { label: '$(debug-alt) What F5 does', description: 'VS Code decides', step: { debug: '' } }];
    }
    return [...taskItems, ...launchItems];
  }

  private memoryKey(project: Project, action: string): string {
    return `target:${project.folder?.uri.toString() ?? ''}:${action}`;
  }

  /** The earlier pick, unless its task or configuration is gone. */
  private remembered(project: Project, action: string,
                     targets: { step: Step }[]): Step | undefined {
    const step = this.memory.get<Step>(this.memoryKey(project, action));
    const json = JSON.stringify(step);
    return targets.some(t => JSON.stringify(t.step) === json) ? step : undefined;
  }

  forget(project: Project, action: string): Thenable<void> {
    return this.memory.update(this.memoryKey(project, action), undefined);
  }

  async choose(project: Project, action: string,
               token?: vscode.CancellationToken): Promise<Step | undefined> {
    const targets = await this.validTargets(project, action);
    if (!targets.length) {
      const configure = 'Configure Tasks';
      void vscode.window.showWarningMessage(
        `G-Keys: nothing here can do "${action}". Add a task to this project.`, configure)
        .then(c => c === configure
          && vscode.commands.executeCommand('workbench.action.tasks.configureTaskRunner'));
      return undefined;
    }
    const picked = await vscode.window.showQuickPick(targets, {
      placeHolder: `What should "${action}" do in this project?`, ignoreFocusOut: true,
    }, token);
    if (picked) await this.memory.update(this.memoryKey(project, action), picked.step);
    return picked?.step;
  }
}

export function describe(steps: Step[]): string {
  return steps.map(s => {
    if ('task' in s) return `task "${s.task}"`;
    if ('run' in s) return s.run ? `run "${s.run}"` : 'Ctrl+F5';
    if ('debug' in s) return s.debug ? `debug "${s.debug}"` : 'F5';
    if ('command' in s) return `command ${s.command}`;
    return `action ${s.action}`;
  }).join(', then ');
}
