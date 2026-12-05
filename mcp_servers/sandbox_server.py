import json
import os
import time
import uuid
from pathlib import Path
import docker
from docker.errors import DockerException, ImageNotFound
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("sandbox-server")

WORKSPACE_DIR = str(Path(os.getenv("WORKSPACE_DIR", "./workspace")).resolve())
SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", "data-agent-sandbox:latest")
SANDBOX_TIMEOUT = int(os.getenv("SANDBOX_TIMEOUT", "15"))
SANDBOX_MEM_LIMIT = os.getenv("SANDBOX_MEM_LIMIT", "512m")


@mcp.tool()
def run_python(code: str, timeout: int = SANDBOX_TIMEOUT) -> str:
    """Execute Python code inside an isolated, network-disabled Docker container.
    CSVs saved by execute_sql are available in /workspace. Save charts to /workspace/*.png.
    """
    os.makedirs(WORKSPACE_DIR, exist_ok=True)
    before_files = set(os.listdir(WORKSPACE_DIR))
    script_name = f"_run_{uuid.uuid4().hex[:8]}.py"
    script_path = Path(WORKSPACE_DIR) / script_name
    script_path.write_text(code, encoding="utf-8")

    container = None
    start_ts = time.perf_counter()
    try:
        client = docker.from_env()
        container = client.containers.run(
            image=SANDBOX_IMAGE,
            command=["python", f"/workspace/{script_name}"],
            volumes={WORKSPACE_DIR: {"bind": "/workspace", "mode": "rw"}},
            working_dir="/workspace",
            network_disabled=True,
            mem_limit=SANDBOX_MEM_LIMIT,
            nano_cpus=1_000_000_000,
            read_only=True,
            tmpfs={"/tmp": "size=64m"},
            detach=True,
        )
        result = container.wait(timeout=timeout)
        exit_code = result.get("StatusCode", -1)
        stdout = container.logs(stdout=True, stderr=False).decode("utf-8", errors="replace")
        stderr = container.logs(stdout=False, stderr=True).decode("utf-8", errors="replace")
        elapsed_ms = round((time.perf_counter() - start_ts) * 1000, 1)

        after_files = set(os.listdir(WORKSPACE_DIR))
        new_files = sorted(
            f for f in (after_files - before_files) if f != script_name
        )

        payload = {
            "exit_code": exit_code,
            "elapsed_ms": elapsed_ms,
            "stdout": stdout[:4000],
            "stderr": stderr[:4000],
            "generated_files": new_files,
        }
        if exit_code != 0:
            payload["error"] = f"Python exited with code {exit_code}: {stderr[:1500]}"
        return json.dumps(payload, ensure_ascii=False)

    except ImageNotFound:
        return json.dumps(
            {
                "error": (
                    f"Docker image '{SANDBOX_IMAGE}' not found. "
                    f"Run: docker build -t {SANDBOX_IMAGE} ./sandbox"
                )
            },
            ensure_ascii=False,
        )
    except DockerException as exc:
        return json.dumps(
            {"error": f"Docker execution failed (is Docker Desktop running?): {exc}"},
            ensure_ascii=False,
        )
    except Exception as exc:
        if container is not None:
            try:
                container.kill()
            except Exception:
                pass
        return json.dumps(
            {"error": f"Sandbox timeout or runtime error ({timeout}s limit): {exc}"},
            ensure_ascii=False,
        )
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass
        if script_path.exists():
            try:
                script_path.unlink()
            except Exception:
                pass


if __name__ == "__main__":
    mcp.run(transport="stdio")
