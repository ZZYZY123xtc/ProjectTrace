const test = require("node:test");
const assert = require("node:assert/strict");
const {findGit} = require("./git_command.cjs");
const missing = () => ({error: Object.assign(Error("not found"), {code: "ENOENT"})});

test("可用的 PATH 命令直接使用，不经过 shell", () => {
  const calls = [];
  const command = findGit(["git"], (...args) => {
    calls.push(args);
    return {status: 0, stdout: "git version synthetic", stderr: ""};
  });
  assert.equal(command, "git");
  assert.deepEqual(calls[0][1], ["--version"]);
  assert.notEqual(calls[0][2].shell, true);
});

test("PATH 找不到时可使用包含空格的 Git 安装路径", () => {
  const installed = "C:/Program Files/Git/cmd/git.exe";
  const command = findGit(["git", installed], name => name === "git" ? missing() : {status: 0});
  assert.equal(command, installed);
});

test("所有候选都为 ENOENT 时明确返回缺失", () => {
  assert.equal(findGit(["git", "synthetic/missing/git.exe"], missing), null);
});

test("权限错误和 Git 自身失败不能伪装成依赖缺失", () => {
  const denied = Object.assign(Error("permission denied"), {code: "EACCES"});
  assert.throws(() => findGit(["git"], () => ({error: denied})), error => error === denied);
  assert.throws(() => findGit(["git"], () => ({status: 1, stderr: "synthetic failure"})), /Git 探测失败/);
});
