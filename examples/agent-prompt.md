Set up this project for the G-Keys VS Code extension (G9 build & install, G10 build, G11 build & run,
G12 installer (or other release package); G7 stage & AI commit message and G8 commit & push work
automatically for Git repos and submodules with no project setup). It reads .vscode/tasks.json and
launch.json itself:
- One default build task (`"group": {"kind": "build", "isDefault": true}`) that ends
  and exits non-zero on failure. No watch/background task; prefer one shell task over dependsOn.
- One launch configuration that starts the app (run and debug both use it; build runs
  first unless it has a preLaunchTask).
- If the project makes a release/installer/package: a task labelled `installer`.
- If it can be installed on this machine: a task labelled `install` that builds, creates what
  this project installs with, and installs it. That is whatever fits the project: a VS Code
  extension packages its .vsix and installs it; an app runs its installer silently (Inno Setup
  `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART`, MSI `msiexec /i <file> /qn`); a Python package
  runs `pip install .`. Rules:
  - It upgrades the existing install in place: same identity (Inno `AppId`, MSI `UpgradeCode`
    with a `MajorUpgrade` rule, or `msiexec` would fail or put a second copy beside the first),
    same location, and it closes the running installed app first.
  - A single UAC prompt is fine for an installer that needs admin rights. Don't change the
    install scope (per-user / per-machine) to avoid it. Otherwise no prompts: no `pause`, no
    "press a key", no dialogs.
  - A VS Code extension goes into the VS Code build that runs the task, not a hard-coded
    `code` or `code-insiders`: use the CLI in the `bin` folder next to `${execPath}`
    (`code.cmd` or `code-insiders.cmd`; not `new_*`, which is a pending update).
  - Keep it fast: skip the release-only checks `installer` runs (full test suite, signing,
    checks of the packaged files). It only builds what it installs.
  - It ends on its own, leaves nothing running, and exits non-zero if any part fails, the
    installer's exit code included.
Reuse what exists. Only with several launch configurations, add to .vscode/settings.json
`"gkeys.actions": {"run": [{"action": "build"}, {"run": "<name>"}], "debug": [{"action": "build"}, {"debug": "<name>"}]}`.
Verify each task's command in a shell: exit 0, and non-zero after a deliberate break (revert it).
Verifying `install` really installs: it replaces the version installed on this machine. Say
which version that was before you run it. Put its deliberate break before the install step.
Don't commit.
