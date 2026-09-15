"""Start and supervise the FAQ compiler and results services without a shell script."""

from __future__ import annotations

import argparse
import importlib.util
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent


def _preferred_python() -> Path:
    candidate = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    return candidate if candidate.is_file() else Path(sys.executable)


def _relaunch_in_virtualenv() -> int | None:
    preferred = _preferred_python().resolve()
    if preferred == Path(sys.executable).resolve():
        return None
    print(f"Using virtual environment: {preferred}")
    return subprocess.call([str(preferred), str(Path(__file__).resolve()), *sys.argv[1:]])


def _positive_port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            connection.connect(("192.0.2.1", 9))
            address = connection.getsockname()[0]
            if address and not address.startswith("127."):
                return address
    except OSError:
        pass

    try:
        addresses = socket.gethostbyname_ex(socket.gethostname())[2]
        return next(address for address in addresses if not address.startswith("127."))
    except (OSError, StopIteration):
        return "localhost"


def _check_dependencies() -> None:
    missing = [
        module
        for module in ("argon2", "fastapi", "mammoth", "oracledb", "streamlit", "uvicorn")
        if importlib.util.find_spec(module) is None
    ]
    if missing:
        modules = ", ".join(missing)
        raise RuntimeError(
            f"Missing dependencies: {modules}. Run: python -m pip install -r requirements.txt"
        )


def _check_oracle_settings() -> None:
    missing = [
        name for name in ("DB_DSN", "DB_USER", "DB_PASS") if not os.getenv(name)
    ]
    if missing:
        raise RuntimeError(
            "Missing Oracle settings in .env: " + ", ".join(missing)
        )


def _check_ports(bind_host: str, ports: dict[str, int]) -> None:
    if len(set(ports.values())) != len(ports):
        raise RuntimeError("API, results, and Streamlit ports must be different")
    for name, port in ports.items():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind((bind_host, port))
        except OSError as exc:
            raise RuntimeError(f"{name} port {port} is unavailable: {exc}") from exc


def _is_ready(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            return 200 <= response.status < 500
    except (OSError, urllib.error.URLError):
        return False


def _wait_until_ready(
    processes: list[tuple[str, subprocess.Popen]],
    health_urls: dict[str, str],
    timeout: int,
) -> bool:
    pending = dict(health_urls)
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        for name, process in processes:
            code = process.poll()
            if code is not None:
                print(f"{name} exited during startup with code {code}.", file=sys.stderr)
                return False
        for name, url in list(pending.items()):
            if _is_ready(url):
                print(f"{name} is ready.")
                del pending[name]
        if pending:
            time.sleep(0.5)
    if pending:
        print(f"Startup timed out waiting for: {', '.join(pending)}", file=sys.stderr)
        return False
    return True


def _stop_processes(processes: list[tuple[str, subprocess.Popen]]) -> None:
    if os.name == "nt":
        for _name, process in reversed(processes):
            if process.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
        return

    for _name, process in reversed(processes):
        if process.poll() is None:
            process.terminate()
    deadline = time.monotonic() + 10
    for _name, process in reversed(processes):
        if process.poll() is not None:
            continue
        try:
            process.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
    for _name, process in processes:
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Start the FAQ compiler API, GUI, and results portal."
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Bind services to this computer only instead of the network.",
    )
    parser.add_argument(
        "--public-host",
        help="Hostname or IP shown in team URLs (default: auto-detected LAN IP).",
    )
    parser.add_argument(
        "--public-results-url",
        help="Externally accessible results URL, such as an HTTPS reverse proxy URL.",
    )
    parser.add_argument("--api-port", type=_positive_port, default=None)
    parser.add_argument("--results-port", type=_positive_port, default=None)
    parser.add_argument("--streamlit-port", type=_positive_port, default=None)
    parser.add_argument("--startup-timeout", type=int, default=45)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate dependencies and port availability without starting services.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    relaunched = _relaunch_in_virtualenv()
    if relaunched is not None:
        return relaunched

    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    args = build_parser().parse_args(argv)
    if args.startup_timeout <= 0:
        raise SystemExit("--startup-timeout must be positive")

    api_port = args.api_port or _positive_port(os.getenv("API_PORT", "8000"))
    results_port = args.results_port or _positive_port(os.getenv("RESULTS_PORT", "8100"))
    streamlit_port = args.streamlit_port or _positive_port(
        os.getenv("STREAMLIT_PORT", "8501")
    )
    bind_host = "127.0.0.1" if args.local else "0.0.0.0"
    public_host = "localhost" if args.local else (args.public_host or _lan_ip())
    ports = {
        "Compiler API": api_port,
        "Results service": results_port,
        "Streamlit GUI": streamlit_port,
    }

    try:
        _check_dependencies()
        _check_oracle_settings()
        _check_ports(bind_host, ports)
    except RuntimeError as exc:
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 1

    if args.check:
        print("Dependencies and ports are ready.")
        return 0

    python = str(Path(sys.executable).resolve())
    local_api_url = f"http://127.0.0.1:{api_port}"
    local_results_url = f"http://127.0.0.1:{results_port}"
    public_results_url = (
        args.public_results_url.rstrip("/")
        if args.public_results_url
        else f"http://{public_host}:{results_port}"
    )
    gui_url = f"http://{public_host}:{streamlit_port}"

    environment = os.environ.copy()
    environment.update(
        {
            "API_BASE_URL": local_api_url,
            "RESULTS_HOST": bind_host,
            "RESULTS_PORT": str(results_port),
            "RESULTS_SERVICE_URL": local_results_url,
            "RESULTS_PUBLIC_URL": public_results_url,
            "STREAMLIT_PORT": str(streamlit_port),
        }
    )

    commands = [
        (
            "Results service",
            [python, "-m", "results_service"],
        ),
        (
            "Compiler API",
            [
                python,
                "-m",
                "uvicorn",
                "interface_api:app",
                "--host",
                bind_host,
                "--port",
                str(api_port),
            ],
        ),
        (
            "Streamlit GUI",
            [
                python,
                "-m",
                "streamlit",
                "run",
                "interface_gui.py",
                "--server.address",
                bind_host,
                "--server.port",
                str(streamlit_port),
                "--server.headless",
                "true",
            ],
        ),
    ]

    print("Starting FAQ system directly with Python...")
    processes: list[tuple[str, subprocess.Popen]] = []
    try:
        for name, command in commands:
            creation_flags = (
                subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            )
            processes.append(
                (
                    name,
                    subprocess.Popen(
                        command,
                        cwd=PROJECT_ROOT,
                        env=environment,
                        creationflags=creation_flags,
                    ),
                )
            )

        health_urls = {
            "Results service": f"{local_results_url}/health",
            "Compiler API": f"{local_api_url}/",
            "Streamlit GUI": f"http://127.0.0.1:{streamlit_port}/",
        }
        if not _wait_until_ready(processes, health_urls, args.startup_timeout):
            return 1

        print("\nFAQ system is ready:")
        print(f"  Compiler GUI: {gui_url}")
        print(f"  Compiler API: http://{public_host}:{api_port}")
        print(f"  Results portal: {public_results_url}/results")
        print("\nPress Ctrl+C to stop all services.")
        if not args.no_browser:
            webbrowser.open(gui_url)

        while True:
            for name, process in processes:
                code = process.poll()
                if code is not None:
                    print(f"{name} stopped with code {code}.", file=sys.stderr)
                    return code or 1
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping FAQ system...")
        return 0
    finally:
        _stop_processes(processes)


if __name__ == "__main__":
    raise SystemExit(main())
