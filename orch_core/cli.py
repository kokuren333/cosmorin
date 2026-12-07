# SPDX-License-Identifier: Apache-2.0
"""Local CLI for validation, run control and foreground scheduling."""

import argparse
from importlib.util import find_spec
import os
import re
from pathlib import Path
import signal
import sqlite3
import sys
from time import time

from . import workflow_defaults
from . import gateway, platform, reasoning
from .adapter import ESCALATION_ERRORS, EXIT_ERRORS
from .config import DEFAULT_CONFIG, load_config, read_document
from .profile import check_profile, load_profile
from .registry import Registry
from .router import audit as router_audit, evaluation
from .router.eval_safety import DEFAULT_SAFETY
from .runner import Scheduler, approve
from .schema import Invalid, encode, finite_number, mapping, parse_json
from .store import Store
from .template import Workflow, load_workflow


def parser():
    root = argparse.ArgumentParser(prog="orch")
    root.add_argument("--config", type=Path)
    root.add_argument("--data-dir", type=Path, help="override the configured data directory")
    root.add_argument("--profile", metavar="ID|PATH")
    commands = root.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="check setup and workflow readiness")
    doctor.add_argument("--json", action="store_true", help="emit a machine-readable report")
    if find_spec(".preview", __package__) is not None:
        from .preview import add_command as add_preview

        add_preview(commands)
    profile = commands.add_parser("profile").add_subparsers(dest="profile_command", required=True)
    profile.add_parser("check").add_argument("file", type=Path)

    def template_command(name, **kwargs):
        command = commands.add_parser(name, **kwargs)
        command.add_argument("template", nargs="?" if name in ("run", "create") else None)
        command.add_argument("--mode", choices=("normal", "secret"), default="normal")
        command.add_argument("-i", "--input", action="append", default=[], metavar="NAME=VALUE")
        return command

    template_command("validate")
    create = template_command("create")
    run = template_command("run")
    for command in (create, run):
        command.add_argument("--file", type=Path)
        command.add_argument("--fake-plan", type=Path)
        command.add_argument("--idempotency-key")
    platform_commands = commands.add_parser("platform").add_subparsers(dest="platform_command", required=True)
    platform_commands.add_parser("status")
    platform_commands.add_parser("bootstrap")
    workflow = commands.add_parser("workflow").add_subparsers(dest="workflow_command", required=True)
    workflow.add_parser("list")
    workflow.add_parser("import").add_argument("id", nargs="?")
    replace_draft = workflow.add_parser("replace-draft", help="import edited source for an unpublished draft")
    replace_draft.add_argument("id")
    replace_draft.add_argument("version", type=int)
    replace_draft.add_argument("--expected-sha", required=True)
    for name in ("show", "archive", "activate", "diff"):
        sub = workflow.add_parser(name)
        sub.add_argument("id")
        if name == "diff":
            sub.add_argument("old", type=int)
            sub.add_argument("new", type=int)
        elif name == "activate":
            sub.add_argument("version", type=int)
        else:
            sub.add_argument("version", type=int, nargs="?")
            if name == "archive":
                sub.add_argument("--undo", action="store_true")
    capability = commands.add_parser("capability").add_subparsers(dest="capability_command", required=True)
    import_command = capability.add_parser("import")
    import_command.add_argument("id", nargs="?")
    import_command.add_argument("--file", type=Path)
    capability.add_parser("show").add_argument("id")
    node = commands.add_parser("node").add_subparsers(dest="node_command", required=True)
    enroll = node.add_parser("enroll")
    enroll.add_argument("name")
    enroll.add_argument("--scope", choices=sorted(gateway.SCOPES), required=True)
    for action in ("rotate", "revoke", "retire"):
        node.add_parser(action).add_argument("name")
    node.add_parser("list")
    debug = commands.add_parser("reasoning").add_subparsers(dest="reasoning_command", required=True)
    debug.add_parser("purge")
    router = commands.add_parser("router").add_subparsers(dest="router_command", required=True)
    evaluate = router.add_parser("eval")
    evaluate.add_argument("--cases", type=Path)
    safety = evaluate.add_mutually_exclusive_group()
    safety.add_argument("--safety", type=Path, default=evaluation.SAFETY_CASES)
    safety.add_argument("--routing-only", action="store_true", help="skip the safety suite for diagnostic runs")
    evaluate.add_argument("--split", choices=evaluation.SPLITS, default="dev")
    evaluate.add_argument("--repeat", type=int, default=1)
    source = evaluate.add_mutually_exclusive_group(required=True)
    source.add_argument("--real", action="store_true")
    source.add_argument("--responses", type=Path)
    evaluate.add_argument("--today")
    evaluate.add_argument("--pace-ms", type=int, default=0, help="increase the configured minimum pacing")
    evaluate.add_argument("--safety-config", type=Path, default=DEFAULT_SAFETY)
    evaluate.add_argument("--model-manifest", type=Path, help="model identity and verified weights SHA-256 manifest")
    evaluate.add_argument("--strata-config", type=Path, help="launch JSON used by the running Strata instance")
    evaluate.add_argument("--suite-version", default="benchmark-v2")
    evaluate.add_argument("--smoke", action="store_true", help="mark a five-case live run as smoke evidence")
    evaluate.add_argument("--out", type=Path)
    evaluate.add_argument("--gate", action="store_true")
    evidence = router.add_parser("evidence")
    evidence.add_argument("report", type=Path)
    evidence.add_argument("--owner-override", metavar="DECISION_ID", help="register a failed report with explicit owner authorization")
    evidence.add_argument("--output", type=Path, help="new path for the owner-override evidence record")
    decisions = router.add_parser("decisions")
    decisions.add_argument("--since", default="7d")
    decisions.add_argument("--state", choices=router_audit.STATES)
    decisions.add_argument("--would-fire", action="store_true")
    decisions.add_argument("--unlabeled", action="store_true")
    decisions.add_argument("--json", action="store_true")
    label = router.add_parser("label")
    label.add_argument("decision_id")
    label.add_argument("label", choices=router_audit.LABELS)
    shadow = router.add_parser("shadow-report")
    shadow.add_argument("--since", default="30d")
    shadow.add_argument("--export", type=Path)
    commands.add_parser("list")
    status = commands.add_parser("status")
    status.add_argument("run_id", nargs="?")
    for name in ("inspect", "cancel", "resume", "delete"):
        commands.add_parser(name).add_argument("run_id")
    rerun = commands.add_parser("rerun")
    rerun.add_argument("run_id")
    rerun.add_argument("--from", dest="from_node", required=True)
    rerun.add_argument("-i", "--input", action="append", default=[], metavar="NAME=VALUE")
    for name in ("approve", "reject"):
        command = commands.add_parser(name)
        command.add_argument("run_id")
        command.add_argument("node_id")
        command.add_argument("--note")
        if name == "approve":
            decision = command.add_mutually_exclusive_group()
            decision.add_argument("--edited", type=Path, help="JSON object of edited outputs")
            decision.add_argument("--reject", action="store_true")
    worker = commands.add_parser("worker")
    worker.add_argument("--once", action="store_true", help="return when no attempt can start now")
    return root


def template_path(value, config):
    path = Path(value).expanduser()
    if path.suffix:
        return path
    for suffix in (".yaml", ".yml", ".json"):
        candidate = config.templates / f"{value}{suffix}"
        if candidate.is_file():
            return candidate
    raise Invalid(f"unknown template {value}")


def input_values(items, workflow):
    result = {}
    for item in items:
        name, delimiter, value = item.partition("=")
        if not delimiter or name not in workflow.inputs:
            raise Invalid(f"expected NAME=VALUE for a known input, got {name!r}")
        if name in result:
            raise Invalid(f"input {name} was supplied twice")
        kind = workflow.inputs[name]["type"]
        result[name] = value if kind in ("text", "enum") or kind == "artifact" and value.startswith("art_") else parse_json(value)
    return result


def fake_plan(path, workflow):
    if path is None:
        return None
    raw = mapping(read_document(path), "fake plan")
    if raw.keys() - workflow.nodes.keys():
        raise Invalid("fake plan names an unknown node")
    errors = set(EXIT_ERRORS.values()) | ESCALATION_ERRORS

    def check(options, node):
        mapping(options, "fake options")
        delay = options.get("delay_s", 0)
        if not finite_number(delay) or delay < 0:
            raise Invalid("fake delay must be nonnegative")
        if "error" in options and options["error"] is not None:
            if not isinstance(options["error"], str) or options["error"] not in errors:
                raise Invalid("unknown fake error")
        for key in ("outputs", "raw_outputs"):
            output = mapping(options.get(key, {}), f"fake {key}")
            if output.keys() - node["out"].keys():
                raise Invalid("fake plan names an undeclared output")
            if key == "raw_outputs" and any(not isinstance(value, str) for value in output.values()):
                raise Invalid("fake raw outputs must be strings")
        mapping(options.get("usage", {}), "fake usage")

    for name, plan in raw.items():
        check(plan, workflow.nodes[name])
        for attempt, entry in mapping(plan.get("attempts", {}), "fake attempts").items():
            if not attempt.isascii() or not attempt.isdecimal() or attempt.startswith("0"):
                raise Invalid("fake attempts must be numbered from 1")
            check(entry, workflow.nodes[name])
    encode(raw)
    return raw


def serve(config, store, once):
    scheduler = Scheduler(config, store)
    previous = {sig: signal.signal(sig, lambda *_: scheduler.stop.set())
                for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        return scheduler.serve(once=once)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def router_history(config, args):
    store = Store(config.data, config.production_storage, orch_assets=config.orch_assets)
    now = time()
    if args.router_command == "label":
        with store.connection(write=True) as db:
            updated = db.execute("UPDATE router_decisions SET owner_label=?,labeled_at=? WHERE id=?",
                                 (args.label, now, args.decision_id)).rowcount
            if not updated:
                raise Invalid("router decision not found")
        print(encode({"id": args.decision_id, "owner_label": args.label}))
        return
    if not re.fullmatch(r"[1-9][0-9]{0,5}d", args.since):
        raise Invalid("--since must be a positive duration in days (for example 7d)")
    since = now - int(args.since[:-1]) * 86400
    with store.connection() as db:
        if args.router_command == "decisions":
            rows = [{"id": row["id"], "turn_id": row["turn_id"], "created_at": row["created_at"],
                     "chat_mode": row["chat_mode"], **router_audit.view(row)}
                    for row in router_audit.decisions(db, since, state=args.state,
                                                      would_fire=args.would_fire, unlabeled=args.unlabeled)]
            if args.json:
                print(encode(rows))
            else:
                for row in rows:
                    print(row["id"], row["turn_id"], row["phase"], row["state"], row["decision"] or "-",
                          row["capability"] or "-", ",".join(row["reason_codes"]) or "-", row["owner_label"] or "-")
            return
        rows = [{"id": row["id"], **router_audit.view(row),
                 "explicit_search": (parse_json(row["snapshot_json"])["explicit"]["tool"] == "search")}
                for row in router_audit.decisions(db, since, state="done", phase="shadow")]
    if args.export:
        args.export.write_text("".join(encode(row) + "\n" for row in rows if row["owner_label"]), encoding="utf-8")
    summary = router_audit.report(rows)
    labeled = router_audit.report([row for row in rows if row["owner_label"]])
    labeled.update(explicit_search=summary["explicit_search"], explicit_matches=summary["explicit_matches"],
                   explicit_agreement=summary["explicit_agreement"])
    print(encode(labeled))


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    if args.config is None and args.command != "preview":
        args.config = DEFAULT_CONFIG
    if args.command == "doctor":
        from .doctor import main as diagnose

        return diagnose(args)
    try:
        if args.command == "preview":
            from .preview import run

            return run(args, DEFAULT_CONFIG)
        if args.command == "profile":
            profile = check_profile(args.file)
            print(encode(profile.view()))
            return 0
        if args.command == "router":
            profile = load_profile(args.profile, config_path=args.config)
            if not profile.enabled("router"):
                raise Invalid("router is disabled by the profile")
            if args.router_command == "evidence":
                evaluation.print_evidence(args.report, owner_override=args.owner_override, output=args.output)
                return 0
            config = load_config(args.config, data=args.data_dir, profile=args.profile)
            if args.router_command != "eval":
                router_history(config, args)
                return 0
            report, path = evaluation.run(config, args)
            evaluation.print_report(report, path)
            return 3 if args.gate and not report["gates"]["pass"] else 0
        config = load_config(args.config, data=args.data_dir, profile=args.profile)
        if args.command in ("validate", "create", "run"):
            if args.command == "validate":
                path = template_path(args.template, config)
                # Ordinary validation remains read-only when no local store exists.
                db_path = config.data / "state.sqlite"
                if db_path.is_file():
                    db = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
                    db.row_factory = sqlite3.Row
                    try:
                        workflow = load_workflow(path, config, args.mode,
                                                 capabilities=lambda *key: gateway.capability(db, *key))
                        if args.input:
                            gateway.validate_run(db, workflow, workflow.bind(input_values(args.input, workflow),
                                                                             args.mode, config=config), args.mode)
                    finally:
                        db.close()
                else:
                    workflow = load_workflow(path, config, args.mode)
                    if args.input:
                        workflow.bind(input_values(args.input, workflow), args.mode, config=config)
                print(f"{workflow.id}: valid ({args.mode})")
                return 0
            if bool(args.file) == bool(args.template):
                raise Invalid("specify a workflow ID or --file")
            store = Store(config.data, config.production_storage, orch_assets=config.orch_assets)
            registry = Registry(config, store)
            development_path = args.file or (Path(args.template).expanduser() if Path(args.template).suffix else None)
            if development_path is None:
                with store.connection() as db:
                    registered = db.execute("SELECT 1 FROM workflows WHERE id=?", (args.template,)).fetchone()
                if not registered:
                    registry.import_sources(args.template)
            with store.connection(write=True) as db:
                if development_path is None:
                    workflow, version_row = registry.resolve(args.template, db=db)
                    if "delegation" in workflow.spec:
                        raise Invalid("platform_workflow_requires_delegation")
                    workflow.validate_mode(args.mode)
                else:
                    if not config.profile.templates_enabled():
                        raise Invalid("workflow files are disabled by the profile")
                    workflow = load_workflow(development_path, config, args.mode,
                                             capabilities=lambda *key: gateway.capability(db, *key))
                    version_row = None
                values = input_values(args.input, workflow)
                if development_path is None:
                    values, notes = workflow_defaults.bind_inputs(db, workflow, values, config=config)
                    for note in notes:
                        print(note, file=sys.stderr)
                if args.fake_plan and any(node["kind"] == "job" for node in workflow.nodes.values()):
                    raise Invalid("fake plans do not execute gateway jobs")
                plan = fake_plan(args.fake_plan, workflow)
                run_id = store.create(workflow, values, args.mode, plan, key=args.idempotency_key,
                                      config=config, version_row=version_row, db=db)
            print(run_id, flush=True)
            if args.command == "run":
                serve(config, store, True)
                if store.inspect(run_id)["state"] in ("failed", "cancelled"):
                    return 1
            return 0

        store = Store(config.data, config.production_storage, orch_assets=config.orch_assets)
        if args.command == "reasoning":
            print(encode({"deleted": reasoning.purge(store)}))
            return 0
        if args.command == "capability":
            if not config.profile.enabled("gateway"):
                raise Invalid("gateway is disabled by the profile")
            importing = args.capability_command == "import"
            with store.connection(write=importing) as db:
                result = (gateway.import_source(db, args.id, args.file, config=config) if importing
                          else gateway.show_capability(db, args.id, config=config))
            print(encode(result))
            return 0
        if args.command == "node":
            if not config.profile.enabled("gateway"):
                raise Invalid("gateway is disabled by the profile")
            action = args.node_command
            with store.connection(write=action != "list") as db:
                if action == "list":
                    result = gateway.nodes(db, config)
                elif action in {"enroll", "rotate"}:
                    result = gateway.enrollment(db, args.name, getattr(args, "scope", None), rotate=action == "rotate")
                else:
                    gateway.node_action(store, db, args.name, action)
                    return 0
            print(encode(result))
            return 0
        if args.command == "platform":
            registry = Registry(config, store)
            if args.platform_command == "bootstrap":
                registry._import_sources(platform_class=True)
                platform.bootstrap(registry)
            print(encode(platform.status(registry)))
            return 0
        if args.command == "workflow":
            registry = Registry(config, store)
            name = args.workflow_command
            if name == "import":
                result = registry.import_sources(args.id)
                print(encode(result))
                return 2 if any(item["status"] in ("invalid", "conflict") for item in result.values()) else 0
            if name == "list":
                result = registry.list()
            elif name == "show":
                result = registry.show(args.id, args.version)
            elif name == "diff":
                result = registry.diff(args.id, args.old, args.new)
            elif name == "activate":
                result = registry.activate_cli(args.id, args.version)
            elif name == "replace-draft":
                result = registry.replace_draft(args.id, args.version, args.expected_sha)
            else:
                registry.archive(args.id, not args.undo, args.version)
                return 0
            print(encode(result))
            return 0
        if args.command == "worker":
            if not serve(config, store, args.once):
                raise Invalid("a scheduler is already running for this data directory")
            return 0
        store.recover_if_idle()
        if args.command == "list" or args.command == "status" and args.run_id is None:
            print(encode(store.list()))
        elif args.command in ("inspect", "status"):
            print(encode(store.inspect(args.run_id)))
        elif args.command == "cancel":
            store.cancel(args.run_id)
        elif args.command == "delete":
            store.delete_run(args.run_id, config=config)
        elif args.command == "resume":
            store.resume(args.run_id)
        elif args.command == "rerun":
            with store.connection() as db:
                workflow = Workflow(parse_json(store.run(db, args.run_id)["template_json"]))
            print(store.rerun(args.run_id, args.from_node, input_values(args.input, workflow), config=config))
        elif args.command in ("approve", "reject"):
            decision = "reject" if args.command == "reject" or args.reject else "approve"
            edited = (parse_json(args.edited.read_text(encoding="utf-8"))
                      if getattr(args, "edited", None) else None)
            approve(store, args.run_id, args.node_id, decision, edited=edited, note=args.note)
        return 0
    except (ValueError, OSError, sqlite3.Error) as error:
        print(f"orch: {error}", file=sys.stderr)
        return 1 if args.command == "router" else 2


if __name__ == "__main__":
    sys.exit(main())
