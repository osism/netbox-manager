# netbox-manager

A Python CLI tool that automates NetBox infrastructure management through
YAML-based configuration files. It streamlines the process of importing
device types, module types, and managing NetBox resources using Ansible
playbooks, making it easy to define and deploy complex network infrastructures
with consistent configuration management.

## Installation

```
$ python3 -m venv .venv && source .venv/bin/activate
$ pip install netbox-manager
$ ansible-galaxy collection install -r requirements.yml
```

## Configuration

```toml
DEVICETYPE_LIBRARY = "example/devicetypes"
IGNORE_SSL_ERRORS = true
MODULETYPE_LIBRARY = "example/moduletypes"
RESOURCES = "example/resources"
TOKEN = ""
URL = "https://XXX.netbox.regio.digital"
VARS = "example/vars"
VERBOSE = true
```

## Usage

```
$ netbox-manager --help

 Usage: netbox-manager [OPTIONS]

╭─ Options ───────────────────────────────────────────────────────────────────────────────────────────╮
│ --limit                      TEXT  Limit files by prefix [default: None]                            │
│ --skipdtl    --no-skipdtl          Skip devicetype library [default: no-skipdtl]                    │
│ --skipmtl    --no-skipmtl          Skip moduletype library [default: no-skipmtl]                    │
│ --skipres    --no-skipres          Skip resources [default: no-skipres]                             │
│ --wait       --no-wait             Wait for NetBox service [default: wait]                          │
│ --help                             Show this message and exit.                                      │
╰─────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

### Limit Functionality

The `--limit` option allows you to process only specific resources by their numeric prefix. The limit is applied at the top level (files and directories in the resources directory) but not to files within directories.

**Examples:**

```bash
# Process only resources starting with "300"
netbox-manager --limit 300

# Process only resources starting with "200"
netbox-manager --limit 200
```

**Behavior:**

- **Files**: `--limit 300` processes `300-devices.yml` but skips `200-racks.yml`
- **Directories**: `--limit 300` processes the entire `300-devices/` directory
- **Directory contents**: ALL files within `300-devices/` are processed, regardless of their names
- **Mixed resources**: Both `300-devices.yml` and `300-devices/` would be processed together

**Directory Structure Example:**
```
resources/
├── 200-racks.yml              # Skipped with --limit 300
├── 300-devices.yml            # Processed with --limit 300
├── 300-networks/              # Processed with --limit 300
│   ├── cables.yml            # Processed (all files in directory)
│   ├── interfaces.yml        # Processed (all files in directory)
│   └── vlans.yml             # Processed (all files in directory)
└── 400-maintenance.yml        # Skipped with --limit 300
```

This approach allows you to:
- Test specific phases of your deployment (`--limit 100` for infrastructure only)
- Rerun specific resource groups after changes
- Organize complex configurations into directories without losing limit functionality

### Task and Device Filters

`--filter-task` and `--filter-device` select tasks inside the processed files.
`vars` blocks always apply; every other task, including `uri` and `debug`, has
to pass both filters.

1. `--filter-task TYPE` keeps only tasks of that type (`-` and `_` are
   interchangeable, e.g. `device-interface` matches `device_interface`).
2. `--filter-device NAME` keeps only tasks that reference a matching device.
   The match is a substring match: `--filter-device node-1` also matches
   `node-10`. The option can be given several times; a task is kept if any of
   its devices matches any filter. Tasks without a device reference are
   dropped.

A NetBox resource task references a device through its top-level `device`
field, through the `name` of a `device` task, or through any nested `device`
field, e.g. either termination of a `cable`.

A `uri` task usually addresses its target through a path built from a
registered result and has no device reference, so a device-filtered run drops
it. Give it a top-level `device` to associate it with a device:

```yaml
- register: iface
  device_interface:
    device: node-1
    name: eth0

- uri:
    device: node-1
    path: "/dcim/interfaces/{{ iface.interface.id }}/"
    method: PATCH
    body:
      description: uplink
```

The `device` key is used only for filtering and is not sent to NetBox. It must
be a string, and that is checked on every run, with or without filters. When it
is set, it is the only device the filter looks at; a `device` field inside
`body` is then ignored. Without it, nested `device` fields are used as for
NetBox resource tasks.

The association only decides whether the `uri` task runs. It does not make
`iface` available: the task that registers it must be selected by the filters
as well.

### Loopback Address Generation

`netbox-manager autoconf` generates a Loopback0 address for each eligible
device that has a cluster. It reads the addressing from the config context
named after the cluster: `_segment_loopback_network_ipv4`,
`_segment_loopback_network_ipv6`, `_segment_loopback_offset_ipv4` (default 0)
and `_segment_loopback_network_multiplicator` (default 2).

The host number of the IPv4 loopback address is:

```
byte_4 = position * multiplicator - 1 + _segment_loopback_offset_ipv4 + device_offset
```

`position` is the device's own rack position, or the rack position of its
chassis when the device is installed in a device bay. NetBox gives a device in
a bay no rack position of its own. `device_offset` is resolved per device, and
the first rule that matches wins:

1. The integer custom field `loopback_device_offset` on the device. It applies
   to every device, rack-mounted or installed in a bay.
2. For a device in a bay: the entry for its bay name in the JSON custom field
   `loopback_bay_offsets` on the device type of the chassis. The value is an
   object that maps a bay name to an offset, for example
   `{"sled-a": 0, "sled-b": 1}`.
3. For a device in a bay: the trailing number of the bay name minus 1, so
   `node-1` gives 0 and `node-2` gives 1.
4. For a rack-mounted device: 0.

For example, the chassis `hou3017` sits at rack position 17, and `mgr3017` is
installed in its bay `node-1`:

```yaml
- device_bay:
    device: hou3017
    name: node-1
    installed_device: mgr3017
    description: node-1
```

With the segment network `10.10.128.0/24`, no segment offset and the default
multiplicator, `mgr3017` gets `17 * 2 - 1 + 0 + 0 = 33`, so `10.10.128.33/32`.
The device in bay `node-2` gets `10.10.128.34/32`. A chassis with two bays in
one rack unit uses exactly the two addresses of that unit.

Each rack unit owns `multiplicator` addresses, so a chassis that is `h` units
high owns the offsets `0` to `h * multiplicator - 1`. A larger offset reaches
into the next rack unit and collides with the address of a device there. With
the default multiplicator, a 1U chassis such as `Baremetal-Housing` has the
offsets 0 and 1.

NetBox does not know the two custom fields until a resource file defines them.
A chassis whose bay names have no trailing number, such as `sled-a` and
`sled-b`, needs the mapping. A `device_type` task sets it for the chassis
model:

```yaml
- custom_field:
    name: loopback_device_offset
    type: integer
    label: Loopback device offset
    required: false
    object_types:
      - dcim.device

- custom_field:
    name: loopback_bay_offsets
    type: json
    label: Loopback bay offsets
    required: false
    object_types:
      - dcim.devicetype

- device_type:
    manufacturer: Other
    model: Baremetal-Housing
    slug: baremetal-housing
    custom_fields:
      loopback_bay_offsets:
        sled-a: 0
        sled-b: 1
```

The `device_type` task needs the `slug` of the imported device type, because
the `netbox.netbox.netbox_device_type` module matches an existing device type
by its slug.

A device in a bay gets an address only when it has its own cluster and its own
role makes it eligible for a Loopback0 interface, as a node role does; it
inherits neither from the chassis. When a bay name has no trailing number, or
its trailing number is 0 (`node-0`), the device in that bay gets no address until
`loopback_device_offset` is set on the device or `loopback_bay_offsets` on the
device type of the chassis, and `autoconf` logs a warning for it.

A deployment that sets neither custom field keeps the addresses of its
rack-mounted devices. Eligible devices in bays, which got no address so far,
get `ip_address` tasks on the next `autoconf` run. A device in a bay that already
carries a hand-written Loopback0 address different from the computed one ends
up with both: remove the hand-written address, or set `loopback_device_offset`
so that the computed address matches it.

## Variables

netbox-manager supports both local and global variables for flexible configuration management.

### Local Variables

Variables can be defined within individual resource files using the `vars` section:

```yaml
- vars:
    site: Discworld
    location: Ankh-Morpork
    rack: "1000"
    tenant: Testbed

- device:
    name: "{{ tenant }}-switch-1"
    site: "{{ site }}"
    location: "{{ location }}"
    rack: "{{ rack }}"
```

### Global Variables

Global variables are defined in YAML files within the `VARS` directory (configured in settings.toml). These variables are automatically loaded and available in all resource files.

**Global Variable Files (`example/vars/`):**

```yaml
# 000-global.yml
site: Discworld
location: Ankh-Morpork
rack: "1000"
tenant: Testbed

networks:
  oob:
    vlan: 100
    subnet: "172.16.0.0/20"
  management:
    vlan: 200
    subnet: "192.168.16.0/20"
```

```yaml
# 100-overrides.yml - loaded after 000-global.yml
networks:
  oob:
    description: "Out-of-band management network"

environment: production
```

**Variable Precedence:**
1. Global variables are loaded first (sorted by filename)
2. Later global variable files can override earlier ones
3. Local `vars` sections in resource files override global variables
4. Deep merging preserves nested structures

**Usage in Resource Files:**
```yaml
# No local vars needed - uses global variables
- device:
    name: "{{ tenant }}-node-1"
    site: "{{ site }}"
    rack: "{{ rack }}"

# Local vars override global vars
- vars:
    rack: "2000"  # Overrides global rack setting

- device:
    name: "{{ tenant }}-node-2"
    site: "{{ site }}"        # Still uses global site
    rack: "{{ rack }}"        # Uses local override
```

## Export and Import

`export-archive` packs a configuration into one file, and `import-archive`
restores it on another machine, for example one without network access to the
source repository.

```bash
# In the root directory of the configuration repository: writes netbox-export.tar.gz
netbox-manager export-archive

# On the other machine
netbox-manager import-archive --input netbox-export.tar.gz --destination /opt/configuration/netbox
```

The values of `--input` and `--destination` above are the defaults. The import
needs `rsync` and write access to the destination directory.

### What the archive contains

The export packs the directories that `DEVICETYPE_LIBRARY`,
`MODULETYPE_LIBRARY`, `RESOURCES` and `VARS` name. It skips a setting that is
not set and a directory that does not exist.

Each directory is packed at the top level of the archive under its own name,
also when `VARS` lies inside `RESOURCES`. `VARS` must not have the same name as
another exported directory, otherwise the export stops with an error.

Variable files are packed in plain text, including any secrets in them. Handle
the archive like the files themselves.

Symbolic links inside a directory stay links. The import rejects an archive with
a link that is absolute or points outside of it.

### What the import changes

The import mirrors each directory of the archive to the destination. **It deletes
files that exist only at the destination, variable files included**, and keeps
no backup. A directory that the archive does not contain stays as it is.

The archive contains no settings. A run at the destination uses the variables
only when `VARS` in the settings there names the restored directory, for example
`VARS = "vars"`. Without it, the files are restored but not loaded.

### Which commit was imported

An export that runs in the root directory of a Git repository records the hash
and the date of the last commit in `COMMIT_INFO.txt`, and the branch if one is
checked out. The import writes that file to the root of the destination. Changes
that were not committed are exported as well, but the file does not show them.

The file is missing at the destination when the archive has none, or when the
last import failed while it copied the files.

## Example Configuration

The `example/` directory contains a complete example configuration for a testbed setup with multiple network switches and compute nodes. This configuration demonstrates all key features of netbox-manager.

### Directory Structure

```
example/
├── devicetypes/           # Device type definitions
│   ├── Edgecore/         # Edgecore switch models
│   │   ├── 5835-54X-O-AC-F.yaml
│   │   └── 7726-32X-O-AC-F.yaml
│   └── Other/            # Generic device types
│       ├── baremetal-device.yml
│       ├── baremetal-housing.yml
│       ├── manager.yml
│       └── node.yml
├── moduletypes/          # Module definitions (empty)
├── vars/                 # Global variable files
│   ├── 000-global.yml   # Base global variables
│   └── 100-overrides.yml # Environment-specific overrides
└── resources/            # Numbered resource files and directories
    ├── 100-initialise.yml          # Base infrastructure
    ├── 200-rack-1000.yml          # Rack and device definitions
    ├── 300-testbed-manager.yml    # Manager configuration
    ├── 300-testbed-node-*.yml     # Node configurations (0-9)
    ├── 300-testbed-switch-*.yml   # Switch configurations (0-3)
    ├── 300-testbed-switch-oob.yml # Out-of-band switch
    └── 400-networks/               # Directory with network configurations
        ├── cables.yml
        ├── interfaces.yml
        └── vlans.yml
```

### Execution Order

Files and directories are processed by their numeric prefix. Files within numbered directories are processed together in the same execution group:

1. **100-initialise.yml**: Creates base infrastructure
   - Tenant: `Testbed`
   - Site: `Discworld`
   - Location: `Ankh-Morpork`
   - VLANs: OOB Testbed (VLAN 100)
   - IP ranges: OOB (172.16.0.0/20), Management (192.168.16.0/20), External (192.168.112.0/20)
   - IPv6 range: fda6:f659:8c2b::/48

2. **200-rack-1000.yml**: Defines physical infrastructure
   - Rack "1000" with 47 rack units
   - 11 devices (1 Manager, 10 Nodes, 5 Switches) with exact rack positions

3. **300-*.yml**: Detailed configuration for individual devices
   - Network interfaces and VLAN assignments
   - IP addresses and MAC addresses
   - Cable connections between devices

4. **400-networks/**: Directory containing all network configuration files
   - All YAML files within this directory are processed together
   - Files are sorted alphabetically within the directory (cables.yml, interfaces.yml, vlans.yml)

### Resource Organization

netbox-manager supports two organizational approaches:

**File-based (traditional):**
```
resources/
├── 100-sites.yml
├── 200-racks.yml
├── 300-devices.yml
└── 400-networks.yml
```

**Directory-based (new):**
```
resources/
├── 100-infrastructure/
│   ├── sites.yml
│   └── tenants.yml
├── 200-physical/
│   ├── locations.yml
│   └── racks.yml
└── 300-devices/
    ├── managers.yml
    ├── nodes.yml
    └── switches.yml
```

**Mixed approach:**
```
resources/
├── 100-sites.yml          # Single file
├── 200-physical/          # Directory with multiple files
│   ├── locations.yml
│   └── racks.yml
└── 300-devices.yml        # Back to single file
```

### Device Types

**Manager (manager.yml)**
- 1U server with management function
- 1x 1000Base-T (management), 2x 10GBase-T, 2x 100G QSFP28

**Node (node.yml)**
- 1U server for Control/Compute/Storage roles
- Identical configuration to Manager

**Edgecore Switches**
- 7726-32X: 32-port 100G switch (Leaf/Spine)
- 5835-54X: 54-port switch for out-of-band management

### Network Architecture

The example implements a typical leaf-spine architecture:

- **2x Leaf Switches** (testbed-switch-0/1): Connection to compute nodes
- **2x Spine Switches** (testbed-switch-2/3): Interconnect between leafs
- **1x OOB Switch** (testbed-switch-oob): Out-of-band management
- **1x Manager**: Orchestration and deployment
- **10x Nodes**: OpenStack Control/Compute/Storage nodes

### IP Addressing

- **OOB Network**: 172.16.0.0/20 (Out-of-band management)
- **Management**: 192.168.16.0/20 (OpenStack management)
- **External**: 192.168.112.0/20 (Public API access)
- **IPv6**: fda6:f659:8c2b::/48 (Management IPv6)

## Testing

Dependencies are declared as ranges in `pyproject.toml`; the exact versions
used for development and CI are locked in `uv.lock`, managed with
[uv](https://docs.astral.sh/uv/). netbox-manager requires Python 3.12 or
newer; the Zuul jobs run on Python 3.13 (unit tests) and 3.12 (E2E).

Tests and type checks run through [tox](https://tox.wiki/), locally exactly
as in CI:

```
$ tox -e test    # unit tests under tests/unit/
$ tox -e mypy    # type checking
```

tox installs its uv plugin (tox-uv) by itself on first use, so plain tox 4
is all you need. Each environment installs the project from `uv.lock` with
its dependency group (`dev` for the tests, `typecheck` for mypy) and fails
before running anything when the lock does not match `pyproject.toml`.
Arguments after `--` go to pytest or mypy, e.g. `tox -e test -- -k export`.

For an interactive development environment, `uv sync` creates `.venv` with
the project, its dependencies and the `dev` group.

After changing dependencies in `pyproject.toml`, run `uv lock` and commit
`uv.lock` with the change.

The `netbox-manager-unit-tests` and `netbox-manager-mypy` Zuul jobs run
`tox -e test` and `tox -e mypy`. Coverage rollout is tracked in
[issue #232](https://github.com/osism/netbox-manager/issues/232).

### End-to-end tests

A real end-to-end test deploys NetBox on a local
[kind](https://kind.sigs.k8s.io/) cluster, exports and imports the bundled
`example/` data, applies the imported files with `netbox-manager run`, and
verifies the result via the NetBox REST API:

```
$ make e2e
```

It requires `kind`, `kubectl`, `helm`, `rsync`, and a running Docker (or
Podman) daemon. See [`tests/e2e/README.md`](tests/e2e/README.md) for
prerequisites and usage. The test runs in CI via the
`netbox-manager-e2e` Zuul job, both in the PR `check` gate and nightly
in the `periodic-daily` pipeline.

## Documentation

* https://docs.ansible.com/ansible/latest/collections/netbox/netbox/index.html
* https://github.com/netbox-community/devicetype-library/tree/master/device-types
* https://github.com/netbox-community/devicetype-library/tree/master/module-types
