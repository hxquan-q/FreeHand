// Build the self-contained CLI on the desktop app's target OS/architecture.
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "..", "..");
const exe = process.platform === "win32" ? "freehand.exe" : "freehand";
function run(command, args, options = {}) {
  const done = spawnSync(command, args, { cwd: root, stdio: "inherit", shell: false, ...options });
  if (done.error) throw done.error;
  if (done.status) throw new Error(`${command} exited with status ${done.status}`);
}
function uv(args) {
  try {
    run("uv", args);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    for (const python of ["python", "python3"]) {
      try { return run(python, ["-m", "uv", ...args]); } catch (missing) {
        if (missing.code !== "ENOENT") throw missing;
      }
    }
    throw error;
  }
}
const args = [
  "run", "--with", "pyinstaller", "pyinstaller", "--noconfirm", "--clean", "--onedir", "--name", "freehand",
  "--distpath", "desktop/runtime", "--workpath", "desktop/.pyinstaller", "--specpath", "desktop/.pyinstaller",
  "--collect-all", "freehand", "--collect-all", "anthropic", "--collect-all", "prompt_toolkit",
  "--collect-all", "rich", "--hidden-import", "freehand.terminal_child",
  "--hidden-import", "freehand.__main__",
];
if (process.platform === "win32") args.push("--collect-all", "winpty");
args.push("desktop/bundle_entry.py");
uv(args);
const home = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-bundle-home-"));
try {
  run(path.join(root, "desktop", "runtime", "freehand", exe), ["--version"], { env: { ...process.env, FREEHAND_HOME: home } });
} finally {
  fs.rmSync(home, { recursive: true, force: true });
}
