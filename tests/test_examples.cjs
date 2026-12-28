// 仅验证仓库内合成材料与 Git 元数据，不执行样例脚本，不读取 .env。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const {spawnSync} = require("node:child_process");
const {findGit} = require("./git_command.cjs");
const repo = path.resolve(__dirname, "..");
const examples = path.join(repo, "examples");
const manifest = JSON.parse(fs.readFileSync(path.join(examples, "manifest.json"), "utf8"));
const bytes = name => fs.readFileSync(path.join(examples, name));
const text = name => bytes(name).toString("utf8");
const digest = data => crypto.createHash("sha256").update(data).digest("hex");
const count = name => text(name).trimEnd().split("\n").length - 1;
let gitCommand;

function requireGit(context) {
  if (gitCommand === undefined) gitCommand = findGit();
  if (gitCommand === null) {
    context.skip("GIT_UNAVAILABLE: 找不到 Git 可执行文件，两项 Git 发布检查未验证");
    return false;
  }
  return true;
}

function filesUnder(directory) {
  return fs.readdirSync(directory, {withFileTypes: true}).flatMap(entry => {
    const full = path.join(directory, entry.name);
    assert.equal(entry.isSymbolicLink(), false);
    return entry.isDirectory() ? filesUnder(full) : [path.relative(examples, full).split(path.sep).join("/")];
  });
}
function git(args, input) {
  const result = spawnSync(gitCommand, args, {cwd: repo, input, encoding: "utf8", windowsHide: true});
  if (result.error) throw result.error;
  return result;
}

test("素材清单完整，字节摘要和 LF 换行一致", () => {
  const actual = ["non_slurm", "slurm"].flatMap(name => filesUnder(path.join(examples, name))).sort();
  assert.deepEqual(actual, Object.keys(manifest.files).sort());
  assert.equal(actual.length, 32);
  for (const name of actual) {
    assert.equal(bytes(name).includes(13), false, name + " 不能是 CRLF");
    assert.equal(digest(bytes(name)), manifest.files[name], name);
  }
});

test("日志中的所有历史摘要有可复核的合成字节来源", () => {
  let checked = 0;
  for (const name of Object.keys(manifest.files).filter(name => name.endsWith(".out") || name.endsWith("terminal.txt"))) {
    const project = name.split("/")[0];
    for (const line of text(name).split("\n")) {
      const match = /^([a-f0-9]{64}) [ *](.+)$/.exec(line);
      if (!match) continue;
      const source = manifest.historical[name]?.[match[2]] || project + "/" + match[2];
      assert.equal(digest(bytes(source)), match[1], name + " -> " + source);
      checked++;
    }
  }
  assert.equal(checked, 15);
});

test("样本计数、筛选阈值和失败后残留的表头一致", () => {
  assert.equal(count("non_slurm/data/raw.csv"), 12);
  assert.equal(count("non_slurm/results/selected.csv"), 8);
  assert.equal(count("slurm/02_results/run_73101/selected.csv"), 0);
  assert.equal(count("slurm/versions/selected_73102.csv"), 10);
  assert.equal(count("slurm/02_results/shared/selected.csv"), 6);
  assert.equal(count("slurm/02_results/run_73104/selected.csv"), 8);
  for (const id of ["73102", "73103", "73104"]) {
    const match = /total=(\d+) kept=(\d+) threshold=(\d+)/.exec(text("slurm/00-log/" + id + ".out"));
    const values = text("slurm/01_data/samples.csv").trim().split("\n").slice(1).map(line => Number(line.split(",")[1]));
    assert.equal(values.length, Number(match[1]));
    assert.equal(values.filter(value => value >= Number(match[3])).length, Number(match[2]));
  }
});

test("报告第三行的引用与模拟调度文件均可定位", () => {
  assert.match(text("slurm/03_report/weekly.md").split("\n")[2], /8.*run_73104\/selected.csv/);
  assert.match(text("slurm/03_report/ambiguous.md").split("\n")[2], /shared\/selected.csv/);
  const rows = text("slurm/00-log/sacct.psv").trimEnd().split("\n").slice(1);
  assert.equal(rows.length, 4);
  for (const row of rows) {
    const [id, state, exit, , out, err] = row.split("|");
    assert.ok(fs.existsSync(path.join(examples, "slurm", out)));
    assert.ok(fs.existsSync(path.join(examples, "slurm", err)));
    if (id === "73101") {
      assert.equal(state, "FAILED");
      assert.equal(exit, "1:0");
      assert.match(text("slurm/" + err), /KeyError: 'score'/);
      assert.doesNotMatch(text("slurm/" + out), /END=/);
    } else {
      assert.equal(state, "COMPLETED");
      assert.equal(exit, "0:0");
      assert.match(text("slurm/" + out), /END=/);
      assert.equal(text("slurm/" + err), "");
    }
  }
});

test("项目材料不含答案文件、凭据或私有机器路径", () => {
  for (const name of Object.keys(manifest.files)) {
    assert.doesNotMatch(name, /(?:^|\/)(?:README|manifest|expected|answers|\.env|\.venv|output)(?:[./]|$)/i);
    assert.doesNotMatch(text(name), /[A-Za-z]:[\\/]|\/(?:home|Users|share)\/|sk-[A-Za-z0-9]{10}|PRIVATE KEY-----/);
  }
  assert.equal(Object.keys(manifest.files).filter(name => name.startsWith("non_slurm/") && name.endsWith(".R")).length, 2);
});

test("Git 保留 LF 属性且没有忽略样例日志和历史文件", context => {
  if (!requireGit(context)) return;
  const names = Object.keys(manifest.files).map(name => "examples/" + name);
  const attributes = git(["check-attr", "eol", "--", ...names]);
  assert.equal(attributes.status, 0, attributes.stderr);
  assert.equal(attributes.stdout.trim().split("\n").length, names.length);
  for (const line of attributes.stdout.trim().split("\n")) assert.ok(line.endsWith(": eol: lf"), line);
  const ignored = git(["check-ignore", "--no-index", "--stdin"], names.join("\n") + "\n");
  assert.equal(ignored.status, 1, ignored.stdout + ignored.stderr);
  assert.equal(ignored.stdout, "");
});

test("发布候选路径不含秘密文件、虚拟环境或本地输出", context => {
  if (!requireGit(context)) return;
  const protectedNames = [".env", ".env.local", ".venv/Lib/check.py", "output/check.json", "private.pem", "private.key"];
  const ignored = git(["check-ignore", "--no-index", "--stdin"], protectedNames.join("\n") + "\n");
  assert.equal(ignored.status, 0, ignored.stderr);
  assert.deepEqual(new Set(ignored.stdout.trim().split("\n")), new Set(protectedNames));
  const candidates = git(["ls-files", "--cached", "--others", "--exclude-standard", "-z"]);
  assert.equal(candidates.status, 0, candidates.stderr);
  for (const name of candidates.stdout.split("\0").filter(Boolean)) {
    assert.doesNotMatch(name, /(?:^|\/)(?:\.venv|output|Demo_Thesis)(?:\/|$)/);
    if (name !== ".env.example") assert.doesNotMatch(name, /(?:^|\/)\.env(?:\.|$)|\.(?:pem|key|pfx|p12)$/i);
  }
});
