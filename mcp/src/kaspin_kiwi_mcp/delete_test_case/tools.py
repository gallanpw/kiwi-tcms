import os

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from ..core.runtime import _thread
from ..update_test_case.tools import _field_lines, _find_case, _single_match


def _check_case(case, case_id):
    if (case["id"] != case_id or type(case.get("case_status")) is not int or case["case_status"] <= 0
            or any(not isinstance(case.get(field), str) for field in (
                "summary", "case_status__name", "priority__value", "category__name",
            ))):
        raise ValueError("Unexpected response from TestCase.filter: invalid case details.")


async def _disabled_status(kiwi):
    status = await _thread(_single_match, kiwi, "TestCaseStatus.filter", {"name__iexact": "DISABLED"})
    if status is not None and (not isinstance(status.get("name"), str)
                               or status["name"].upper() != "DISABLED"
                               or type(status.get("is_confirmed")) is not bool):
        raise ValueError("Unexpected response from TestCaseStatus.filter: invalid DISABLED status.")
    return status


async def _disable(kiwi, case, dry_run):
    disabled = await _disabled_status(kiwi)
    if disabled is None:
        raise ValueError("Status DISABLED does not exist in Kiwi. Nothing changed.")
    case_id = case["id"]
    if case["case_status"] == disabled["id"]:
        return f"No changes: test case #{case_id} ({case['summary']}) is already DISABLED."
    if not dry_run:
        await _thread(kiwi.call, "TestCase.update", case_id, {"case_status": disabled["id"]})
    heading = "DRY RUN (nothing written)" if dry_run else "DISABLED"
    lines = [
        f"{heading} - test case #{case_id} ({case['summary']})",
        f"status: {case['case_status__name']} -> DISABLED",
        f"Reversible with update_test_case(status={case['case_status__name']!r}). Execution history is kept.",
    ]
    if not disabled["is_confirmed"]:
        lines.append("A case with this DISABLED status cannot be added to new test runs.")
    if dry_run:
        lines.append("Run again with dry_run=false to write this to Kiwi after the user agrees.")
    return "\n".join(lines)


async def _require_no_executions(kiwi, case_id):
    executions = await _thread(kiwi.call, "TestExecution.filter", {"case": case_id})
    if not isinstance(executions, list) or any(
        not isinstance(row, dict) or type(row.get("run")) is not int or row["run"] <= 0
        or type(row.get("case")) is not int or row["case"] != case_id
        or type(row.get("id")) is not int or row["id"] <= 0 for row in executions
    ):
        raise ValueError("Unexpected response from TestExecution.filter: invalid execution list.")
    if executions:
        run_ids = sorted({row["run"] for row in executions})
        runs = ", ".join(map(str, run_ids[:10]))
        if len(run_ids) > 10:
            runs += f", ... ({len(run_ids) - 10} more)"
        raise ValueError(
            f"Permanent removal refused: test case #{case_id} has {len(executions)} execution(s) "
            f"in run IDs {runs}. Nothing changed. Keep the case disabled to preserve its history."
        )


def _require_disabled(case, disabled):
    status = case["case_status__name"]
    if (disabled is not None and not disabled["is_confirmed"]
            and case["case_status"] == disabled["id"] and status.upper() == "DISABLED"):
        return
    reason = "The case must already be DISABLED and that status must have is_confirmed=false."
    if disabled is None:
        reason = "Status DISABLED does not exist in Kiwi."
    raise ValueError(
        f"Permanent removal refused: test case #{case['id']} currently has status {status}. "
        f"{reason} Nothing changed. Once DISABLED is available with is_confirmed=false, "
        "first use permanent=false, dry_run=false to disable the case, then use permanent=true in a later call."
    )


async def _preview_removal(kiwi, case, product):
    case_id = case["id"]
    lines = [f"DRY RUN (nothing written) - permanent removal of test case #{case_id}"]
    for label, value in (("title", case["summary"]), ("product", product),
                         ("status", case["case_status__name"]), ("priority", case["priority__value"]),
                         ("category", case["category__name"])):
        lines.extend(_field_lines(label, value))
    for label, method, query in (("plans", "TestPlan.filter", {"cases": case_id}),
                                 ("tags", "Tag.filter", {"case": case_id})):
        rows = await _thread(kiwi.call, method, query)
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("name"), str)
            or type(row.get("id")) is not int or row["id"] <= 0 for row in rows
        ):
            raise ValueError(f"Unexpected response from {method}: invalid {label} list.")
        names = (f"{row['name']} (#{row['id']})" if label == "plans" else row["name"] for row in rows)
        lines.extend(_field_lines(label, ", ".join(sorted(names))))
    lines.append("Will remove the case, its plan, tag and component links, properties, "
                 "email settings, comments and attachments. The case has no executions.")
    lines.append("Permanent removal cannot be undone. Keeping the case disabled is the reversible alternative.")
    lines.append("Run again with permanent=true and dry_run=false to write this to Kiwi after the user agrees.")
    return "\n".join(lines)


def _removed_one_case(result):
    if not isinstance(result, list) or len(result) != 2:
        return False
    total, counts = result
    return (type(total) is int and isinstance(counts, dict)
            and all(type(count) is int and count > 0 for count in counts.values())
            and total == sum(counts.values()) and counts.get("testcases.TestCase") == 1)


async def delete_test_case(ctx: Context, product: str, case_id: int,
                           permanent: bool = False, dry_run: bool = True) -> str:
    """Remove ONE test case in its owning Kiwi product. By default (permanent=false), set its status to DISABLED, preserving execution history. This is reversible with update_test_case.

    dry_run=true (default) previews without writing. Show the preview and use dry_run=false only after the user agrees.

    permanent=true requires an explicit user request and the server flag MCP_ENABLE_DELETE=1, true or yes. The case must already be DISABLED with is_confirmed=false and have no executions. Permanently deleting the case and its related data cannot be undone. One case per call.
    """
    if case_id <= 0:
        raise ValueError("case_id must be a positive integer.")
    if permanent and os.environ.get("MCP_ENABLE_DELETE", "").strip().lower() not in {"1", "true", "yes"}:
        raise ValueError(
            "Permanent removal refused: MCP_ENABLE_DELETE is off. Nothing changed. "
            "The reversible permanent=false mode is available."
        )

    kiwi, case, _ = await _find_case(ctx, product, case_id, include_product=True)
    _check_case(case, case_id)
    if not permanent:
        return await _disable(kiwi, case, dry_run)

    await _require_no_executions(kiwi, case_id)
    disabled = await _disabled_status(kiwi)
    _require_disabled(case, disabled)
    if dry_run:
        return await _preview_removal(kiwi, case, product)

    # Refresh the status definition before the final ownership and execution reads.
    disabled = await _disabled_status(kiwi)
    kiwi, case, product_id = await _find_case(ctx, product, case_id, include_product=True)
    _check_case(case, case_id)
    await _require_no_executions(kiwi, case_id)
    _require_disabled(case, disabled)

    query = {"pk": case_id, "category__product": product_id,
             "case_status": disabled["id"], "executions__isnull": True}
    unconfirmed = f"Kiwi did not confirm permanent removal of test case #{case_id}."
    retry_hint = "Check with get_test_case before retrying."
    try:
        result = await _thread(kiwi.call, "TestCase.remove", query)
    except Exception as exc:
        raise ValueError(f"{unconfirmed} {retry_hint} Kiwi error: {exc}") from exc
    if not _removed_one_case(result):
        raise ValueError(f"{unconfirmed} The case may have changed or gained an execution. {retry_hint}")
    return f"PERMANENTLY REMOVED - test case #{case_id} ({case['summary']}) in {product}."


def register(mcp):
    mcp.tool(annotations=ToolAnnotations(destructiveHint=True, readOnlyHint=False))(delete_test_case)
