import argparse
import asyncio
import datetime
import hmac
import importlib
import ipaddress
import logging
import os
import re
from typing import Annotated

import aiohttp
import psutil
import uvicorn
from fastapi import APIRouter, Body, Depends, FastAPI, File, Header, HTTPException, Path, Request, UploadFile, status
from fastapi.concurrency import asynccontextmanager

from nebula.config.defaults import (
    BIND_HOST,
    CONTROLLER_PORT,
    GPU_BUSY_THRESHOLD,
    GPU_FREE_THRESHOLD,
    PHYSICAL_TIMEOUT_S,
    load_node_registry,
    node_ips,
)
from nebula.controller.api import include_api, init_api
from nebula.controller.database import (
    check_scenario_federation_completed,
    scenario_set_all_status_to_finished,
    scenario_set_status_to_completed,
    scenario_set_status_to_finished,
)
from nebula.controller.http_helpers import remote_get, remote_post_form
from nebula.utils import (
    DockerUtils,
    scenario_docker_network_name,
    scenario_docker_network_prefix,
    scenario_docker_participant_prefix,
    scenario_docker_participant_user_prefix,
)

CONTROLLER_AUTH_ENV = "NEBULA_CONTROLLER_TOKEN"
ALLOWED_ROLES = frozenset({"admin", "operator", "user"})

_unauthenticated_warning_logged = False


def _expected_controller_token() -> str | None:
    """Return the service token the controller expects, if any.

    Returns:
        str | None: The token configured in ``NEBULA_CONTROLLER_TOKEN``, or
            ``None`` when the controller runs without a service token.
    """
    token = os.environ.get(CONTROLLER_AUTH_ENV, "").strip()
    return token or None


def _warn_unauthenticated_once() -> None:
    """Warn once while the controller runs without a service token."""
    global _unauthenticated_warning_logged
    if _unauthenticated_warning_logged:
        return
    _unauthenticated_warning_logged = True
    logging.warning(
        "%s is not set: the controller API is unauthenticated (development mode only)",
        CONTROLLER_AUTH_ENV,
    )


def _extract_request_token(authorization: str | None, x_nebula_token: str | None) -> str | None:
    """Extract the service token carried by a request.

    Args:
        authorization (str | None): Value of the ``Authorization`` header.
        x_nebula_token (str | None): Value of the ``X-NEBULA-Token`` header.

    Returns:
        str | None: The token supplied by the caller, or ``None`` when the
            request carries none.
    """
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
    if x_nebula_token and x_nebula_token.strip():
        return x_nebula_token.strip()
    return None


def require_controller_token(
    authorization: str | None = Header(default=None),
    x_nebula_token: str | None = Header(default=None),
) -> None:
    """Require the internal service token on every controller route.

    In development the controller stays open when no token is configured, but
    in production the token is mandatory.

    Args:
        authorization (str | None): Value of the ``Authorization`` header.
        x_nebula_token (str | None): Value of the ``X-NEBULA-Token`` header.

    Raises:
        HTTPException: With status 401 when a token is configured and the
            request does not carry the expected one.
    """
    expected = _expected_controller_token()
    if expected is None:
        _warn_unauthenticated_once()
        return
    provided = _extract_request_token(authorization, x_nebula_token)
    if provided is None or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid controller token")


def _frontend_base_url() -> str:
    """Return the base URL used to call back into the frontend service.

    Resolution order: NEBULA_FRONTEND_PUBLIC_ENDPOINT (absolute URL, used
    as-is), then NEBULA_FRONTEND_SCHEME/HOST/PORT, and finally the Docker
    Compose DNS name ``{NEBULA_CONTROLLER_NAME}_nebula-frontend``.

    Returns:
        str: The frontend base URL without a trailing slash.
    """
    endpoint = str(os.environ.get("NEBULA_FRONTEND_PUBLIC_ENDPOINT") or "").strip().rstrip("/")
    if endpoint:
        return endpoint
    host = str(os.environ.get("NEBULA_FRONTEND_HOST") or "").strip()
    if host:
        scheme = str(os.environ.get("NEBULA_FRONTEND_SCHEME") or "https").strip().rstrip(":/").lower() or "https"
        try:
            port = int(os.environ.get("NEBULA_FRONTEND_PORT") or 443)
        except (TypeError, ValueError):
            port = 443
        if port in (80, 443):
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{port}"
    name = os.environ.get("NEBULA_CONTROLLER_NAME", "")
    return f"http://{name}_nebula-frontend"


def _frontend_service_headers() -> dict[str, str]:
    """Build the headers used to authenticate the calls to the frontend.

    Returns:
        dict: The ``X-NEBULA-Token`` header when a service token is
            configured, an empty mapping otherwise.
    """
    token = _expected_controller_token()
    if not token:
        return {}
    return {"X-NEBULA-Token": token}


def _validate_role(role: str) -> str:
    """Validate that a role belongs to the set allowed by the platform.

    Args:
        role (str): The role supplied by the caller.

    Returns:
        str: The validated role.

    Raises:
        HTTPException: With status 400 when the role is not allowed.
    """
    if role not in ALLOWED_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid role. Allowed roles: {sorted(ALLOWED_ROLES)}",
        )
    return role


def _assert_controller_token_configured() -> None:
    """Fail closed when production runs without a configured service token.

    Raises:
        RuntimeError: If production is enabled and no service token is set.
    """
    if os.environ.get("NEBULA_PRODUCTION", "False") == "True" and _expected_controller_token() is None:
        message = f"{CONTROLLER_AUTH_ENV} must be configured when NEBULA_PRODUCTION=True"
        raise RuntimeError(message)


# Setup controller logger
class TermEscapeCodeFormatter(logging.Formatter):
    """
    Custom logging formatter that removes ANSI terminal escape codes from log messages.

    This formatter is useful when you want to clean up log outputs by stripping out
    any terminal color codes or formatting sequences before logging them to a file
    or other non-terminal output.

    Attributes:
        fmt (str): Format string for the log message.
        datefmt (str): Format string for the date in the log message.
        style (str): Formatting style (default is '%').
        validate (bool): Whether to validate the format string.

    Methods:
        format(record): Strips ANSI escape codes from the log message and formats it.
    """

    def __init__(self, fmt=None, datefmt=None, style="%", validate=True):
        """
        Initializes the TermEscapeCodeFormatter.

        Args:
            fmt (str, optional): The format string for the log message.
            datefmt (str, optional): The format string for the date.
            style (str, optional): The formatting style. Defaults to '%'.
            validate (bool, optional): Whether to validate the format string. Defaults to True.
        """
        super().__init__(fmt, datefmt, style, validate)

    def format(self, record):
        """
        Formats the specified log record, stripping out any ANSI escape codes.

        Args:
            record (logging.LogRecord): The log record to be formatted.

        Returns:
            str: The formatted log message with escape codes removed.
        """
        escape_re = re.compile(r"\x1b\[[0-9;]*m")
        record.msg = re.sub(escape_re, "", str(record.msg))
        return super().format(record)


def _controller_name() -> str:
    """Nombre del controlador con fallback seguro (USER puede no existir)."""
    import getpass

    return os.environ.get("NEBULA_CONTROLLER_NAME") or os.environ.get("USER") or getpass.getuser()


os.environ["NEBULA_CONTROLLER_NAME"] = _controller_name()


def configure_logger(controller_log):
    """
    Configures the logging system for the controller.

    - Sets a format for console and file logging.
    - Creates a console handler with INFO level.
    - Creates a file handler for 'controller.log' with INFO level.
    - Configures specific Uvicorn loggers to use the file handler
      without duplicating log messages.
    """
    log_console_format = "[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s"
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(TermEscapeCodeFormatter(log_console_format))
    console_handler_file = logging.FileHandler(os.path.join(controller_log), mode="w")
    console_handler_file.setLevel(logging.INFO)
    console_handler_file.setFormatter(logging.Formatter("[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s"))
    logging.basicConfig(
        level=logging.DEBUG,
        handlers=[
            console_handler,
            console_handler_file,
        ],
    )
    uvicorn_loggers = ["uvicorn", "uvicorn.error", "uvicorn.access"]
    for logger_name in uvicorn_loggers:
        logger = logging.getLogger(logger_name)
        logger.handlers = []  # Remove existing handlers
        logger.propagate = False  # Prevent duplicate logs
        handler = logging.FileHandler(os.path.join(controller_log), mode="a")
        handler.setFormatter(logging.Formatter("[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s"))
        logger.addHandler(handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    databases_dir: str = os.environ.get("NEBULA_DATABASES_DIR") or os.path.join(
        os.getcwd(), "app", "databases"
    )
    controller_log: str = os.environ.get("NEBULA_CONTROLLER_LOG") or os.path.join(
        os.getcwd(), "app", "logs", "controller.log"
    )

    from nebula.controller.database import initialize_databases

    _assert_controller_token_configured()

    os.makedirs(databases_dir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(controller_log)), exist_ok=True)

    await initialize_databases(databases_dir)
    init_api()  # tablas de la API JWT (usuarios, refresh tokens, experimentos)

    configure_logger(controller_log)

    yield


# Initialize FastAPI app outside the Controller class
app = FastAPI(lifespan=lifespan)
ctrl = APIRouter(dependencies=[Depends(require_controller_token)])
# Endpoints are registered on ctrl below; routers are included at the end of
# this module so every @ctrl route is already defined.


# Define endpoints outside the Controller class
@ctrl.get("/")
async def read_root():
    """
    Root endpoint of the NEBULA Controller API.

    Returns:
        dict: A welcome message indicating the API is accessible.
    """
    return {"message": "Welcome to the NEBULA Controller API"}


@ctrl.get("/status")
async def get_status():
    """
    Check the status of the NEBULA Controller API.

    Returns:
        dict: A status message confirming the API is running.
    """
    return {"status": "NEBULA Controller API is running"}


@ctrl.get("/resources")
async def get_resources():
    """
    Get system resource usage including RAM and GPU memory usage.

    Returns:
        dict: A dictionary containing:
            - gpus (int): Number of GPUs detected.
            - memory_percent (float): Percentage of used RAM.
            - gpu_memory_percent (List[float]): List of GPU memory usage percentages.
    """
    devices = 0
    gpu_memory_percent = []

    # Obtain available RAM
    memory_info = await asyncio.to_thread(psutil.virtual_memory)

    if importlib.util.find_spec("pynvml") is not None:
        try:
            import pynvml

            await asyncio.to_thread(pynvml.nvmlInit)
            devices = await asyncio.to_thread(pynvml.nvmlDeviceGetCount)

            # Obtain GPU info
            for i in range(devices):
                handle = await asyncio.to_thread(pynvml.nvmlDeviceGetHandleByIndex, i)
                memory_info_gpu = await asyncio.to_thread(pynvml.nvmlDeviceGetMemoryInfo, handle)
                memory_used_percent = (memory_info_gpu.used / memory_info_gpu.total) * 100
                gpu_memory_percent.append(memory_used_percent)

        except Exception:  # noqa: S110
            pass

    return {
        # "cpu_percent": psutil.cpu_percent(),
        "gpus": devices,
        "memory_percent": memory_info.percent,
        "gpu_memory_percent": gpu_memory_percent,
    }


@ctrl.get("/least_memory_gpu")
async def get_least_memory_gpu():
    """
    Identify the GPU with the highest memory usage above a threshold (50%).

    Note:
        Despite the name, this function returns the GPU using the **most**
        memory above 50% usage.

    Returns:
        dict: A dictionary with the index of the GPU using the most memory above the threshold,
              or None if no such GPU is found.
    """
    gpu_with_least_memory_index = None

    if importlib.util.find_spec("pynvml") is not None:
        max_memory_used_percent = GPU_BUSY_THRESHOLD
        try:
            import pynvml

            await asyncio.to_thread(pynvml.nvmlInit)
            devices = await asyncio.to_thread(pynvml.nvmlDeviceGetCount)

            # Obtain GPU info
            for i in range(devices):
                handle = await asyncio.to_thread(pynvml.nvmlDeviceGetHandleByIndex, i)
                memory_info = await asyncio.to_thread(pynvml.nvmlDeviceGetMemoryInfo, handle)
                memory_used_percent = (memory_info.used / memory_info.total) * 100

                # Obtain GPU with less memory available
                if memory_used_percent > max_memory_used_percent:
                    max_memory_used_percent = memory_used_percent
                    gpu_with_least_memory_index = i

        except Exception:  # noqa: S110
            pass

    return {
        "gpu_with_least_memory_index": gpu_with_least_memory_index,
    }


@ctrl.get("/available_gpus/")
async def get_available_gpu():
    """
    Get the list of GPUs with memory usage below 5%.

    Returns:
        dict: A dictionary with a list of GPU indices that are mostly free (usage < 5%).
    """
    available_gpus = []

    if importlib.util.find_spec("pynvml") is not None:
        try:
            import pynvml

            await asyncio.to_thread(pynvml.nvmlInit)
            devices = await asyncio.to_thread(pynvml.nvmlDeviceGetCount)

            # Obtain GPU info
            for i in range(devices):
                handle = await asyncio.to_thread(pynvml.nvmlDeviceGetHandleByIndex, i)
                memory_info = await asyncio.to_thread(pynvml.nvmlDeviceGetMemoryInfo, handle)
                memory_used_percent = (memory_info.used / memory_info.total) * 100

                # Obtain available GPUs
                if memory_used_percent < GPU_FREE_THRESHOLD:
                    available_gpus.append(i)

            return {
                "available_gpus": available_gpus,
            }
        except Exception:  # noqa: S110
            pass

    # Hosts without NVML (CPU-only, cloud) must still return the expected shape.
    return {
        "available_gpus": available_gpus,
    }


def _docker_available() -> bool:
    """Return True when a Docker daemon is reachable from this process.

    Returns:
        bool: True when the Docker client can talk to a daemon, False otherwise
            (for example on a managed PaaS without nested containers).
    """
    return DockerUtils.is_available()


def _assert_deployment_supported(scenario_data: dict) -> None:
    """Reject scenario deployments that the current host cannot execute.

    Args:
        scenario_data (dict): The scenario configuration sent by the client.

    Raises:
        HTTPException: With status 501 when a docker deployment is requested on a
            host without a Docker daemon.
    """
    deployment = str(scenario_data.get("deployment") or "").strip().lower()
    if deployment == "docker" and not _docker_available():
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=(
                "docker deployment is not available on this host "
                "(no Docker daemon); use deployment='physical' with registered nodes"
            ),
        )


def validate_physical_fields(data: dict):
    if data.get("deployment") != "physical":
        return

    ips = data.get("physical_ips")
    if not ips:
        raise HTTPException(
            status_code=400,
            detail="physical deployment requires 'physical_ips'"
        )

    if len(ips) != data.get("n_nodes"):
        raise HTTPException(
            status_code=400,
            detail="'physical_ips' must have the same length as 'n_nodes'"
        )

    try:
        for ip in ips:
            ipaddress.ip_address(ip)
            print(ip)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@ctrl.post("/scenarios/run")
async def run_scenario(
    scenario_data: dict = Body(..., embed=True), role: str = Body(..., embed=True), user: str = Body(..., embed=True)
):
    """
    Launches a new scenario based on the provided configuration.

    Args:
        scenario_data (dict): The complete configuration of the scenario to be executed.
        role (str): The role of the user initiating the scenario.
        user (str): The username of the user initiating the scenario.

    Returns:
        str: The name of the scenario that was started.
    """

    import subprocess

    from nebula.controller.scenarios import ScenarioManagement

    validate_physical_fields(scenario_data)
    _assert_deployment_supported(scenario_data)
    _validate_role(role)

    # Manager for the actual scenario
    try:
        scenarioManagement = ScenarioManagement(scenario_data, user)
    except ValueError as e:
        logging.warning("Scenario rejected: %s", e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except Exception as e:
        logging.exception("Failed to initialize scenario for user %s", user)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Scenario initialization failed",
        ) from e

    await update_scenario(
        scenario_name=scenarioManagement.scenario_name,
        start_time=scenarioManagement.start_date_scenario,
        end_time="",
        scenario=scenario_data,
        status="running",
        role=role,
        username=user,
    )

    # Run the actual scenario
    try:
        if scenarioManagement.scenario.mobility:
            additional_participants = scenario_data["additional_participants"]
            schema_additional_participants = scenario_data["schema_additional_participants"]
            await scenarioManagement.load_configurations_and_start_nodes(
                additional_participants, schema_additional_participants
            )
        else:
            await scenarioManagement.load_configurations_and_start_nodes()
    except subprocess.CalledProcessError as e:
        logging.exception(f"Error docker-compose up: {e}")
        return

    return scenarioManagement.scenario_name


@ctrl.post("/scenarios/stop")
async def stop_scenario(
    scenario_name: str = Body(..., embed=True),
    username: str = Body(..., embed=True),
    all: bool = Body(False, embed=True),
):
    """
    Stops the execution of a federated learning scenario and performs cleanup operations.

    This endpoint:
        - Stops all participant containers associated with the specified scenario.
        - Removes Docker containers and network resources tied to the scenario and user.
        - Sets the scenario's status to "finished" in the database.
        - Optionally finalizes all active scenarios if the 'all' flag is set.

    Args:
        scenario_name (str): Name of the scenario to stop.
        username (str): User who initiated the stop operation.
        all (bool): Whether to stop all running scenarios instead of just one (default: False).

    Raises:
        HTTPException: Returns a 500 status code if any step fails.

    Note:
        This function does not currently trigger statistics generation.
    """

    # ScenarioManagement.stop_participants(scenario_name)
    from nebula.controller.scenarios import (
        cancel_all_scenario_preparations,
        cancel_scenario_preparation,
    )

    if all:
        cancel_all_scenario_preparations()
    else:
        cancel_scenario_preparation(scenario_name)

    controller_name = os.environ.get("NEBULA_CONTROLLER_NAME", "nebula-controller")
    if all:
        DockerUtils.remove_containers_by_prefix(
            scenario_docker_participant_user_prefix(controller_name, username)
        )
        DockerUtils.remove_docker_networks_by_prefix(
            scenario_docker_network_prefix(controller_name, username)
        )
    else:
        DockerUtils.remove_containers_by_prefix(
            scenario_docker_participant_prefix(controller_name, username, scenario_name)
        )
        DockerUtils.remove_docker_network(
            scenario_docker_network_name(controller_name, username, scenario_name)
        )
    try:
        if all:
            scenario_set_all_status_to_finished()
        else:
            scenario_set_status_to_finished(scenario_name)
    except Exception as e:
        logging.exception(f"Error setting scenario {scenario_name} to finished: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@ctrl.post("/scenarios/remove")
async def remove_scenario(
    scenario_name: str = Body(..., embed=True),
):
    """
    Removes a scenario from the database by its name.

    Args:
        scenario_name (str): Name of the scenario to remove.

    Returns:
        dict: A message indicating successful removal.

    Raises:
        HTTPException: With status 400 when the scenario name is not safe to
            use in a path, and 500 when the removal fails.
    """
    from nebula.controller.database import remove_scenario_by_name
    from nebula.controller.scenarios import ScenarioManagement, _safe_component

    try:
        _safe_component(scenario_name)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

    try:
        remove_scenario_by_name(scenario_name)
    except Exception:
        logging.exception(f"Error removing scenario {scenario_name} from the database")
        raise HTTPException(status_code=500, detail="Internal server error") from None

    try:
        ScenarioManagement.remove_files_by_scenario(scenario_name)
    except Exception:
        # The database is the source of truth: the scenario is already gone, so a
        # leftover file must not turn a successful deletion into an error.
        logging.exception(f"Could not remove the files of scenario {scenario_name}; the row is already deleted")

    return {"message": f"Scenario {scenario_name} removed successfully"}


@ctrl.get("/scenarios/{user}/{role}")
async def get_scenarios(
    user: Annotated[str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid username")],
    role: Annotated[str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid role")],
):
    """
    Retrieves all scenarios associated with a given user and role.

    Args:
        user (str): Username to filter scenarios.
        role (str): Role of the user (e.g., "admin").

    Returns:
        dict: A list of scenarios and the currently running scenario.
    """
    from nebula.controller.database import get_all_scenarios_and_check_completed, get_running_scenario

    try:
        scenarios = get_all_scenarios_and_check_completed(username=user, role=role)
        if role == "admin":
            scenario_running = get_running_scenario()
        else:
            scenario_running = get_running_scenario(username=user)
    except Exception as e:
        logging.exception(f"Error obtaining scenarios: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"scenarios": scenarios, "scenario_running": scenario_running}


@ctrl.post("/scenarios/update")
async def update_scenario(
    scenario_name: str = Body(..., embed=True),
    start_time: str = Body(..., embed=True),
    end_time: str = Body(..., embed=True),
    scenario: dict = Body(..., embed=True),
    status: str = Body(..., embed=True),
    role: str = Body(..., embed=True),
    username: str = Body(..., embed=True),
):
    """
    Updates the status and metadata of a scenario.

    Args:
        scenario_name (str): Name of the scenario.
        start_time (str): Start time of the scenario.
        end_time (str): End time of the scenario.
        scenario (dict): Scenario configuration.
        status (str): New status of the scenario (e.g., "running", "finished").
        role (str): Role associated with the scenario.
        username (str): User performing the update.

    Returns:
        dict: A message confirming the update.
    """
    from nebula.controller.database import scenario_update_record
    from nebula.controller.scenarios import Scenario

    _validate_role(role)

    try:
        scenario = Scenario.from_dict(scenario)
    except ValueError as e:
        logging.warning("Scenario rejected: %s", e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

    try:
        scenario_update_record(scenario_name, start_time, end_time, scenario, status, role, username)
    except Exception as e:
        logging.exception(f"Error updating scenario {scenario_name}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"message": f"Scenario {scenario_name} updated successfully"}


@ctrl.post("/scenarios/set_status_to_finished")
async def set_scenario_status_to_finished(
    scenario_name: str = Body(..., embed=True), all: bool = Body(False, embed=True)
):
    """
    Sets the status of a scenario (or all scenarios) to 'finished'.

    Args:
        scenario_name (str): Name of the scenario to mark as finished.
        all (bool): If True, sets all scenarios to finished.

    Returns:
        dict: A message confirming the operation.
    """
    try:
        if all:
            scenario_set_all_status_to_finished()
        else:
            scenario_set_status_to_finished(scenario_name)
    except Exception as e:
        logging.exception(f"Error setting scenario {scenario_name} to finished: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"message": f"Scenario {scenario_name} status set to finished successfully"}


@ctrl.get("/scenarios/running")
async def get_running_scenario(get_all: bool = False):
    """
    Retrieves the currently running scenario(s).

    Args:
        get_all (bool): If True, retrieves all running scenarios.

    Returns:
        dict or list: Running scenario(s) information.
    """
    from nebula.controller.database import get_running_scenario

    try:
        return get_running_scenario(get_all=get_all)
    except Exception as e:
        logging.exception(f"Error obtaining running scenario: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@ctrl.get("/scenarios/check/{role}/{scenario_name}")
async def check_scenario(
    role: Annotated[str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid role")],
    scenario_name: Annotated[
        str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid scenario name")
    ],
):
    """
    Checks if a scenario is allowed for a specific role.

    Args:
        role (str): Role to validate.
        scenario_name (str): Name of the scenario.

    Returns:
        dict: Whether the scenario is allowed for the role.
    """
    from nebula.controller.database import check_scenario_with_role

    try:
        allowed = check_scenario_with_role(role, scenario_name)
        return {"allowed": allowed}
    except Exception as e:
        logging.exception(f"Error checking scenario with role: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@ctrl.get("/scenarios/{scenario_name}")
async def get_scenario_by_name(
    scenario_name: Annotated[
        str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid scenario name")
    ],
):
    """
    Fetches a scenario by its name.

    Args:
        scenario_name (str): The name of the scenario.

    Returns:
        dict: The scenario data.
    """
    from nebula.controller.database import get_scenario_by_name

    try:
        scenario = get_scenario_by_name(scenario_name)
    except Exception as e:
        logging.exception(f"Error obtaining scenario {scenario_name}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return scenario


@ctrl.get("/nodes/{scenario_name}")
async def list_nodes_by_scenario_name(
    scenario_name: Annotated[
        str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid scenario name")
    ],
):
    """
    Lists all nodes associated with a specific scenario.

    Args:
        scenario_name (str): Name of the scenario.

    Returns:
        list: List of nodes.
    """
    from nebula.controller.database import list_nodes_by_scenario_name

    try:
        nodes = list_nodes_by_scenario_name(scenario_name)
    except Exception as e:
        logging.exception(f"Error obtaining nodes: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return nodes


def _mark_scenario_completed_if_done(scenario_name: str) -> None:
    """Flip a scenario to ``completed`` once the federation reached its last round.

    Called after each node update and when a node reports ``done`` so the
    transition never depends on the dashboard list being opened. Never raises.
    """
    try:
        if check_scenario_federation_completed(scenario_name):
            scenario_set_status_to_completed(scenario_name)
    except Exception:
        logging.exception("Error marking scenario %s as completed", scenario_name)


@ctrl.post("/nodes/{scenario_name}/update")
async def update_nodes(
    scenario_name: Annotated[
        str,
        Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid scenario name"),
    ],
    request: Request,
):
    """
    Updates the configuration of a node in the database and notifies the frontend.

    Args:
        scenario_name (str): The scenario to which the node belongs.
        request (Request): The HTTP request containing the node data.

    Returns:
        dict: Confirmation or response from the frontend.
    """
    from nebula.controller.database import update_node_record

    try:
        config = await request.json()
        timestamp = datetime.datetime.now()
        # Update the node in database
        await update_node_record(
            str(config["device_args"]["uid"]),
            str(config["device_args"]["idx"]),
            str(config["network_args"]["ip"]),
            str(config["network_args"]["port"]),
            str(config["device_args"]["role"]),
            str(config["network_args"]["neighbors"]),
            str(config["mobility_args"]["latitude"]),
            str(config["mobility_args"]["longitude"]),
            str(timestamp),
            str(config["scenario_args"]["federation"]),
            str(config["federation_args"]["round"]),
            str(config["scenario_args"]["name"]),
            str(config["tracking_args"]["run_hash"]),
            str(config["device_args"]["malicious"]),
        )
    except Exception as e:
        logging.exception(f"Error updating nodes: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    url = (
        f"{_frontend_base_url()}/platform/dashboard/{scenario_name}/node/update"
    )

    config["timestamp"] = str(timestamp)
    config.pop("controller_token", None)

    async with aiohttp.ClientSession() as session, session.post(
        url, json=config, headers=_frontend_service_headers()
    ) as response:
        if response.status == 200:
            return await response.json()
        else:
            logging.warning(
                "Frontend node update returned %s for scenario %s",
                response.status,
                scenario_name,
            )
            return {"message": "Nodes updated in database; frontend notification failed", "status": "accepted"}


@ctrl.post("/nodes/{scenario_name}/done")
async def node_done(
    scenario_name: Annotated[
        str,
        Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid scenario name"),
    ],
    request: Request,
):
    """
    Endpoint to forward node status to the frontend.

    Receives a JSON payload and forwards it to the frontend's /node/done route
    for the given scenario.

    Parameters:
    - scenario_name: Name of the scenario.
    - request: HTTP request with JSON body.

    Returns the response from the frontend or raises an HTTPException if it fails.
    """
    # Mark the scenario completed as soon as the last node reports done. This
    # must not depend on the dashboard list being opened, otherwise the status
    # stays "running" forever while the live view keeps polling.
    _mark_scenario_completed_if_done(scenario_name)

    url = f"{_frontend_base_url()}/platform/dashboard/{scenario_name}/node/done"

    data = await request.json()

    async with aiohttp.ClientSession() as session, session.post(
        url, json=data, headers=_frontend_service_headers()
    ) as response:
        if response.status == 200:
            return await response.json()
        else:
            raise HTTPException(status_code=response.status, detail="Error posting data")


@ctrl.post("/nodes/remove")
async def remove_nodes_by_scenario_name(scenario_name: str = Body(..., embed=True)):
    """
    Endpoint to remove all nodes associated with a scenario.

    Body Parameters:
    - scenario_name: Name of the scenario whose nodes should be removed.

    Returns a success message or an error if something goes wrong.
    """
    from nebula.controller.database import remove_nodes_by_scenario_name

    try:
        remove_nodes_by_scenario_name(scenario_name)
    except Exception as e:
        logging.exception(f"Error removing nodes: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"message": f"Nodes for scenario {scenario_name} removed successfully"}


@ctrl.get("/notes/{scenario_name}")
async def get_notes_by_scenario_name(
    scenario_name: Annotated[
        str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid scenario name")
    ],
):
    """
    Endpoint to retrieve notes associated with a scenario.

    Path Parameters:
    - scenario_name: Name of the scenario.

    Returns the notes or raises an HTTPException on error.
    """
    from nebula.controller.database import get_notes

    try:
        notes = get_notes(scenario_name)
    except Exception as e:
        logging.exception(f"Error obtaining notes {notes}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return notes


@ctrl.post("/notes/update")
async def update_notes_by_scenario_name(scenario_name: str = Body(..., embed=True), notes: str = Body(..., embed=True)):
    """
    Endpoint to update notes for a given scenario.

    Body Parameters:
    - scenario_name: Name of the scenario.
    - notes: Text content to store as notes.

    Returns a success message or an error if something goes wrong.
    """
    from nebula.controller.database import save_notes

    try:
        save_notes(scenario_name, notes)
    except Exception as e:
        logging.exception(f"Error updating notes: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"message": f"Notes for scenario {scenario_name} updated successfully"}


@ctrl.post("/notes/remove")
async def remove_notes_by_scenario_name(scenario_name: str = Body(..., embed=True)):
    """
    Endpoint to remove notes associated with a scenario.

    Body Parameters:
    - scenario_name: Name of the scenario.

    Returns a success message or an error if something goes wrong.
    """
    from nebula.controller.database import remove_note

    try:
        remove_note(scenario_name)
    except Exception as e:
        logging.exception(f"Error removing notes: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"message": f"Notes for scenario {scenario_name} removed successfully"}


@ctrl.get("/user/list")
async def list_users_controller(all_info: bool = False):
    """
    Endpoint to list all users in the database.

    Query Parameters:
    - all_info (bool): If True, returns full user info as dictionaries.

    Returns a list of users or raises an HTTPException on error.
    """
    from nebula.controller.database import list_users

    try:
        user_list = list_users(all_info)
        if all_info:
            # Convert each sqlite3.Row to a dictionary so that it is JSON serializable.
            user_list = [dict(user) for user in user_list]
        return {"users": user_list}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Error retrieving users: {e}")


@ctrl.get("/users/roles")
async def get_users_roles_controller():
    """
    Endpoint to resolve who administers the platform, according to the database.

    The platform administrator is the first registered user: that information
    lives in ``users.db``, not in a hardcoded name. The response also lists the
    role of every user (without password hashes) and the registration order.

    Returns:
        dict: {"users": [...], "platform_admin": str | None, "first_registered": str | None}
    """
    from nebula.controller.database import get_first_registered_user, get_platform_admin, list_user_roles

    try:
        admin = get_platform_admin()
        first = get_first_registered_user()
        return {
            "users": list_user_roles(),
            "platform_admin": admin["user"] if admin else None,
            "first_registered": first["user"] if first else None,
        }
    except Exception as e:
        logging.exception(f"Error retrieving user roles: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Error retrieving user roles: {e}")


@ctrl.get("/user/{scenario_name}")
async def get_user_by_scenario_name(
    scenario_name: Annotated[
        str, Path(regex="^[a-zA-Z0-9_-]+$", min_length=1, max_length=50, description="Valid scenario name")
    ],
):
    """
    Endpoint to retrieve the user assigned to a scenario.

    Path Parameters:
    - scenario_name: Name of the scenario.

    Returns user info or raises an HTTPException on error.
    """
    from nebula.controller.database import get_user_by_scenario_name

    try:
        user = get_user_by_scenario_name(scenario_name)
    except Exception as e:
        logging.exception(f"Error obtaining user {user}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return user


@ctrl.get("/discover-vpn")
async def discover_vpn():
    """
    Return node addresses from the static registry (NEBULA_NODES or
    NEBULA_NODE_REGISTRY_FILE). Replaces the old Tailscale CLI discovery.

    The response keeps the historical ``{"ips": [...]}`` shape and adds a
    ``nodes`` map with the full ``host[:port]`` endpoints.
    """
    try:
        return {"ips": node_ips(), "nodes": load_node_registry()}
    except Exception:
        logging.exception("Error discovering nodes")
        raise HTTPException(status_code=500, detail="No nodes discovered")


@ctrl.get("/physical/run/{ip}", tags=["physical"])
async def physical_run(ip: str):
    status, data = await remote_get(ip, "/run/")

    if status == 200:
        return data
    if status is None:
        raise HTTPException(status_code=502, detail=f"Node unreachable: {data}")
    raise HTTPException(status_code=status, detail=data)


@ctrl.get("/physical/stop/{ip}", tags=["physical"])
async def physical_stop(ip: str):
    status, data = await remote_get(ip, "/stop/")
    if status == 200:
        return data
    if status is None:
        raise HTTPException(status_code=502, detail=f"Node unreachable: {data}")
    raise HTTPException(status_code=status, detail=data)


@ctrl.put("/physical/setup/{ip}", tags=["physical"],
         status_code=status.HTTP_201_CREATED)
async def physical_setup(
    ip: str,
    config:      UploadFile = File(..., description="*.json* configuration file"),
    global_test: UploadFile = File(..., description="Global Dataset*.h5*"),
    train_set:   UploadFile = File(..., description="Training dataset*.h5*"),
):

    form = aiohttp.FormData()
    await config.seek(0)
    form.add_field("config", config.file,
                   filename=config.filename, content_type="application/json")
    await global_test.seek(0)
    form.add_field("global_test", global_test.file,
                   filename=global_test.filename, content_type="application/octet-stream")
    await train_set.seek(0)
    form.add_field("train_set", train_set.file,
                   filename=train_set.filename, content_type="application/octet-stream")

    status_code, data = await remote_post_form(
        ip, "/setup/", form, method="PUT"
    )

    if status_code == 201:
        return data
    if status_code is None:
        raise HTTPException(status_code=502, detail=f"Node unreachable: {data}")
    raise HTTPException(status_code=status_code, detail=data)

# ──────────────────────────────────────────────────────────────
# Physical · single-node state
# ──────────────────────────────────────────────────────────────
@ctrl.get("/physical/state/{ip}", tags=["physical"])
async def get_physical_node_state(ip: str):
    """
    Query a single Raspberry Pi (or other node) for its training state.

    Parameters
    ----------
    ip : str
        IP address or hostname of the node.

    Returns
    -------
    dict
        • running (bool) – True if a training process is active.
        • error   (str)  – Optional error message when the node is unreachable
                            or returns a non-200 HTTP status.
    """
    # Short global timeout so a dead node doesn't block the whole request
    timeout = aiohttp.ClientTimeout(total=PHYSICAL_TIMEOUT_S)            # seconds

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"http://{ip}/state/") as resp:
                if resp.status == 200:
                    # Forward the node's own JSON, expected to be {"running": bool}
                    return await resp.json()
                # Node responded but with an HTTP error code
                return {"running": False,
                        "error": f"HTTP {resp.status}"}
    except Exception as exc:
        # Network errors, timeouts, DNS failures, …
        return {"running": False, "error": str(exc)}


# ──────────────────────────────────────────────────────────────
# Physical · aggregate state for an entire scenario
# ──────────────────────────────────────────────────────────────
@ctrl.get("/physical/scenario-state/{scenario_name}", tags=["physical"])
async def get_physical_scenario_state(scenario_name: str):
    """
    Check the training state of *every* physical node assigned to a scenario.

    Parameters
    ----------
    scenario_name : str
        Scenario identifier.

    Returns
    -------
    dict
        {
          "running":       bool,            # True  ⇢ at least one node is training
          "nodes_state":   { ip: {...} },   # result from each /state/ call
          "all_available": bool             # True  ⇢ every node responded and
                                            #          none is training
        }
    """
    # 1) Retrieve scenario metadata and node list from the DB
    scenario = await get_scenario_by_name(scenario_name)
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    nodes = await list_nodes_by_scenario_name(scenario_name)
    if not nodes:
        raise HTTPException(status_code=404, detail="No nodes found for scenario")

    # 2) Probe all nodes concurrently
    ips   = [n["ip"] for n in nodes]
    tasks = [get_physical_node_state(ip) for ip in ips]
    states = await asyncio.gather(*tasks)               # parallel HTTP calls

    # 3) Aggregate results
    nodes_state  = dict(zip(ips, states))
    any_running  = any(s.get("running") for s in states)
    # 'all_available' is true only if *every* node answered with running=False
    # *and* without an error field.
    all_available = all(
        (not s.get("running")) and (not s.get("error")) for s in states
    )

    return {
        "running": any_running,
        "nodes_state": nodes_state,
        "all_available": all_available,
    }


@ctrl.post("/user/add")
async def add_user_controller(user: str = Body(...), password: str = Body(...), role: str = Body(...)):
    """
    Endpoint to add a new user to the database.

    Body Parameters:
    - user: Username.
    - password: Password for the new user.
    - role: Role assigned to the user (e.g., "admin", "user").

    Returns a success message or an error if the user could not be added.
    """
    from nebula.controller.database import add_user

    _validate_role(role)

    try:
        add_user(user, password, role)
        return {"detail": "User added successfully"}
    except Exception:
        logging.exception("Error adding user")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error adding user")


@ctrl.post("/user/delete")
async def remove_user_controller(user: str = Body(..., embed=True)):
    """
    Controller endpoint that inserts a new user into the database.

    Parameters:
    - user: The username for the new user.

    Returns a success message if the user is deleted, or an HTTP error if an exception occurs.
    """
    from nebula.controller.database import delete_user_from_db

    try:
        delete_user_from_db(user)
        return {"detail": "User deleted successfully"}
    except Exception:
        logging.exception("Error deleting user")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error deleting user")


@ctrl.post("/user/update")
async def update_user_controller(user: str = Body(...), password: str = Body(...), role: str = Body(...)):
    """
    Controller endpoint that modifies a user of the database.

    Parameters:
    - user: The username of the user.
    - password: The user's password.
    - role: The role of the user.

    Returns a success message if the user is updated, or an HTTP error if an exception occurs.
    """
    from nebula.controller.database import update_user

    _validate_role(role)

    try:
        update_user(user, password, role)
        return {"detail": "User updated successfully"}
    except Exception:
        logging.exception("Error updating user")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error updating user")


@ctrl.post("/user/verify")
async def verify_user_controller(user: str = Body(...), password: str = Body(...)):
    """
    Endpoint to verify user credentials.

    Body Parameters:
    - user: Username.
    - password: Password.

    Returns the user role on success or raises an error on failure.
    """
    from nebula.controller.database import get_user_info, list_users, verify

    try:
        user_submitted = user.upper()
        if (user_submitted in list_users()) and verify(user_submitted, password):
            user_info = get_user_info(user_submitted)
            return {"user": user_submitted, "role": user_info[2]}
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    except HTTPException:
        raise
    except Exception:
        logging.exception("Error verifying user")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error verifying user")


# Register all protected controller routes and the JWT API. Protected routes are
# added first so their static paths take precedence over the API's parametric
# ones (e.g. /users/roles vs /users/{user_id}).
app.include_router(ctrl)
include_api(app)  # /public, /auth, /users, /experiments (JWT API, no token)

if __name__ == "__main__":
    # Parse args from command line
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=CONTROLLER_PORT, help="Port to run the controller on.")
    args = parser.parse_args()
    logging.info(f"Starting frontend on port {args.port}")
    import uvicorn

    uvicorn.run(app, host=BIND_HOST, port=args.port)
