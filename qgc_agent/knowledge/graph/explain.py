"""Trace upstream dependencies, keeping observed facts separate from declarations."""

from collections import defaultdict, deque


class UnknownGraphNode(KeyError):
    """The caller requested an ID outside this catalog."""


def observation_status(sample):
    if sample is None:
        return "unknown"
    if isinstance(sample, dict):
        if "health" in sample:
            return {"OK": "observed", "STALE": "stale", "OFFLINE": "offline",
                    "DEGRADED": "degraded"}.get(sample["health"], "unknown")
        if "fresh" in sample:
            if not sample["fresh"]:
                return "stale"
            if sample.get("value", True) is None:
                return "unknown"
        if sample.get("available") is False:
            return "unavailable"
    return "observed"


def explain(catalog, kind, name, max_depth):
    """Return an upstream subgraph. Edges point from prerequisites to dependents."""
    nodes = {}
    incoming = defaultdict(list)

    def node(kind, name, **attributes):
        key = f"{kind}:{name}"
        nodes[key] = {"id": key, "kind": kind, "name": name, **attributes}
        return key

    def edge(source, target, relation):
        incoming[target].append((source, target, relation))

    samples = catalog["observations"]
    vehicle = catalog.get("vehicle")
    evaluated = vehicle is not None or bool(samples)
    for definition in catalog["definitions"]:
        key = definition["id"]
        sample = samples.get(key)
        source_kind = definition.get("source_kind")
        status = observation_status(sample)
        if status == "observed" and source_kind == "configuration":
            status = "configured"
        data = node("data", key, status=status, unit=definition["unit"],
             frame_id=definition["frame_id"],
             source_kind=source_kind, source_ref=definition.get("source_ref"),
             reason=sample.get("reason") if isinstance(sample, dict) else None)
        if isinstance(sample, dict):
            for evidence in ("age_s", "source", "provider", "sample_time", "raw_ref",
                             "derivation_id", "calibration_id"):
                if evidence in sample:
                    nodes[data][evidence] = sample[evidence]
        if definition.get("capability"):
            capability = node("capability", definition["capability"], status="declared")
            edge(data, capability, "supports")
    for skill in catalog["skills"]:
        owner = node("skill", skill["id"], status="enabled" if skill["enabled"] else "disabled",
                     version=skill["version"], role=skill["role"],
                     display_name=skill.get("name", skill["id"]), inputs_evaluated=evaluated,
                     required_inputs=skill["inputs"], optional_inputs=skill["optional_inputs"])
        for field, relation in (("inputs", "requires"), ("optional_inputs", "optional_input")):
            for key in skill[field]:
                edge(f"data:{key}", owner, relation)
        for key in skill["unresolved_requirements"]:
            edge(node("unresolved", key, status="undefined"), owner, "requires")
        for key in skill["outputs"]:
            edge(owner, f"data:{key}", "declares_output")
        for key in skill["provided_capabilities"]:
            edge(owner, node("capability", key, status="declared"), "declares_capability")
    for rule in catalog["derivations"]:
        sample = samples.get(rule["input_id"])
        status = observation_status(sample)
        summary = sample.get("summary") if isinstance(sample, dict) else None
        if status == "observed" and (not isinstance(summary, dict) or summary.get(rule["field"]) is None):
            status = "missing_field"
        output = samples.get(rule["output_id"])
        selected = False
        if isinstance(output, dict):
            if "derivation_id" in output:
                selected = output["derivation_id"] == rule["id"]
            else:
                selected = output.get("source") == rule["input_id"] and output.get("provider") == rule["operation"]
        converter = node("conversion", rule["id"], status=status,
                         selected=selected, input_id=rule["input_id"],
                         required_field=rule["field"], operation=rule["operation"])
        edge(f"data:{rule['input_id']}", converter, "requires")
        edge(converter, f"data:{rule['output_id']}", "derives")

    # Required inputs and optional ports carry distinct meanings. Report gaps
    # per skill, including a disabled producer reached on an alternative path.
    for skill in catalog["skills"]:
        checks = [nodes[f"data:{key}"] for key in skill["inputs"]]
        nodes[f"skill:{skill['id']}"]["input_gaps"] = [
            {"data_id": item["name"], "state": item["status"]} for item in checks
            if item["status"] not in ("observed", "configured")
        ] + [{"data_id": key, "state": "undefined"} for key in skill["unresolved_requirements"]]

    root = f"{kind}:{name}"
    if root not in nodes:
        raise UnknownGraphNode(root)
    found = {root}
    queue = deque([(root, 0)])
    edges = set()
    frontier = set()
    while queue:
        target, depth = queue.popleft()
        if depth == max_depth:
            frontier.add(target)
            continue
        for item in incoming[target]:
            edges.add(item)
            source = item[0]
            if source not in found:
                found.add(source)
                queue.append((source, depth + 1))
    return {
        "root": root, "nodes": [nodes[key] for key in sorted(found)],
        "edges": [{"from": a, "to": b, "relation": r} for a, b, r in sorted(edges)],
        "truncated": any(item not in edges for key in frontier for item in incoming[key]),
        "vehicle_snapshot_requested": evaluated, "vehicle": vehicle,
    }
