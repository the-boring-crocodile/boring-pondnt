"""The MCP layer: tool definitions only. Logic lives in the other modules.

Served over HTTP from a configuration (`--config`, boring-service-kit's
ServiceConfig): for Copilot on loopback, started at logon as the person,
or behind a Pond through the tunnel. Stdio is gone. Descriptions are short on
purpose: every definition is re-sent with every Copilot request.
Each tool is registered twice: as an MCP tool (compact result, outcomes as
`isError`) and as a plain function that `batch` calls. Both are the same
permission-checked function (boring-service-kit's `permitted`): every tool
names the role it needs, reader for reads, writer for writes, execution and
job control. `batch` itself needs reader; its preflight checks every step's
role before any step runs, so a reader's batch with one writer step is
refused whole, like any other invalid step.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from contextlib import asynccontextmanager

import anyio
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field, ValidationError

from . import __version__, binfiles, disk, execs, jobs, listing, textfiles
from .core_file_tools import register_file_tools
from boring_service_kit.access import permitted, require
from boring_service_kit.calllog import CallLog
from boring_service_kit.http import ServiceConfig, add_config_argument
from boring_service_kit.pond import attach_heartbeat, remaining_call_seconds
from boring_service_kit.tools import READ_ONLY, RUNS, WRITES, as_mcp_tool, default_state_dir, refuse_unknown_arguments
from boring_service_kit.outcomes import Failed, Outcome, Refused

INSTRUCTIONS = (
    "Local tools for this Windows development machine: read and search files anywhere, run "
    "commands and long jobs, and verify edits (encodings and line endings are kept, output is "
    "bounded). Everything Visual Studio manages stays with VS/GitHub Copilot tooling, including "
    "creation, edits, deletion, builds and generated-artifact cleanup; no external workaround "
    "after an IDE failure. Use these tools within the agreed scope outside that ownership. "
    "Call `bootstrap` at session start and after context loss. Paths are absolute "
    "Windows paths; edits name the sha256 of the latest read."
)

BATCH_MAX_STEPS = 32
BATCH_TIMEOUT_DEFAULT = 300.0
BATCH_TIMEOUT_MAX = 600.0
BATCH_RESULT_MAX = 256 * 1024  # characters of all step results together (initial)
NOT_IN_BATCH = {"bootstrap", "batch"}
BATCH_POLICIES = ("stop", "continue")
CommandShell = Annotated[str | None, Field(
    description="Use a shell listed for this platform. Omit or pass an empty string for the default.",
    json_schema_extra={"enum": (*(execs.SHELLS_WINDOWS if execs.IS_WINDOWS else execs.SHELLS_POSIX), "", None)},
)]


# Each server its own name: support bundles collect several state folders flat.
CALL_LOG = "calls-core.jsonl"


def long_paths_enabled() -> bool | None:
    """True or False on Windows; None elsewhere."""
    if sys.platform != "win32":
        return None
    import winreg  # noqa: PLC0415 -- Windows only

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            return winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1
    except OSError:
        return False


def bootstrap_result(kit: Path | None) -> dict[str, Any]:
    result: dict[str, Any] = {"server": "boring-pondnt-core", "version": __version__}
    if kit is None:
        result["handbook"] = None
        result["note"] = "no handbook configured (--handbook); working without the shared agreement"
    else:
        start = kit / "bootstrap.md"
        try:
            result["bootstrap"] = start.read_text(encoding="utf-8-sig")
        except OSError as exc:
            result["bootstrap"] = None
            result["note"] = f"handbook bootstrap not readable: {exc}"
        result["handbook"] = str(kit)
        result["handbook_files"] = sorted(str(p) for p in kit.rglob("*.md") if p != start)
        shipped = default_kit()
        if shipped is not None and shipped.resolve() != kit.resolve():
            # The served kit is the owner's; the release's own kit is only a proposal.
            result["release_handbook"] = str(shipped)
    checks: dict[str, Any] = {}
    if sys.platform == "win32":
        checks["default_shell"] = execs.default_shell()
        checks["pwsh"] = execs.pwsh_path()
        if checks["pwsh"] is None:
            checks["shell_note"] = "PowerShell 7 not found; exec falls back to Windows PowerShell 5.1"
    lp = long_paths_enabled()
    if lp is not None:
        checks["long_paths_enabled"] = lp
        if not lp:
            checks["warning"] = "LongPathsEnabled is off; deep paths will fail (an admin enables it once)"
    if checks:
        result["checks"] = checks
    return result


def default_kit() -> Path | None:
    """The kit shipped in the release folder (`<release>/handbook`), if any."""
    bundled = Path(sys.prefix).parent / "handbook"
    return bundled if (bundled / "bootstrap.md").is_file() else None


def create_server(kit: Path | None = None, state_dir: Path | None = None,
                  log_calls: bool = False, token_verifier: Any = None, auth: Any = None,
                  on_discover: Callable[[str], None] | None = None,
                  call_budget: float | None = None, auth_server_provider: Any = None) -> MCPServer:
    """The tools; over HTTP also the token check and the discover hook (boring-service-kit).

    `call_budget` (behind a Pond: every call must answer within the Pond's call
    bound, ServiceConfig.call_limit) caps exec, job_wait and batch at that many
    seconds and makes those the defaults. The descriptions say so, since a Pond
    agent sees only them. None (HTTP for Copilot on loopback): no cap.

    A server that authenticates callers (any ServiceConfig: issuer, oauth or keys)
    authorizes every call by the caller's role. Without authentication (in-process
    use, tests) there is no caller to authorize.
    """
    budget = call_budget
    enforce_access = token_verifier is not None or auth_server_provider is not None

    def within_budget(name: str, seconds: float) -> None:
        if budget is not None and seconds > budget:
            raise Refused("invalid_request",
                          f"{name} must be at most {budget:g} s here: every call answers within {budget:g} s "
                          "(a Pond service); longer work: job_start, then job_wait in short steps")

    def described(text: str) -> Callable[[Any], Any]:
        def set_doc(fn: Any) -> Any:
            fn.__doc__ = text
            return fn
        return set_doc

    def default_shell(shell: str | None) -> str | None:
        return shell  # execs picks PowerShell 7 when bundled, as over stdio

    exec_default = min(execs.TIMEOUT_DEFAULT, budget) if budget else execs.TIMEOUT_DEFAULT
    wait_default = min(30.0, budget) if budget else 30.0
    batch_default = min(BATCH_TIMEOUT_DEFAULT, budget) if budget else BATCH_TIMEOUT_DEFAULT
    limit = f" Up to {budget:g} s here." if budget else ""
    job_manager: list[jobs.Jobs] = []  # discovery does not create state
    manager_lock = threading.Lock()
    closed = False

    def manager() -> jobs.Jobs:
        with manager_lock:
            if closed:
                raise Failed("unavailable", "the server is closed")
            if not job_manager:
                job_manager.append(jobs.Jobs(state_dir or default_state_dir("boring-pondnt")))
            return job_manager[0]

    def shutdown() -> None:
        nonlocal closed
        with manager_lock:
            closed = True
            current = job_manager[0] if job_manager else None
        if current is not None:
            current.shutdown()

    @asynccontextmanager
    async def lifespan(server: Any):
        try:
            yield
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(shutdown)

    mcp = MCPServer("boring-pondnt-core", instructions=INSTRUCTIONS, version=__version__,
                    token_verifier=token_verifier, auth=auth, auth_server_provider=auth_server_provider,
                    lifespan=lifespan)
    attach_heartbeat(mcp, on_discover)
    log = CallLog((state_dir or default_state_dir("boring-pondnt")) / CALL_LOG if log_calls else None)
    plain: dict[str, Callable[..., dict[str, Any]]] = {}
    roles: dict[str, str] = {}
    def check_arguments(method: str, args: dict[str, Any]) -> None:
        """Use operation owners' stateless checks; never create managers or access file contents."""
        if enforce_access:
            require(roles[method])  # the step's own role, before any step runs
        if method.startswith("file_"):
            disk.absolute(args["path"])
        if method == "file_read":
            textfiles.check_read(args["start_line"], args["line_count"])
        elif method == "file_write":
            textfiles.encode(args["content"], textfiles.target_format(
                None, args["encoding"], args["bom"], args["newline"]))
        elif method == "file_patch":
            fmt = textfiles.target_format(None, None, None, args["newline"])
            for _, replacement in textfiles.check_patch(args["edits"]):
                textfiles.encode(replacement, fmt)
        elif method == "file_list":
            listing.check_list(args["limit"])
        elif method == "file_search":
            listing.check_search(args["query"], args["limit"])
        elif method == "file_read_bytes":
            binfiles.check_read(args["offset"], args["length"])
        elif method == "file_write_bytes":
            binfiles.decode_write(args["data"], args["expected_sha256"], args["offset"])
        elif method in ("exec", "job_start"):
            if method == "exec":
                within_budget("timeout_seconds", args["timeout_seconds"])
            maximum = execs.TIMEOUT_MAX if method == "exec" else jobs.TIMEOUT_MAX
            execs.check_command(args["command"], default_shell(args["shell"]), args["timeout_seconds"], maximum)
            if args["cwd"] is not None:
                disk.absolute(args["cwd"])
        elif method == "job_wait":
            jobs.check_wait(args["job_ids"], args["wait_seconds"])
        elif method == "job_output":
            jobs.check_output(args["stream"], args["tail_lines"], args["start_line"], args["line_count"])
        elif method == "job_list":
            jobs.check_list(args["limit"])

    def tool(annotations: ToolAnnotations, role: str) -> Callable[[Callable[..., dict[str, Any]]], None]:
        """Register `fn` for MCP and for batch, both behind the same permission check."""
        def register(fn: Callable[..., dict[str, Any]]) -> None:
            guarded = permitted(fn, role) if enforce_access else fn
            plain[fn.__name__] = guarded
            roles[fn.__name__] = role
            mcp.tool(annotations=annotations)(as_mcp_tool(guarded, log))
        return register

    @tool(READ_ONLY, "reader")
    def bootstrap() -> dict[str, Any]:
        """Read the working agreement and handbook file list. Use guides such as d365.md and data.md for workflows."""
        return bootstrap_result(kit)

    register_file_tools(tool, budget)

    @tool(RUNS, "writer")
    @described("Run a command and return exit code and bounded output. For long commands, use job_start." + limit)
    def exec(
        command: Annotated[str, Field(description="Command text in the chosen shell.")],
        shell: CommandShell = None,
        cwd: Annotated[str | None, Field(
            description="Working directory on the server. Omit to use the current directory.",
        )] = None,
        timeout_seconds: Annotated[float, Field(
            description="Seconds allowed for the command. A service may set a lower limit.",
            json_schema_extra={"minimum": 0.1, "maximum": execs.TIMEOUT_MAX},
        )] = exec_default,
    ) -> dict[str, Any]:
        within_budget("timeout_seconds", timeout_seconds)
        execs.check_command(command, default_shell(shell), timeout_seconds, execs.TIMEOUT_MAX)
        remaining = remaining_call_seconds(timeout_seconds)
        if remaining < 0.1:
            raise Refused("not_admitted", "no time left to start the command")
        return execs.run(command, default_shell(shell), cwd, remaining)

    @tool(RUNS, "writer")
    def job_start(
        command: Annotated[str, Field(description="Command text in the chosen shell.")],
        shell: CommandShell = None,
        cwd: Annotated[str | None, Field(
            description="Working directory on the server. Omit to use the current directory.",
        )] = None,
        timeout_seconds: Annotated[float, Field(
            description="Seconds allowed for the command. Maximum 24 hours.",
            json_schema_extra={"minimum": 0.1, "maximum": jobs.TIMEOUT_MAX},
        )] = 3600.0,
    ) -> dict[str, Any]:
        """Start a command in the background. Use job_wait with its job_id, then job_output for stdout or stderr."""
        return manager().start(command, default_shell(shell), cwd, timeout_seconds)

    @tool(READ_ONLY, "reader")
    @described("Wait for all jobs. Mode any returns on a settled job or refused ID. finished lists terminal IDs." + limit)
    def job_wait(
        job_ids: Annotated[list[str], Field(
            description="IDs from job_start.",
            json_schema_extra={
                "minItems": 1,
                "maxItems": 32,
                "items": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            },
        )],
        wait_seconds: Annotated[float, Field(
            description=(
                "Maximum seconds to observe the jobs. Zero reads status immediately. A service may set a "
                "lower limit."
            ),
            json_schema_extra={"minimum": 0, "maximum": jobs.WAIT_MAX},
        )] = wait_default,
        mode: Literal["all", "any"] = "all",
    ) -> dict[str, Any]:
        jobs.check_wait(job_ids, wait_seconds)
        limit = min(wait_seconds, budget) if budget is not None else wait_seconds
        return manager().wait(job_ids, remaining_call_seconds(limit), mode)

    @tool(READ_ONLY, "reader")
    def job_output(
        job_id: Annotated[str, Field(
            description="Job ID returned by job_start.",
            json_schema_extra={"pattern": "^[0-9a-f]{32}$"},
        )],
        stream: Annotated[str, Field(json_schema_extra={"enum": jobs.OUTPUT_STREAMS})] = "stdout",
        tail_lines: Annotated[int | None, Field(
            description="Last N lines. Cannot be used with start_line.",
            json_schema_extra={"minimum": 1, "maximum": jobs.OUTPUT_LINES_MAX},
        )] = None,
        start_line: Annotated[int | None, Field(
            description="First line, counted from 1. Omit both line selectors for the last 100 lines.",
            json_schema_extra={"minimum": 1},
        )] = None,
        line_count: Annotated[int, Field(
            description="Number of lines (1–2,000) when tail_lines is omitted. Ignored with tail_lines.",
        )] = jobs.OUTPUT_LINES_DEFAULT,
    ) -> dict[str, Any]:
        """Read one stream of a job's output. Continue with start_line when reading by line."""
        return manager().output(job_id, stream, tail_lines, start_line, line_count)

    @tool(WRITES, "writer")
    def job_stop(
        job_id: Annotated[str, Field(
            description="Job ID returned by job_start.",
            json_schema_extra={"pattern": "^[0-9a-f]{32}$"},
        )],
    ) -> dict[str, Any]:
        """Stop a background job and its child processes. Use job_wait to check the final state."""
        return manager().stop(job_id)

    @tool(READ_ONLY, "reader")
    def job_list(
        limit: Annotated[int, Field(json_schema_extra={"minimum": 1, "maximum": jobs.LIST_MAX})] = 20,
    ) -> dict[str, Any]:
        """Read this session's jobs, newest first. Use job_output to read a job's output."""
        return manager().list(limit)

    @tool(RUNS, "reader")  # each step needs its own role: checked in check_arguments
    @described("Check and run this server's file, exec and job calls in order. Earlier effects remain if a step fails." + limit)
    def batch(
        operations: Annotated[list[dict[str, Any]], Field(
            description=(
                "Steps with a unique id, this server's method name and optional arguments object. "
                "No nested batch or bootstrap."
            ),
            json_schema_extra={"minItems": 1, "maxItems": BATCH_MAX_STEPS},
        )],
        on_error: Annotated[str, Field(
            description="Stop skips the remaining steps after an error. Continue attempts them.",
            json_schema_extra={"enum": BATCH_POLICIES},
        )] = "stop",
        timeout_seconds: Annotated[float, Field(
            description=("Seconds for all steps together: no step starts after it; exec and job_wait steps get "
                         "only what remains, other steps run to their own limits. A service may set a lower limit."),
            json_schema_extra={"minimum": 0.1, "maximum": BATCH_TIMEOUT_MAX},
        )] = batch_default,
    ) -> dict[str, Any]:
        within_budget("timeout_seconds", timeout_seconds)
        return run_batch(mcp, plain, operations, on_error, timeout_seconds, check_arguments)

    refuse_unknown_arguments(mcp)
    return mcp


def exec_failure(result: dict[str, Any]) -> str:
    """Why an exec step counts as failed in a batch."""
    if result["timed_out"]:
        return "command timed out"
    if result.get("cleanup_confirmed") is False:
        return "command cleanup unconfirmed"
    if result["exit_code"] is None:
        return "command failed"
    return "command exited nonzero"


def run_batch(mcp: MCPServer, plain: dict[str, Callable[..., dict[str, Any]]],
              operations: list[dict[str, Any]], on_error: str, timeout_seconds: float,
              check_arguments: Callable[[str, dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Like the Pond's batch: every step is checked before any runs; no rollback."""
    if on_error not in BATCH_POLICIES:
        raise Refused("invalid_request", "on_error must be stop or continue")
    if not 0.1 <= timeout_seconds <= BATCH_TIMEOUT_MAX:
        raise Refused("invalid_request", f"timeout_seconds must be 0.1-{BATCH_TIMEOUT_MAX:g}")
    if not 1 <= len(operations) <= BATCH_MAX_STEPS:
        raise Refused("invalid_request", f"operations must list 1-{BATCH_MAX_STEPS} steps")
    started = time.monotonic()
    prepared: list[tuple[str, str, dict[str, Any]]] = []
    seen: set[str] = set()
    for index, operation in enumerate(operations):
        if not isinstance(operation, dict) or set(operation) - {"id", "method", "arguments"}:
            raise Refused("invalid_request", "a step has only id, method and arguments", step=index)
        step_id, method = operation.get("id"), operation.get("method")
        if not isinstance(step_id, str) or not step_id or step_id in seen:
            raise Refused("invalid_request", "each step needs a unique, nonempty string id", step=index)
        seen.add(step_id)
        if not isinstance(method, str) or method not in plain or method in NOT_IN_BATCH:
            if isinstance(method, str) and (method.replace("-", "_").startswith(("d365_", "xref_"))
                                            or method == "xref"):
                # Seen on a dev VM: Copilot put "xref-names" into a core batch.
                raise Refused("invalid_request", f"{method} is a tool of the d365 server, not of this one: "
                              "call it directly; batch takes only this server's methods", step=step_id)
            allowed = sorted(set(plain) - NOT_IN_BATCH)
            raise Refused("invalid_request", f"unknown method; one of {', '.join(allowed)}", step=step_id)
        arguments = operation.get("arguments", {})
        model = mcp._tool_manager.get_tool(method).fn_metadata.arg_model
        try:
            validated = model.model_validate(arguments)
        except ValidationError as exc:
            problems = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]
            raise Refused("invalid_request", "invalid arguments", step=step_id, problems=problems) from None
        values = validated.model_dump_one_level()
        if check_arguments is not None:
            try:
                check_arguments(method, values)
            except Refused as refusal:
                refusal.details = {**refusal.details, "step": step_id}
                raise
        prepared.append((step_id, method, values))

    deadline = min(started + timeout_seconds, time.monotonic() + remaining_call_seconds(timeout_seconds))
    results: list[dict[str, Any]] = []
    stop_reason = None
    result_chars = 0
    for step_id, method, arguments in prepared:
        if stop_reason is not None:
            results.append({"id": step_id, "method": method, "status": "not_started"})
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (method == "exec" and remaining < 0.1):
            stop_reason = "deadline"
            results.append({"id": step_id, "method": method, "status": "not_started"})
            continue
        # Do not turn an invalid request into a valid one while narrowing its budget.
        # The operation owner retains validation and cleanup responsibility.
        if method == "exec" and 0.1 <= arguments["timeout_seconds"] <= execs.TIMEOUT_MAX:
            arguments["timeout_seconds"] = min(arguments["timeout_seconds"], remaining)
        elif method == "job_wait" and 0 <= arguments["wait_seconds"] <= jobs.WAIT_MAX:
            arguments["wait_seconds"] = min(arguments["wait_seconds"], remaining)
        step_start = time.monotonic()
        entry: dict[str, Any] = {"id": step_id, "method": method}
        try:
            entry["status"] = "succeeded"
            result = entry["result"] = plain[method](**arguments)
            if method == "exec" and (result["timed_out"] or result["exit_code"] != 0):
                entry["status"] = "failed"
                entry["failure"] = Failed("command_failed", exec_failure(result)).as_data()
        except Outcome as outcome:
            entry["status"] = outcome.status
            entry["failure" if outcome.status == "failed" else "refusal"] = outcome.as_data()
        except Exception as exc:  # a bug, not an outcome: report it, keep the batch honest
            entry["status"] = "failed"
            entry["failure"] = Failed("internal_error", repr(exc)).as_data()
        entry["duration_ms"] = round((time.monotonic() - step_start) * 1000)
        results.append(entry)
        result_chars += len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        if entry["status"] != "succeeded" and on_error == "stop":
            stop_reason = f"step_{entry['status']}"
        elif result_chars > BATCH_RESULT_MAX:
            stop_reason = "output_limit"  # every result is re-sent on every later turn
    return {
        "results": results,
        "stop_reason": stop_reason,
        "all_attempted": all(r["status"] != "not_started" for r in results),
        "result_chars": result_chars,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def main(argv: list[str] | None = None) -> None:
    import argparse  # noqa: PLC0415

    parser = argparse.ArgumentParser(prog="boring-pondnt-core", description=INSTRUCTIONS)
    parser.add_argument("--handbook", dest="kit", type=Path, help="handbook folder with bootstrap.md")
    parser.add_argument("--state-dir", type=Path, help=f"job output, call log (default {default_state_dir('boring-pondnt')})")
    parser.add_argument("--no-call-log", action="store_true", help=f"do not write {CALL_LOG}")
    parser.add_argument("--self-check", action="store_true", help="check this machine, print JSON, exit")
    http = parser.add_argument_group("HTTP (the only transport; setup.ps1 writes the configuration)")
    add_config_argument(http)
    http.add_argument("--call-budget", type=float, default=None,
                      help="seconds every call must answer within; caps exec, job_wait, batch "
                           "(default: the Pond's call bound with a pond section, none without)")
    args = parser.parse_args(argv)
    if args.self_check:
        from .selfcheck import main as self_check  # noqa: PLC0415

        raise SystemExit(self_check(args.state_dir))
    if args.config:
        # Who may call is the configuration's access list; tokens come from its issuer.
        config = ServiceConfig(args.config)
        budget = args.call_budget if args.call_budget is not None else config.call_limit
        config.serve(lambda auth, on_discover: create_server(
            args.kit or default_kit(), args.state_dir, log_calls=not args.no_call_log, on_discover=on_discover,
            call_budget=budget, **auth))
        return
    parser.error("--config is required: the core speaks HTTP only; setup.ps1 writes the configuration")


if __name__ == "__main__":
    main()
