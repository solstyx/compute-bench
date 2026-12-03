"""Config-driven staged suites.

prepare is offline: it validates the suite spec, the inspected environment and every
plan, freezes the plans, resolves node slots and seals the setup. Stages run only
when invoked explicitly, never provision resources and never change cloud policies.

Everything that used to be hard-coded is declared in the suite spec:

- plans: any number of named plans (each compared only with itself across groups)
- plan_requirements: dotted-path constraints every plan must satisfy
- stages: ordered; each runs job templates for every (node group, plan) pair
- job templates: cases, axis values per group, node slot, plan serialisation,
  one-job-per-case chaining and boundary selection from an earlier exploration
- baseline: optional earlier workspace whose plans/environment must match

See docs/architecture.md (suite spec) for the schema.
"""

from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from copy import deepcopy
from fnmatch import fnmatch
from pathlib import Path
import fcntl
import re
import shutil
import subprocess
import sys
import threading

from .boundaries import case_key, select as select_boundary
from .common import BenchError, check_bundle, digest, exact_round_coverage, file_hash, load, require, seal, utc, write
from .plans import cases, freeze, read_frozen, read_plan, selected_cases, validate
from .reporting import report
from .results import evaluate
from . import scenarios

SCHEMA = 2
NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
PHASE = re.compile(r"[a-z][a-z0-9-]{0,39}")
TERMINAL = ("completed", "completed_with_blockers")
SPEC_FIELDS = {
    "schema_version",
    "plans",
    "environment_ref",
    "seed",
    "max_workers",
    "plan_requirements",
    "stages",
    "baseline",
}
STAGE_FIELDS = {"name", "profile", "requires", "gate", "prerequisite", "jobs"}
JOB_FIELDS = {"phase", "cases", "values", "nodes", "serial_across_plans", "split", "boundary"}
BOUNDARY_FIELDS = {"case", "from_phase", "strategy", "required"}
ERRORS = (BenchError, OSError, KeyError, ValueError, StopIteration)


# -- spec ----------------------------------------------------------------------


def _lookup(value, path):
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None, False
        value = value[part]
    return value, True


def check_requirements(plan, requirements, label):
    for path, constraint in sorted((requirements or {}).items()):
        value, present = _lookup(plan, path)
        require(present, f"{label}: required plan field {path} is missing")
        if isinstance(constraint, dict):
            require(bool(constraint) and set(constraint) <= {"min", "max", "in"}, f"invalid requirement for {path}")
            require(
                "min" not in constraint or value >= constraint["min"], f"{label}: {path} below {constraint.get('min')}"
            )
            require(
                "max" not in constraint or value <= constraint["max"], f"{label}: {path} above {constraint.get('max')}"
            )
            require(
                "in" not in constraint or value in constraint["in"], f"{label}: {path} not in {constraint.get('in')}"
            )
        else:
            require(value == constraint, f"{label}: {path} must equal {constraint!r}")


def _validate_slot(slot, plan_names):
    if slot in ("dedicated", "group"):
        return
    require(isinstance(slot, dict) and len(slot) == 1, "nodes must be dedicated, group, slice or pick")
    if "slice" in slot:
        bounds = slot["slice"]
        require(
            isinstance(bounds, list)
            and len(bounds) == 2
            and all(type(b) is int and b >= 0 for b in bounds)
            and bounds[0] < bounds[1],
            "nodes.slice must be [start, end) with start < end",
        )
    else:
        require("pick" in slot and set(slot["pick"]) == set(plan_names), "nodes.pick must map every plan to indices")
        picked = [i for indices in slot["pick"].values() for i in indices]
        require(bool(picked) and all(type(i) is int and i >= 0 for i in picked), "nodes.pick indices must be integers")
        require(len(picked) == len(set(picked)), "nodes.pick must not share nodes between plans")


def validate_spec(spec):
    require(spec.get("schema_version") == SCHEMA, "suite schema_version must be 2 (see docs/architecture.md)")
    require(not set(spec) - SPEC_FIELDS, "unknown suite fields")
    require(isinstance(spec.get("plans"), dict) and bool(spec["plans"]), "suite needs named plans")
    require(all(NAME.fullmatch(name) for name in spec["plans"]), "plan names must be short DNS labels")
    require(type(spec.get("seed")) is int, "seed must be an integer")
    if "max_workers" in spec:
        _worker_limit(spec["max_workers"])
    require(isinstance(spec.get("stages"), list) and bool(spec["stages"]), "suite needs stages")
    names, phases = [], {}
    for stage in spec["stages"]:
        require(not set(stage) - STAGE_FIELDS, "unknown stage fields")
        require(
            bool(NAME.fullmatch(stage.get("name", ""))) and stage["name"] not in names,
            "stage names must be unique labels",
        )
        require(isinstance(stage.get("profile"), str), f"stage {stage['name']} needs a profile")
        require(stage.get("gate", "completed") in ("completed", "passed"), "stage gate must be completed or passed")
        require(stage.get("requires") is None or stage["requires"] in names, "requires must name an earlier stage")
        require(isinstance(stage.get("jobs"), list) and bool(stage["jobs"]), f"stage {stage['name']} needs jobs")
        has_boundary = False
        for job in stage["jobs"]:
            require(not set(job) - JOB_FIELDS, "unknown job template fields")
            require(
                bool(PHASE.fullmatch(job.get("phase", ""))) and job["phase"] not in phases, "job phases must be unique"
            )
            require(bool(job.get("cases") or job.get("boundary")), f"job {job['phase']} needs cases or a boundary")
            require(job.get("split") in (None, "per_case"), "split must be per_case")
            require(type(job.get("serial_across_plans", False)) is bool, "serial_across_plans must be a boolean")
            _validate_slot(job.get("nodes", "dedicated"), list(spec["plans"]))
            values = job.get("values")
            if values is not None:
                require(isinstance(values, dict) and set(values) <= {"default", "groups"}, "invalid values filter")
            boundary = job.get("boundary")
            if boundary:
                has_boundary = True
                require(
                    set(boundary) <= BOUNDARY_FIELDS and {"case", "from_phase"} <= set(boundary), "invalid boundary"
                )
                require(boundary["from_phase"] in phases, "boundary.from_phase must be a job phase of an earlier stage")
                require(boundary.get("strategy", "strict") in ("strict", "lenient"), "invalid boundary strategy")
                require(bool(stage.get("requires")), "boundary stages must require the exploration stage")
            phases[job["phase"]] = stage["name"]
        prerequisite = stage.get("prerequisite")
        if prerequisite:
            require(not has_boundary, "a stage uses either boundary selection or a prerequisite")
            require(set(prerequisite) == {"phase", "case"}, "prerequisite needs phase and case")
            require(
                prerequisite["phase"] in phases and phases[prerequisite["phase"]] != stage["name"],
                "unknown prerequisite phase",
            )
        names.append(stage["name"])
    return spec


def stage_of(definition, name):
    stage = next((s for s in definition["spec"]["stages"] if s["name"] == name), None)
    require(stage is not None, f"unknown suite stage: {name}")
    return stage


def template_of(definition, phase):
    for stage in definition["spec"]["stages"]:
        for job in stage["jobs"]:
            if job["phase"] == phase:
                return stage, job
    raise BenchError(f"unknown job phase: {phase}")


def selects(stage):
    return any(job.get("boundary") for job in stage["jobs"])


# -- slots and cases -------------------------------------------------------------


def slot_nodes(nodes, slot, plan_index, plan):
    if slot == "dedicated":
        return [nodes[plan_index]] if plan_index < len(nodes) else []
    if slot == "group":
        return list(nodes)
    if "slice" in slot:
        start, end = slot["slice"]
        return nodes[start:end] if end <= len(nodes) else []
    indices = slot["pick"][plan]
    return [nodes[i] for i in indices] if max(indices) < len(nodes) else []


def slot_label(slot, plan):
    if slot == "dedicated":
        return plan + "-dedicated"
    if slot == "group":
        return "all"
    if "slice" in slot:
        return "slice-{}-{}".format(*slot["slice"])
    return plan + "-pick-" + "-".join(map(str, slot["pick"][plan]))


def axis_values(job, group):
    values = job.get("values")
    if not values:
        return None
    for pattern, chosen in sorted(values.get("groups", {}).items()):
        if fnmatch(group, pattern):
            return chosen
    return values.get("default")


def template_cases(plan, job, group, ids=None):
    """Frozen cases a job template runs for one group (before boundary filters)."""
    ids = ids if ids is not None else job.get("cases") or []
    if not ids:
        return []
    chosen = selected_cases(plan, ids)
    values = axis_values(job, group)
    if values is not None:
        filtered = []
        for case in chosen:
            axis = scenarios.get(case["kind"]).axis
            require(axis is not None, f"values filter needs a scenario axis: {case['id']}")
            if case[axis] in values:
                filtered.append(case)
        chosen = filtered
    return chosen


# -- prepare ---------------------------------------------------------------------


def _check_environment(env):
    require(env.get("cluster_uid") and env.get("nodes") and env.get("node_groups"), "need an inspected environment")
    require(all(env.get(k) for k in ("id", "context", "workload_labels")), "incomplete environment description")
    require(len({n["uid"] for n in env["nodes"]}) == len(env["nodes"]), "duplicate node identity")
    require(len({g["id"] for g in env["node_groups"]}) == len(env["node_groups"]), "duplicate group identity")
    require({n["group"] for n in env["nodes"]} == {g["id"] for g in env["node_groups"]}, "unassigned node group")
    require(all(NAME.fullmatch(g["id"]) for g in env["node_groups"]), "unsafe group id")
    # Capability conformance is verified once here, at plan time, and sealed into setup.
    require(
        all(all(n.get("feature_checks", {}).values()) for n in env["nodes"]),
        "environment platform capabilities did not converge at plan time",
    )


def _strip(plan, paths):
    value = deepcopy(plan)
    for path in paths:
        parts = path.split(".")
        cursor = value
        for part in parts[:-1]:
            cursor = cursor.get(part, {}) if isinstance(cursor, dict) else {}
        if isinstance(cursor, dict):
            cursor.pop(parts[-1], None)
    return value


def _baseline(spec, spec_path, env, plans):
    baseline = spec["baseline"]
    require(
        set(baseline) <= {"workspace", "stage", "allowed_plan_changes"} and bool(baseline.get("workspace")),
        "invalid baseline",
    )
    workspace = (spec_path.parent / baseline["workspace"]).resolve()
    check_bundle(workspace / "setup")
    previous = load(workspace / "setup/suite.json")
    require(previous.get("schema_version") == SCHEMA, "baseline workspace must be prepared by the v2 engine")
    stage = baseline.get("stage")
    if stage:
        require(load(workspace / f"stage-{stage}.json")["status"] in TERMINAL, "baseline stage is not safely terminal")
    require(digest(load(workspace / "setup/environment.json")) == digest(env), "environment differs from baseline")
    allowed = baseline.get("allowed_plan_changes", [])
    for name, plan in plans.items():
        require(name in previous["plan_refs"], f"baseline has no plan {name}")
        earlier = read_frozen(previous["plan_refs"][name])["plan"]
        require(_strip(earlier, allowed) == _strip(plan, allowed), f"plan {name} changes more than the allowed fields")
    unsafe = set()
    for path in workspace.glob("stage-*.json"):
        unsafe.update(j["group"] for j in load(path).get("jobs", []) if j.get("unsafe_group"))
    return {"workspace": str(workspace), "stage": stage, "unsafe_groups": sorted(unsafe)}


def _worker_limit(value):
    require(type(value) is int and 1 <= value <= 20, "max_workers must be 1..20")
    return value


def _inputs(spec, spec_path, binding_path):
    if binding_path is None:
        require(spec.get("environment_ref"), "suite prepare requires --binding or an inline environment_ref")
        return spec_path.parent / spec["environment_ref"], {}, spec.get("max_workers", 1)
    require(
        "environment_ref" not in spec and "max_workers" not in spec, "binding conflicts with inline runtime settings"
    )
    binding_path = Path(binding_path).resolve()
    binding = load(binding_path)
    require(
        isinstance(binding, dict) and set(binding) <= {"environment_ref", "images", "max_workers"},
        "unknown suite binding fields",
    )
    ref = binding.get("environment_ref")
    require(isinstance(ref, str) and bool(ref), "binding requires an inspected environment_ref")
    images = binding.get("images", {})
    require(isinstance(images, dict) and set(images) <= set(spec["plans"]), "binding images must name declared plans")
    return binding_path.parent / ref, images, _worker_limit(binding.get("max_workers", 1))


def load_plans(spec, spec_path, images=None):
    """Check plan templates offline; supplied runtime images must resolve before freezing."""
    plans = {}
    for name, ref in spec["plans"].items():
        plan = read_plan(spec_path.parent / ref)
        deployment = plan["workload"]["deployment"]
        if images is not None:
            if deployment.get("image_binding") is True:
                require(name in images, f"plan {name} requires an image binding")
                validate(plan)
                deployment.pop("image_binding")
                deployment["image"] = images[name]
            else:
                require(name not in images, f"plan {name} does not declare an image binding")
        validate(plan, frozen=images is not None or "image_binding" not in deployment)
        check_requirements(plan, spec.get("plan_requirements"), f"plan {name}")
        for stage in spec["stages"]:
            require(stage["profile"] in plan["profiles"], f"plan {name} lacks profile {stage['profile']}")
            if stage.get("prerequisite"):
                selected_cases(plan, [stage["prerequisite"]["case"]])
            for job in stage["jobs"]:
                if job.get("cases"):
                    selected_cases(plan, job["cases"])
                if job.get("boundary"):
                    candidates = selected_cases(plan, [job["boundary"]["case"]])
                    require(scenarios.get(candidates[0]["kind"]).axis is not None, "boundary case needs an axis")
        plans[name] = plan
    return plans


def check(spec_path):
    """Offline spec check: schema, plan requirements, case ids and boundary axes."""
    spec_path = Path(spec_path).resolve()
    spec = validate_spec(load(spec_path))
    plans = load_plans(spec, spec_path)
    return {"plans": sorted(plans), "stages": [s["name"] for s in spec["stages"]]}


def prepare(spec_path, output, *, binding_path=None):
    spec_path, output = Path(spec_path).resolve(), Path(output).resolve()
    spec = validate_spec(load(spec_path))
    env_path, images, workers = _inputs(spec, spec_path, binding_path)
    plans = load_plans(spec, spec_path, images)
    env = load(env_path)
    _check_environment(env)
    plan_names = list(spec["plans"])
    groups = [g["id"] for g in env["node_groups"]]
    slots = {}
    for group in groups:
        nodes = sorted([n for n in env["nodes"] if n["group"] == group], key=lambda n: n["internal_ip"])
        for stage in spec["stages"]:
            for job in stage["jobs"]:
                slot = job.get("nodes", "dedicated")
                for index, name in enumerate(plan_names):
                    chosen = slot_nodes(nodes, slot, index, name)
                    require(bool(chosen), f"group {group} has too few nodes for {job['phase']} ({name})")
                    planned = template_cases(plans[name], job, group)
                    if job.get("boundary"):
                        source = next(
                            t for s in spec["stages"] for t in s["jobs"] if t["phase"] == job["boundary"]["from_phase"]
                        )
                        planned += template_cases(plans[name], source, group, [job["boundary"]["case"]])
                    needed = max([c.get("node_count") or 1 for c in planned] or [1])
                    require(len(chosen) >= needed, f"insufficient isolated nodes for {job['phase']} in {group}")
                    slots[(group, slot_label(slot, name))] = chosen
    baseline = _baseline(spec, spec_path, env, plans) if spec.get("baseline") else None
    require(not output.exists(), "suite workspace already exists; never overwrite evidence")
    setup = output / "setup"
    setup.mkdir(parents=True)
    write(setup / "environment.json", env)
    frozen_paths = {}
    for name, plan in plans.items():
        source = setup / (name + "-plan.json")
        write(source, plan)
        frozen_paths[name] = setup / (name + "-frozen.json")
        freeze(source, frozen_paths[name])
    for (group, label), chosen in slots.items():
        description = deepcopy(env)
        description["nodes"] = chosen
        description["node_groups"] = [deepcopy(g) for g in env["node_groups"] if g["id"] == group]
        write(setup / f"env-{group}-{label}.json", description)
    definition = {
        "schema_version": SCHEMA,
        "kind": "TestSuite",
        "created_at": utc(),
        "spec": {**spec, "max_workers": workers},
        "groups": groups,
        "plans": plan_names,
        "plan_refs": {k: str(v) for k, v in frozen_paths.items()},
        "baseline": baseline,
        "environment_readiness": {
            "capability_conformance": "verified at plan time and sealed",
            "feature_checks": "all passed" if any(n.get("feature_checks") for n in env["nodes"]) else "not declared",
        },
    }
    definition["jobs"] = [
        job
        for stage in spec["stages"]
        if not selects(stage)
        for job in stage_jobs(output, setup, definition, stage, plans)
    ]
    write(setup / "suite.json", definition)
    seal(setup)
    return definition


# -- jobs ------------------------------------------------------------------------


def environment_path(root, group, plan, slot):
    return root / "setup" / f"env-{group}-{slot_label(slot, plan)}.json"


def make_job(root, configs, definition, stage, template, group, plan, selection, filters=None, suffix=None):
    phase = template["phase"] + ("-" + suffix if suffix else "")
    name = f"{phase}-{group}-{plan}"
    run_spec = {
        "schema_version": 1,
        "plan_ref": definition["plan_refs"][plan],
        "environment_refs": [str(environment_path(root, group, plan, template.get("nodes", "dedicated")))],
        "profile": stage["profile"],
        "case_selection": selection,
        "stop_on_incomplete": True,
        "seed": definition["spec"]["seed"],
        "output": str(root / "runs" / name),
    }
    if filters is not None:
        selected_cases(read_frozen(run_spec["plan_ref"])["plan"], selection, filters)
        run_spec["case_filters"] = filters
    path = configs / (name + "-run.json")
    require(not path.exists(), f"duplicate job name: {name}")
    write(path, run_spec)
    return {
        "name": name,
        "stage": stage["name"],
        "template": template["phase"],
        "phase": phase,
        "group": group,
        "plan": plan,
        "spec": str(path),
        "bundle": run_spec["output"],
    }


def expand_template(root, configs, definition, stage, template, group, plan, chosen):
    """Turn a template plus its chosen cases into one job, or one job per case."""
    if not chosen:
        return []
    if template.get("split") != "per_case":
        ids = sorted({c["id"] for c in chosen})
        return [make_job(root, configs, definition, stage, template, group, plan, ids, [case_key(c) for c in chosen])]
    jobs = []
    for case in chosen:
        axis = scenarios.get(case["kind"]).axis
        suffix = str(case[axis]) if axis else case["id"]
        jobs.append(
            make_job(root, configs, definition, stage, template, group, plan, [case["id"]], [case_key(case)], suffix)
        )
    return jobs


def stage_jobs(root, configs, definition, stage, plans):
    jobs = []
    for template in stage["jobs"]:
        for group in definition["groups"]:
            for plan in definition["plans"]:
                chosen = template_cases(plans[plan], template, group)
                jobs.extend(expand_template(root, configs, definition, stage, template, group, plan, chosen))
    return jobs


def verify_job(job, definition):
    bundle = Path(job["bundle"])
    check_bundle(bundle)
    frozen = read_frozen(bundle / "frozen-plan.json")
    expected = read_frozen(definition["plan_refs"][job["plan"]])
    require(frozen["sha256"] == expected["sha256"], "job frozen plan mismatch")
    require(load(bundle / "run.json") == load(job["spec"]), "job run spec mismatch")
    run_spec = load(job["spec"])
    planned = selected_cases(frozen["plan"], run_spec.get("case_selection"), run_spec.get("case_filters"))
    profile = frozen["plan"]["profiles"][run_spec["profile"]]
    expected_cases = {(digest(c), round_number) for c in planned for round_number in range(1, profile["rounds"] + 1)}
    environment = digest(load(run_spec["environment_refs"][0]))
    actual_cases = []
    for item in load(bundle / "execution.json")["trials"]:
        directory = (bundle / item["path"]).resolve()
        require(directory.is_relative_to(bundle / "trials"), "trial path escapes bundle")
        observed = load(directory / "trial.json")
        require(observed["group"] == job["group"], "job group mismatch")
        require(observed["profile"] == {**profile, "name": run_spec["profile"]}, "job profile mismatch")
        actual_cases.append((digest(observed["case"]), item["round"]))
        require(digest(load(directory / "environment.json")) == environment, "job environment mismatch")
    require(len(actual_cases) == len(set(actual_cases)), "duplicate trial coverage")
    require(set(actual_cases) <= expected_cases, "trial case differs from frozen selection")
    if not (bundle / "run-error.json").exists():
        require(set(actual_cases) == expected_cases, "job trial coverage incomplete")
    return evaluate(bundle)


def round_points(rows, rounds):
    """Per-case round coverage: verified_pass / verified_fail only with every round present."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[digest(case_key(row["case"]))].append(row)
    points = []
    for records in grouped.values():
        observed = sorted(r["round"] for r in records)
        exact = exact_round_coverage(observed, rounds)
        statuses = [r["status"] for r in sorted(records, key=lambda r: r["round"])]
        if exact and all(s == "passed" for s in statuses):
            status = "verified_pass"
        elif exact and all(s == "failed" for s in statuses):
            status = "verified_fail"
        else:
            status = "unresolved"
        points.append(
            {"case": case_key(records[0]["case"]), "status": status, "rounds": observed, "verdicts": statuses}
        )
    return sorted(points, key=lambda p: (p["case"]["id"], p["case"]["replicas"], p["case"]["node_count"] or 0))


# -- workspace state ----------------------------------------------------------------


def with_workspace_lock(root, function, *args):
    root = Path(root).resolve()
    require((root / "setup/manifest.json").exists(), "suite must be prepared first")
    with (root / "suite-exclusive.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BenchError("another stage or selection is running in this suite") from error
        return function(root, *args)


def load_definition(root):
    check_bundle(root / "setup")
    definition = load(root / "setup/suite.json")
    require(
        definition.get("schema_version") == SCHEMA,
        "workspace was prepared by the retired v1 suite engine; prepare a new schema v2 workspace",
    )
    return definition


def stage_state(root, name):
    state = load(root / f"stage-{name}.json")
    require(state["status"] in TERMINAL, f"stage {name} must finish first")
    return state


def stage_job_list(root, definition, name):
    if selects(stage_of(definition, name)):
        check_bundle(root / "selections" / name)
        return load(root / "selections" / name / "selection.json")["jobs"]
    return [j for j in definition["jobs"] if j["stage"] == name]


def completed(state, job):
    return any(r["name"] == job["name"] and r["status"] == "completed" for r in state["jobs"])


def unsafe_groups(state):
    return {r["group"] for r in state["jobs"] if r.get("unsafe_group")}


# -- selection --------------------------------------------------------------------


def _boundary(root, definition, boundary, group, plan_name, plan):
    source_stage, source = template_of(definition, boundary["from_phase"])
    state = stage_state(root, source_stage["name"])
    strategy = boundary.get("strategy", "strict")
    jobs = [
        j
        for j in stage_job_list(root, definition, source_stage["name"])
        if j["template"] == source["phase"] and j["group"] == group and j["plan"] == plan_name
    ]
    require(bool(jobs), "exploration job was not planned")
    observations = []
    for job in jobs:
        if strategy == "strict":
            require(completed(state, job), "exploration job blocked or skipped")
        elif not (Path(job["bundle"]) / "manifest.json").exists():
            continue
        observations.extend(verify_job(job, definition)["trials"])
    candidates = template_cases(plan, source, group, [boundary["case"]])
    choice = select_boundary(candidates, observations, strategy)
    require(choice["status"] == "ready", choice.get("reason", "no boundary"))
    return choice


def select(root, stage=None):
    return with_workspace_lock(root, _select, stage)


def _select(root, name=None):
    root = Path(root).resolve()
    definition = load_definition(root)
    if name is None:
        pending = [
            s for s in definition["spec"]["stages"] if selects(s) and not (root / "selections" / s["name"]).exists()
        ]
        require(bool(pending), "no stage awaits boundary selection")
        name = pending[0]["name"]
    stage = stage_of(definition, name)
    require(selects(stage), f"stage {name} has no boundary selection")
    previous = stage_state(root, stage["requires"])
    plans = {p: read_frozen(definition["plan_refs"][p])["plan"] for p in definition["plans"]}
    configs = root / "selections" / name
    require(not configs.exists(), "selection already exists")
    configs.mkdir(parents=True)
    inherited = {tuple(p) for p in previous.get("inherited_blocked_pairs", [])}
    unsafe = unsafe_groups(previous)
    decisions, jobs = [], []
    for group in definition["groups"]:
        for plan_name in definition["plans"]:
            plan = plans[plan_name]
            decision = {"group": group, "plan": plan_name, "status": "blocked"}
            try:
                require((group, plan_name) not in inherited, "blocked before the exploration stage")
                require(group not in unsafe, "group execution or cleanup unverified")
                boundaries, blockers = {}, {}
                for template in stage["jobs"]:
                    chosen = template_cases(plan, template, group)
                    boundary = template.get("boundary")
                    if boundary:
                        _, source = template_of(definition, boundary["from_phase"])
                        if not template_cases(plan, source, group, [boundary["case"]]):
                            continue  # the exploration template does not apply to this group
                        try:
                            choice = _boundary(root, definition, boundary, group, plan_name, plan)
                            boundaries[template["phase"]] = choice
                            wanted = {digest(f) for f in choice["filters"]} - {digest(case_key(c)) for c in chosen}
                            chosen += [c for c in cases(plan) if digest(case_key(c)) in wanted]
                        except ERRORS as error:
                            blockers[template["phase"]] = str(error)
                            if boundary.get("required", True):
                                continue
                    jobs.extend(expand_template(root, configs, definition, stage, template, group, plan_name, chosen))
                decision.update(
                    status="partial" if blockers else "ready", scope_blockers=blockers, boundaries=boundaries
                )
            except ERRORS as error:
                decision["reason"] = str(error)
            decisions.append(decision)
    result = {"schema_version": SCHEMA, "stage": name, "decisions": decisions, "jobs": jobs, "created_at": utc()}
    write(configs / "selection.json", result)
    seal(configs)
    return result


# -- execution --------------------------------------------------------------------


def aggregate_stage(root, stage, jobs, definition):
    """Publish per-plan comparable evidence without waiting for later stages."""
    outputs = []
    for plan in definition["plans"]:
        sources = [j for j in jobs if j["plan"] == plan and j["status"] == "completed"]
        if not sources:
            continue
        bundle = root / "bundles" / (stage + "-" + plan)
        bundle.mkdir(parents=True, exist_ok=False)
        write(bundle / "frozen-plan.json", read_frozen(definition["plan_refs"][plan]))
        write(
            bundle / "run.json", {"stage": stage, "scope": "completed jobs only; see stage status for blocked groups"}
        )
        index = []
        for job in sources:
            verify_job(job, definition)
            source = Path(job["bundle"])
            for item in load(source / "execution.json")["trials"]:
                name = "trial-" + str(len(index) + 1).zfill(5)
                shutil.copytree(source / item["path"], bundle / "trials" / name)
                index.append({**item, "path": "trials/" + name})
        write(bundle / "execution.json", {"schema_version": 1, "trials": index})
        write(bundle / "source-jobs.json", sources)
        seal(bundle)
        out = root / "reports" / (stage + "-" + plan)
        report(bundle, out)
        outputs.append(str(out))
    return outputs


def _prerequisite_blocks(root, definition, prerequisite):
    source_stage, _ = template_of(definition, prerequisite["phase"])
    state = stage_state(root, source_stage["name"])
    unsafe = unsafe_groups(state)
    sources = [
        j for j in stage_job_list(root, definition, source_stage["name"]) if j["template"] == prerequisite["phase"]
    ]
    blocked = set()
    for group in definition["groups"]:
        for plan in definition["plans"]:
            jobs = [j for j in sources if (j["group"], j["plan"]) == (group, plan)]
            valid = len(jobs) == 1 and group not in unsafe and completed(state, jobs[0])
            if valid:
                verdict = verify_job(jobs[0], definition)
                rows = [t for t in verdict["trials"] if t["case"]["id"] == prerequisite["case"]]
                rounds = rows[0]["profile"]["rounds"] if rows else 0
                valid = not any(t["status"] == "inconclusive" for t in verdict["trials"]) and any(
                    p["status"] == "verified_pass" for p in round_points(rows, rounds)
                )
            if not valid:
                blocked.add((group, plan))
    return blocked


def _carried(root, definition, stage):
    """Pairs that may not run in this stage, and scope blockers to report."""
    blocked, blockers = set(), []
    if selects(stage):
        if not (root / "selections" / stage["name"]).exists():
            _select(root, stage["name"])
        check_bundle(root / "selections" / stage["name"])
        selection = load(root / "selections" / stage["name"] / "selection.json")
        blocked = {(d["group"], d["plan"]) for d in selection["decisions"] if d["status"] == "blocked"}
        blockers = [d for d in selection["decisions"] if d["status"] != "ready"]
    elif stage.get("prerequisite"):
        blocked = _prerequisite_blocks(root, definition, stage["prerequisite"])
    elif stage.get("requires"):
        previous_stage = stage_of(definition, stage["requires"])
        previous = stage_state(root, previous_stage["name"])
        blocked.update(tuple(p) for p in previous.get("blocked_pairs", []))
        for job in stage_job_list(root, definition, previous_stage["name"]):
            valid = completed(previous, job)
            if valid and previous_stage.get("gate") == "passed":
                valid = verify_job(job, definition)["status"] == "passed"
            if not valid:
                blocked.add((job["group"], job["plan"]))
    baseline = definition.get("baseline") or {}
    blocked.update((g, p) for g in baseline.get("unsafe_groups", []) for p in definition["plans"])
    return blocked, blockers


def batches(stage, jobs, plans):
    """Ordered batches of chains. Templates run in order; serial templates run one plan
    at a time; split templates chain their per-case jobs per (group, plan)."""
    ordered = []
    for template in stage["jobs"]:
        members = [j for j in jobs if j["template"] == template["phase"]]
        if template.get("serial_across_plans"):
            groups = [[j for j in members if j["plan"] == p] for p in plans]
        else:
            groups = [members]
        for batch in groups:
            if not batch:
                continue
            if template.get("split") == "per_case":
                chains = defaultdict(list)
                for job in batch:
                    chains[(job["group"], job["plan"])].append(job)
                ordered.append(list(chains.values()))
            else:
                ordered.append([[job] for job in batch])
    return ordered


def execute_stage(root, stage):
    return with_workspace_lock(root, _execute_stage, stage)


def _execute_stage(root, name):
    root = Path(root).resolve()
    definition = load_definition(root)
    stage = stage_of(definition, name)
    state_path = root / f"stage-{name}.json"
    require(not state_path.exists(), "stage already started; retain evidence, do not automatically retry")
    blocked, scope_blockers = _carried(root, definition, stage)
    jobs = stage_job_list(root, definition, name)
    state = {
        "stage": name,
        "status": "running",
        "started_at": utc(),
        "jobs": [],
        "inherited_blocked_pairs": sorted(blocked),
        "blocked_pairs": sorted(blocked),
        "scope_blockers": scope_blockers,
        "source_sha256": {p.name: file_hash(p) for p in Path(__file__).parent.glob("*.py")},
    }
    write(state_path, state)
    for directory in ("logs", "runs", "reports", "bundles"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    mutex = threading.Lock()

    def perform(job):
        log = root / "logs" / (job["name"] + ".log")
        require(not Path(job["bundle"]).exists(), "run output already exists")
        with log.open("x") as stream:
            process = subprocess.run(
                [sys.executable, "-m", "compute_bench", "run", "--spec", job["spec"]],
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        result = {**job, "status": "blocked", "returncode": process.returncode, "log": str(log), "finished_at": utc()}
        verdict = verify_job(job, definition)
        report(job["bundle"], root / "reports" / job["name"])
        result["verdict"] = verdict["status"]
        rounds = verdict["trials"][0]["profile"]["rounds"] if verdict["trials"] else 0
        result["points"] = round_points(verdict["trials"], rounds)
        result["unsafe_group"] = any(
            load(Path(job["bundle"]) / item["path"] / "trial.json").get("cleanup_incomplete", False)
            for item in load(Path(job["bundle"]) / "execution.json")["trials"]
        )
        if (
            process.returncode == 0
            and not any(t["status"] == "inconclusive" for t in verdict["trials"])
            and (stage.get("gate") != "passed" or verdict["status"] == "passed")
        ):
            result["status"] = "completed"
        else:
            result["reason"] = "incomplete execution, policy block, evidence gap, or failed gate; inspect retained log"
        return result

    def record(job, result):
        with mutex:
            state["jobs"].append(result)
            if result["status"] not in ("completed", "skipped"):
                blocked.add((job["group"], job["plan"]))
            if result.get("unsafe_group"):
                blocked.update((job["group"], plan) for plan in definition["plans"])
            state["blocked_pairs"] = sorted(blocked)
            write(state_path, state)

    def chain(members):
        for job in members:
            with mutex:
                skip = (job["group"], job["plan"]) in blocked
            if skip:
                record(job, {**job, "status": "skipped", "reason": "blocked prerequisite"})
                continue
            try:
                result = perform(job)
            except Exception as error:
                result = {**job, "status": "blocked", "reason": str(error), "unsafe_group": True}
            record(job, result)

    try:
        for batch in batches(stage, jobs, definition["plans"]):
            with ThreadPoolExecutor(max_workers=definition["spec"]["max_workers"]) as pool:
                list(pool.map(chain, batch))
        state["reports"] = aggregate_stage(root, name, state["jobs"], definition)
        state["status"] = "completed_with_blockers" if blocked or scope_blockers else "completed"
    except Exception as error:
        state.update(status="blocked", error=str(error))
        raise
    finally:
        state["finished_at"] = utc()
        write(state_path, state)
    return state


def run_all(root):
    """Run every not-yet-started stage in order; stop at the first stage that raises."""
    root = Path(root).resolve()
    definition = load_definition(root)
    status_path = root / "all-status.json"
    summary = {"status": "running", "started_at": utc(), "stages": []}
    write(status_path, summary)
    try:
        for stage in definition["spec"]["stages"]:
            path = root / f"stage-{stage['name']}.json"
            if path.exists():
                result = load(path)
                require(result["status"] in TERMINAL, f"stage {stage['name']} needs diagnosis before continuing")
            else:
                summary["current_stage"] = stage["name"]
                write(status_path, summary)
                result = execute_stage(root, stage["name"])
            summary["stages"].append(
                {"stage": stage["name"], "status": result["status"], "reports": result.get("reports", [])}
            )
            write(status_path, summary)
        failed = any(s["status"] != "completed" for s in summary["stages"])
        summary["status"] = "completed_with_blockers" if failed else "completed"
    except Exception as error:
        summary.update(status="blocked", error=str(error))
        raise
    finally:
        summary["finished_at"] = utc()
        write(status_path, summary)
    return summary
