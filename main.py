"""ProjectTrace 多智能体调查入口。"""
import argparse
from pathlib import Path

import agent_loop
import jobs
import report
import model
import time


def show(ctx):
    """打印交接轨迹与工具结果摘要，完整证据位置见 JSON。"""
    print(ctx["mode"])
    for event in ctx["history"]:
        print(event["role"], event.get("tool") or event.get("action"), event.get("target", ""))
    print(report.render(ctx))


def main():
    """读取演示问题，运行调查，保存结构化调查记录。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--mode", choices=["offline", "model"], default="offline")
    parser.add_argument("--ask", required=True)
    args = parser.parse_args()
    try:
        started = time.perf_counter()
        if args.mode == "model":
            ctx = model.run(args.root, args.ask)
        else:
            ctx = agent_loop.run(args.root, args.ask)
            ctx["usage"] = {"calls": 0}
        ctx["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        show(ctx)
        print("模型用量", ctx["usage"], "耗时（毫秒）", ctx["elapsed_ms"])
        record = ctx.copy()
        root = record.pop("root")
        target = jobs.save(root, "agents", record)
        with target.with_suffix(".md").open("x", encoding="utf-8-sig") as stream:
            stream.write(report.markdown(report.render(ctx)))
        print(target, target.with_suffix(".md"))
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
