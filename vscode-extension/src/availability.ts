import * as vscode from 'vscode';
import { Planner, Project } from './actions';
import { APP, request, WINDOW } from './daemon';
import { getGitApi } from './git';

/**
 * Tells the daemon which keys have something to do in this window, and when this window
 * is the one in front, so that the keys always show the focused window.
 */

/** Files that task detection and launch configurations come from. */
const PROJECT_FILES = '**/{tasks.json,launch.json,package.json,Makefile,CMakeLists.txt,'
  + 'platformio.ini,Cargo.toml,build.gradle,build.gradle.kts,*.csproj,*.sln,*.slnx}';
/** Repeats the report, for a daemon that was restarted. */
const HEARTBEAT_MS = 10000;
/** Some task providers only have their tasks a while after startup. */
const RESCAN_AFTER_MS = [10000, 60000];

export class Availability {
  private project?: Project; // kept so tasks aren't detected again for every change
  private stale = true;
  private keys?: Record<string, boolean>;
  private pending?: ReturnType<typeof setTimeout>;
  private latest = 0;
  private closed = false;
  private focused = false;
  private gitWatched = false;

  constructor(private readonly planner: Planner,
              private readonly running: (key?: string) => boolean) {}

  register(): vscode.Disposable[] {
    const rescan = (uri?: vscode.Uri) => {
      if (!uri?.path.includes('/node_modules/')) this.refresh(true);
    };
    const gitDisposables: vscode.Disposable[] = [];
    const watchGit = () => {
      if (this.gitWatched || this.closed) return;
      void getGitApi(false).then(git => {
        if (!git || this.gitWatched || this.closed) return;
        this.gitWatched = true;
        gitDisposables.push(
          git.onDidOpenRepository(() => this.refresh()),
          git.onDidCloseRepository(() => this.refresh()),
        );
        this.refresh();
      });
    };
    const files = vscode.workspace.createFileSystemWatcher(PROJECT_FILES);
    const heartbeat = setInterval(() => this.send(), HEARTBEAT_MS);
    const later = RESCAN_AFTER_MS.map(ms => setTimeout(() => { watchGit(); this.refresh(true); }, ms));
    this.focusChanged(vscode.window.state.focused); // at once: detecting tasks takes a while
    watchGit();
    this.refresh(true);
    return [
      files,
      files.onDidCreate(rescan),
      files.onDidChange(rescan),
      files.onDidDelete(rescan),
      vscode.workspace.onDidChangeWorkspaceFolders(() => this.refresh(true)),
      vscode.workspace.onDidChangeConfiguration(e => {
        if (['gkeys', 'tasks', 'launch'].some(s => e.affectsConfiguration(s))) this.refresh(true);
      }),
      vscode.extensions.onDidChange(() => { watchGit(); this.refresh(true); }),
      // in multi-root workspaces the project follows the active editor
      vscode.window.onDidChangeActiveTextEditor(() => this.refresh()),
      vscode.window.onDidChangeWindowState(s => this.focusChanged(s.focused)),
      {
        dispose: () => {
          clearInterval(heartbeat);
          for (const timer of [...later, this.pending]) clearTimeout(timer);
          for (const d of gitDisposables) d.dispose();
        },
      },
    ];
  }

  private focusChanged(focused: boolean): void {
    const gained = focused && !this.focused;
    this.focused = focused;
    if (gained) this.send(true);
  }

  /** Works the keys out again shortly; `rescan` also detects the tasks again. */
  refresh(rescan = false): void {
    if (this.closed) return;
    this.stale ||= rescan;
    clearTimeout(this.pending);
    this.pending = setTimeout(() => void this.update(), 300);
  }

  private async update(): Promise<void> {
    const turn = ++this.latest;
    const folder = Project.active().folder;
    if (this.stale || !this.project || this.project.folder !== folder) {
      this.project = new Project(folder);
      this.stale = false;
    }
    const project = this.project;
    const keys: Record<string, boolean> = {};
    for (const [key, action] of Object.entries(project.setting<string>('keys'))) {
      try {
        keys[key] = !!action && (this.running(key)
          || (action === 'stop' && !(action in project.setting('actions'))
            ? this.running()
            : await this.planner.available(project, action)));
      } catch {
        keys[key] = true; // unknown: better lit than wrongly off
      }
    }
    if (turn !== this.latest) return; // overtaken by a newer update
    this.keys = keys;
    this.send();
  }

  /** Every window reports, so that the daemon can switch the moment one gets focus. */
  private send(gained = false): void {
    if (this.closed) return;
    request('POST', '/context', {
      id: WINDOW, app: APP, keys: this.keys ?? {},
      focused: vscode.window.state.focused, gained,
    }).catch(() => {}); // no daemon: the heartbeat tries again
  }

  close(): Promise<unknown> {
    this.closed = true;
    clearTimeout(this.pending);
    return request('POST', '/context', { id: WINDOW, keys: null }).catch(() => {});
  }
}
