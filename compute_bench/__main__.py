"""compute-bench: prepare environments, freeze plans, execute, verify, report."""

import argparse
import json
from pathlib import Path
import sys

from .common import BenchError, check_bundle, load, require, write
from .environments import attach, provider_type, validate as validate_environment
from .execution import run
from .plans import freeze, read_plan, validate
from .reporting import report
from .results import evaluate, exit_code
from .scoring import report_scores
from .suite import check as check_suite, execute_stage, prepare as prepare_suite, run_all, select as select_suite


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    env = commands.add_parser("env")
    actions = env.add_subparsers(dest="action", required=True)
    for name in ("attach", "inspect", "configure", "render", "plan", "apply", "destroy"):
        item = actions.add_parser(name)
        item.add_argument("--spec", type=Path, required=True)
        item.add_argument("--out", type=Path)
        item.add_argument("--workspace", type=Path)
    plan = commands.add_parser("plan")
    actions = plan.add_subparsers(dest="action", required=True)
    for name in ("validate", "freeze"):
        item = actions.add_parser(name)
        item.add_argument("--spec", type=Path, required=True)
        item.add_argument("--out", type=Path)
    execute_run = commands.add_parser("run")
    execute_run.add_argument("--spec", type=Path, required=True)
    suite = commands.add_parser("suite", help="offline preparation and explicit test stages")
    actions = suite.add_subparsers(dest="action", required=True)
    item = actions.add_parser("validate", help="offline check of a suite spec and its plans")
    item.add_argument("--spec", type=Path, required=True)
    item = actions.add_parser("prepare")
    item.add_argument("--spec", type=Path, required=True)
    item.add_argument("--binding", type=Path, help="runtime binding: inspected environment, images and concurrency")
    item.add_argument("--out", type=Path, required=True)
    item = actions.add_parser("select", help="choose confirmation steps for a boundary stage")
    item.add_argument("--workspace", type=Path, required=True)
    item.add_argument("--stage", help="boundary stage name; default: the next stage awaiting selection")
    item = actions.add_parser("run", help="run one declared stage, or every remaining stage with --all")
    item.add_argument("--workspace", type=Path, required=True)
    stage = item.add_mutually_exclusive_group(required=True)
    stage.add_argument("--stage", help="stage name declared in the suite spec")
    stage.add_argument("--all", action="store_true")
    scoring = commands.add_parser("score", help="compare workers using verified evidence and a frozen scoring policy")
    scoring.add_argument("--spec", type=Path, required=True)
    scoring.add_argument("--out", type=Path, required=True)
    for name in ("check", "verify", "report"):
        item = commands.add_parser(name)
        item.add_argument("bundle", type=Path)
        item.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "env":
            spec = validate_environment(load(args.spec))
            if args.action in ("render", "plan", "apply", "destroy"):
                require(args.workspace, "managed environments need an explicit isolated --workspace")
                factory = provider_type(spec)
                require(hasattr(factory, "provision"), "this provider has no provisioning adapter")
                configuration = factory.provision(spec, args.workspace, args.action)
                if args.out:
                    write(args.out, configuration)
                print(str(args.workspace / "main.tf.json"))
            else:
                require(args.out, "environment description needs --out")
                value = attach(args.spec, args.out, configure=args.action == "configure")
                print(json.dumps({"id": value["id"], "nodes": len(value["nodes"]), "out": str(args.out)}))
        elif args.command == "plan":
            if args.action == "validate":
                validate(read_plan(args.spec))
                print("plan valid")
            else:
                require(args.out, "plan freeze needs --out")
                print(freeze(args.spec, args.out))
        elif args.command == "run":
            print(run(args.spec))
        elif args.command == "suite":
            if args.action == "validate":
                print(json.dumps(check_suite(args.spec), ensure_ascii=False))
                return 0
            if args.action == "prepare":
                value = prepare_suite(args.spec, args.out, binding_path=args.binding)
            elif args.action == "select":
                value = select_suite(args.workspace, args.stage)
            elif args.all:
                value = run_all(args.workspace)
            else:
                value = execute_stage(args.workspace, args.stage)
            print(json.dumps(value, ensure_ascii=False))
            blocked = value.get("status") in ("blocked", "completed_with_blockers")
            blocked = blocked or any(d["status"] == "blocked" for d in value.get("decisions", []))
            return 2 if blocked else 0
        elif args.command == "score":
            value = report_scores(args.spec, args.out)
            print(json.dumps({"status": value["status"], "out": str(args.out)}, ensure_ascii=False))
            return exit_code(value)
        elif args.command == "check":
            print(json.dumps({"verified_files": len(check_bundle(args.bundle))}))
        elif args.command == "verify":
            value = evaluate(args.bundle)
            if args.out:
                require(not args.out.resolve().is_relative_to(args.bundle.resolve()), "verdict must be outside bundle")
                write(args.out, value)
            print(json.dumps(value, ensure_ascii=False))
            return exit_code(value)
        else:
            require(args.out, "report needs --out")
            return exit_code(report(args.bundle, args.out))
        return 0
    except (BenchError, OSError, KeyError, TypeError, ValueError) as error:
        print(f"compute-bench: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
