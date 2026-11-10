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
| `labels` | key/value, applied to all three resources |

### Instance types

`{family}{gen}d{GiB per core}-{cores}` — `m1d30-4` is Memory Optimized, 4 cores,
30 GiB of OS disk per core. Families: `e`, `g`, `c`, `m`.

You give `os_disk` as the **total**; to build machines, please check sotoon catalog
for size of disks it offer in your desired type/resources.

## Not supported

Network-attached disks. The API can reference an existing claim but cannot create
a volume or choose a tier, so disks are left to the console.

## Permissions

The service user needs create/get/list/delete (and update, for `--release-ip`) on `workspaces/links` and
`workspaces/externalips` (`networking.cafebazaar.cloud`) and on
`workspaces/instances` (`compute.cafebazaar.cloud`), plus get/list on
`workspaces/secrets` (`core/v1`). A 403 naming your user means the token is valid
but no rules are bound to it.
