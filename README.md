# sotoon_vm

Create Sotoon compute VMs from a declarative inventory.
One VM = one ExternalIP (optional) + one Link + one Instance.

Requires `python3` and `PyYAML`.

## Commands

```bash
./sotoon_vm.py inventory.yaml --dry-run          # print request bodies, send nothing
./sotoon_vm.py inventory.yaml                    # create everything, wait for ready
./sotoon_vm.py inventory.yaml elasticsearch      # only that group
./sotoon_vm.py inventory.yaml haproxy bastion    # only these groups
./sotoon_vm.py inventory.yaml --no-wait          # create, skip the ready poll
./sotoon_vm.py inventory.yaml <group> --skip-nics  # reuse existing NIC links
./sotoon_vm.py inventory.yaml elasticsearch --delete   # instance -> link -> external IP

./sotoon_vm.py inventory.yaml elasticsearch --release-ip --dry-run  # show the plan
./sotoon_vm.py inventory.yaml elasticsearch --release-ip            # drop the group's public IPs
./sotoon_vm.py inventory.yaml --release-ip es-01 es-02              # or name VMs

# network disks (v1 API; needs `workspace_name:`)
./sotoon_vm.py inventory.yaml disk list
./sotoon_vm.py inventory.yaml disk create es-data-01-disk-3 --size 100Gi --tier ultra --attach es-data-01
./sotoon_vm.py inventory.yaml disk attach es-data-01-disk-3 --to es-data-01
./sotoon_vm.py inventory.yaml disk detach es-data-01-disk-3
./sotoon_vm.py inventory.yaml disk resize es-data-01-disk-3 --size 200Gi
./sotoon_vm.py inventory.yaml disk retier es-data-01-disk-3 --tier ultra2
./sotoon_vm.py inventory.yaml disk delete es-data-01-disk-3
./sotoon_vm.py --dry-run inventory.yaml disk create scratch --size 20Gi   # print, send no writes
```

--skip-nics reuses each existing <vm>-nic0 Link and skips ExternalIP/Link creation.
Use it only when those links already exist; it does not attach a new public IP.

Exit code is 0 only if every VM was created and became ready (or, for
`--delete` / `--release-ip`, every resource was handled).

`--delete` needs group names: it refuses to run on the whole inventory.
`--dry-run` covers it too and prints the DELETEs instead of sending them.

## Releasing public IPs

`--release-ip` detaches each VM's ExternalIP and deletes it. The VM and its link
stay up on the private network.

```bash
./sotoon_vm.py inventory.yaml [group ...] --release-ip [VM ...] [--dry-run]
```

- Groups and VM names mix freely, before or after the flag. A name matching a
  group key in the inventory means that group; anything else is a VM name.
- Naming nothing is refused.
- The IP is read from the live instance -> link, not from the `<vm>-eip` naming,
  so VMs made outside this tool work too. VMs without one are skipped.
- It prints the plan, then asks you to type `DELETE <n>`. Anything else aborts
  with nothing changed. `--dry-run` stops after the plan.
- Per VM: PUT the link with `externalIPRef: null`, wait (up to 120s) until the
  link no longer reports the IP, then DELETE the ExternalIP. The API does not
  detach on delete, so an IP that won't unbind is left alone.
- `reserve_ip` is not consulted: a named VM's IP is deleted either way.
- A VM that loses its IP loses inbound access on it and, without NAT, outbound
  internet too.

## Inventory

```yaml
workspace: "00000000-0000-0000-0000-000000000000"
workspace_name: "my-workspace"   # network disks: builds <workspace_name>-<workspace w/o dashes>
token: "service-user:<token>"

vars:                        # inherited by every group
  region: thr1               # thr1 | thr3 | thr4
  image: ubuntu-22.04
  iam_ssh: true              # SSH via Sotoon IAM (default)
  network:
    vpc: default
    subnet: default
    public_ip: false
  user:
    name: ubuntu             # default OS user
  labels:
    env: prod

groups:

  elasticsearch:             # group name is the VM name prefix
    count: 40                # -> elasticsearch-01 .. elasticsearch-40
    type:
      group: memory          # eco | general | compute | memory
      cores: 4
      os_disk: 120Gi         # total OS disk, must divide by cores -> m1d30-4
    labels:
      app: elasticsearch     # merges with the inherited labels

  haproxy:
    name: lb                 # -> lb-1, lb-2
    count: 2
    type: g1d60-1            # a literal instance-type name also works
    network:
      public_ip: true        # merges over the inherited network block
      reserve_ip: true       # keep the IP after the VM is deleted
    labels:
      app: haproxy

  bastion:
    hosts: [bastion]         # explicit names instead of a count
    type:
      group: eco
      cores: 1
      os_disk: 30Gi
    network:
      public_ip: true
      ip: 10.0.0.15          # pin the private IP (single VM only)
    disks:
      data:
        size: 500Gi
        tier: Ultra5
      log:
        size: 100Gi
        tier: Ultra
```

Group values override `vars`; nested maps (`network`, `user`, `labels`) merge key
by key rather than replacing the whole block.

### Keys

| Key | Meaning |
|---|---|
| `count` | fan out to numbered VMs, zero-padded to fit |
| `width` | digits to zero-pad to (`width: 2` + `count: 6` -> `-01` .. `-06`); default fits the count |
| `start` | first index, for growing a fleet (`start: 41` -> `-41` onward) |
| `hosts` | explicit VM names, instead of `count` |
| `name` | name prefix, if not the group name |
| `region` | `thr1`, `thr3`, `thr4`; per group |
| `image` | exact image name, e.g. `ubuntu-22.04` |
| `type` | `{group, cores, os_disk}` or a literal name |
| `network.vpc` / `.subnet` | required |
| `network.public_ip` | allocate an ExternalIP and bind it to the link |
| `network.reserve_ip` | create the ExternalIP as reserved (note: `--delete` still deletes it) |
| `network.ip` | pin the private IP |
| `user.name` | default OS user; the password is generated into `<vm>-login` |
| `iam_ssh` | SSH auth through Sotoon IAM, default `true` |
| `powered_on` | create stopped with `false` |
| `cloud_init_base64` | base64 cloud-init, sent as `userData` |
| `disks` | per-VM data disks to create or existing PVCs to attach, requires top-level `workspace_name` |
| `labels` | key/value, applied to all three resources |

### Instance types

`{family}{gen}d{GiB per core}-{cores}` — `m1d30-4` is Memory Optimized, 4 cores,
30 GiB of OS disk per core. Families: `e`, `g`, `c`, `m`.

You give `os_disk` as the **total**; to build machines, please check sotoon catalog
for size of disks it offer in your desired type/resources.

## Disks

Network disks are `PersistentVolumeClaim`s (core/v1) inside the workspace
namespace `<workspace_name>-<workspace-without-dashes>`. The v2 VM API only
references claims; disk CRUD goes through v1, so `disk` commands read
`workspace_name:` too.


Declare network data disks under a VM group's `disks` map:

```yaml
disks:
  data:
    size: 500Gi
    tier: ultra
  logs:
    size: 100Gi
```

For each disk declared with `size`, VM creation requests a PVC named
`<vm>-<key>` and includes it in the instance creation request. Sizes must be positive
whole GiB and the default tier is `premium`. Set `workspace_name` at the
inventory root. Use the normal group command with `--dry-run` to preview both
requests. The instance type still determines the local OS disk.

If a PVC with the generated name already exists, provisioning that VM fails
with the Sotoon conflict. PVCs created before the failure remain available.
To attach a specific detached PVC while creating a VM, use `existing` in place
of `size` and `tier`:

```yaml
disks:
  data:
    existing: retained-data
```

Put an `existing` reference in a single-VM group. Each PVC name must be unique
across the selected VMs, including generated names. If a disk key inherits
`size` or `tier` from `vars.disks`, use a different key or remove the inherited
fields. The inventory merges nested maps.

If provisioning stops after creating PVCs, declare each retained PVC by name
with `existing` in the retry group. Select that group explicitly when the
original group would generate the same names. The live command checks that
each PVC exists, is detached, and has no pending deletion. Dry run prints the
claim references and skips these live checks.
For a VM that already exists, use `disk attach`. Group deletion keeps PVCs.
Use `disk delete` to remove them explicitly.

```bash
./sotoon_vm.py inventory.yaml disk list [--json]
./sotoon_vm.py inventory.yaml disk create NAME --size 20Gi [--tier premium] [--attach VM]
./sotoon_vm.py inventory.yaml disk attach NAME --to VM
./sotoon_vm.py inventory.yaml disk detach NAME [--from VM]
./sotoon_vm.py inventory.yaml disk delete NAME
./sotoon_vm.py inventory.yaml disk resize NAME --size 30Gi
./sotoon_vm.py inventory.yaml disk retier NAME --tier ultra
```

- **list** prints every PVC plus each VM's local OS disk, with tier, GiB, and
  attached/unattached state (holder VM). `--json` for machine output.
- **create** makes a blank disk: `source-type: blank`, `storageClassName:
  general-purpose`, `volumeMode: Block`, `ReadWriteOnce`, tier in the
  `compute.cafebazaar.cloud/storage-tier` annotation. Default tier `premium`.
  `--attach` adds it to a VM right away.
- **attach/detach** are a JSON patch on the instance. `attach` appends
  `{persistentVolumeClaim:{claimName:NAME}}` via `/spec/volumes/-` (creating
  `/spec/volumes` if the VM has none); `detach` `test`s the expected claim at the
  index and then `remove`s it.
- **delete** detaches first (deleting an attached claim is rejected) and only
  touches PVCs — a local/OS disk name errors out.
- **resize** grows only; shrinking is refused before anything is sent.
- **retier** replaces the tier annotation. Valid names come from
  `GET .../v1alpha1/storagetiers` (standard, premium, ultra, ultra2, ultra3,
  ultra5). Create and retier exclude test and unlimited tiers listed by Sotoon.

If your inventory has a VM group named `disk`, `inventory.yaml disk <action>` is
ambiguous whenever `<action>` is also a disk command. That is rejected before
anything runs; pass `--disk` to manage disks or `--vm` to run the VM groups
(e.g. `--vm inventory.yaml disk list`).

`--dry-run` is global (before or after the subcommand) and suppresses writes, but
it still performs the authenticated GETs it needs — tier list, current size,
attachment state, and the target VM for `create --attach` — so it needs a
working token.

Detach/delete/resize/retier ask you to type a confirmation (`DETACH <name>`,
`DELETE <name>`, `RESIZE <name>`, `RETIER <name>`); `--yes` skips it.

Safety details:

- **detach** patches `test` for the expected `claimName` at the chosen volume
  index immediately before `remove`, in the same JSON patch. A moved index
  surfaces as a conflict and nothing is removed.
- **delete** re-reads the PVC (uid check) *before* detaching, then detaches with
  the guarded patch and deletes with a `DeleteOptions` `preconditions.uid` from
  the PVC shown at confirmation. Live testing in `intouch` returned HTTP 409
  for a mismatched UID and succeeded with the matching UID. The command displays
  any deletion error from Sotoon.
- **create --attach** validates the target VM (including its `resourceVersion`)
  before creating the PVC. If the PVC is created but attachment fails, it says so
  and prints a shell-quoted `disk attach` command to resume (including `--disk`
  when it was supplied, plus any `--workspace`/`--workspace-name` overrides).
- **attach/resize/retier** prepend a `test` on the object's `resourceVersion`
  read just before writing, so creating an absent
  `spec.volumes`/`metadata.annotations` cannot overwrite a concurrent change and
  a resize cannot shrink a disk someone else already grew. A changed object
  fails the whole patch; the original API error is shown unchanged.

## Permissions

The service user needs create/get/list/delete (and update, for `--release-ip`) on `workspaces/links` and
`workspaces/externalips` (`networking.cafebazaar.cloud`) and on
`workspaces/instances` (`compute.cafebazaar.cloud`), plus get/list on
`workspaces/secrets` (`core/v1`). A 403 naming your user means the token is valid
but no rules are bound to it.

Disk commands additionally need get/list/create/update/delete on
`persistentvolumeclaims` (`core/v1`) in the workspace namespace, get/list on
`storagetiers` (`compute.cafebazaar.cloud`), and update on `instances` for
attach/detach.
