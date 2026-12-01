"""Measure serialized canonical Kubernetes replies."""

from __future__ import annotations

import json
from pathlib import Path
from statistics import median
from time import perf_counter

from incidentflow_mcp.mcp.compatibility.fastmcp_contracts import (
    K8S_NESTED_DATA_TOOLS,
    flatten_kubernetes_data,
)
from incidentflow_mcp.tools.contracts import success_envelope

fixture = Path(__file__).parents[1] / "tests" / "fixtures" / "live_dev_responses_2026-12-01.json"


def measure(tool: str, payload: dict) -> tuple[int, float]:
    envelope = success_envelope(payload, tool_name=tool)
    measurements = []
    for _ in range(500):
        start = perf_counter()
        if tool in K8S_NESTED_DATA_TOOLS:
            envelope["data"] = flatten_kubernetes_data(payload)
        size = len(json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode())
        measurements.append((perf_counter() - start) * 1_000_000)
    return size, median(measurements)


if __name__ == "__main__":
    responses = json.loads(fixture.read_text())["responses"]
    print("tool,canonical_bytes,canonical_median_us")
    for tool, payload in responses.items():
        if tool.startswith("k8s_"):
            size, duration = measure(tool, payload)
            print(f"{tool},{size},{duration:.2f}")
