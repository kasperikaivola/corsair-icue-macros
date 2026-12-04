import * as fs from 'fs';
import * as path from 'path';
import * as vscode from 'vscode';
import type { Project } from './actions';

export interface GitExtension {
  getAPI(version: 1): GitAPI;
}

export interface GitAPI {
  repositories: Repository[];
  onDidOpenRepository: vscode.Event<Repository>;
  onDidCloseRepository: vscode.Event<Repository>;
  getRepository(uri: vscode.Uri): Repository | null;
  openRepository(uri: vscode.Uri): Promise<Repository | null>;
}

export interface Submodule {
  name: string;
  path: string;
  url: string;
}

export interface Remote {
  name: string;
  fetchUrl?: string;
  pushUrl?: string;
  isReadOnly: boolean;
}

export interface Branch {
  name?: string;
  commit?: string;
  ahead?: number;
  behind?: number;
  upstream?: { remote: string; name: string };
}

export interface Change {
  uri: vscode.Uri;
}

export interface Repository {
  rootUri: vscode.Uri;
  inputBox: { value: string };
  state: {
    HEAD?: Branch;
    remotes: Remote[];
    submodules: Submodule[];
    mergeChanges: Change[];
    indexChanges: Change[];
    workingTreeChanges: Change[];
  };
  status(): Promise<void>;
  add(paths: string[]): Promise<void>;
  commit(message: string, opts?: { all?: boolean }): Promise<void>;
  push(remoteName?: string, branchName?: string, setUpstream?: boolean): Promise<void>;
}

export const GENERATE_COMMIT_COMMAND = 'github.copilot.git.generateCommitMessage';

function normPath(fsPath: string): string {
  const resolved = path.resolve(fsPath);
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved;
}

function repoName(repo: Repository): string {
  return path.basename(repo.rootUri.fsPath) || repo.rootUri.fsPath;
}

export async function getGitApi(activate = true): Promise<GitAPI | undefined> {
  const ext = vscode.extensions.getExtension<GitExtension>('vscode.git');
  if (!ext) return undefined;
  if (!ext.isActive) {
    if (!activate) return undefined;
    await ext.activate();
  }
  return ext.exports?.getAPI(1);
}

/**
 * Repositories for the active project (plus all initialized submodules), ordered
 * bottom-up so submodules are processed before their parent repositories.
 */
export async function collectRepositories(git: GitAPI, project: Project): Promise<Repository[]> {
  const seeds: Repository[] = [];
  const folder = project.folder;
  if (folder) {
    const direct = git.getRepository(folder.uri) ?? await git.openRepository(folder.uri);
    if (direct) seeds.push(direct);
    const prefix = normPath(folder.uri.fsPath) + path.sep;
    for (const r of git.repositories) {
      const p = normPath(r.rootUri.fsPath);
      if (p === normPath(folder.uri.fsPath) || p.startsWith(prefix)) seeds.push(r);
    }
  } else {
    const uri = vscode.window.activeTextEditor?.document.uri;
    const active = uri ? (git.getRepository(uri) ?? await git.openRepository(uri)) : undefined;
    if (active) seeds.push(active);
    else seeds.push(...git.repositories);
  }

  const visited = new Set<string>();
  const ordered: Repository[] = [];
  const visit = async (repo: Repository): Promise<void> => {
    const key = normPath(repo.rootUri.fsPath);
    if (visited.has(key)) return;
    visited.add(key);
    await repo.status();
    for (const sub of repo.state.submodules) {
      const subDir = path.resolve(repo.rootUri.fsPath, sub.path);
      if (!fs.existsSync(path.join(subDir, '.git'))) continue;
      const subUri = vscode.Uri.file(subDir);
      const subRepo = git.getRepository(subUri) ?? await git.openRepository(subUri);
      if (subRepo) await visit(subRepo);
    }
    ordered.push(repo);
  };

  for (const s of seeds) await visit(s);
  return ordered;
}

/** Fast availability check (never activates or prompts). */
export function hasRepositories(project: Project): boolean {
  const ext = vscode.extensions.getExtension<GitExtension>('vscode.git');
  if (!ext?.isActive) return false;
  const git = ext.exports?.getAPI(1);
  if (!git) return false;
  const folder = project.folder;
  if (!folder) return git.repositories.length > 0;
  if (git.getRepository(folder.uri)) return true;
  const root = normPath(folder.uri.fsPath);
  const prefix = root + path.sep;
  return git.repositories.some(r => {
    const p = normPath(r.rootUri.fsPath);
    return p === root || p.startsWith(prefix);
  });
}

async function generateMessage(repo: Repository, token?: vscode.CancellationToken): Promise<void> {
  await vscode.commands.executeCommand(GENERATE_COMMIT_COMMAND, repo.rootUri, undefined, token);
}

function hasAnyChanges(repo: Repository): boolean {
  return repo.state.indexChanges.length > 0 || repo.state.workingTreeChanges.length > 0;
}

/**
 * G7: Stage all changes across the open repository and any initialized submodules,
 * then generate an AI commit message for every repository that has changes.
 */
export async function stageAndGenerateMessages(
  project: Project,
  token?: vscode.CancellationToken,
): Promise<'ok' | 'stopped'> {
  const git = await getGitApi(true);
  if (!git) throw new Error('VS Code Git extension is not available.');
  const repos = await collectRepositories(git, project);
  if (!repos.length) throw new Error('No Git repository is open in this window.');

  const commands = await vscode.commands.getCommands(true);
  if (!commands.includes(GENERATE_COMMIT_COMMAND)) {
    throw new Error('GitHub Copilot commit message generator is not available.');
  }

  await vscode.commands.executeCommand('workbench.view.scm');

  const dirty: Repository[] = [];
  for (const repo of repos) {
    if (token?.isCancellationRequested) return 'stopped';
    if (repo.state.mergeChanges.length > 0) {
      throw new Error(`Resolve merge conflicts in ${repoName(repo)} first.`);
    }
    await repo.add([]);
    await repo.status();
    if (hasAnyChanges(repo)) dirty.push(repo);
  }

  if (!dirty.length) {
    vscode.window.setStatusBarMessage('G-Keys: No changes to stage.', 5000);
    return 'ok';
  }

  for (const repo of dirty) {
    if (token?.isCancellationRequested) return 'stopped';
    await generateMessage(repo, token);
    if (token?.isCancellationRequested) return 'stopped';
    if (!repo.inputBox.value.trim()) {
      throw new Error(`No commit message generated for ${repoName(repo)}.`);
    }
  }

  vscode.window.setStatusBarMessage(
    `G-Keys: Staged & generated commit message for ${dirty.length} ${dirty.length === 1 ? 'repo' : 'repos'}.`,
    5000,
  );
  return 'ok';
}

function pickRemote(repo: Repository): string | undefined {
  const remotes = repo.state.remotes.filter(r => !r.isReadOnly);
  const pool = remotes.length ? remotes : repo.state.remotes;
  return pool.find(r => r.name === 'origin')?.name ?? pool[0]?.name;
}

async function pushRepo(repo: Repository): Promise<boolean> {
  const head = repo.state.HEAD;
  if (!head?.name) return false;
  const needsPush = (head.ahead ?? 0) > 0 || !head.upstream;
  if (!needsPush) return false;
  if (head.upstream) {
    await repo.push(head.upstream.remote, `${head.name}:${head.upstream.name}`);
    return true;
  }
  const remote = pickRemote(repo);
  if (!remote) {
    throw new Error(`Repository "${repoName(repo)}" has no remote configured.`);
  }
  await repo.push(remote, head.name, true);
  return true;
}

/**
 * G8: Commit staged changes and push to remote across submodules (first) and the parent
 * repository. Updated submodule pointers created here are staged into their parent.
 */
export async function commitAndPush(
  project: Project,
  token?: vscode.CancellationToken,
): Promise<'ok' | 'stopped'> {
  const git = await getGitApi(true);
  if (!git) throw new Error('VS Code Git extension is not available.');
  const repos = await collectRepositories(git, project);
  if (!repos.length) throw new Error('No Git repository is open in this window.');

  const hasGenerator = (await vscode.commands.getCommands(true)).includes(GENERATE_COMMIT_COMMAND);
  const committedPaths = new Set<string>();
  let committedCount = 0;
  let pushedCount = 0;

  for (const repo of repos) {
    if (token?.isCancellationRequested) return 'stopped';
    await repo.status();
    if (repo.state.mergeChanges.length > 0) {
      throw new Error(`Resolve merge conflicts in ${repoName(repo)} first.`);
    }

    // If a child submodule was just committed in this run, stage its updated pointer here.
    const updatedSubs = repo.state.submodules
      .map(s => path.resolve(repo.rootUri.fsPath, s.path))
      .filter(p => committedPaths.has(normPath(p)));
    if (updatedSubs.length) {
      await repo.add(updatedSubs);
      await repo.status();
    }

    if (repo.state.indexChanges.length > 0) {
      if (!repo.state.HEAD?.name) {
        throw new Error(`${repoName(repo)} is on a detached HEAD; check out a branch first.`);
      }
      let message = repo.inputBox.value.trim();
      if (!message && updatedSubs.length && hasGenerator) {
        await generateMessage(repo, token);
        if (token?.isCancellationRequested) return 'stopped';
        message = repo.inputBox.value.trim();
      }
      if (!message) {
        const entered = await vscode.window.showInputBox({
          prompt: `Commit message for ${repoName(repo)}`,
          placeHolder: `Message (commit on "${repo.state.HEAD.name}")`,
          ignoreFocusOut: true,
        });
        if (!entered?.trim()) return 'stopped';
        message = entered.trim();
      }
      await repo.commit(message);
      await repo.status();
      committedPaths.add(normPath(repo.rootUri.fsPath));
      committedCount++;
    }

    if (token?.isCancellationRequested) return 'stopped';
    if (await pushRepo(repo)) pushedCount++;
  }

  const summary = committedCount || pushedCount
    ? `G-Keys: Committed ${committedCount}, pushed ${pushedCount} ${Math.max(committedCount, pushedCount) === 1 ? 'repo' : 'repos'}.`
    : 'G-Keys: Nothing to commit or push.';
  vscode.window.setStatusBarMessage(summary, 5000);
  return 'ok';
}
