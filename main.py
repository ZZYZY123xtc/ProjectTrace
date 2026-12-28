"""ProjectTrace 多智能体调查入口。"""
import argparse
from pathlib import Path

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
    """显式启用模型并确认发送后调查；默认不联网，也不返回演示结果。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--mode", choices=["model"])
    parser.add_argument("--allow-model", action="store_true")
    parser.add_argument("--confirm-send", action="store_true",
                        help="确认可向模型发送必要的项目相对路径、脱敏片段及工具观察")
    parser.add_argument("--model-read-timeout", type=int, default=45,
                        help="模型 HTTP 读取等待上限，1 到 300 秒，默认 45")
    parser.add_argument("--ask", required=True)
    args = parser.parse_args()
    try:
        started = time.perf_counter()
        if args.mode != "model" and not args.allow_model:
            parser.error("未启用模型，请显式使用 --mode model 或 --allow-model")
        if not args.confirm_send:
            parser.error("模型将接收必要的脱敏项目片段，可能产生费用；确认可发送后添加 --confirm-send")
        ctx = model.run(args.root, args.ask, read_timeout=args.model_read_timeout)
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
