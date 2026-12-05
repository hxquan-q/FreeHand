// Cross-platform desktop smoke entrypoint; npm scripts cannot use POSIX environment assignments on Windows.
const { spawnSync } = require("node:child_process");
const electron = require("electron");

const done = spawnSync(electron, ["."], {
  stdio: "inherit",
  env: { ...process.env, FREEHAND_DESKTOP_SMOKE: "1" },
});
if (done.error) throw done.error;
process.exit(done.status ?? 1);
