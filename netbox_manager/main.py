# SPDX-License-Identifier: Apache-2.0

import concurrent.futures
import glob
from importlib import metadata
import ipaddress
from itertools import groupby
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Optional, Set, Tuple, Dict, List
from typing_extensions import Annotated
import warnings

import ansible_runner
from dynaconf import Dynaconf, Validator, ValidationError
import git
from jinja2 import Template
from loguru import logger
import pynetbox
import typer
import yaml
from copy import deepcopy

from .dtl import Repo, NetBox

files_changed: list[str] = []

warnings.filterwarnings("ignore")


# Custom YAML Dumper for proper indentation of nested sequences
class ProperIndentDumper(yaml.Dumper):
    """Custom YAML Dumper that properly indents nested sequences.

    This ensures nested lists (like tags:) are indented correctly
    for yamllint validation. Without this, PyYAML's default behavior
    makes nested sequences align at the same indentation level as
    their parent key, which violates yamllint's indentation rules.
    """

    def increase_indent(self, flow=False, indentless=False):
        """Override to prevent indentless sequences."""
        return super(ProperIndentDumper, self).increase_indent(flow, False)


settings = Dynaconf(
    envvar_prefix="NETBOX_MANAGER",
    settings_files=["settings.toml", ".secrets.toml"],
    load_dotenv=True,
)


def _as_bool(value: object) -> bool:
    """Cast a bool, or a "true"/"yes" string, to bool for env-provided flags."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ["true", "yes"]


# NOTE: Register validators for common settings.
#
# Each setting uses a single validator that carries its default. A combined
# `Validator(X, is_type_of=...) | Validator(X, ..., default=D)` does NOT apply
# the default when X is unset: the first branch accepts the absence and
# short-circuits the OR, so the default never runs and `settings.X` then
# raises AttributeError (e.g. VERBOSE when configured purely via env vars).
settings.validators.register(
    Validator("DEVICETYPE_LIBRARY", default=None),
    Validator("MODULETYPE_LIBRARY", default=None),
    Validator("RESOURCES", default=None),
    Validator("VARS", default=None),
    Validator(
        "IGNORED_FILES",
        default=["000-external.yml", "000-external.yaml"],
    ),
    Validator("IGNORE_SSL_ERRORS", default=False, cast=_as_bool),
    Validator("VERBOSE", default=False, cast=_as_bool),
)

# Default device roles that should get Loopback0 interfaces
_DEFAULT_NODE_ROLES = [
    "compute",
    "storage",
    "resource",
    "control",
    "manager",
    "network",
    "metalbox",
    "dpu",
    "loadbalancer",
    "router",
    "firewall",
]

# Default switch roles that should also get Loopback0 interfaces
_DEFAULT_SWITCH_ROLES = [
    "accessleaf",
    "borderleaf",
    "computeleaf",
    "dataleaf",
    "leaf",
    "serviceleaf",
    "spine",
    "storageleaf",
    "superspine",
    "switch",
    "transferleaf",
]


def get_node_roles() -> List[str]:
    """Get node roles from settings, falling back to defaults."""
    return getattr(settings, "NODE_ROLES", None) or _DEFAULT_NODE_ROLES


def get_switch_roles() -> List[str]:
    """Get switch roles from settings, falling back to defaults."""
    return getattr(settings, "SWITCH_ROLES", None) or _DEFAULT_SWITCH_ROLES


def validate_netbox_connection():
    """Validate NetBox connection settings."""
    settings.validators.register(
        Validator("TOKEN", is_type_of=(str, int)),
        Validator("URL", is_type_of=str),
    )
    try:
        settings.validators.validate_all()
    except ValidationError as e:
        logger.error(f"Error validating NetBox connection settings: {e.details}")
        raise typer.Exit(1)


inventory = {
    "all": {
        "hosts": {
            "localhost": {
                "ansible_connection": "local",
                "ansible_python_interpreter": sys.executable,
            }
        }
    }
}

playbook_template = """
- name: Manage NetBox resources defined in {{ name }}
  connection: local
  hosts: localhost
  gather_facts: false

  vars:
    {{ vars | indent(4) }}

  tasks:
    {{ tasks | indent(4) }}
"""


def get_leading_number(path: str) -> str:
    """Extract the leading number from a filename for grouping purposes."""
    basename = os.path.basename(path)
    return basename.split("-")[0]


def find_device_names_in_structure(data: Dict[str, Any]) -> List[str]:
    """Recursively search for device names in a nested data structure."""
    device_names = []

    def _recursive_search(obj: Any) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key == "device" and isinstance(value, str):
                    device_names.append(value)
                elif isinstance(value, (dict, list)):
                    _recursive_search(value)
        elif isinstance(obj, list):
            for item in obj:
                _recursive_search(item)

    _recursive_search(data)
    return device_names


def deep_merge(dict1: Dict[str, Any], dict2: Dict[str, Any]) -> Dict[str, Any]:
    """Deep merge two dictionaries, with dict2 values taking precedence."""
    result = deepcopy(dict1)

    for key, value in dict2.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)

    return result


def find_yaml_files(directory: str) -> List[str]:
    """Find all YAML files in a directory and return sorted list."""
    yaml_files = []
    for ext in ["*.yml", "*.yaml"]:
        yaml_files.extend(glob.glob(os.path.join(directory, ext)))
    return sorted(yaml_files)


def create_netbox_api() -> pynetbox.api:
    """Create and configure NetBox API connection."""
    api = pynetbox.api(settings.URL, token=str(settings.TOKEN))
    if settings.IGNORE_SSL_ERRORS:
        api.http_session.verify = False
    return api


def get_device_role_slug(device: Any) -> str:
    """Extract device role slug from a device object."""
    if not device.role:
        return ""

    if hasattr(device.role, "slug"):
        return device.role.slug.lower()
    elif hasattr(device.role, "name"):
        return device.role.name.lower()
    return ""


def get_resource_name(resource: Any) -> str:
    """Extract a displayable name from a resource object."""
    return getattr(
        resource,
        "name",
        getattr(
            resource,
            "address",
            getattr(resource, "id", "unknown"),
        ),
    )


def load_global_vars() -> Dict[str, Any]:
    """Load and merge global variables from the VARS directory."""
    global_vars: Dict[str, Any] = {}

    vars_dir = getattr(settings, "VARS", None)
    if not vars_dir:
        return global_vars
    if not os.path.exists(vars_dir):
        logger.debug(f"VARS directory {vars_dir} does not exist, skipping global vars")
        return global_vars

    yaml_files = find_yaml_files(vars_dir)
    logger.debug(f"Loading global vars from {len(yaml_files)} files in {vars_dir}")

    for yaml_file in yaml_files:
        try:
            with open(yaml_file, "r", encoding="utf-8") as f:
                file_vars = yaml.safe_load(f)
                if file_vars:
                    logger.debug(f"Loading vars from {os.path.basename(yaml_file)}")
                    global_vars = deep_merge(global_vars, file_vars)
        except yaml.YAMLError as e:
            # Extract line and column information if available
            error_msg = f"Invalid YAML syntax in vars file '{yaml_file}'"
            if hasattr(e, "problem_mark"):
                mark = e.problem_mark
                error_msg += f" at line {mark.line + 1}, column {mark.column + 1}"
            if hasattr(e, "problem"):
                error_msg += f": {e.problem}"
            if hasattr(e, "context"):
                error_msg += f" ({e.context})"
            logger.error(error_msg)
        except FileNotFoundError:
            logger.error(f"Vars file not found: {yaml_file}")
        except Exception as e:
            logger.error(f"Error loading vars from {yaml_file}: {e}")

    return global_vars


def should_skip_task_by_filter(key: str, task_filter: str) -> bool:
    """Check if task should be skipped based on task filter."""
    normalized_filter = task_filter.replace("-", "_")
    normalized_key = key.replace("-", "_")
    return normalized_key != normalized_filter


def extract_device_names_from_task(key: str, value: Dict[str, Any]) -> List[str]:
    """Extract all device names referenced in a task."""
    device_names = []

    # A top-level 'device' on a uri task is a filter-only association and the
    # sole answer, so a device inside the request body cannot override it
    if key == "uri" and "device" in value:
        return [value["device"]]

    # Check if task has a 'device' field (for tasks that reference a device)
    if "device" in value:
        device_names.append(value["device"])
    # Check if task has a 'name' field and this is a device creation task
    elif key == "device" and "name" in value:
        device_names.append(value["name"])

    # Search for device names in nested structures
    nested_device_names = find_device_names_in_structure(value)
    device_names.extend(nested_device_names)

    return device_names


def validate_uri_device_association(value: Dict[str, Any]) -> None:
    """Reject a uri task whose filter-only 'device' association is not a string."""
    # Check presence, not truthiness: an empty 'device:' is still an
    # association to the extractor, so it must be rejected as well
    if "device" in value and not isinstance(value["device"], str):
        raise ValueError(
            f"uri task 'device' must be a string, got {type(value['device']).__name__}"
        )


def should_skip_task_by_device_filter(
    device_names: List[str], device_filters: List[str]
) -> bool:
    """Check if task should be skipped based on device filters."""
    if not device_names:
        return True  # Skip if no device names found

    return not any(
        filter_device in device_name
        for device_name in device_names
        for filter_device in device_filters
    )


def create_netbox_task(
    key: str,
    value: Dict[str, Any],
    register_var: Optional[str] = None,
    ignore_errors: bool = False,
) -> Dict[str, Any]:
    """Create a NetBox Ansible task from resource data."""
    state = value.pop("state", "present")

    # Extract update_vc_child parameter for device_interface tasks
    update_vc_child = None
    if key == "device_interface" and "update_vc_child" in value:
        update_vc_child = value.pop("update_vc_child")

    task: Dict[str, Any] = {
        "name": f"Manage NetBox resource {value.get('name', '')} of type {key}".replace(
            "  ", " "
        ),
        f"netbox.netbox.netbox_{key}": {
            "data": value,
            "state": state,
            "netbox_token": str(settings.TOKEN),
            "netbox_url": settings.URL,
            "validate_certs": not settings.IGNORE_SSL_ERRORS,
        },
    }

    # Add update_vc_child at the same level as data for device_interface tasks
    if update_vc_child is not None:
        netbox_module_key = f"netbox.netbox.netbox_{key}"
        netbox_module_config = task[netbox_module_key]
        assert isinstance(netbox_module_config, dict)  # Type narrowing for mypy
        netbox_module_config["update_vc_child"] = update_vc_child

    # Add register field if specified
    if register_var:
        task["register"] = register_var

    # Add ignore_errors if specified
    if ignore_errors:
        task["ignore_errors"] = True

    return task


def create_uri_task(
    value: Dict[str, Any],
    register_var: Optional[str] = None,
    ignore_errors: bool = False,
) -> Dict[str, Any]:
    """Create an ansible.builtin.uri task for direct NetBox API calls.

    Args:
        value: Dictionary containing 'body', 'method', and 'path' parameters
        register_var: Optional variable name to register the result
        ignore_errors: Whether to continue execution even if this task fails

    Returns:
        Dict containing the Ansible task configuration
    """
    # Extract parameters from value
    body = value.get("body", {})
    method = value.get("method", "GET")  # Default to GET if not specified
    path = value.get("path", "")

    # Ensure path doesn't start with /api/ as it will be added automatically
    if path.startswith("/api/"):
        path = path[5:]  # Remove /api/ prefix
    elif path.startswith("api/"):
        path = path[4:]  # Remove api/ prefix without leading slash

    # Clean up the path - remove leading slashes to avoid double slashes
    path = path.lstrip("/")

    # Construct the full URL
    netbox_url = settings.URL.rstrip("/")
    full_url = f"{netbox_url}/api/{path}"

    # Create the task
    task: Dict[str, Any] = {
        "name": f"NetBox API call: {method} {path}",
        "ansible.builtin.uri": {
            "url": full_url,
            "method": method,
            "headers": {
                "Authorization": f"Token {str(settings.TOKEN)}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            "body_format": "json",
            "body": body if body else None,
            "validate_certs": not settings.IGNORE_SSL_ERRORS,
            "status_code": [200, 201, 204],
        },
    }

    # Remove body if it's empty (for GET requests)
    if not body:
        uri_config = task["ansible.builtin.uri"]
        assert isinstance(uri_config, dict)  # Type narrowing for mypy
        del uri_config["body"]
        del uri_config["body_format"]

    # Add register field if specified
    if register_var:
        task["register"] = register_var

    # Add ignore_errors if specified
    if ignore_errors:
        task["ignore_errors"] = True

    return task


def create_ansible_playbook(
    file: str, template_vars: Dict[str, Any], template_tasks: List[Dict[str, Any]]
) -> str:
    """Create Ansible playbook from template variables and tasks."""
    template = Template(playbook_template)
    return template.render(
        {
            "name": os.path.basename(file),
            "vars": yaml.dump(template_vars, indent=2, default_flow_style=False),
            "tasks": yaml.dump(template_tasks, indent=2, default_flow_style=False),
        }
    )


def handle_file(
    file: str,
    dryrun: bool,
    task_filter: Optional[str] = None,
    device_filters: Optional[List[str]] = None,
    fail_fast: bool = False,
    show_playbooks: bool = False,
    verbose: bool = False,
    ignore_errors: bool = False,
) -> None:
    """Process a single YAML resource file and execute corresponding Ansible playbook."""
    # Load global vars first
    template_vars = load_global_vars()
    template_tasks = []

    logger.info(f"Handle file {file}")
    try:
        with open(file) as fp:
            data = yaml.safe_load(fp)
    except yaml.YAMLError as e:
        # Extract line and column information if available
        error_msg = f"Invalid YAML syntax in file '{file}'"
        if hasattr(e, "problem_mark"):
            mark = e.problem_mark
            error_msg += f" at line {mark.line + 1}, column {mark.column + 1}"
        if hasattr(e, "problem"):
            error_msg += f": {e.problem}"
        if hasattr(e, "context"):
            error_msg += f" ({e.context})"
        logger.error(error_msg)
        if fail_fast:
            raise typer.Exit(1)
        return
    except FileNotFoundError:
        logger.error(f"File not found: {file}")
        if fail_fast:
            raise typer.Exit(1)
        return
    except Exception as e:
        logger.error(f"Error reading file '{file}': {e}")
        if fail_fast:
            raise typer.Exit(1)
        return

    # Check if data is None (empty file)
    if data is None:
        logger.warning(f"File '{file}' is empty or contains only comments")
        return

    # Check if data is a list (expected format)
    if not isinstance(data, list):
        logger.error(
            f"Invalid YAML structure in file '{file}': Expected a list of tasks, got {type(data).__name__}"
        )
        if fail_fast:
            raise typer.Exit(1)
        return

    try:
        for idx, rtask in enumerate(data):
            # Validate task structure
            if not isinstance(rtask, dict):
                logger.error(
                    f"Invalid task structure in file '{file}' at index {idx}: Expected a dictionary, got {type(rtask).__name__}"
                )
                if fail_fast:
                    raise typer.Exit(1)
                continue

            if not rtask:
                logger.warning(f"Empty task in file '{file}' at index {idx}, skipping")
                continue

            # Check if task has a register field
            register_var = rtask.pop("register", None)

            # Get the first remaining key-value pair (the actual task)
            try:
                key, value = next(iter(rtask.items()))
            except StopIteration:
                logger.warning(
                    f"Task in file '{file}' at index {idx} has no content after removing 'register' field, skipping"
                )
                continue
            if key == "vars":
                # Merge local vars with global vars, local vars take precedence
                template_vars = deep_merge(template_vars, value)
                continue

            # Validate before filtering so a malformed association fails on
            # every run, not only on runs whose filters select the task
            if key == "uri" and isinstance(value, dict):
                validate_uri_device_association(value)

            # Apply task filter if specified
            if task_filter and should_skip_task_by_filter(key, task_filter):
                logger.debug(f"Skipping task of type '{key}' (filter: {task_filter})")
                continue

            # Apply device filter if specified, also to debug and uri tasks
            if device_filters:
                device_names = (
                    extract_device_names_from_task(key, value)
                    if isinstance(value, dict)
                    else []
                )
                if should_skip_task_by_device_filter(device_names, device_filters):
                    if device_names:
                        logger.debug(
                            f"Skipping task with devices '{device_names}' (device filters: {device_filters})"
                        )
                    else:
                        logger.debug(
                            f"Skipping task of type '{key}' with no device reference (device filters active)"
                        )
                    continue

            if key == "debug":
                task = {"ansible.builtin.debug": value}
                # Add register field if specified for debug tasks
                if register_var:
                    task["register"] = register_var
                # Add ignore_errors if specified
                if ignore_errors:
                    task["ignore_errors"] = True
                template_tasks.append(task)
            elif key == "uri":
                # Handle direct NetBox API calls via ansible.builtin.uri
                task = create_uri_task(value, register_var, ignore_errors)
                template_tasks.append(task)
            else:
                task = create_netbox_task(key, value, register_var, ignore_errors)
                template_tasks.append(task)
    except Exception as e:
        logger.error(f"Error processing tasks in file '{file}': {e}")
        if fail_fast:
            raise typer.Exit(1)
        return

    # Skip file if no tasks remain after filtering
    if not template_tasks:
        logger.info(f"No tasks to execute in {file} after filtering")
        return

    playbook_resources = create_ansible_playbook(file, template_vars, template_tasks)

    if show_playbooks:
        # Output the playbook to stdout
        print(f"# Playbook for {file}")
        print(playbook_resources)
        print()  # Add blank line between playbooks
        return

    with tempfile.TemporaryDirectory() as temp_dir:
        with tempfile.NamedTemporaryFile(
            mode="w+", suffix=".yml", delete=False, dir=temp_dir
        ) as temp_file:
            temp_file.write(playbook_resources)

        if dryrun:
            logger.info(f"Skip the execution of {file} as only one dry run")
        else:
            # Prepare verbosity parameters - ansible-runner expects an integer
            verbosity = 3 if verbose else None

            result = ansible_runner.run(
                playbook=temp_file.name,
                private_data_dir=temp_dir,
                inventory=inventory,
                cancel_callback=lambda: None,
                verbosity=verbosity,
                envvars={
                    "ANSIBLE_STDOUT_CALLBACK": "ansible.builtin.default",
                    "ANSIBLE_CALLBACKS_ENABLED": "ansible.builtin.default",
                    "ANSIBLE_STDOUT_CALLBACK_RESULT_FORMAT": "yaml",
                },
            )
            if fail_fast and result.status == "failed":
                logger.error(
                    f"Ansible playbook failed for {file}. Exiting due to --fail option."
                )
                raise typer.Exit(1)


def signal_handler_sigint(sig: int, frame: Any) -> None:
    """Handle SIGINT signal gracefully."""
    print("SIGINT received. Exit.")
    raise typer.Exit()


def init_logger(debug: bool = False) -> None:
    """Initialize logger with consistent format and level."""
    log_fmt = (
        "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | "
        "<level>{message}</level>"
    )

    log_level = "DEBUG" if debug else "INFO"

    logger.remove()
    logger.add(sys.stderr, format=log_fmt, level=log_level, colorize=True)


def process_device_and_module_types(
    settings_attr: str, skip_flag: bool, type_name: str
) -> None:
    """Process device types or module types with common logic."""
    library_path = getattr(settings, settings_attr, None)
    if not library_path or skip_flag:
        return

    logger.info(f"Manage {type_name}")
    dtl_repo = Repo(library_path)
    dtl_netbox = NetBox(settings)

    try:
        files, vendors = dtl_repo.get_devices()
        types_data = dtl_repo.parse_files(files)

        dtl_netbox.create_manufacturers(vendors)

        if type_name == "devicetypes":
            dtl_netbox.create_device_types(types_data)
        else:  # moduletypes
            dtl_netbox.create_module_types(types_data)

    except FileNotFoundError:
        logger.error(f"Could not load {type_name} in {library_path}")


def discover_resource_files(
    resources_dir: str, limit: Optional[str] = None
) -> List[str]:
    """Discover and return sorted list of resource files."""
    files = []

    # Find files directly in resources directory
    for extension in ["yml", "yaml"]:
        try:
            top_level_files = glob.glob(os.path.join(resources_dir, f"*.{extension}"))
            # Apply limit filter at file level
            if limit:
                top_level_files = [
                    f for f in top_level_files if os.path.basename(f).startswith(limit)
                ]
            files.extend(top_level_files)
        except FileNotFoundError:
            logger.error(f"Could not load resources in {resources_dir}")

    # Find files in numbered subdirectories (excluding vars directory)
    vars_dirname = None
    vars_dir = getattr(settings, "VARS", None)
    if vars_dir:
        vars_dirname = os.path.basename(vars_dir)

    try:
        for item in os.listdir(resources_dir):
            item_path = os.path.join(resources_dir, item)
            if os.path.isdir(item_path) and (not vars_dirname or item != vars_dirname):
                # Only process directories that start with a number and hyphen
                if re.match(r"^\d+-.+", item):
                    # Apply limit filter at directory level
                    if limit and not item.startswith(limit):
                        continue

                    dir_files = []
                    for extension in ["yml", "yaml"]:
                        dir_files.extend(
                            glob.glob(os.path.join(item_path, f"*.{extension}"))
                        )
                    # Sort files within the directory by their basename
                    dir_files.sort(key=lambda f: os.path.basename(f))
                    files.extend(dir_files)
    except FileNotFoundError:
        pass

    return files


def callback_version(value: bool) -> None:
    """Show version and exit if requested."""
    if value:
        print(f"Version {metadata.version('netbox-manager')}")
        raise typer.Exit()


def _run_main(
    always: bool = True,
    debug: bool = False,
    dryrun: bool = False,
    limit: Optional[str] = None,
    parallel: Optional[int] = 1,
    version: Optional[bool] = None,
    skipdtl: bool = False,
    skipmtl: bool = False,
    skipres: bool = False,
    wait: bool = True,
    filter_task: Optional[str] = None,
    include_ignored_files: bool = False,
    filter_device: Optional[list[str]] = None,
    fail_fast: bool = False,
    show_playbooks: bool = False,
    verbose: bool = False,
    ignore_errors: bool = False,
) -> None:
    start = time.time()

    # Initialize logger
    init_logger(debug)

    # Validate NetBox connection settings for run command
    validate_netbox_connection()

    # install netbox.netbox collection
    # ansible-galaxy collection install netbox.netbox

    # check for changed files
    if not always:
        try:
            config_repo = git.Repo(".")
        except git.exc.InvalidGitRepositoryError:
            logger.error(
                "If only changed files are to be processed, the netbox-manager must be called in a Git repository."
            )
            raise typer.Exit()

        commit = config_repo.head.commit
        files_changed = [str(item.a_path) for item in commit.diff(commit.parents[0])]

        if debug:
            logger.debug(
                "A list of the changed files follows. Only changed files are processed."
            )
            for f in files_changed:
                logger.debug(f"- {f}")

        # skip devicetype library when no files changed there
        if not skipdtl and not any(
            f.startswith(settings.DEVICETYPE_LIBRARY) for f in files_changed
        ):
            logger.debug(
                "No file changes in the devicetype library. Devicetype library will be skipped."
            )
            skipdtl = True

        # skip moduletype library when no files changed there
        if not skipmtl and not any(
            f.startswith(settings.MODULETYPE_LIBRARY) for f in files_changed
        ):
            logger.debug(
                "No file changes in the moduletype library. Moduletype library will be skipped."
            )
            skipmtl = True

        # skip resources when no files changed there
        if not skipres and not any(
            f.startswith(settings.RESOURCES) for f in files_changed
        ):
            logger.debug("No file changes in the resources. Resources will be skipped.")
            skipres = True

    if skipdtl and skipmtl and skipres:
        raise typer.Exit()

    # wait for NetBox service
    if wait:
        logger.info("Wait for NetBox service")

        # Create playbook_wait with validated settings
        playbook_wait = f"""
- name: Wait for NetBox service
  hosts: localhost
  gather_facts: false

  tasks:
    - name: Wait for NetBox service REST API
      ansible.builtin.uri:
        url: "{settings.URL.rstrip('/')}/api/"
        headers:
          Authorization: "Token {str(settings.TOKEN)}"
          Accept: application/json
        status_code: [200]
        validate_certs: {not settings.IGNORE_SSL_ERRORS}
      register: result
      retries: 60
      delay: 5
      until: result.status == 200 or result.status == 403
"""

        with tempfile.TemporaryDirectory() as temp_dir:
            with tempfile.NamedTemporaryFile(
                mode="w+", suffix=".yml", delete=False
            ) as temp_file:
                temp_file.write(playbook_wait)

            ansible_result = ansible_runner.run(
                playbook=temp_file.name,
                private_data_dir=temp_dir,
                inventory=inventory,
                cancel_callback=lambda: None,
                envvars={
                    "ANSIBLE_STDOUT_CALLBACK": "ansible.builtin.default",
                    "ANSIBLE_CALLBACKS_ENABLED": "ansible.builtin.default",
                    "ANSIBLE_STDOUT_CALLBACK_RESULT_FORMAT": "yaml",
                },
            )
            if (
                "localhost" in ansible_result.stats["failures"]
                and ansible_result.stats["failures"]["localhost"] > 0
            ):
                logger.error("Failed to establish connection to netbox")
                raise typer.Exit()

    # prepare devicetype and moduletype library
    if (settings.DEVICETYPE_LIBRARY and not skipdtl) or (
        settings.MODULETYPE_LIBRARY and not skipmtl
    ):
        dtl_netbox = NetBox(settings)

    # manage devicetypes
    if settings.DEVICETYPE_LIBRARY and not skipdtl:
        logger.info("Manage devicetypes")

        dtl_repo = Repo(settings.DEVICETYPE_LIBRARY)

        try:
            files, vendors = dtl_repo.get_devices()
            device_types = dtl_repo.parse_files(files)

            dtl_netbox.create_manufacturers(vendors)
            dtl_netbox.create_device_types(device_types)
        except FileNotFoundError:
            logger.error(
                f"Could not load device types in {settings.DEVICETYPE_LIBRARY}"
            )

    # manage moduletypes
    if settings.MODULETYPE_LIBRARY and not skipmtl:
        logger.info("Manage moduletypes")

        dtl_repo = Repo(settings.MODULETYPE_LIBRARY)

        try:
            files, vendors = dtl_repo.get_devices()
            module_types = dtl_repo.parse_files(files)

            dtl_netbox.create_manufacturers(vendors)
            dtl_netbox.create_module_types(module_types)
        except FileNotFoundError:
            logger.error(
                f"Could not load module types in {settings.MODULETYPE_LIBRARY}"
            )

    # manage resources
    if not skipres:
        logger.info("Manage resources")

        files = discover_resource_files(settings.RESOURCES, limit)

        if not always:
            files_filtered = [f for f in files if f in files_changed]
        else:
            files_filtered = files

        # Filter out ignored files unless include_ignored_files is True
        if not include_ignored_files:
            ignored_files = getattr(
                settings, "IGNORED_FILES", ["000-external.yml", "000-external.yaml"]
            )
            files_filtered = [
                f
                for f in files_filtered
                if not any(
                    os.path.basename(f) == ignored_file
                    for ignored_file in ignored_files
                )
            ]
            if debug and len(files) != len(files_filtered):
                logger.debug(
                    f"Filtered out {len(files) - len(files_filtered)} ignored files"
                )

        files_filtered.sort(key=get_leading_number)
        files_grouped = []
        for _, group in groupby(files_filtered, key=get_leading_number):
            files_grouped.append(list(group))

        for group in files_grouped:  # type: ignore[assignment]
            if group:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=parallel
                ) as executor:
                    futures = [
                        executor.submit(
                            handle_file,
                            file,
                            dryrun,
                            filter_task,
                            filter_device,
                            fail_fast,
                            show_playbooks,
                            verbose,
                            ignore_errors,
                        )
                        for file in group
                    ]
                    for future in concurrent.futures.as_completed(futures):
                        future.result()

    end = time.time()
    logger.info(f"Runtime: {(end-start):.4f}s")


app = typer.Typer()


@app.command(
    name="run", help="Process NetBox resources, device types, and module types"
)
def run_command(
    always: Annotated[bool, typer.Option(help="Always run")] = True,
    debug: Annotated[bool, typer.Option(help="Debug")] = False,
    dryrun: Annotated[bool, typer.Option(help="Dry run")] = False,
    limit: Annotated[Optional[str], typer.Option(help="Limit files by prefix")] = None,
    parallel: Annotated[
        Optional[int], typer.Option(help="Process up to n files in parallel")
    ] = 1,
    version: Annotated[
        Optional[bool],
        typer.Option(
            "--version",
            help="Show version and exit",
            callback=callback_version,
            is_eager=True,
        ),
    ] = None,
    skipdtl: Annotated[bool, typer.Option(help="Skip devicetype library")] = False,
    skipmtl: Annotated[bool, typer.Option(help="Skip moduletype library")] = False,
    skipres: Annotated[bool, typer.Option(help="Skip resources")] = False,
    wait: Annotated[bool, typer.Option(help="Wait for NetBox service")] = True,
    filter_task: Annotated[
        Optional[str],
        typer.Option(
            help="Filter tasks by type (e.g., 'device', 'device_interface', 'uri')"
        ),
    ] = None,
    include_ignored_files: Annotated[
        bool, typer.Option(help="Include files that are normally ignored")
    ] = False,
    filter_device: Annotated[
        Optional[List[str]],
        typer.Option(
            help="Filter tasks by device name, matched as a substring (can be used multiple times)"
        ),
    ] = None,
    fail_fast: Annotated[
        bool, typer.Option("--fail-fast", help="Exit on first Ansible playbook failure")
    ] = False,
    show_playbooks: Annotated[
        bool,
        typer.Option(
            "--show-playbooks",
            help="Output generated playbooks to stdout without executing them",
        ),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose", help="Run ansible-playbook with -vvv for detailed output"
        ),
    ] = False,
    ignore_errors: Annotated[
        bool,
        typer.Option("--ignore-errors", help="Continue execution even if tasks fail"),
    ] = False,
) -> None:
    """Process NetBox resources, device types, and module types."""
    _run_main(
        always,
        debug,
        dryrun,
        limit,
        parallel,
        version,
        skipdtl,
        skipmtl,
        skipres,
        wait,
        filter_task,
        include_ignored_files,
        filter_device,
        fail_fast,
        show_playbooks,
        verbose,
        ignore_errors,
    )


@app.command(
    name="export-archive",
    help="Export devicetypes, moduletypes, resources, and variables to netbox-export.tar.gz",
)
def export_archive(
    image: bool = typer.Option(
        False,
        "--image",
        "-i",
        help="Create an ext4 image file containing the tarball",
    ),
    image_size: int = typer.Option(
        100,
        "--image-size",
        help="Size of the ext4 image in MB (default: 100)",
    ),
) -> None:
    """Export devicetypes, moduletypes, resources, and variables to netbox-export.tar.gz."""
    # Initialize logger
    init_logger()

    directories: List[Tuple[str, str]] = []
    for setting in ("DEVICETYPE_LIBRARY", "MODULETYPE_LIBRARY", "RESOURCES", "VARS"):
        directory = getattr(settings, setting, None)
        if not directory or not os.path.exists(directory):
            continue

        name = os.path.basename(os.path.abspath(directory))
        source = os.path.realpath(directory)
        # Merged into another directory, variable files would run as resource files
        if setting == "VARS" and any(
            name == other_name and source != other_source
            for other_name, other_source in directories
        ):
            logger.error(
                f"VARS directory {directory} has the same name as another exported directory"
            )
            raise typer.Exit(1)
        directories.append((name, source))

    if not directories:
        logger.error("No directories found to export")
        raise typer.Exit(1)

    output_file = "netbox-export.tar.gz"
    image_file = "netbox-export.img"

    try:
        # Create temporary file with git commit information
        commit_info_file = None
        try:
            repo = git.Repo(".")
            commit = repo.head.commit

            # Create temporary file with commit information
            with tempfile.NamedTemporaryFile(
                mode="w", delete=False, suffix=".txt"
            ) as f:
                commit_info_file = f.name
                f.write("NetBox Manager Export - Git Commit Information\n")
                f.write("=" * 50 + "\n\n")
                f.write(f"Commit Hash:   {commit.hexsha}\n")
                f.write(
                    f"Commit Date:   {commit.committed_datetime.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
                )
                f.write(f"Branch:        {repo.active_branch.name}\n")

            logger.info(f"Git commit info captured: {commit.hexsha[:8]}")
        except git.exc.InvalidGitRepositoryError:
            logger.warning("Not a git repository - skipping commit info in export")
        except Exception as e:
            logger.warning(f"Could not retrieve git commit info: {e}")

        with tarfile.open(output_file, "w:gz") as tar:
            # Add git commit info file if it was created
            if commit_info_file and os.path.exists(commit_info_file):
                logger.info("Adding COMMIT_INFO.txt to archive")
                tar.add(commit_info_file, arcname="COMMIT_INFO.txt")

            for name, source in directories:
                logger.info(f"Adding {source} to archive as {name}")
                tar.add(source, arcname=name)

        # Clean up temporary commit info file
        if commit_info_file and os.path.exists(commit_info_file):
            os.remove(commit_info_file)

        logger.info(f"Export completed: {output_file}")

        if image:
            # Check if running on Linux
            if platform.system() != "Linux":
                logger.error("Creating ext4 images is only supported on Linux systems")
                raise typer.Exit(1)

            # Create image file with specified size
            logger.info(f"Creating {image_size}MB ext4 image: {image_file}")

            # Create empty image file
            with open(image_file, "wb") as f:
                f.truncate(image_size * 1024 * 1024)

            logger.info("Creating ext4 filesystem")
            subprocess.check_call(["mkfs.ext4", "-F", image_file])

            logger.info(f"Copying tarball {output_file} into image")
            subprocess.check_call(
                ["e2cp", output_file, f"{image_file}:/{os.path.basename(output_file)}"]
            )
            os.remove(output_file)

            logger.info(
                f"Export completed: {image_file} ({image_size}MB ext4 image containing {output_file})"
            )

    except Exception as e:
        logger.error(f"Failed to create export: {e}")
        raise typer.Exit(1)


# Ceilings for _safe_extractall's decompression-bomb guard. Both are generous
# for a real netbox-export archive (YAML config directories); adjust here if a
# legitimate export ever approaches them.
_MAX_EXTRACT_BYTES = 10 * 1024**3  # 10 GiB decompressed
_MAX_EXTRACT_MEMBERS = 100_000


def _safe_extractall(tar: tarfile.TarFile, path: str) -> None:
    """Extract ``tar`` into ``path`` without letting members escape it.

    Guards against CVE-2007-4559: a crafted archive whose member names use
    ``../`` or absolute paths (or point outside via symlinks) can otherwise
    write anywhere the process can reach. Prefers the ``data`` extraction
    filter (PEP 706) and falls back to an explicit destination check on
    interpreters that predate it.

    Also bounds the member count and cumulative decompressed size so a
    decompression bomb (a few-MB gzip expanding to hundreds of GB or to
    millions of members) cannot exhaust the extraction filesystem or buffer
    an unbounded member index into memory. Headers are streamed lazily and
    the ceilings checked before extraction, so an oversized archive is
    rejected before any of its data is written.
    """
    total_bytes = 0
    for count, member in enumerate(tar, start=1):
        if count > _MAX_EXTRACT_MEMBERS:
            raise tarfile.TarError(
                f"Archive exceeds member cap of {_MAX_EXTRACT_MEMBERS}"
            )
        total_bytes += member.size
        if total_bytes > _MAX_EXTRACT_BYTES:
            raise tarfile.TarError(
                "Archive exceeds decompressed-size cap of "
                f"{_MAX_EXTRACT_BYTES} bytes"
            )

    if hasattr(tarfile, "data_filter"):
        tar.extractall(path, filter="data")
        return

    base = os.path.abspath(path)
    for member in tar.getmembers():
        target = os.path.abspath(os.path.join(base, member.name))
        if os.path.commonpath([base, target]) != base:
            raise tarfile.TarError(
                f"Blocked path traversal in tar member: {member.name}"
            )
        if member.issym() or member.islnk():
            # Link targets must also stay within ``base``: a link pointing
            # outside lets a later member be written through it and escape the
            # extraction root. A hardlink target is resolved relative to the
            # archive root; a symlink target relative to the link's directory.
            if member.islnk():
                link_target = os.path.join(base, member.linkname)
            else:
                link_target = os.path.join(
                    base, os.path.dirname(member.name), member.linkname
                )
            link_target = os.path.abspath(link_target)
            if os.path.commonpath([base, link_target]) != base:
                raise tarfile.TarError(
                    "Blocked link traversal in tar member: "
                    f"{member.name} -> {member.linkname}"
                )
    tar.extractall(path)


@app.command(
    name="import-archive",
    help="Import and sync content from a netbox-export.tar.gz file",
)
def import_archive(
    input_file: str = typer.Option(
        "netbox-export.tar.gz",
        "--input",
        "-i",
        help="Input tarball file to import (default: netbox-export.tar.gz)",
    ),
    destination: str = typer.Option(
        "/opt/configuration/netbox",
        "--destination",
        "-d",
        help="Destination directory for imported content (default: /opt/configuration/netbox)",
    ),
) -> None:
    """Import and sync content from a netbox-export.tar.gz file to local directories."""
    # Initialize logger
    init_logger()

    if not os.path.exists(input_file):
        logger.error(f"Input file not found: {input_file}")
        raise typer.Exit(1)

    # Create temporary directory for extraction
    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            logger.info(f"Extracting {input_file} to temporary directory")
            with tarfile.open(input_file, "r:gz") as tar:
                _safe_extractall(tar, temp_dir)

            # Removed before the first sync and written after the last one, so the
            # file never names a commit the files at the destination do not come from
            commit_info = os.path.join(destination, "COMMIT_INFO.txt")
            if os.path.lexists(commit_info):
                os.remove(commit_info)

            # Process each extracted directory
            for item in os.listdir(temp_dir):
                source_path = os.path.join(temp_dir, item)
                if not os.path.isdir(source_path):
                    continue

                # Target path is the item name under the destination directory
                target_path = os.path.join(destination, item)
                logger.info(f"Syncing {item} to {target_path}")

                # Ensure target directory exists
                os.makedirs(target_path, exist_ok=True)

                # Use rsync to sync directories
                rsync_cmd = [
                    "rsync",
                    "-av",
                    "--delete",
                    f"{source_path}/",
                    f"{target_path}/",
                ]

                result = subprocess.run(rsync_cmd, capture_output=True, text=True)

                if result.returncode != 0:
                    logger.error(f"rsync failed: {result.stderr}")
                    raise typer.Exit(1)

                logger.info(f"Successfully synced {item}")

            extracted_commit_info = os.path.join(temp_dir, "COMMIT_INFO.txt")
            if os.path.isfile(extracted_commit_info):
                os.makedirs(destination, exist_ok=True)
                # Not copy or copy2: they keep the mode, which is 0600 in the archive
                shutil.copyfile(extracted_commit_info, commit_info)
                logger.info(f"Wrote {commit_info}")
            else:
                logger.warning("Archive has no COMMIT_INFO.txt")

            logger.info("Import completed successfully")

        except Exception as e:
            logger.error(f"Failed to import: {e}")
            raise typer.Exit(1)


def has_sonic_hwsku_parameter(device: Any) -> bool:
    """Check if device has sonic_parameters.hwsku custom field."""
    if not (hasattr(device, "custom_fields") and device.custom_fields):
        return False

    sonic_params = device.custom_fields.get("sonic_parameters")
    return bool(
        sonic_params and isinstance(sonic_params, dict) and sonic_params.get("hwsku")
    )


def should_have_loopback_interface(device: Any) -> bool:
    """Determine if a device should have a Loopback0 interface."""
    device_role_slug = get_device_role_slug(device)
    node_roles = get_node_roles()
    switch_roles = get_switch_roles()

    # Node roles always get Loopback0 interfaces
    if device_role_slug in node_roles:
        return True

    # Switch roles and switch device types only get Loopback0 if they have sonic_parameters.hwsku
    is_switch_role = device_role_slug in switch_roles
    is_switch_type = (
        device.device_type
        and hasattr(device.device_type, "model")
        and "switch" in device.device_type.model.lower()
    )

    if is_switch_role or is_switch_type:
        if has_sonic_hwsku_parameter(device):
            sonic_params = device.custom_fields.get("sonic_parameters")
            context = (
                f"role: {device_role_slug}"
                if is_switch_role
                else f"type: {device.device_type.model.lower()}"
            )
            logger.debug(
                f"Switch {device.name} ({context}) has sonic_parameters.hwsku: {sonic_params.get('hwsku')}"
            )
            return True
        else:
            context = (
                f"role: {device_role_slug}"
                if is_switch_role
                else f"type: {device.device_type.model.lower()}"
            )
            logger.debug(
                f"Switch {device.name} ({context}) does not have sonic_parameters.hwsku, skipping Loopback0"
            )

    return False


def _generate_loopback_interfaces() -> List[Dict[str, Any]]:
    """Generate Loopback0 interfaces for eligible devices that don't have them."""
    tasks = []
    netbox_api = create_netbox_api()

    logger.info("Analyzing devices for Loopback0 interface creation...")
    all_devices = netbox_api.dcim.devices.all()

    for device in all_devices:
        if should_have_loopback_interface(device):
            tasks.append(
                {
                    "device_interface": {
                        "device": device.name,
                        "name": "Loopback0",
                        "type": "virtual",
                        "enabled": True,
                        "tags": ["managed-by-osism"],
                    }
                }
            )
            logger.info(f"Will create Loopback0 interface for device: {device.name}")

    logger.info(f"Generated {len(tasks)} Loopback0 interface creation tasks")
    return tasks


def _get_cluster_segment_config_context(
    netbox_api: pynetbox.api, cluster_id: int, cluster_name: str = ""
) -> Dict[str, Any]:
    """
    Retrieve the specific segment config context for a cluster via separate API call.

    Each cluster has a config context assigned with the same name as the segment.
    This function retrieves the content of that specific config context.

    Args:
        netbox_api: The NetBox API connection
        cluster_id: The cluster ID to retrieve context for
        cluster_name: Optional cluster name for logging

    Returns:
        dict: The configuration context data from the segment-specific config context
    """
    try:
        logger.debug(
            f"Retrieving segment config context for cluster {cluster_name} (ID: {cluster_id}) via separate API call"
        )

        # Get all config contexts that apply to this cluster
        config_contexts = netbox_api.extras.config_contexts.filter(clusters=cluster_id)

        # Look for the config context with the same name as the cluster (segment name)
        segment_context = None
        for ctx in config_contexts:
            if ctx.name == cluster_name:
                logger.debug(
                    f"Found segment config context: '{ctx.name}' for cluster {cluster_name}"
                )
                segment_context = ctx
                break

        if segment_context and segment_context.data:
            logger.info(
                f"Retrieved segment config context '{segment_context.name}' for cluster {cluster_name}"
            )

            # Log the specific loopback configuration found
            if "_segment_loopback_network_ipv4" in segment_context.data:
                ipv4_net = segment_context.data.get("_segment_loopback_network_ipv4")
                ipv6_net = segment_context.data.get("_segment_loopback_network_ipv6")
                logger.debug(
                    f"Found loopback config in {segment_context.name}: IPv4={ipv4_net}, IPv6={ipv6_net}"
                )

            return segment_context.data
        elif segment_context and not segment_context.data:
            logger.warning(
                f"Config context '{segment_context.name}' found for cluster {cluster_name} but contains no data"
            )
            return {}
        else:
            logger.warning(
                f"No segment config context found for cluster {cluster_name} (expected config context with name '{cluster_name}')"
            )
            return {}

    except Exception as e:
        logger.error(
            f"Error retrieving segment config context for cluster {cluster_name} (ID: {cluster_id}): {e}"
        )
        return {}


def group_devices_by_cluster(
    devices_with_clusters: List[Any],
) -> Dict[int, Dict[str, Any]]:
    """Group devices by their assigned cluster."""
    clusters_dict = {}
    for device in devices_with_clusters:
        cluster_id = device.cluster.id
        if cluster_id not in clusters_dict:
            clusters_dict[cluster_id] = {"cluster": device.cluster, "devices": []}
        clusters_dict[cluster_id]["devices"].append(device)
    return clusters_dict


_BAY_OFFSETS_LOOKUP_FAILED: Any = object()


def _bay_name_offset(bay_name: Optional[str]) -> Optional[int]:
    """Trailing integer of the bay name minus 1, or None."""
    if not bay_name:
        return None
    match = re.search(r"(\d+)$", bay_name)
    if not match:
        return None
    offset = int(match.group(1)) - 1
    if offset < 0:
        return None
    return offset


def _get_device_type_bay_offsets(
    netbox_api: pynetbox.api, device_type_id: int, cache: Dict[int, Any]
) -> Any:
    """loopback_bay_offsets of a device type, fetched at most once per run."""
    if device_type_id in cache:
        return cache[device_type_id]

    try:
        device_type = netbox_api.dcim.device_types.get(device_type_id)
    except Exception as e:
        logger.error(
            f"Error retrieving loopback_bay_offsets of device type id {device_type_id}: {e}"
        )
        bay_offsets = _BAY_OFFSETS_LOOKUP_FAILED
    else:
        if device_type is None:
            # pynetbox returns None instead of raising on a 404. The id comes
            # from the chassis record, so a missing device type is a failed
            # lookup, not a device type without a mapping.
            logger.error(
                f"Error retrieving loopback_bay_offsets of device type id {device_type_id}: NetBox returned no device type with this id"
            )
            bay_offsets = _BAY_OFFSETS_LOOKUP_FAILED
        else:
            custom_fields = getattr(device_type, "custom_fields", None)
            bay_offsets = (
                custom_fields.get("loopback_bay_offsets") if custom_fields else None
            )

    cache[device_type_id] = bay_offsets
    return bay_offsets


def _resolve_loopback_placement(
    netbox_api: pynetbox.api,
    device: Any,
    devices_by_id: Dict[int, Any],
    bay_offsets_cache: Dict[int, Any],
) -> Optional[Tuple[Any, int]]:
    """Return (rack_device, device_offset), or None when the device is skipped."""
    name = device.name

    explicit: Optional[int] = None
    if hasattr(device, "custom_fields") and device.custom_fields:
        raw = device.custom_fields.get("loopback_device_offset")
        if raw is not None:
            try:
                explicit = int(raw)
            except (ValueError, TypeError):
                logger.warning(
                    f"Device '{name}' has invalid loopback_device_offset '{raw}' (not convertible to int), skipping loopback generation"
                )
                return None

    parent = getattr(device, "parent_device", None)
    if parent is None:
        return device, (0 if explicit is None else explicit)

    rack_device = devices_by_id.get(parent.id)
    if rack_device is None:
        logger.warning(
            f"Device '{name}' is installed in a bay of device id {parent.id}, which NetBox did not return, skipping loopback generation"
        )
        return None

    bay_name = getattr(getattr(parent, "device_bay", None), "name", None)
    if explicit is not None:
        device_offset, source = explicit, "device custom field"
    else:
        device_type_id = getattr(getattr(rack_device, "device_type", None), "id", None)
        bay_offsets = (
            _get_device_type_bay_offsets(netbox_api, device_type_id, bay_offsets_cache)
            if device_type_id is not None
            else None
        )

        if bay_offsets is _BAY_OFFSETS_LOOKUP_FAILED:
            logger.warning(
                f"Device '{name}': loopback_bay_offsets of the device type of '{rack_device.name}' could not be read, skipping loopback generation"
            )
            return None
        if bay_offsets is not None and not isinstance(bay_offsets, dict):
            logger.warning(
                f"Device type of '{rack_device.name}' has invalid loopback_bay_offsets (expected an object mapping bay name to offset), skipping loopback generation for device '{name}'"
            )
            return None

        if bay_offsets is not None and bay_name in bay_offsets:
            value = bay_offsets[bay_name]
            try:
                device_offset = int(value)
            except (ValueError, TypeError):
                logger.warning(
                    f"Device type of '{rack_device.name}' has invalid loopback_bay_offsets entry '{value}' for bay '{bay_name}' "
                    f"(not convertible to int), skipping loopback generation for device '{name}'"
                )
                return None
            source = "device type mapping"
        else:
            derived = _bay_name_offset(bay_name)
            if derived is None:
                logger.warning(
                    f"Device '{name}' is installed in bay '{bay_name}' of '{rack_device.name}', but no loopback offset can be derived from the bay name; "
                    "set loopback_device_offset on the device or loopback_bay_offsets on the device type, skipping loopback generation"
                )
                return None
            device_offset, source = derived, "bay name"

    logger.debug(
        f"Device '{name}' in bay '{bay_name}' of '{rack_device.name}': loopback offset {device_offset} ({source})"
    )
    return rack_device, device_offset


def calculate_loopback_ips(
    device: Any,
    ipv4_network: Any,
    ipv6_network: Optional[Any],
    offset: int,
    multiplicator: int = 2,
    rack_device: Optional[Any] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Calculate IPv4 and IPv6 loopback addresses for a device.

    The rack position is read from ``rack_device`` when it is given and is not
    ``device``: the chassis of a device installed in a device bay.
    """
    position_source = device if rack_device is None else rack_device
    position = getattr(position_source, "position", None)
    if position is None:
        if position_source is device:
            logger.warning(
                f"Device '{device.name}' has no rack position, skipping loopback generation"
            )
        else:
            logger.warning(
                f"Device '{device.name}' is installed in a bay of '{position_source.name}', which has no rack position, skipping loopback generation"
            )
        return None, None

    # Validate position is an integer
    if not isinstance(position, int):
        try:
            position = int(position)
            logger.debug(
                f"Device '{device.name}' position converted from {type(getattr(position_source, 'position', None)).__name__} to int: {position}"
            )
        except (ValueError, TypeError) as e:
            logger.warning(
                f"Device '{device.name}' has invalid position '{getattr(position_source, 'position', None)}' (not convertible to int), skipping loopback generation: {e}"
            )
            return None, None

    # Calculate IPv4 address: byte_4 = device_position * multiplicator - 1 + offset
    byte_4 = position * multiplicator - 1 + offset

    try:
        # Convert network to list of octets and modify the last octet
        network_int = int(ipv4_network.network_address)
        device_ipv4_int = network_int + byte_4
        device_ipv4 = ipaddress.IPv4Address(device_ipv4_int)
        device_ipv4_with_mask = f"{device_ipv4}/32"

        ipv6_addr = None
        if ipv6_network:
            try:
                # Convert IPv4 to IPv6: fd93:363d:dab8:0:10:10:128:3/128
                ipv4_octets = str(device_ipv4).split(".")
                ipv6_suffix = f"{ipv4_octets[0]}:{ipv4_octets[1]}:{ipv4_octets[2]}:{ipv4_octets[3]}"

                # Create IPv6 address using the network prefix and IPv4-based suffix
                network_prefix = str(ipv6_network.network_address).rstrip("::")
                if network_prefix.endswith(":"):
                    network_prefix = network_prefix.rstrip(":")
                ipv6_addr = f"{network_prefix}:0:{ipv6_suffix}/128"
            except Exception as e:
                logger.error(
                    f"Error generating IPv6 address for device '{device.name}': {e}"
                )

        return device_ipv4_with_mask, ipv6_addr

    except Exception as e:
        logger.error(f"Error generating IPv4 address for device '{device.name}': {e}")
        return None, None


def _generate_cluster_loopback_tasks() -> Dict[str, List[Dict[str, Any]]]:
    """Generate loopback IP address assignments for devices with assigned clusters."""
    tasks_by_type: Dict[str, List[Dict[str, Any]]] = {"ip_address": []}
    netbox_api = create_netbox_api()

    logger.info("Analyzing devices with clusters for loopback IP generation...")

    # Get all devices with clusters assigned
    all_devices = list(netbox_api.dcim.devices.all())
    devices_with_clusters = [device for device in all_devices if device.cluster]
    # The chassis of a device in a bay usually has no cluster, so look it up
    # among all devices.
    devices_by_id = {device.id: device for device in all_devices}
    bay_offsets_cache: Dict[int, Any] = {}

    for device in devices_with_clusters:
        logger.debug(f"Found device {device.name} with cluster {device.cluster.name}")

    logger.info(f"Found {len(devices_with_clusters)} devices with assigned clusters")

    # Group devices by cluster
    clusters_dict = group_devices_by_cluster(devices_with_clusters)

    # Process each cluster
    for cluster_id, cluster_data in clusters_dict.items():
        cluster = cluster_data["cluster"]
        devices = cluster_data["devices"]

        logger.info(f"Processing cluster '{cluster.name}' with {len(devices)} devices")

        # Get the segment-specific config context via separate API call
        try:
            config_context = _get_cluster_segment_config_context(
                netbox_api, cluster_id, cluster.name
            )
            if not config_context:
                logger.warning(
                    f"Cluster '{cluster.name}' has no config context assigned, skipping loopback generation for {len(devices)} devices"
                )
                continue

            # Extract loopback network configuration
            loopback_ipv4_network = config_context.get("_segment_loopback_network_ipv4")
            loopback_ipv6_network = config_context.get("_segment_loopback_network_ipv6")
            loopback_offset_ipv4 = config_context.get(
                "_segment_loopback_offset_ipv4", 0
            )
            loopback_multiplicator = config_context.get(
                "_segment_loopback_network_multiplicator", 2
            )

            if not loopback_ipv4_network:
                logger.info(
                    f"Cluster '{cluster.name}' has no _segment_loopback_network_ipv4 in config context, skipping"
                )
                continue

            logger.debug(
                f"Cluster '{cluster.name}' config: IPv4={loopback_ipv4_network}, IPv6={loopback_ipv6_network}, offset={loopback_offset_ipv4}, multiplicator={loopback_multiplicator}"
            )

            # Parse networks
            try:
                ipv4_network = ipaddress.IPv4Network(
                    loopback_ipv4_network, strict=False
                )
            except ValueError as e:
                logger.error(
                    f"Invalid IPv4 network '{loopback_ipv4_network}' for cluster '{cluster.name}': {e}"
                )
                continue

            ipv6_network = None
            if loopback_ipv6_network:
                try:
                    ipv6_network = ipaddress.IPv6Network(
                        loopback_ipv6_network, strict=False
                    )
                except ValueError as e:
                    logger.error(
                        f"Invalid IPv6 network '{loopback_ipv6_network}' for cluster '{cluster.name}': {e}"
                    )

            # Generate IP addresses for each device
            for device in devices:
                # Check if device should have a Loopback0 interface
                if not should_have_loopback_interface(device):
                    logger.debug(
                        f"Skipping cluster loopback IP generation for {device.name} "
                        f"(does not meet Loopback0 interface criteria)"
                    )
                    continue

                placement = _resolve_loopback_placement(
                    netbox_api, device, devices_by_id, bay_offsets_cache
                )
                if placement is None:
                    continue
                rack_device, device_offset = placement

                ipv4_addr, ipv6_addr = calculate_loopback_ips(
                    device,
                    ipv4_network,
                    ipv6_network,
                    loopback_offset_ipv4 + device_offset,
                    loopback_multiplicator,
                    rack_device=rack_device,
                )

                if ipv4_addr:
                    tasks_by_type["ip_address"].append(
                        {
                            "ip_address": {
                                "address": ipv4_addr,
                                "assigned_object": {
                                    "name": "Loopback0",
                                    "device": device.name,
                                },
                            }
                        }
                    )
                    logger.info(
                        f"Generated IPv4 loopback: {device.name} -> {ipv4_addr}"
                    )

                if ipv6_addr:
                    tasks_by_type["ip_address"].append(
                        {
                            "ip_address": {
                                "address": ipv6_addr,
                                "assigned_object": {
                                    "name": "Loopback0",
                                    "device": device.name,
                                },
                            }
                        }
                    )
                    logger.info(
                        f"Generated IPv6 loopback: {device.name} -> {ipv6_addr}"
                    )

        except Exception as e:
            logger.error(f"Error processing cluster '{cluster.name}': {e}")
            continue

    total_tasks = sum(len(tasks) for tasks in tasks_by_type.values())
    logger.info(f"Generated {total_tasks} cluster-based loopback IP assignment tasks")
    return tasks_by_type


def _natural_sort_key(name: str) -> List[Any]:
    """Build a numeric-aware sort key so e.g. 'Ethernet2' sorts before 'Ethernet10'."""
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", name)
    ]


def _label_suffix(index: int) -> str:
    """Map a zero-based index to a spreadsheet-style suffix: 0->a, 25->z, 26->aa."""
    suffix = ""
    index += 1
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        suffix = chr(ord("a") + remainder) + suffix
    return suffix


def _disambiguate_interface_labels(
    tasks: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Append suffixes to duplicate interface labels on the same device.

    A switch's ``device_interface_label`` (e.g. ``data1``) is applied to every
    connected node interface. When a single node has multiple links carrying the
    same label, the labels collide. This detects such duplicates per
    ``(device, label)`` and renames them ``data1a``, ``data1b``, ... in natural
    order of the node interface name. Labels that occur only once are left
    unchanged, and tasks without a label are passed through untouched.

    Generated suffixes are checked against every other label already present on
    the same device, so a suffix can never re-introduce a duplicate by colliding
    with an unrelated label. For example, if one switch labels a node ``data1``
    twice and another switch labels the same node ``data1a`` once, the ``data1``
    group skips the taken ``data1a`` and becomes ``data1b``, ``data1c``.
    """
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for task in tasks:
        interface = task.get("device_interface")
        if not interface:
            continue
        label = interface.get("label")
        if not label:
            continue
        key = (interface["device"], label)
        groups.setdefault(key, []).append(interface)

    # Per device, reserve every label that keeps its original value (labels that
    # occur only once). Generated suffixes for the renamed groups must avoid
    # these, and avoid each other, so disambiguation never recreates a duplicate.
    reserved: Dict[str, Set[str]] = {}
    for (device, label), interfaces in groups.items():
        if len(interfaces) < 2:
            reserved.setdefault(device, set()).add(label)

    for (device, label), interfaces in groups.items():
        if len(interfaces) < 2:
            continue

        taken = reserved.setdefault(device, set())
        interfaces.sort(key=lambda iface: _natural_sort_key(iface["name"]))
        renamed = []
        index = 0
        for interface in interfaces:
            new_label = f"{label}{_label_suffix(index)}"
            while new_label in taken:
                index += 1
                new_label = f"{label}{_label_suffix(index)}"
            taken.add(new_label)
            interface["label"] = new_label
            renamed.append(new_label)
            index += 1

        logger.info(
            f"Disambiguated {len(interfaces)} duplicate '{label}' labels on "
            f"{device}: {', '.join(renamed)}"
        )

    return tasks


def _resolve_device_interface_label(
    netbox_api: pynetbox.api,
    device: Any,
    segment_label_cache: Dict[int, Optional[str]],
) -> Optional[str]:
    """Resolve the interface label for a source device.

    The per-device ``device_interface_label`` custom field takes precedence.
    When it is not set, fall back to the ``_segment_device_interface_label`` key
    of the device's segment (cluster) config context, retrieved via
    ``_get_cluster_segment_config_context()``. Config contexts are fetched at
    most once per cluster through ``segment_label_cache``. Returns ``None`` when
    neither source provides a label.
    """
    if hasattr(device, "custom_fields") and device.custom_fields:
        device_label = device.custom_fields.get("device_interface_label")
        if device_label:
            return device_label

    cluster = getattr(device, "cluster", None)
    if not cluster:
        return None

    cluster_id = cluster.id
    if cluster_id not in segment_label_cache:
        config_context = _get_cluster_segment_config_context(
            netbox_api, cluster_id, getattr(cluster, "name", "")
        )
        segment_label_cache[cluster_id] = config_context.get(
            "_segment_device_interface_label"
        )

    return segment_label_cache[cluster_id]


def _generate_device_interface_labels() -> List[Dict[str, Any]]:
    """Generate device interface label tasks for switches, routers, and firewalls.

    The interface label of a source device is taken from its
    ``device_interface_label`` custom field, falling back to the
    ``_segment_device_interface_label`` segment config context key when the
    custom field is not set.
    """
    tasks = []
    netbox_api = create_netbox_api()

    logger.info(
        "Analyzing switch, router, and firewall devices for device interface labeling..."
    )

    # Get all devices and filter for switches, routers, and firewalls that have
    # an interface label, either from the device_interface_label custom field or
    # the segment-level _segment_device_interface_label config context.
    all_devices = netbox_api.dcim.devices.all()
    devices_with_labels = []
    switch_roles = get_switch_roles()
    segment_label_cache: Dict[int, Optional[str]] = {}

    for device in all_devices:
        device_role_slug = get_device_role_slug(device)

        # Check if device is a switch, router, or firewall
        if device_role_slug in switch_roles or device_role_slug in [
            "router",
            "firewall",
        ]:
            label_value = _resolve_device_interface_label(
                netbox_api, device, segment_label_cache
            )
            if label_value:
                devices_with_labels.append((device, label_value))
                device_type_name = (
                    "switch" if device_role_slug in switch_roles else device_role_slug
                )
                logger.debug(
                    f"Found {device_type_name} {device.name} with interface label: {label_value}"
                )

    logger.info(
        f"Found {len(devices_with_labels)} devices (switches/routers/firewalls) with an interface label"
    )

    # Process each device with device_interface_label
    for source_device, label_value in devices_with_labels:
        source_device_role = get_device_role_slug(source_device)
        device_type_name = (
            "switch" if source_device_role in switch_roles else source_device_role
        )
        logger.debug(
            f"Processing {device_type_name} {source_device.name} with label '{label_value}'"
        )

        # Check if source device has frr_local_pref custom field
        frr_local_pref = None
        if hasattr(source_device, "custom_fields") and source_device.custom_fields:
            frr_local_pref = source_device.custom_fields.get("frr_local_pref")
            if frr_local_pref:
                logger.debug(
                    f"{device_type_name} {source_device.name} has frr_local_pref: {frr_local_pref}"
                )

        # Get all interfaces for this device
        source_interfaces = netbox_api.dcim.interfaces.filter(
            device_id=source_device.id
        )

        for interface in source_interfaces:
            # Check if interface has connected endpoints
            if not (
                hasattr(interface, "connected_endpoints")
                and interface.connected_endpoints
            ):
                continue

            # Process each connected endpoint
            for endpoint in interface.connected_endpoints:
                # Check if endpoint has a device
                if not (hasattr(endpoint, "device") and endpoint.device):
                    continue

                connected_device = endpoint.device
                connected_role_slug = get_device_role_slug(connected_device)

                # Check if connected device is a node
                node_roles = get_node_roles()
                if connected_role_slug in node_roles:
                    interface_name = getattr(endpoint, "name", None)
                    if interface_name:
                        # Build device_interface task
                        interface_task = {
                            "device": connected_device.name,
                            "name": interface_name,
                            "label": label_value,
                            "tags": ["managed-by-osism"],
                        }

                        # Add custom_fields if frr_local_pref is set
                        if frr_local_pref is not None:
                            interface_task["custom_fields"] = {
                                "frr_local_pref": frr_local_pref
                            }
                            logger.info(
                                f"Will set label on {connected_device.name}:{interface_name} -> '{label_value}' "
                                f"with frr_local_pref={frr_local_pref} "
                                f"(from {device_type_name} {source_device.name}:{interface.name})"
                            )
                        else:
                            logger.info(
                                f"Will set label on {connected_device.name}:{interface_name} -> '{label_value}' (from {device_type_name} {source_device.name}:{interface.name})"
                            )

                        tasks.append({"device_interface": interface_task})
                    else:
                        logger.warning(
                            f"Could not determine interface name for connection to {connected_device.name}"
                        )

    tasks = _disambiguate_interface_labels(tasks)
    logger.info(f"Generated {len(tasks)} device interface label tasks")
    return tasks


def _generate_portchannel_tasks() -> List[Dict[str, Any]]:
    """Generate PortChannel configuration tasks for switch-to-switch connections.

    A PortChannel is created when there are multiple cable connections between two switches.
    The PortChannel name is derived from the lowest port number in the group.

    Naming examples:
    - Eth1/3/1, Eth1/4/1 -> PortChannel3
    - Ethernet48, Ethernet49 -> PortChannel48

    This function analyzes cable connections between switches and creates PortChannel
    LAG interfaces when multiple cables connect the same two switches. It generates
    tasks to:
    1. Create the PortChannel LAG interface on each switch
    2. Assign member interfaces to the LAG on each switch

    Returns:
        List[Dict[str, Any]]: List of device_interface tasks
    """
    # Use two-phase approach: collect LAG creation tasks separately from member assignments
    lag_creation_tasks = []
    member_assignment_tasks = []

    netbox_api = create_netbox_api()

    logger.info("Analyzing switch-to-switch connections for PortChannel generation...")

    # Get all switch devices
    all_devices = netbox_api.dcim.devices.all()
    switch_devices = []

    switch_roles = get_switch_roles()
    for device in all_devices:
        device_role_slug = get_device_role_slug(device)
        if device_role_slug in switch_roles:
            switch_devices.append(device)
            logger.debug(f"Found switch: {device.name}")

    logger.info(f"Found {len(switch_devices)} switch devices")

    def parse_portchannel_number(name: Optional[str]) -> Optional[int]:
        match = re.fullmatch(r"PortChannel(\d+)", name or "")
        return int(match.group(1)) if match else None

    # Track connections between switches
    # Key: tuple of (switch1_name, switch2_name) where switch1_name < switch2_name
    # Value: list of tuples (switch1_interface, switch2_interface)
    switch_connections: Dict[Tuple[str, str], List[Tuple[Any, Any]]] = {}

    # Collect existing PortChannel assignments per device (populated in the loop
    # below before the cable/endpoint gates skip LAG interfaces).
    existing_lag_numbers: Dict[str, Set[int]] = {}
    member_to_number: Dict[str, Dict[str, int]] = {}

    # Analyze connections for each switch
    for switch in switch_devices:
        interfaces = list(netbox_api.dcim.interfaces.filter(device_id=switch.id))

        for interface in interfaces:
            # Collect existing LAG interfaces and member back-references before
            # the cable/endpoint gates: LAGs are virtual (uncabled) and would
            # otherwise be silently skipped.
            iface_type = getattr(interface, "type", None)
            if getattr(iface_type, "value", None) == "lag":
                number = parse_portchannel_number(interface.name)
                if number is not None:
                    existing_lag_numbers.setdefault(switch.name, set()).add(number)
            member_lag = getattr(interface, "lag", None)
            if member_lag is not None:
                number = parse_portchannel_number(getattr(member_lag, "name", None))
                if number is not None:
                    member_to_number.setdefault(switch.name, {})[
                        interface.name
                    ] = number

            # Skip if no cable connection
            if not (hasattr(interface, "cable") and interface.cable):
                continue

            # Skip if no connected endpoints
            if not (
                hasattr(interface, "connected_endpoints")
                and interface.connected_endpoints
            ):
                continue

            # Check each connected endpoint
            for endpoint in interface.connected_endpoints:
                if not (hasattr(endpoint, "device") and endpoint.device):
                    continue

                connected_device = endpoint.device
                connected_role_slug = get_device_role_slug(connected_device)

                # Only process switch-to-switch connections
                if connected_role_slug not in switch_roles:
                    continue

                # Create a normalized key for the switch pair (alphabetically sorted)
                switch_pair = tuple(sorted([switch.name, connected_device.name]))

                # Store the connection with proper direction
                if switch.name == switch_pair[0]:
                    connection = (interface, endpoint)
                else:
                    connection = (endpoint, interface)

                if switch_pair not in switch_connections:
                    switch_connections[switch_pair] = []

                # Avoid duplicates by checking if this connection already exists
                connection_exists = False
                for existing_conn in switch_connections[switch_pair]:
                    if (
                        existing_conn[0].id == connection[0].id
                        and existing_conn[1].id == connection[1].id
                    ):
                        connection_exists = True
                        break

                if not connection_exists:
                    switch_connections[switch_pair].append(connection)
                    logger.debug(
                        f"Found connection: {switch.name}:{interface.name} <-> "
                        f"{connected_device.name}:{endpoint.name}"
                    )

    # Track PortChannel numbers already assigned per device. The number is
    # derived per switch pair, but a PortChannel name must be unique per device:
    # when one switch participates in several pairs whose member interfaces
    # extract to the same number (e.g. modular names like Ethernet3/1 and
    # Ethernet4/1 both -> 1, or digit-less names both -> 0), the later pair would
    # otherwise collide on the same name. Disambiguate by bumping to the next
    # free number on that device.
    # Pre-seeded with numbers already held by existing PortChannel LAGs so that
    # genuinely new channels never grab a number an existing LAG already holds,
    # and so that surviving channels can reuse their existing number via
    # member_to_number (read back from interface.lag in the loop above).
    used_portchannel_numbers: Dict[str, Set[int]] = {
        device: set(numbers) for device, numbers in existing_lag_numbers.items()
    }

    def assign_portchannel_number(
        device_name: str, desired: int, member_names: List[str]
    ) -> int:
        used = used_portchannel_numbers.setdefault(device_name, set())
        device_members = member_to_number.get(device_name, {})
        existing = {
            device_members[name] for name in member_names if name in device_members
        }
        if existing:
            number = min(existing)
            if len(existing) > 1:
                logger.warning(
                    f"Members of a PortChannel on {device_name} map to multiple "
                    f"existing LAG numbers {sorted(existing)}; reusing {number}"
                )
            used.add(number)
            return number
        number = desired
        while number in used:
            number += 1
        used.add(number)
        return number

    # Process switch pairs with multiple connections in sorted order
    for switch_pair in sorted(switch_connections.keys()):
        connections = switch_connections[switch_pair]
        if len(connections) < 2:
            # Skip if only one connection between switches
            continue

        switch1_name, switch2_name = switch_pair
        logger.info(
            f"Processing {len(connections)} connections between "
            f"{switch1_name} and {switch2_name}"
        )

        # Extract interface names and determine PortChannel number
        switch1_interfaces = []
        switch2_interfaces = []

        for interface1, interface2 in connections:
            switch1_interfaces.append(interface1.name)
            switch2_interfaces.append(interface2.name)

        # Sort interface names for stable ordering
        switch1_interfaces.sort()
        switch2_interfaces.sort()

        # Determine PortChannel number from the lowest numbered interface
        def extract_portchannel_number(interface_name: str) -> int:
            """Extract PortChannel number from interface name.

            Examples:
            - 'Eth1/3/1' -> 3 (use second number)
            - 'Ethernet48' -> 48 (use first/only number)
            - 'GigabitEthernet1/0/1' -> 0 (use second number)
            """
            # Extract all numbers from the interface name
            numbers = re.findall(r"\d+", interface_name)

            if not numbers:
                return 0

            # If interface name contains slashes, use the second number (index 1)
            # Examples: Eth1/3/1 -> 3, GigabitEthernet1/0/1 -> 0
            if "/" in interface_name and len(numbers) >= 2:
                return int(numbers[1])

            # Otherwise use the first (and possibly only) number
            # Examples: Ethernet48 -> 48, eth0 -> 0
            return int(numbers[0])

        # Get the lowest port number from each switch's interfaces separately
        switch1_port_numbers = [
            extract_portchannel_number(name) for name in switch1_interfaces
        ]
        switch1_portchannel_number = assign_portchannel_number(
            switch1_name,
            min(switch1_port_numbers) if switch1_port_numbers else 1,
            switch1_interfaces,
        )
        switch1_portchannel_name = f"PortChannel{switch1_portchannel_number}"

        switch2_port_numbers = [
            extract_portchannel_number(name) for name in switch2_interfaces
        ]
        switch2_portchannel_number = assign_portchannel_number(
            switch2_name,
            min(switch2_port_numbers) if switch2_port_numbers else 1,
            switch2_interfaces,
        )
        switch2_portchannel_name = f"PortChannel{switch2_portchannel_number}"

        logger.info(
            f"Creating {switch1_portchannel_name} on {switch1_name} and {switch2_portchannel_name} on {switch2_name} "
            f"for {len(connections)} connections"
        )

        # Phase 1: Collect LAG creation tasks
        lag_creation_tasks.append(
            {
                "device_interface": {
                    "device": switch1_name,
                    "name": switch1_portchannel_name,
                    "type": "lag",
                    "tags": ["managed-by-osism"],
                }
            }
        )
        logger.info(
            f"Will create LAG interface: {switch1_name}:{switch1_portchannel_name}"
        )

        lag_creation_tasks.append(
            {
                "device_interface": {
                    "device": switch2_name,
                    "name": switch2_portchannel_name,
                    "type": "lag",
                    "tags": ["managed-by-osism"],
                }
            }
        )
        logger.info(
            f"Will create LAG interface: {switch2_name}:{switch2_portchannel_name}"
        )

        # Phase 2: Collect member assignment tasks
        for interface_name in switch1_interfaces:
            member_assignment_tasks.append(
                {
                    "device_interface": {
                        "device": switch1_name,
                        "name": interface_name,
                        "lag": switch1_portchannel_name,
                        "tags": ["managed-by-osism"],
                    }
                }
            )
            logger.info(
                f"Will assign member to LAG: {switch1_name}:{interface_name} -> {switch1_portchannel_name}"
            )

        for interface_name in switch2_interfaces:
            member_assignment_tasks.append(
                {
                    "device_interface": {
                        "device": switch2_name,
                        "name": interface_name,
                        "lag": switch2_portchannel_name,
                        "tags": ["managed-by-osism"],
                    }
                }
            )
            logger.info(
                f"Will assign member to LAG: {switch2_name}:{interface_name} -> {switch2_portchannel_name}"
            )

    # Sort each group by (device, name) for stable ordering
    def sort_key(task):
        iface = task["device_interface"]
        return (iface["device"], iface["name"])

    lag_creation_tasks.sort(key=sort_key)
    member_assignment_tasks.sort(key=sort_key)

    # Combine: LAG creations first, then member assignments
    tasks = lag_creation_tasks + member_assignment_tasks

    logger.info(f"Generated {len(tasks)} PortChannel LAG interface tasks")
    return tasks


def _split_tasks_by_type(
    all_tasks: List[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Split a list of tasks into separate lists by resource type."""
    tasks_by_type: Dict[str, List[Dict[str, Any]]] = {}

    for task in all_tasks:
        # Get the first key from the task dict (the resource type)
        resource_type = next(iter(task.keys()))
        if resource_type not in tasks_by_type:
            tasks_by_type[resource_type] = []
        tasks_by_type[resource_type].append(task)

    return tasks_by_type


def _write_autoconf_files(
    tasks_by_type: Dict[str, List[Dict[str, Any]]],
    file_prefix: str,
    resources_dir: Optional[str] = None,
) -> int:
    """Write autoconf tasks to separate files by resource type."""
    if not resources_dir and settings.RESOURCES:
        resources_dir = settings.RESOURCES

    files_written = 0

    for resource_type, tasks in tasks_by_type.items():
        if not tasks:
            continue

        filename = f"{file_prefix}-{resource_type.replace('_', '-')}.yml"

        if resources_dir:
            filepath = os.path.join(resources_dir, filename)
            # Ensure directory exists
            os.makedirs(resources_dir, exist_ok=True)
        else:
            filepath = filename

        with open(filepath, "w") as f:
            yaml.dump(
                tasks,
                f,
                Dumper=ProperIndentDumper,
                default_flow_style=False,
                sort_keys=False,
                explicit_start=True,
            )

        logger.info(f"Generated {len(tasks)} {resource_type} tasks in {filepath}")
        files_written += 1

    return files_written


def is_virtual_interface(interface: Any) -> bool:
    """Check if an interface is virtual based on its type."""
    if interface.type:
        if (
            hasattr(interface.type, "value")
            and "virtual" in interface.type.value.lower()
        ):
            return True
        if (
            hasattr(interface.type, "label")
            and "virtual" in interface.type.label.lower()
        ):
            return True
    return False


def collect_interface_assignments(
    netbox_api: pynetbox.api, non_switch_devices: Dict[int, Any]
) -> List[Dict[str, Any]]:
    """Collect MAC address assignments for interfaces."""
    tasks = []
    logger.info("Checking interfaces for MAC address assignments...")

    # Sort devices by name for stable ordering
    for device_id in sorted(
        non_switch_devices.keys(), key=lambda d_id: non_switch_devices[d_id].name
    ):
        device = non_switch_devices[device_id]
        device_interfaces = netbox_api.dcim.interfaces.filter(device_id=device_id)

        for interface in device_interfaces:
            if is_virtual_interface(interface):
                continue

            # Check if interface has a MAC address that should be set as primary
            mac_to_assign = None
            if interface.mac_address:
                # interface.mac_address is typically already a string
                mac_to_assign = str(interface.mac_address)
            elif interface.mac_addresses and not interface.mac_address:
                # interface.mac_addresses contains Record objects with mac_address attribute
                mac_to_assign = str(interface.mac_addresses[0].mac_address)

            if mac_to_assign:
                tasks.append(
                    {
                        "device_interface": {
                            "device": device.name,
                            "name": interface.name,
                            "primary_mac_address": mac_to_assign,
                        }
                    }
                )
                logger.info(
                    f"Found MAC assignment: {device.name}:{interface.name} -> {mac_to_assign}"
                )

    return tasks


def collect_ip_assignments_by_interface(
    netbox_api: pynetbox.api,
    non_switch_devices: Dict[int, Any],
    interface_name: str,
    assignment_type: str,
) -> Dict[str, Dict[str, Any]]:
    """Collect IP assignments from a specific interface type."""
    device_assignments = {}
    logger.info(
        f"Checking {interface_name} interfaces for {assignment_type} IP assignments..."
    )

    # Sort devices by name for stable ordering
    for device_id in sorted(
        non_switch_devices.keys(), key=lambda d_id: non_switch_devices[d_id].name
    ):
        device = non_switch_devices[device_id]
        interfaces = netbox_api.dcim.interfaces.filter(
            device_id=device_id, name=interface_name
        )

        for interface in interfaces:
            ip_addresses = netbox_api.ipam.ip_addresses.filter(
                assigned_object_id=interface.id
            )

            for ip_addr in ip_addresses:
                if device.name not in device_assignments:
                    device_assignments[device.name] = {"name": device.name}

                if assignment_type == "OOB":
                    device_assignments[device.name]["oob_ip"] = ip_addr.address
                    logger.info(
                        f"Found OOB IP assignment: {device.name} -> {ip_addr.address}"
                    )
                else:  # Primary IP assignments
                    if ":" not in ip_addr.address:  # IPv4
                        device_assignments[device.name]["primary_ip4"] = ip_addr.address
                        logger.info(
                            f"Found primary IPv4 assignment: {device.name} -> {ip_addr.address}"
                        )
                    else:  # IPv6
                        device_assignments[device.name]["primary_ip6"] = ip_addr.address
                        logger.info(
                            f"Found primary IPv6 assignment: {device.name} -> {ip_addr.address}"
                        )

    return device_assignments


def _generate_autoconf_tasks() -> Dict[str, List[Dict[str, Any]]]:
    """Generate automatic configuration tasks based on NetBox API data."""
    tasks_by_type: Dict[str, List[Dict[str, Any]]] = {
        "device": [],
        "device_interface": [],
        "ip_address": [],
    }

    netbox_api = create_netbox_api()
    logger.info("Analyzing NetBox data for automatic configuration...")

    # Get all devices and create two dictionaries:
    # 1. all_devices_dict: for device IP assignments (includes switches)
    # 2. non_switch_devices: for interface MAC assignments (excludes switches)
    logger.info("Loading devices from NetBox...")
    all_devices = netbox_api.dcim.devices.all()
    all_devices_dict = {}
    non_switch_devices = {}

    for device in all_devices:
        device_role_slug = get_device_role_slug(device)
        all_devices_dict[device.id] = device
        if device_role_slug not in get_switch_roles():
            non_switch_devices[device.id] = device

    logger.info(
        f"Found {len(all_devices_dict)} total devices "
        f"({len(non_switch_devices)} non-switch, {len(all_devices_dict) - len(non_switch_devices)} switches)"
    )

    # 1. MAC address assignment for interfaces (includes all devices)
    logger.info("Collecting interface MAC assignments (including switches)...")
    interface_tasks = collect_interface_assignments(netbox_api, all_devices_dict)
    tasks_by_type["device_interface"].extend(interface_tasks)

    # 2. Consolidated device IP assignments (OOB, primary IPv4, primary IPv6)
    # Note: Includes ALL devices (including switches)
    logger.info("Checking for device IP assignments (including switches)...")

    # Collect OOB IP assignments from eth0 interfaces
    oob_assignments = collect_ip_assignments_by_interface(
        netbox_api, all_devices_dict, "eth0", "OOB"
    )

    # Collect primary IPv4 and IPv6 assignments from Loopback0 interfaces
    primary_assignments = collect_ip_assignments_by_interface(
        netbox_api, all_devices_dict, "Loopback0", "Primary"
    )

    # Merge assignments
    all_device_assignments = {}
    for assignments_dict in [oob_assignments, primary_assignments]:
        for device_name, assignment in assignments_dict.items():
            if device_name not in all_device_assignments:
                all_device_assignments[device_name] = assignment
            else:
                all_device_assignments[device_name].update(assignment)

    # Create consolidated device tasks from collected assignments in sorted order
    for device_name in sorted(all_device_assignments.keys()):
        device_assignment = all_device_assignments[device_name]
        tasks_by_type["device"].append({"device": device_assignment})

    total_tasks = sum(len(tasks) for tasks in tasks_by_type.values())
    logger.info(f"Generated {total_tasks} automatic configuration tasks")
    return tasks_by_type


def detect_site_folders(resources_dir: str) -> Dict[str, str]:
    """Detect numbered site subdirectories in the resources directory.

    Scans for subdirectories matching numbered-name pattern (e.g. 200-aa, 300-ab, 1000-xx).

    Returns:
        Dict mapping folder_path -> folder_name (e.g. {"/path/200-aa": "200-aa"})
    """
    site_folders: Dict[str, str] = {}
    if not os.path.isdir(resources_dir):
        return site_folders

    for entry in sorted(os.listdir(resources_dir)):
        full_path = os.path.join(resources_dir, entry)
        if os.path.isdir(full_path) and re.match(r"^\d+-.+", entry):
            site_folders[full_path] = entry

    return site_folders


def extract_device_names_from_folder(folder_path: str) -> set:
    """Parse all YAML files in a site folder and extract device names.

    Looks for entries like ``- device: {name: X}`` in the resource files.

    Returns:
        set of device name strings found in the folder
    """
    device_names: set = set()
    yaml_files = find_yaml_files(folder_path)

    for yaml_file in yaml_files:
        try:
            with open(yaml_file, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
            if not isinstance(data, list):
                continue
            for item in data:
                if not isinstance(item, dict):
                    continue
                # Look for device definitions: - device: {name: X}
                if "device" in item and isinstance(item["device"], dict):
                    name = item["device"].get("name")
                    if name:
                        device_names.add(name)
        except Exception as e:
            logger.debug(f"Error reading {yaml_file} for device names: {e}")

    return device_names


def get_autoconf_prefix(folder_name: str) -> str:
    """Derive autoconf file prefix from site folder number.

    Uses x99 in each site's hundred-range for all autoconf output.
    E.g. '200-aa' -> '299-autoconf', '1000-xx' -> '1099-autoconf'.
    """
    leading = folder_name.split("-")[0]
    base = int(leading)
    hundred_base = (base // 100) * 100
    return f"{hundred_base + 99}-autoconf"


def _extract_device_names_from_autoconf_task(task: Dict[str, Any]) -> List[str]:
    """Extract device names from an autoconf task.

    Handles both direct references (``"device": "node-0"``) found by
    ``find_device_names_in_structure`` and device-definition tasks like
    ``{"device": {"name": "node-0", ...}}``.
    """
    names = find_device_names_in_structure(task)
    # Also check for device-definition tasks: {"device": {"name": ...}}
    for key, value in task.items():
        if key == "device" and isinstance(value, dict) and "name" in value:
            names.append(value["name"])
    return names


def _filter_tasks_by_device(
    tasks: List[Dict[str, Any]], device_filter: set
) -> List[Dict[str, Any]]:
    """Filter a list of tasks, keeping only those referencing devices in device_filter."""
    filtered = []
    for task in tasks:
        names = _extract_device_names_from_autoconf_task(task)
        if any(name in device_filter for name in names):
            filtered.append(task)
    return filtered


def _filter_tasks_by_type_by_device(
    tasks_by_type: Dict[str, List[Dict[str, Any]]], device_filter: set
) -> Dict[str, List[Dict[str, Any]]]:
    """Filter a tasks_by_type dict, keeping only tasks referencing devices in device_filter."""
    filtered: Dict[str, List[Dict[str, Any]]] = {}
    for resource_type, tasks in tasks_by_type.items():
        filtered[resource_type] = _filter_tasks_by_device(tasks, device_filter)
    return filtered


def _run_autoconf_for_devices(
    device_filter: Optional[set],
    output_dir: str,
    prefix: str = "999-autoconf",
    dryrun: bool = False,
) -> int:
    """Run autoconf generation, optionally filtered to a set of device names.

    Returns the number of files written.
    """
    # Generate all tasks (unfiltered from NetBox)
    loopback_tasks_list = _generate_loopback_interfaces()
    loopback_tasks = _split_tasks_by_type(loopback_tasks_list)

    cluster_loopback_tasks = _generate_cluster_loopback_tasks()

    portchannel_tasks_list = _generate_portchannel_tasks()

    interface_label_tasks_list = _generate_device_interface_labels()
    interface_label_tasks = _split_tasks_by_type(interface_label_tasks_list)

    other_autoconf_tasks = _generate_autoconf_tasks()

    # Merge interface label tasks with other autoconf tasks
    merged_tasks: dict[str, list[dict]] = {}
    interface_task_map = {}

    for task in interface_label_tasks.get("device_interface", []):
        if "device_interface" in task:
            device_name = task["device_interface"]["device"]
            interface_name = task["device_interface"]["name"]
            key = f"{device_name}:{interface_name}"
            interface_task_map[key] = task["device_interface"]

    for resource_type in ["device", "device_interface", "ip_address"]:
        merged_tasks[resource_type] = []

    for task in other_autoconf_tasks.get("device_interface", []):
        if "device_interface" in task:
            device_name = task["device_interface"]["device"]
            interface_name = task["device_interface"]["name"]
            key = f"{device_name}:{interface_name}"

            if key in interface_task_map:
                merged_interface = {
                    **task["device_interface"],
                    **interface_task_map[key],
                }
                merged_tasks["device_interface"].append(
                    {"device_interface": merged_interface}
                )
                del interface_task_map[key]
            else:
                merged_tasks["device_interface"].append(task)
        else:
            merged_tasks["device_interface"].append(task)

    for interface_data in interface_task_map.values():
        merged_tasks["device_interface"].append({"device_interface": interface_data})

    for resource_type in ["device", "ip_address"]:
        merged_tasks[resource_type].extend(other_autoconf_tasks.get(resource_type, []))

    other_tasks = merged_tasks

    # Apply device filter if provided
    if device_filter is not None:
        loopback_tasks = _filter_tasks_by_type_by_device(loopback_tasks, device_filter)
        cluster_loopback_tasks = _filter_tasks_by_type_by_device(
            cluster_loopback_tasks, device_filter
        )
        # PortChannel generation only emits single-device `device_interface`
        # tasks (LAG creations + member assignments), so the generic per-task
        # device filter is sufficient -- there is no two-device "pair" to keep.
        portchannel_tasks_list = _filter_tasks_by_device(
            portchannel_tasks_list, device_filter
        )
        other_tasks = _filter_tasks_by_type_by_device(other_tasks, device_filter)

    if dryrun:
        if any(tasks for tasks in loopback_tasks.values()):
            logger.info(
                f"Dry run ({output_dir}) - would generate the following loopback interface tasks:"
            )
            for resource_type, tasks in loopback_tasks.items():
                if tasks:
                    logger.info(f"  {resource_type}:")
                    for task in tasks:
                        logger.info(
                            f"    {yaml.dump(task, default_flow_style=False).strip()}"
                        )

        if any(tasks for tasks in cluster_loopback_tasks.values()):
            logger.info(
                f"Dry run ({output_dir}) - would generate the following cluster-based loopback IP tasks:"
            )
            for resource_type, tasks in cluster_loopback_tasks.items():
                if tasks:
                    logger.info(f"  {resource_type}:")
                    for task in tasks:
                        logger.info(
                            f"    {yaml.dump(task, default_flow_style=False).strip()}"
                        )

        if portchannel_tasks_list:
            logger.info(
                f"Dry run ({output_dir}) - would generate the following PortChannel LAG interface tasks:"
            )
            for task in portchannel_tasks_list:
                logger.info(f"    {yaml.dump(task, default_flow_style=False).strip()}")

        if any(tasks for tasks in other_tasks.values()):
            logger.info(
                f"Dry run ({output_dir}) - would generate the following other autoconf tasks:"
            )
            for resource_type, tasks in other_tasks.items():
                if tasks:
                    logger.info(f"  {resource_type}:")
                    for task in tasks:
                        logger.info(
                            f"    {yaml.dump(task, default_flow_style=False).strip()}"
                        )
        return 0

    # Merge all tasks into a single tasks_by_type dict
    all_tasks_by_type: Dict[str, List[Dict[str, Any]]] = {}
    for source in [loopback_tasks, cluster_loopback_tasks, other_tasks]:
        for resource_type, tasks in source.items():
            if resource_type not in all_tasks_by_type:
                all_tasks_by_type[resource_type] = []
            all_tasks_by_type[resource_type].extend(tasks)

    # Add portchannel tasks as device_interface
    if portchannel_tasks_list:
        if "device_interface" not in all_tasks_by_type:
            all_tasks_by_type["device_interface"] = []
        all_tasks_by_type["device_interface"].extend(portchannel_tasks_list)

    if not any(tasks for tasks in all_tasks_by_type.values()):
        return 0

    return _write_autoconf_files(all_tasks_by_type, prefix, output_dir)


@app.command(
    name="autoconf", help="Generate automatic configuration based on NetBox data"
)
def autoconf_command(
    output: Annotated[
        str, typer.Option(help="Output file prefix (flat mode only)")
    ] = "999-autoconf",
    debug: Annotated[bool, typer.Option(help="Debug")] = False,
    dryrun: Annotated[
        bool, typer.Option(help="Dry run - show tasks but don't write file")
    ] = False,
) -> None:
    """Generate automatic configuration based on NetBox API data.

    This command analyzes the NetBox database and generates configuration tasks
    for common patterns:

    1. Create Loopback0 interfaces for switches and devices with specific roles
    2. Generate cluster-based loopback IP addresses for devices with assigned clusters
    3. Set interface labels on connected node devices based on the device_interface_label custom field or the _segment_device_interface_label segment config context
    4. Assign primary MAC addresses to interfaces that have exactly one MAC
    5. Assign OOB IP addresses from eth0 interfaces to devices
    6. Assign primary IPv4 addresses from Loopback0 interfaces to devices
    7. Assign primary IPv6 addresses from Loopback0 interfaces to devices
    8. Create PortChannel LAG interfaces for multiple switch-to-switch connections

    All tasks are written under a single prefix (x99-autoconf) split by resource
    type (device, device-interface, ip-address).

    When the resources directory contains numbered site folders (e.g. 200-aa/,
    300-ab/), autoconf output is generated per-site inside each folder using
    the x99 prefix (e.g. 299-autoconf, 399-autoconf). Otherwise, flat-file
    output is used with the --output prefix.
    """
    # Initialize logger
    init_logger(debug)

    # Validate NetBox connection settings
    validate_netbox_connection()

    try:
        resources_dir = settings.RESOURCES
        site_folders = detect_site_folders(resources_dir) if resources_dir else {}

        if not site_folders:
            # Backward compatible: flat output using CLI option
            flat_prefix = os.path.splitext(os.path.basename(output))[0]
            flat_dir = (
                os.path.dirname(output) if os.path.dirname(output) else resources_dir
            ) or "."

            files_written = _run_autoconf_for_devices(
                device_filter=None,
                output_dir=flat_dir,
                prefix=flat_prefix,
                dryrun=dryrun,
            )

            if not dryrun and files_written == 0:
                logger.info("No automatic configuration tasks found")
        else:
            logger.info(
                f"Detected {len(site_folders)} site folder(s) in {resources_dir}"
            )

            # Check for duplicate device names across folders
            all_seen_devices: Dict[str, str] = {}
            folder_devices: Dict[str, set] = {}

            for folder_path, folder_name in site_folders.items():
                device_names = extract_device_names_from_folder(folder_path)
                folder_devices[folder_path] = device_names

                for name in device_names:
                    if name in all_seen_devices:
                        logger.warning(
                            f"Device '{name}' found in both '{all_seen_devices[name]}' and '{folder_name}'"
                        )
                    else:
                        all_seen_devices[name] = folder_name

            total_files_written = 0
            for folder_path, folder_name in site_folders.items():
                device_names = folder_devices[folder_path]
                if not device_names:
                    logger.debug(
                        f"No devices found in {folder_name}, skipping autoconf"
                    )
                    continue

                logger.info(
                    f"Generating autoconf for site folder '{folder_name}' "
                    f"({len(device_names)} devices)"
                )
                site_prefix = get_autoconf_prefix(folder_name)

                files_written = _run_autoconf_for_devices(
                    device_filter=device_names,
                    output_dir=folder_path,
                    prefix=site_prefix,
                    dryrun=dryrun,
                )
                total_files_written += files_written

            if not dryrun and total_files_written == 0:
                logger.info("No automatic configuration tasks found")

    except pynetbox.RequestError as e:
        logger.error(f"NetBox API error: {e}")
        raise typer.Exit(1)
    except Exception as e:
        logger.error(f"Error generating autoconf: {e}")
        raise typer.Exit(1)


@app.command(name="purge", help="Delete all managed resources from NetBox")
def purge_command(
    debug: Annotated[bool, typer.Option(help="Debug")] = False,
    dryrun: Annotated[
        bool, typer.Option(help="Dry run - show what would be deleted")
    ] = False,
    limit: Annotated[
        Optional[str], typer.Option(help="Limit deletion to specific resource type")
    ] = None,
    exclude_core: Annotated[
        bool, typer.Option(help="Exclude core resources (tenants, sites, locations)")
    ] = False,
    force: Annotated[
        bool, typer.Option(help="Force deletion without confirmation", prompt=False)
    ] = False,
    verbose: Annotated[
        bool, typer.Option(help="Show detailed information about what is being deleted")
    ] = False,
    parallel: Annotated[
        Optional[int],
        typer.Option(help="Delete up to n resources of same type in parallel"),
    ] = 1,
) -> None:
    """Delete all managed resources from NetBox.

    This command removes all resources created by netbox-manager while preserving:
    - Users and user accounts
    - API tokens
    - Permissions and roles
    - Custom fields

    Resources are deleted in reverse dependency order to avoid conflicts.

    Use --verbose to see detailed information about each resource being deleted,
    including the name/identifier of each individual resource as it's processed.
    """
    # Initialize logger
    init_logger(debug)

    # Validate NetBox connection settings
    validate_netbox_connection()

    # Confirm deletion unless force flag is set
    if not force and not dryrun:
        confirm = typer.confirm(
            "⚠️  This will DELETE all managed resources from NetBox. Are you sure?",
            default=False,
        )
        if not confirm:
            logger.info("Purge cancelled by user")
            raise typer.Exit()

    try:
        # Initialize NetBox API connection
        netbox_api = pynetbox.api(settings.URL, token=str(settings.TOKEN))
        if settings.IGNORE_SSL_ERRORS:
            netbox_api.http_session.verify = False

        logger.info("Starting NetBox purge operation...")

        # Define deletion order (reverse of creation order)
        # Later items depend on earlier items, so delete in reverse
        deletion_order = [
            # Network connections and assignments (most dependent)
            ("ipam.ip_addresses", "IP addresses"),
            ("ipam.fhrp_group_assignments", "FHRP group assignments"),
            ("dcim.cables", "cables"),
            ("dcim.mac_addresses", "MAC addresses"),
            # Device components
            ("dcim.interfaces", "interfaces"),
            ("dcim.console_server_ports", "console server ports"),
            ("dcim.console_ports", "console ports"),
            ("dcim.power_outlets", "power outlets"),
            ("dcim.power_ports", "power ports"),
            ("dcim.device_bays", "device bays"),
            ("dcim.inventory_items", "inventory items"),
            # Devices and infrastructure
            ("dcim.devices", "devices"),
            ("dcim.virtual_chassis", "virtual chassis"),
            ("dcim.device_types", "device types"),
            ("dcim.module_types", "module types"),
            # Virtualization resources (clusters depend on cluster types)
            ("virtualization.clusters", "clusters"),
            ("virtualization.cluster_types", "cluster types"),
            # Network resources
            ("ipam.fhrp_groups", "FHRP groups"),
            ("ipam.prefixes", "prefixes"),
            ("ipam.vlans", "VLANs"),
            ("ipam.vlan_groups", "VLAN groups"),
            ("ipam.vrfs", "VRFs"),
            # Infrastructure (if not excluded)
            ("dcim.racks", "racks"),
            ("dcim.locations", "locations"),
            ("dcim.sites", "sites"),
            ("organization.tenants", "tenants"),
            # Config contexts
            ("extras.config_contexts", "config contexts"),
            # Manufacturers (should be last of the device-related items)
            ("dcim.manufacturers", "manufacturers"),
        ]

        # Filter deletion order if limit is specified
        if limit:
            normalized_limit = limit.replace("-", "_").replace(".", "_")
            deletion_order = [
                (api_path, name)
                for api_path, name in deletion_order
                if normalized_limit in api_path.replace(".", "_")
            ]
            if not deletion_order:
                logger.error(f"No resource type matching '{limit}' found")
                raise typer.Exit(1)

        # Apply exclude_core filter
        if exclude_core:
            core_resources = ["sites", "locations", "tenants", "racks"]
            deletion_order = [
                (api_path, name)
                for api_path, name in deletion_order
                if not any(core in name for core in core_resources)
            ]

        total_deleted = 0
        errors = []

        for api_path, resource_name in deletion_order:
            try:
                # Navigate to the API endpoint
                api_parts = api_path.split(".")
                endpoint = netbox_api
                for part in api_parts:
                    endpoint = getattr(endpoint, part)

                resources = list(endpoint.all())

                if not resources:
                    if verbose:
                        logger.info(f"No {resource_name} found to delete")
                    else:
                        logger.debug(f"No {resource_name} found to delete")
                    continue

                if dryrun:
                    logger.info(f"Would delete {len(resources)} {resource_name}")
                    # Show detailed list when verbose flag is used
                    if verbose:
                        for resource in resources:
                            name_attr = get_resource_name(resource)
                            logger.info(f"  Would delete {resource_name}: {name_attr}")
                    else:
                        # Show only first 5 items in non-verbose mode
                        for resource in resources[:5]:
                            name_attr = get_resource_name(resource)
                            logger.debug(f"  - {name_attr}")
                        if len(resources) > 5:
                            logger.debug(f"  ... and {len(resources) - 5} more")
                    continue

                # Show start of deletion process for this resource type
                if verbose:
                    logger.info(f"Deleting {len(resources)} {resource_name}...")

                # Delete resources
                deleted_count = 0

                # Skip deletion of users and tokens
                if api_path in ["users.users", "users.tokens", "auth.tokens"]:
                    continue

                # Function to delete a single resource
                def delete_resource(resource):
                    try:
                        # Get resource identifier for verbose output
                        name_attr = get_resource_name(resource)

                        if verbose:
                            logger.info(f"  Deleting {resource_name}: {name_attr}")

                        resource.delete()
                        return True, None
                    except Exception as e:
                        name_attr = get_resource_name(resource)
                        error_msg = (
                            f"Failed to delete {resource_name} '{name_attr}': {e}"
                        )
                        if verbose:
                            logger.warning(error_msg)
                        else:
                            logger.debug(error_msg)
                        return False, f"{resource_name} '{name_attr}': {e}"

                # Use ThreadPoolExecutor for parallel deletion
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=parallel
                ) as executor:
                    futures = [
                        executor.submit(delete_resource, resource)
                        for resource in resources
                    ]

                    for future in concurrent.futures.as_completed(futures):
                        success, error = future.result()
                        if success:
                            deleted_count += 1
                        elif error:
                            errors.append(error)

                if deleted_count > 0:
                    logger.info(f"Deleted {deleted_count} {resource_name}")
                    total_deleted += deleted_count

            except AttributeError:
                logger.debug(f"API endpoint {api_path} not found, skipping")
            except Exception as e:
                logger.error(f"Error processing {resource_name}: {e}")
                errors.append(f"{resource_name}: {e}")

        # Summary
        if dryrun:
            logger.info("Dry run complete - no resources were deleted")
        else:
            logger.info(f"Purge complete - deleted {total_deleted} resources")

        if errors:
            logger.warning(f"Encountered {len(errors)} errors during deletion:")
            for error in errors[:10]:  # Show first 10 errors
                logger.warning(f"  - {error}")
            if len(errors) > 10:
                logger.warning(f"  ... and {len(errors) - 10} more errors")

    except pynetbox.RequestError as e:
        logger.error(f"NetBox API error: {e}")
        raise typer.Exit(1)
    except Exception as e:
        logger.error(f"Error during purge: {e}")
        raise typer.Exit(1)


def validate_ip_addresses_have_prefixes(
    netbox_api: pynetbox.api, verbose: bool = False
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Validate that all IP addresses belong to a prefix in the same VRF.

    Args:
        netbox_api: NetBox API instance
        verbose: Enable verbose output

    Returns:
        Tuple of (validation_passed, orphaned_ips)
    """
    orphaned_ips = []

    if verbose:
        logger.info("Validating IP addresses have matching prefixes...")

    try:
        # Get all IP addresses from NetBox
        all_ips = netbox_api.ipam.ip_addresses.all()
        total_ips = len(all_ips)

        if verbose:
            logger.info(f"Checking {total_ips} IP addresses...")

        for idx, ip_obj in enumerate(all_ips, 1):
            if verbose and idx % 100 == 0:
                logger.debug(f"Progress: {idx}/{total_ips} IP addresses checked")

            ip_address_str = str(ip_obj.address)
            ip_vrf = ip_obj.vrf

            # Get VRF ID for filtering (None if no VRF)
            vrf_id = ip_vrf.id if ip_vrf else None

            # Extract device and interface information
            device_name = None
            interface_name = None
            if ip_obj.assigned_object:
                assigned_obj = ip_obj.assigned_object
                if hasattr(assigned_obj, "device") and assigned_obj.device:
                    device_name = assigned_obj.device.name
                if hasattr(assigned_obj, "name"):
                    interface_name = assigned_obj.name

            # Parse the IP address
            try:
                ip_iface = ipaddress.ip_interface(ip_address_str)
            except ValueError as e:
                orphaned_ips.append(
                    {
                        "address": ip_address_str,
                        "vrf": str(ip_vrf.name) if ip_vrf else "Global",
                        "device": device_name,
                        "interface": interface_name,
                        "assigned_object": (
                            str(ip_obj.assigned_object)
                            if ip_obj.assigned_object
                            else "Unassigned"
                        ),
                        "reason": f"Invalid IP address format: {e}",
                    }
                )
                continue

            # Find matching prefixes in the same VRF. Query the host IP itself
            # (not its network base): a smaller covering prefix could contain
            # the network address yet exclude the host, wrongly passing an
            # orphaned IP.
            host_ip = str(ip_iface.ip)
            if vrf_id:
                matching_prefixes = netbox_api.ipam.prefixes.filter(
                    contains=host_ip, vrf_id=vrf_id
                )
            else:
                # For global routing table (no VRF), filter for null VRF
                matching_prefixes = netbox_api.ipam.prefixes.filter(
                    contains=host_ip, vrf_id="null"
                )

            # Check if any matching prefix was found
            if not matching_prefixes:
                orphaned_ips.append(
                    {
                        "address": ip_address_str,
                        "vrf": str(ip_vrf.name) if ip_vrf else "Global",
                        "device": device_name,
                        "interface": interface_name,
                        "assigned_object": (
                            str(ip_obj.assigned_object)
                            if ip_obj.assigned_object
                            else "Unassigned"
                        ),
                        "reason": "No matching prefix found in same VRF",
                    }
                )

        validation_passed = len(orphaned_ips) == 0

        if verbose:
            if validation_passed:
                logger.info("✓ All IP addresses have matching prefixes")
            else:
                logger.warning(
                    f"✗ Found {len(orphaned_ips)} IP addresses without matching prefixes"
                )

        return validation_passed, orphaned_ips

    except pynetbox.RequestError as e:
        logger.error(f"NetBox API error during IP-prefix validation: {e}")
        raise


def validate_vrf_consistency(
    netbox_api: pynetbox.api, verbose: bool = False
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Validate VRF consistency between IP addresses and device interfaces.

    If an IP address is assigned to a VRF and also assigned to a device interface,
    the interface must be in the same VRF.

    Args:
        netbox_api: NetBox API instance
        verbose: Enable verbose output

    Returns:
        Tuple of (validation_passed, inconsistencies)
    """
    inconsistencies = []

    if verbose:
        logger.info("Validating VRF consistency between IPs and interfaces...")

    try:
        # Get all IP addresses that have a VRF assigned
        # Filter for IPs where vrf_id is not null
        ips_with_vrf = netbox_api.ipam.ip_addresses.filter(vrf_id__n="null")
        total_ips = len(ips_with_vrf)

        if verbose:
            logger.info(f"Checking {total_ips} IP addresses with VRF assignments...")

        for idx, ip_obj in enumerate(ips_with_vrf, 1):
            if verbose and idx % 100 == 0:
                logger.debug(f"Progress: {idx}/{total_ips} VRF IPs checked")

            # Check if IP is assigned to an interface
            if not ip_obj.assigned_object:
                continue

            # Get the assigned object details
            assigned_obj = ip_obj.assigned_object

            # Check if it's a device interface (not a VM interface or other type)
            if not hasattr(assigned_obj, "device") or not assigned_obj.device:
                # This might be a VM interface or other object type
                # For VM interfaces, we would need different handling
                continue

            # Get the full interface object to access its VRF
            try:
                interface = netbox_api.dcim.interfaces.get(assigned_obj.id)
            except Exception as e:
                if verbose:
                    logger.warning(
                        f"Could not retrieve interface {assigned_obj.id}: {e}"
                    )
                continue

            if not interface:
                continue

            # Get VRFs for comparison
            ip_vrf = ip_obj.vrf
            interface_vrf = interface.vrf

            # Compare VRFs (both ID and name for safety)
            ip_vrf_id = ip_vrf.id if ip_vrf else None
            interface_vrf_id = interface_vrf.id if interface_vrf else None

            if ip_vrf_id != interface_vrf_id:
                inconsistencies.append(
                    {
                        "ip_address": str(ip_obj.address),
                        "ip_vrf": str(ip_vrf.name) if ip_vrf else "None",
                        "device": str(interface.device.name),
                        "interface": str(interface.name),
                        "interface_vrf": (
                            str(interface_vrf.name) if interface_vrf else "None"
                        ),
                        "reason": (
                            f"VRF mismatch: IP in '{ip_vrf.name if ip_vrf else 'None'}', "
                            f"interface in '{interface_vrf.name if interface_vrf else 'None'}'"
                        ),
                    }
                )

        validation_passed = len(inconsistencies) == 0

        if verbose:
            if validation_passed:
                logger.info("✓ All IP-to-interface VRF assignments are consistent")
            else:
                logger.warning(f"✗ Found {len(inconsistencies)} VRF consistency issues")

        return validation_passed, inconsistencies

    except pynetbox.RequestError as e:
        logger.error(f"NetBox API error during VRF consistency validation: {e}")
        raise


@app.command(name="validate", help="Validate NetBox configuration consistency")
def validate_command(
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable verbose output"),
    ] = False,
    check: Annotated[
        Optional[List[str]],
        typer.Option(
            "--check",
            "-c",
            help="Specific check to run (can be used multiple times). Valid: ip-prefixes, vrf-consistency",
        ),
    ] = None,
) -> None:
    """Validate NetBox configuration for common consistency issues.

    Available checks:
    - ip-prefixes: Verify all IP addresses belong to a prefix in the same VRF
    - vrf-consistency: Verify VRF consistency between IPs and device interfaces

    If no --check is specified, all checks will be run.
    """
    # Initialize logger with appropriate format
    init_logger(verbose)

    valid_checks = {"ip-prefixes", "vrf-consistency"}

    # Determine which checks to run
    if check:
        checks_to_run = set(check)
        invalid_checks = checks_to_run - valid_checks
        if invalid_checks:
            logger.error(
                f"Invalid check(s): {', '.join(invalid_checks)}. "
                f"Valid checks: {', '.join(valid_checks)}"
            )
            raise typer.Exit(1)
    else:
        checks_to_run = valid_checks

    logger.info("Starting NetBox validation...")
    if verbose:
        logger.info(f"Running checks: {', '.join(sorted(checks_to_run))}")

    try:
        # Create NetBox API connection
        netbox_api = create_netbox_api()

        all_passed = True
        results = {}

        # Run IP-prefix validation
        if "ip-prefixes" in checks_to_run:
            logger.info("=== Checking: IP addresses have matching prefixes ===")
            ip_passed, orphaned_ips = validate_ip_addresses_have_prefixes(
                netbox_api, verbose
            )
            results["ip-prefixes"] = (ip_passed, orphaned_ips)
            all_passed = all_passed and ip_passed

            if not ip_passed:
                logger.error(
                    f"✗ IP-Prefix Check FAILED: {len(orphaned_ips)} IP(s) without assigned prefix"
                )
                if not verbose:
                    logger.info("Orphaned IP addresses (first 20):")
                    for ip_info in orphaned_ips[:20]:
                        # Build device:interface string
                        if ip_info.get("device") and ip_info.get("interface"):
                            location = f"{ip_info['device']}:{ip_info['interface']}"
                        elif ip_info.get("interface"):
                            location = ip_info["interface"]
                        elif ip_info.get("assigned_object"):
                            location = ip_info["assigned_object"]
                        else:
                            location = "Unassigned"

                        logger.info(
                            f"  • {ip_info['address']} (VRF: {ip_info['vrf']}) - "
                            f"{location}: {ip_info['reason']}"
                        )
                    if len(orphaned_ips) > 20:
                        logger.info(f"  ... and {len(orphaned_ips) - 20} more")
                else:
                    logger.info("All orphaned IP addresses:")
                    for ip_info in orphaned_ips:
                        # Build device:interface string
                        if ip_info.get("device") and ip_info.get("interface"):
                            location = f"{ip_info['device']}:{ip_info['interface']}"
                        elif ip_info.get("interface"):
                            location = ip_info["interface"]
                        elif ip_info.get("assigned_object"):
                            location = ip_info["assigned_object"]
                        else:
                            location = "Unassigned"

                        logger.info(
                            f"  • {ip_info['address']} (VRF: {ip_info['vrf']}) - "
                            f"{location}: {ip_info['reason']}"
                        )
            else:
                logger.info("✓ IP-Prefix Check PASSED")

        # Run VRF consistency validation
        if "vrf-consistency" in checks_to_run:
            logger.info("=== Checking: VRF consistency between IPs and interfaces ===")
            vrf_passed, inconsistencies = validate_vrf_consistency(netbox_api, verbose)
            results["vrf-consistency"] = (vrf_passed, inconsistencies)
            all_passed = all_passed and vrf_passed

            if not vrf_passed:
                count = len(inconsistencies)
                plural = "inconsistencies" if count != 1 else "inconsistency"
                logger.error(f"✗ VRF Consistency Check FAILED: {count} {plural} found")
                if not verbose:
                    logger.info("VRF inconsistencies (first 20):")
                    for issue in inconsistencies[:20]:
                        logger.info(
                            f"  • {issue['device']}:{issue['interface']} - "
                            f"IP {issue['ip_address']} in VRF '{issue['ip_vrf']}', "
                            f"Interface in VRF '{issue['interface_vrf']}'"
                        )
                    if len(inconsistencies) > 20:
                        logger.info(f"  ... and {len(inconsistencies) - 20} more")
                else:
                    logger.info("All VRF inconsistencies:")
                    for issue in inconsistencies:
                        logger.info(
                            f"  • {issue['device']}:{issue['interface']} - "
                            f"IP {issue['ip_address']} in VRF '{issue['ip_vrf']}', "
                            f"Interface in VRF '{issue['interface_vrf']}'"
                        )
            else:
                logger.info("✓ VRF Consistency Check PASSED")

        # Print summary
        logger.info("=" * 50)
        logger.info("VALIDATION SUMMARY")
        logger.info("=" * 50)

        for check_name in sorted(checks_to_run):
            if check_name in results:
                passed, issues = results[check_name]
                status = "✓ PASSED" if passed else f"✗ FAILED ({len(issues)} issues)"
                logger.info(f"{check_name}: {status}")

        logger.info("=" * 50)

        if all_passed:
            logger.info("✓ All validation checks passed!")
            raise typer.Exit(0)
        else:
            logger.error("✗ Some validation checks failed!")
            raise typer.Exit(1)

    except typer.Exit:
        # Re-raise typer.Exit to avoid catching it in the generic exception handler
        raise
    except pynetbox.RequestError as e:
        logger.error(f"NetBox API error: {e}")
        raise typer.Exit(1)
    except Exception as e:
        logger.error(f"Error during validation: {e}")
        if verbose:
            import traceback

            logger.error(traceback.format_exc())
        raise typer.Exit(1)


@app.command(name="version", help="Show version information")
def version_command() -> None:
    """Display version information for netbox-manager."""
    print(f"netbox-manager {metadata.version('netbox-manager')}")


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context):
    """Handle default behavior when no command is specified."""
    if ctx.invoked_subcommand is None:
        # Default to run command when no subcommand is specified
        run_command()


def main() -> None:
    signal.signal(signal.SIGINT, signal_handler_sigint)
    app()


if __name__ == "__main__":
    main()
