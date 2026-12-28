// 只探测可执行文件，不修改 PATH、Git 配置或系统权限。
const path = require("node:path");
const {spawnSync} = require("node:child_process");

function gitCandidates() {
  const commands = ["git"];
  if (process.platform === "win32") {
    for (const root of [process.env.ProgramFiles, process.env["ProgramFiles(x86)"]]) {
      if (!root) continue;
      commands.push(path.join(root, "Git", "cmd", "git.exe"));
      commands.push(path.join(root, "Git", "bin", "git.exe"));
    }
  }
  return [...new Set(commands)];
}

function findGit(commands = gitCandidates(), run = spawnSync) {
  for (const command of commands) {
    const probe = run(command, ["--version"], {encoding: "utf8", windowsHide: true});
    if (probe.error) {
      if (probe.error.code === "ENOENT") continue;
      throw probe.error;
    }
    if (probe.status !== 0) {
      throw Error("Git 探测失败：" + (probe.stderr || "退出码 " + probe.status));
    }
    return command;
  }
  return null;
}

module.exports = {gitCandidates, findGit};
