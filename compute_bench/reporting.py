"""Standalone HTML/SVG/CSV reports rendered from a recomputed verdict."""

import csv
import html
import json
from pathlib import Path

from .common import finite, require, write
from .results import evaluate


def svg_plot(rows, xkey, ykey, xlabel, ylabel):
    points = [(r.get(xkey), r.get(ykey), r["environment"] + "/" + r["group"]) for r in rows]
    points = [(x, y, label) for x, y, label in points if finite(x) and finite(y)]
    if not points:
        return "<p>No complete samples for this plot.</p>"
    xmax, ymax = max(x for x, _, _ in points) or 1, max(y for _, y, _ in points) or 1
    circles = "".join(
        f'<circle cx="{60 + x / xmax * 500:.2f}" cy="{240 - y / ymax * 200:.2f}" r="4"><title>{html.escape(label)}: {x:.3g}, {y:.3g}</title></circle>'
        for x, y, label in points
    )
    return f'<svg viewBox="0 0 620 300" role="img" aria-label="{html.escape(xlabel + " / " + ylabel)}"><path d="M60 30V240H580" fill="none" stroke="currentColor"/>{circles}<text x="150" y="280">{html.escape(xlabel)} (max {xmax:.3g})</text><text x="60" y="20">{html.escape(ylabel)} (max {ymax:.3g})</text></svg>'


def _table(columns, records):
    headings = "".join(f"<th>{html.escape(c)}</th>" for c in columns)
    rows = "".join(
        "<tr>"
        + "".join(f"<td>{html.escape(str(row[c])) if row.get(c) is not None else 'unavailable'}</td>" for c in columns)
        + "</tr>"
        for row in records
    )
    return f"<table><thead><tr>{headings}</tr></thead><tbody>{rows}</tbody></table>"


def _csv(path, columns, records):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)


def report(bundle, output):
    bundle, output = Path(bundle).resolve(), Path(output).resolve()
    require(not output.is_relative_to(bundle), "report output must be outside evidence bundle")
    verdict = evaluate(bundle)
    output.mkdir(parents=True, exist_ok=True)
    write(output / "verdict.json", verdict)
    columns = [
        "id",
        "environment",
        "group",
        "status",
        "success_qps",
        "physical_memory_p95",
        "unavailable_memory_p95",
        "pod_memory_p95",
        "density_memory_metric",
        "node_cpu_mean_cores",
        "node_cpu_seconds_per_1000_success",
        "p50_ms",
        "p95_ms",
        "p99_ms",
        "latency_mean_ms",
        "worst_pod_p99_ms",
        "node_count",
        "ready_seconds",
        "data_preparation_seconds",
        "measurement_seconds",
        "total_seconds",
    ]
    _csv(output / "summary.csv", columns, verdict["trials"])
    class_columns = ("id", "environment", "group", "class", "samples", "p50_ms", "p95_ms", "p99_ms")
    class_records = [
        {"id": r["id"], "environment": r["environment"], "group": r["group"], "class": label, **stats}
        for r in verdict["trials"]
        for label, stats in sorted(r.get("latency_by_class", {}).items())
    ]
    _csv(output / "latency-by-class.csv", class_columns, class_records)
    class_section = (
        "<h2>Successful request latency by class</h2>"
        "<p>Includes drain completions. Unclassified means the response did not carry a valid boolean marker. "
        "Empty classes are unavailable, not zero latency. P99 with few samples is descriptive only. "
        "Overall SLOs are unchanged.</p>" + _table(class_columns, class_records)
        if class_records
        else ""
    )
    plots = svg_plot(
        verdict["trials"], "replicas", "physical_memory_p95", "Pod replicas", "Physical memory P95 (bytes)"
    ) + "".join(
        svg_plot(verdict["trials"], "success_qps", key, "Successful QPS", title)
        for key, title in (
            ("physical_memory_p95", "Physical memory P95 (bytes, includes cache)"),
            ("node_cpu_mean_cores", "Node CPU cores"),
            ("p99_ms", "Request P99 (ms)"),
        )
    )
    notes = html.escape(
        json.dumps(
            {
                "comparisons": verdict["comparisons"],
                "density": verdict["density_steps"],
                "density_frontiers": verdict["density_frontiers"],
                "evidence_issues": verdict["evidence_issues"],
                "failures": [{"id": t["id"], "reasons": t["reasons"]} for t in verdict["trials"]],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    (output / "report.html").write_text(
        f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>Compute Bench</title><style>body{{font:15px system-ui;margin:2rem}}table{{border-collapse:collapse;display:block;overflow:auto}}td,th{{border:1px solid #ccc;padding:.4rem}}svg{{max-width:620px;width:100%;fill:#2868ad}}pre{{white-space:pre-wrap}}</style><h1>Compute Bench</h1><p>Status: {verdict["status"]}. Each result applies to the frozen workload and SLO. Smoke runs do not establish formal capacity.</p>{plots}{_table(columns, verdict["trials"])}{class_section}<h2>Comparability, density and evidence</h2><pre>{notes}</pre></html>'
    )
    return verdict
