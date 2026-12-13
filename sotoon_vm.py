#!/usr/bin/env python3
"""Create Sotoon compute VMs, and manage network disks, from a declarative inventory.

    ./sotoon_vm.py inventory.yaml [group ...] [--dry-run] [--delete] [--no-wait] [--skip-nics]
    ./sotoon_vm.py inventory.yaml [group ...] --release-ip [VM ...] [--dry-run]

    ./sotoon_vm.py inventory.yaml disk list [--json]
    ./sotoon_vm.py inventory.yaml disk create NAME --size 20Gi [--tier premium] [--attach VM]
    ./sotoon_vm.py inventory.yaml disk attach NAME --to VM
    ./sotoon_vm.py inventory.yaml disk detach NAME [--from VM]
    ./sotoon_vm.py inventory.yaml disk delete NAME
    ./sotoon_vm.py inventory.yaml disk resize NAME --size 30Gi
    ./sotoon_vm.py inventory.yaml disk retier NAME --tier ultra

If the inventory also has a VM group named `disk`, pass --disk or --vm to
choose the path explicitly.

Disk commands talk to the v1 compute API and need `workspace_name:` in the
inventory beside `workspace:` and `token:`; the namespace is
`<workspace_name>-<workspace-without-dashes>`. Every disk command takes
`--dry-run` (before or after the subcommand) to preview writes using live GETs.

The inventory has top-level `vars:` inherited by every group and a `groups:` map
that overrides them, ansible-style. Each group fans out to `count:` numbered VMs
(elasticsearch -> elasticsearch-01 .. -40) or to an explicit `hosts:` list, each
with its own link and external IP. Naming a group on the command
line limits the run to it. One VM failing does not stop the rest.

Credentials (`workspace:` and `token:`) live at the top of the inventory.
API: https://api.sotoon.ir/redoc#tag/Compute
"""
import argparse, json, pathlib, re, shlex, sys, time, urllib.error, urllib.request
import yaml

BASE = "https://api.sotoon.ir/compute/v2"
COMPUTE_V1 = "https://api.sotoon.ir/compute/v1"
CORE_V1 = "api/v1"                          # core/v1, unencoded paths answer directly
CRD_V1 = "apis/compute.cafebazaar.cloud/v1alpha1"
TIER_KEY = "compute.cafebazaar.cloud/storage-tier"
TIER_POINTER = "/metadata/annotations/compute.cafebazaar.cloud~1storage-tier"
EXCLUDED_STORAGE_TIERS = {"high-limit-test", "ultra2-second-ceph-test", "unlimited"}
DISK_ACTIONS = ("list", "create", "attach", "detach", "delete", "resize", "retier")
FAMILY = {"eco": "e", "economy": "e", "general": "g", "general-purpose": "g",
          "compute": "c", "compute-optimized": "c", "memory": "m", "memory-optimized": "m"}


class APIError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


def instance_type(want):
    """`{family}{gen}d{GiB per core}-{cores}` -- e.g. c1d30-1, m1d30-4.

    `os_disk` is the total, which the name encodes per core, so it has to divide
    evenly. A plain string passes through for a name that breaks the pattern.
    """
    if isinstance(want, str):
        return want
    letter = FAMILY.get(str(want["group"]).lower().replace("_", "-"))
    if not letter:
        raise SystemExit(f"unknown group {want['group']!r}; use one of {sorted(set(FAMILY))}")
    cores = int(want["cores"])
    total = int(re.sub(r"[^0-9]", "", str(want["os_disk"])))
    per_core, remainder = divmod(total, cores)
    if remainder or not per_core:
        raise SystemExit(
            f"os_disk {total}Gi does not divide into {cores} cores; "
            f"nearest are {per_core * cores}Gi and {(per_core + 1) * cores}Gi")
    return f"{letter}{want.get('gen', 1)}d{per_core}-{cores}"


def merge(base, over):
    """Group vars win over inventory vars; nested dicts merge rather than replace."""
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_inventory(path, only=()):
    """-> (workspace, token, [(group name, resolved config)]) in file order."""
    doc = yaml.safe_load(path.read_text())
    missing = [k for k in ("workspace", "token", "groups") if k not in doc]
    if missing:
        raise SystemExit(f"{path}: missing {', '.join(missing)} (see README.md)")
    unknown = set(only) - set(doc["groups"])
    if unknown:
        raise SystemExit(f"no such group: {', '.join(sorted(unknown))}")
    out = []
    for name, group in doc["groups"].items():
        if only and name not in only:
            continue
        cfg = merge(doc.get("vars", {}), group)
        cfg.setdefault("name", name)
        out.append((name, cfg))
    return doc["workspace"], doc["token"], out


def vm_names(cfg):
    """Explicit `hosts:`, else `count: 40` on `name: es` -> es-01 .. es-40."""
    if cfg.get("hosts"):
        return list(cfg["hosts"])
    count = int(cfg.get("count", 0))
    if not count:
        return [cfg["name"]]
    start = int(cfg.get("start", 1))
    width = int(cfg.get("width", len(str(start + count - 1))))
    return [f"{cfg['name']}-{i:0{width}d}" for i in range(start, start + count)]


class API:
    def __init__(self, token, workspace, region, dry_run=False):
        self.token, self.ws, self.region, self.dry_run = token, workspace, region, dry_run

    def _call(self, method, path, body=None):
        url = f"{BASE}/{self.region}{path}"
        req = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raise APIError(f"{method} {url} -> {e.code}\n"
                           f"{e.read().decode(errors='replace')[:600]}", e.code) from None

    def get(self, path):
        return self._call("GET", path)

    def post(self, kind, plural, name, spec, labels=None):
        body = {"apiVersion": "compute/v2", "kind": kind,
                "metadata": {"name": name, "workspace": self.ws, "labels": labels or {}},
                "spec": spec}
        if self.dry_run:
            print(f"# POST /workspaces/{self.ws}/{plural}\n{json.dumps(body, indent=2)}")
            return name
        return self._call("POST", f"/workspaces/{self.ws}/{plural}", body)["metadata"]["name"]

    def put(self, plural, obj):
        """Full replace: PUT back what GET returned, edited."""
        path = f"/workspaces/{self.ws}/{plural}/{obj['metadata']['name']}"
        if self.dry_run:
            print(f"# PUT {path}\n{json.dumps(obj['spec'], indent=2)}")
            return obj
        return self._call("PUT", path, obj)

    def delete(self, plural, name):
        if self.dry_run:
            print(f"# DELETE /workspaces/{self.ws}/{plural}/{name}")
            return
        self._call("DELETE", f"/workspaces/{self.ws}/{plural}/{name}")


def build(api, cfg, vm, itype, skip_nics=False, claims=()):
    labels, net = dict(cfg.get("labels", {})), cfg["network"]

    if skip_nics:
        # Reuse the existing link and keep its current IP attachments.
        link = f"{vm}-nic0"
    else:
        external_ip = None
        if net.get("public_ip"):
            external_ip = api.post("ExternalIP", "external-ips", f"{vm}-eip",
                                   {"reserved": bool(net.get("reserve_ip", False))}, labels)

        link_spec = {"vpcName": net["vpc"], "subnetName": net["subnet"]}
        if net.get("ip"):
            link_spec["ip"] = net["ip"]  # only sane for a single VM
        if external_ip:
            link_spec["externalIPRef"] = {"name": external_ip}
        link = api.post("Link", "links", f"{vm}-nic0", link_spec, labels)

    spec = {
        "imageSource": {"image": cfg["image"]},
        "type": itype,
        "poweredOn": cfg.get("powered_on", True),
        "interfaces": [{"name": "ens3", "link": link}],
    }
    if claims:
        spec["volumes"] = [{"persistentVolumeClaim": {"claimName": claim}} for claim in claims]
    # SSH is authenticated through Sotoon IAM; set `iam_ssh: false` to turn it off.
    spec["iamEnabled"] = cfg.get("iam_ssh", True)
    if user := cfg.get("user"):
        # password is a secret reference, never a literal; optional:true has the
        # platform generate it into <instance>-login, readable via GET /secrets.
        spec["initialUser"] = {"username": user["name"],
                               "password": {"fromSecret": {"optional": True}}}
    if cfg.get("cloud_init_base64"):
        spec["userData"] = cfg["cloud_init_base64"]

    return api.post("Instance", "instances", vm, spec, labels)


def wait_ready(api, names, timeout=900):
    """Poll until every instance reports status.ready. Returns the stragglers."""
    pending, deadline = list(names), time.time() + timeout
    while pending and time.time() < deadline:
        still = []
        for n in pending:
            try:
                if (api.get(f"/workspaces/{api.ws}/instances/{n}").get("status") or {}).get("ready"):
                    print(f"  ready: {n}")
                    continue
            except APIError as e:
                print(f"  poll failed: {e.args[0].splitlines()[0]}")
            still.append(n)
        pending = still
        if pending:
            print(f"  waiting on {len(pending)}: {', '.join(pending[:5])}"
                  f"{'...' if len(pending) > 5 else ''}")
            time.sleep(10)
    return pending


def teardown(api, cfg):
    """Instance, then its link, then its external IP -- reverse of create."""
    failed = []
    for vm in vm_names(cfg):
        for plural, res in (("instances", vm), ("links", f"{vm}-nic0"),
                            ("external-ips", f"{vm}-eip")):
            try:
                api.delete(plural, res)
                print(f"deleted {plural}/{res}")
            except APIError as e:
                print(f"skip {plural}/{res}: {e.args[0].splitlines()[0]}")
                failed.append(f"{plural}/{res}")
    return failed


def until(check, timeout, every=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(every)
    return False


def release_ip(api, vms):
    """Detach each VM's external IP from its link, then delete the IP.

    The VM and its link are left running on the private network. The IP is read
    from the live link, not from the -eip naming, so hand-made VMs work too.
    Nothing changes until the plan is confirmed.
    """
    ws, plan, failed = api.ws, [], []
    for vm in vms:
        try:
            inst = api.get(f"/workspaces/{ws}/instances/{vm}")
            links = [api.get(f"/workspaces/{ws}/links/{i['link']}")
                     for i in inst["spec"].get("interfaces") or []]
        except APIError as e:
            print(f"skip {vm}: {e.args[0].splitlines()[0]}")
            failed.append(vm)
            continue
        for link in links:
            ref = (link["spec"].get("externalIPRef") or {}).get("name")
            if not ref:
                continue
            pub = (link["status"].get("externalIP") or {}).get("ip", "?")
            print(f"  {vm}: {link['metadata']['name']} private={link['spec'].get('ip', '?')} "
                  f"public={pub} ip-resource={ref}")
            plan.append((vm, link, ref))
        if not any(p[0] == vm for p in plan):
            print(f"  {vm}: no external IP, nothing to do")
    if not plan:
        return failed
    if api.dry_run:
        print("dry run: nothing changed")
        return failed
    try:
        answer = input(f"type 'DELETE {len(plan)}' to detach and delete these {len(plan)} IPs: ")
    except EOFError:
        answer = ""
    if answer.strip() != f"DELETE {len(plan)}":
        raise SystemExit("aborted, nothing changed")

    for vm, link, ref in plan:
        name = link["metadata"]["name"]
        try:
            link["spec"]["externalIPRef"] = None
            api.put("links", link)
            # The API does not detach on delete; make sure it is unbound first.
            if not until(lambda: not (api.get(f"/workspaces/{ws}/links/{name}")["status"]
                                      .get("externalIP") or {}).get("ip"), 120):
                raise APIError(f"{name}: external IP still bound after 120s, not deleted")
            print(f"detached {ref} from {vm}")
            api.delete("external-ips", ref)
            print(f"deleted external-ips/{ref}")
        except APIError as e:
            print(f"FAILED {vm}: {e.args[0].splitlines()[0]}")
            failed.append(f"{vm}/{ref}")
    return failed


def create_group(api, cfg, names, skip_nics=False, disk_api=None, disks=None):
    """-> (created names, failed names). Errors are per VM, never fatal."""
    itype = instance_type(cfg["type"])
    print(f"{len(names)} x {itype} / {cfg['image']}: {names[0]} .. {names[-1]}")
    made, failed = [], []
    for vm in names:
        try:
            claims = (disks or {}).get(vm, {})
            for name, body in claims.items():
                if body is None and not disk_api.dry_run:
                    claim = disk_api.get(pvc(disk_api.ns, name))
                    if claim["metadata"].get("deletionTimestamp"):
                        raise APIError(f"existing disk {name} is being deleted")
                    if attachments(disk_api, disk_api.ns, name):
                        raise APIError(f"existing disk {name} is already attached")
            for body in claims.values():
                if body is not None:
                    disk_api.post(pvcs(disk_api.ns), body)
            made.append(build(api, cfg, vm, itype, skip_nics, claims))
        except APIError as e:
            print(f"  FAILED {vm}: {e.args[0]}")
            failed.append(vm)
    print(f"  created {len(made)}/{len(names)}")
    return made, failed


# --- network disks (v1 compute API) -----------------------------------------

def gib(text):
    """`20Gi`, `1Ti`, `512Mi`, or a bare number (GiB) -> GiB float."""
    match = re.fullmatch(r"\s*([0-9.]+)\s*([KMGTPE])(?:i|b)?\s*", str(text), re.I)
    if match:
        return float(match.group(1)) * {
            "K": 1 / 1024 ** 2, "M": 1 / 1024, "G": 1,
            "T": 1024, "P": 1024 ** 2, "E": 1024 ** 3}[match.group(2).upper()]
    return float(text)


def size_gi(text):
    """Normalise to `<int>Gi`; reject zero, negative, or fractional GiB."""
    value = gib(text)
    if value <= 0 or value != int(value):
        raise SystemExit(f"bad size {text!r}; use whole GiB like 20Gi")
    return f"{int(value)}Gi"


def pvcs(ns):
    return f"{CORE_V1}/namespaces/{ns}/persistentvolumeclaims"


def pvc(ns, name):
    return f"{pvcs(ns)}/{name}"


def instances(ns):
    return f"{CRD_V1}/namespaces/{ns}/instances"


def instance(ns, name):
    return f"{instances(ns)}/{name}"


class DiskAPI:
    def __init__(self, token, namespace, dry_run=False):
        self.token, self.ns, self.dry_run = token, namespace, dry_run

    def _call(self, method, path, body=None, patch=False):
        url = f"{COMPUTE_V1}/{path}"
        if self.dry_run and method != "GET":
            print(f"# {method} {url}")
            if body is not None:
                print(json.dumps(body, indent=2))
            return None
        request = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                     "Content-Type": "application/json-patch+json" if patch else "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
                return json.loads(raw or b"null")
        except urllib.error.HTTPError as e:
            raise APIError(f"{method} {url} -> {e.code}\n"
                           f"{e.read().decode(errors='replace')[:600]}", e.code) from None

    def get(self, path):
        return self._call("GET", path)

    def post(self, path, body):
        return self._call("POST", path, body)

    def patch(self, path, body):
        return self._call("PATCH", path, body, patch=True)

    def delete(self, path, body=None):
        return self._call("DELETE", path, body)


def check_tier(api, tier):
    if tier in EXCLUDED_STORAGE_TIERS:
        raise SystemExit(f"unsupported storage tier {tier!r}")
    try:
        items = (api.get(f"{CRD_V1}/storagetiers") or {}).get("items", [])
        names = [item["metadata"]["name"] for item in items
                 if item["metadata"]["name"] not in EXCLUDED_STORAGE_TIERS]
    except APIError as e:
        print(f"warn: cannot list storage tiers ({e.args[0].splitlines()[0]}); skipping check")
        return
    if tier not in names:
        raise SystemExit(f"unknown tier {tier!r}; available: {', '.join(names)}")


def claim_index(volume_owner, claim):
    for index, volume in enumerate((volume_owner.get("spec") or {}).get("volumes") or []):
        if (volume.get("persistentVolumeClaim") or {}).get("claimName") == claim:
            return index
    return None


def attachments(api, ns, claim):
    found = []
    for node in (api.get(instances(ns)) or {}).get("items", []):
        index = claim_index(node, claim)
        if index is not None:
            found.append((node["metadata"]["name"], index))
    return found


def detach_at(api, ns, vm, index, claim):
    """Remove the volume only if the claim at that index is still the expected one."""
    api.patch(instance(ns, vm), [
        {"op": "test",
         "path": f"/spec/volumes/{index}/persistentVolumeClaim/claimName",
         "value": claim},
        {"op": "remove", "path": f"/spec/volumes/{index}"},
    ])


def confirm(prompt, expected, yes):
    if yes:
        return
    try:
        answer = input(f"{prompt} (type '{expected}' to continue): ")
    except EOFError:
        answer = ""
    if answer.strip() != expected:
        raise SystemExit("aborted, nothing changed")


def require_resource_version(obj, what):
    """Return metadata.resourceVersion, or fail closed before sending a write."""
    rv = ((obj or {}).get("metadata") or {}).get("resourceVersion")
    if not rv:
        raise APIError(f"{what} has no resourceVersion; cannot guard the write", 0)
    return rv


def disk_list(api, ns, as_json):
    claims = (api.get(pvcs(ns)) or {}).get("items", [])
    nodes = (api.get(instances(ns)) or {}).get("items", [])
    attached, rows = {}, []
    for node in nodes:
        vm = node["metadata"]["name"]
        for volume in (node.get("status") or {}).get("attachedVolumes") or []:
            if volume.get("volumeType") == "localdisk":
                rows.append({"name": volume.get("name") or "local", "tier": "local",
                             "gib": gib(volume.get("Size") or 0), "state": "attached",
                             "holder": vm, "kind": "local"})
            else:
                attached[volume.get("name")] = vm
    for claim in claims:
        meta = claim["metadata"]
        name = meta["name"]
        tier = (meta.get("annotations") or {}).get(TIER_KEY, "?")
        request = (((claim.get("spec") or {}).get("resources") or {})
                   .get("requests") or {}).get("storage")
        capacity = ((claim.get("status") or {}).get("capacity") or {}).get("storage") or request or 0
        rows.append({"name": name, "tier": tier, "gib": gib(capacity),
                     "state": "attached" if name in attached else "unattached",
                     "holder": attached.get(name, ""), "kind": "pvc"})
    rows.sort(key=lambda row: (row["state"] != "attached", row["name"]))
    if as_json:
        json.dump(rows, sys.stdout, indent=1)
        print()
        return
    print(f"{'NAME':<42}{'TIER':<10}{'GiB':>7}  {'STATE':<11} HOLDER")
    for row in rows:
        print(f"{row['name']:<42}{row['tier']:<10}{row['gib']:>7.0f}  "
              f"{row['state']:<11} {row['holder']}")
    network = [row for row in rows if row["kind"] == "pvc"]
    print(f"\n{len(rows)} disks: {len(network)} pvcs, {len(rows) - len(network)} local; "
          f"{sum(row['state'] == 'attached' for row in rows)} attached; "
          f"{sum(row['gib'] for row in rows):.0f} GiB")


def disk_body(name, size, tier):
    return {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": name,
                         "annotations": {TIER_KEY: tier,
                                         "pvc.engine.sotoon.ir/source-type": "blank"}},
            "spec": {"resources": {"requests": {"storage": size}},
                     "volumeMode": "Block", "storageClassName": "general-purpose",
                     "accessModes": ["ReadWriteOnce"]}}


def inventory_disks(path, workspace, token, groups, dry_run):
    plans, seen, tiers = {}, set(), set()
    for group, cfg in groups:
        disks = cfg.get("disks", {})
        if not isinstance(disks, dict):
            raise SystemExit(f"{group}: disks must be a mapping")
        if not disks:
            continue
        plans[group] = {}
        for vm in vm_names(cfg):
            claims = {}
            for key, disk in disks.items():
                if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", key):
                    raise SystemExit(f"{group}: invalid disk key {key!r}")
                if not isinstance(disk, dict):
                    raise SystemExit(f"{group}.{key}: expected existing or size and optional tier")
                reuse = "existing" in disk
                if reuse and set(disk) != {"existing"}:
                    raise SystemExit(f"{group}.{key}: existing cannot be combined with size or tier")
                name = disk["existing"] if reuse else f"{vm}-{key}"
                if not isinstance(name, str) or len(name) > 253 or not re.fullmatch(
                    r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*", name
                ):
                    raise SystemExit(f"{group}: invalid disk name {name!r}")
                if name in seen:
                    raise SystemExit(f"duplicate inventory disk {name}")
                seen.add(name)
                if reuse:
                    claims[name] = None
                    continue
                if set(disk) - {"size", "tier"} or "size" not in disk:
                    raise SystemExit(f"{group}.{key}: expected size and optional tier")
                try:
                    size = size_gi(disk["size"])
                except (ValueError, OverflowError, TypeError, SystemExit):
                    raise SystemExit(f"{group}.{key}: use a positive whole GiB size") from None
                tier = disk.get("tier", "premium")
                if not isinstance(tier, str) or not tier or tier in EXCLUDED_STORAGE_TIERS:
                    raise SystemExit(f"{group}.{key}: invalid disk tier {tier!r}")
                claims[name] = disk_body(name, size, tier)
                tiers.add(tier)
            plans[group][vm] = claims
    if not plans:
        return None, plans
    workspace_name = yaml.safe_load(path.read_text()).get("workspace_name")
    if not isinstance(workspace_name, str) or not workspace_name:
        raise SystemExit("inventory disks require workspace_name")
    api = DiskAPI(token, f"{workspace_name}-{str(workspace).replace('-', '')}", dry_run)
    if not dry_run:
        for tier in sorted(tiers):
            check_tier(api, tier)
    return api, plans


def disk_create(api, ns, name, size, tier, attach_to, inventory, globals_):
    check_tier(api, tier)
    size = size_gi(size)
    if attach_to:
        vm = api.get(instance(ns, attach_to))  # fail before creating anything
        require_resource_version(vm, f"instance {attach_to}")
    api.post(pvcs(ns), disk_body(name, size, tier))
    if not api.dry_run:
        print(f"created {name} ({tier}, {size})")
    if attach_to:
        try:
            disk_attach(api, ns, name, attach_to)
        except APIError as e:
            print(f"ERROR: PVC {name} exists, but attaching it to {attach_to} failed: "
                  f"{e.args[0].splitlines()[0]}")
            parts = [sys.argv[0]]
            if globals_.get("disk"):
                parts.append("--disk")
            for key in ("workspace", "workspace_name"):
                value = globals_.get(key)
                if value:
                    parts += ["--" + key.replace("_", "-"), value]
            parts += [str(inventory), "disk", "attach", name, "--to", attach_to]
            print("resume with: " + " ".join(shlex.quote(str(p)) for p in parts))
            return 1
    return 0


def disk_attach(api, ns, name, vm):
    node = api.get(instance(ns, vm))
    volumes = (node.get("spec") or {}).get("volumes")
    if any((v.get("persistentVolumeClaim") or {}).get("claimName") == name
           for v in (volumes or [])):
        print(f"{name} already attached to {vm}")
        return
    value = {"persistentVolumeClaim": {"claimName": name}}
    spec = node.get("spec") or {}
    if isinstance(volumes, list):
        # append, so existing volumes (and concurrent appends) are kept
        ops = [{"op": "add", "path": "/spec/volumes/-", "value": value}]
        where = "append"
    elif "volumes" in spec:  # present but null: only replace if still null
        ops = [{"op": "test", "path": "/spec/volumes", "value": None},
               {"op": "add", "path": "/spec/volumes", "value": [value]}]
        where = "/spec/volumes"
    else:  # absent: create the list
        ops = [{"op": "add", "path": "/spec/volumes", "value": [value]}]
        where = "/spec/volumes"
    rv = require_resource_version(node, f"instance {vm}")
    ops.insert(0, {"op": "test", "path": "/metadata/resourceVersion", "value": rv})
    api.patch(instance(ns, vm), ops)
    print(f"{'would attach' if api.dry_run else 'attached'} {name} to {vm} ({where})")


def disk_detach(api, ns, name, vm, yes):
    if vm:
        index = claim_index(api.get(instance(ns, vm)), name)
        if index is None:
            raise SystemExit(f"{name} is not attached to {vm}")
        targets = [(vm, index)]
    else:
        targets = attachments(api, ns, name)
    if not targets:
        print(f"{name} is not attached to any instance")
        return
    for host, index in targets:
        print(f"  {name} -> {host} (volumes[{index}])")
    if api.dry_run:
        for host, index in targets:
            detach_at(api, ns, host, index, name)
        print("dry run: nothing changed")
        return
    confirm(f"detach {name}", f"DETACH {name}", yes)
    for host, index in targets:
        try:
            detach_at(api, ns, host, index, name)
        except APIError as e:
            raise SystemExit(f"detach conflict on {host} (volumes[{index}]): "
                             f"{e.args[0].splitlines()[0]}\n"
                             f"{name} is still attached to {host}; nothing else changed")
        print(f"detached {name} from {host}")


def disk_delete(api, ns, name, yes):
    claim = api.get(pvc(ns, name))  # raises if it is not a PVC (e.g. a local disk)
    uid = claim["metadata"].get("uid")
    tier = (claim["metadata"].get("annotations") or {}).get(TIER_KEY, "?")
    if not uid:
        raise SystemExit(f"refusing to delete {name}: no uid to guard against "
                         "deleting a same-name replacement")
    targets = attachments(api, ns, name)
    precondition = {"apiVersion": "v1", "kind": "DeleteOptions",
                    "preconditions": {"uid": uid}}
    print(f"  {name} ({tier}) uid={uid}")
    for host, index in targets:
        print(f"    attached to {host} (volumes[{index}]) -> will detach")
    if api.dry_run:
        for host, index in targets:
            detach_at(api, ns, host, index, name)
        api.delete(pvc(ns, name), precondition)
        print("dry run: nothing changed")
        return
    confirm(f"delete {name}", f"DELETE {name}", yes)
    fresh = api.get(pvc(ns, name))
    if fresh["metadata"].get("uid") != uid:
        raise SystemExit(f"{name} changed since confirmation "
                         f"(uid {uid} -> {fresh['metadata'].get('uid')}); "
                         "not detaching or deleting")
    for host, index in targets:
        try:
            detach_at(api, ns, host, index, name)
        except APIError as e:
            raise SystemExit(f"detach conflict on {host} (volumes[{index}]): "
                             f"{e.args[0].splitlines()[0]}\n{name} was not deleted")
        print(f"  detached from {host}")
    api.delete(pvc(ns, name), precondition)
    print(f"deleted {name}")


def disk_resize(api, ns, name, size, yes):
    claim = api.get(pvc(ns, name))
    old = gib(((claim.get("spec") or {}).get("resources") or {})
              .get("requests", {}).get("storage") or 0)
    new = size_gi(size)
    if gib(new) <= old:
        raise SystemExit(f"grow only: {name} is {old:.0f}Gi, refusing {new}")
    rv = require_resource_version(claim, f"PVC {name}")
    ops = [{"op": "test", "path": "/metadata/resourceVersion", "value": rv},
           {"op": "replace", "path": "/spec/resources/requests/storage", "value": new}]
    if api.dry_run:
        api.patch(pvc(ns, name), ops)
        print("dry run: nothing changed")
        return
    confirm(f"resize {name} {old:.0f}Gi -> {new}", f"RESIZE {name}", yes)
    api.patch(pvc(ns, name), ops)
    print(f"resized {name} -> {new}")


def disk_retier(api, ns, name, tier, yes):
    check_tier(api, tier)
    claim = api.get(pvc(ns, name))
    annotations = claim["metadata"].get("annotations")
    old = (annotations or {}).get(TIER_KEY, "?")
    if old == tier:
        print(f"{name} is already {tier}")
        return
    meta = claim["metadata"]
    if isinstance(annotations, dict):
        # add replaces this member if present and keeps every other annotation
        ops = [{"op": "add", "path": TIER_POINTER, "value": tier}]
    elif "annotations" in meta:  # present but null: only replace if still null
        ops = [{"op": "test", "path": "/metadata/annotations", "value": None},
               {"op": "add", "path": "/metadata/annotations",
                "value": {TIER_KEY: tier}}]
    else:
        # annotations absent: create the map; the resourceVersion test below
        # fails if another writer changed the object since our GET.
        ops = [{"op": "add", "path": "/metadata/annotations",
                "value": {TIER_KEY: tier}}]
    rv = require_resource_version(claim, f"PVC {name}")
    ops.insert(0, {"op": "test", "path": "/metadata/resourceVersion", "value": rv})
    if api.dry_run:
        api.patch(pvc(ns, name), ops)
        print("dry run: nothing changed")
        return
    confirm(f"retier {name} {old} -> {tier}", f"RETIER {name}", yes)
    api.patch(pvc(ns, name), ops)
    print(f"retiered {name} {old} -> {tier}")


def split_globals(argv):
    """Pull --dry-run/--workspace/--workspace-name out so they can sit anywhere."""
    globals_, rest, index = {}, [], 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--dry-run", "-n"):
            globals_["dry_run"] = True
        elif arg in ("--disk", "--vm"):
            globals_[arg.lstrip("-")] = True
        elif arg in ("--workspace", "--workspace-name"):
            value = argv[index + 1] if index + 1 < len(argv) else None
            if value is None or value.startswith("-"):
                raise SystemExit(f"{arg} needs a value (got {value!r})")
            index += 1
            globals_[arg.lstrip("-").replace("-", "_")] = value
        elif arg.startswith("--workspace=") or arg.startswith("--workspace-name="):
            key, value = arg.split("=", 1)
            if not value or value.startswith("-"):
                raise SystemExit(f"{key} needs a value")
            globals_[key.lstrip("-").replace("-", "_")] = value
        else:
            rest.append(arg)
        index += 1
    return globals_, rest


def disk_main(path, argv, globals_):
    parser = argparse.ArgumentParser(prog=f"{path.name} disk",
                                     description="Manage Sotoon network disks (v1 PVCs).")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list", help="list disks (PVCs + local VM disks)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("create", help="create a blank disk, optionally attach it")
    p.add_argument("name")
    p.add_argument("--size", required=True, help="e.g. 20Gi")
    p.add_argument("--tier", default="premium")
    p.add_argument("--attach", metavar="VM")

    p = sub.add_parser("attach", help="attach an existing disk to a VM")
    p.add_argument("name")
    p.add_argument("--to", required=True, metavar="VM")

    p = sub.add_parser("detach", help="detach a disk from its VM")
    p.add_argument("name")
    p.add_argument("--from", dest="vm", metavar="VM")
    p.add_argument("--yes", action="store_true")

    p = sub.add_parser("delete", help="detach then delete a disk")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")

    p = sub.add_parser("resize", help="grow a disk (grow only)")
    p.add_argument("name")
    p.add_argument("--size", required=True)
    p.add_argument("--yes", action="store_true")

    p = sub.add_parser("retier", help="change a disk's storage tier")
    p.add_argument("name")
    p.add_argument("--tier", required=True)
    p.add_argument("--yes", action="store_true")

    args = parser.parse_args(argv)

    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise SystemExit(f"{path}: {e}")
    workspace = globals_.get("workspace") or doc.get("workspace")
    workspace_name = globals_.get("workspace_name") or doc.get("workspace_name")
    token = doc.get("token")
    missing = [key for key, value in (("workspace", workspace),
                                      ("workspace_name", workspace_name),
                                      ("token", token)) if not value]
    if missing:
        raise SystemExit(f"{path}: disk commands need {', '.join(missing)} "
                         "(workspace_name builds <workspace_name>-<workspace>; see README)")
    ns = f"{workspace_name}-{str(workspace).replace('-', '')}"
    api = DiskAPI(token, ns, globals_.get("dry_run", False))
    try:
        if args.command == "list":
            disk_list(api, ns, args.json)
        elif args.command == "create":
            return disk_create(api, ns, args.name, args.size, args.tier,
                               args.attach, path, globals_)
        elif args.command == "attach":
            disk_attach(api, ns, args.name, args.to)
        elif args.command == "detach":
            disk_detach(api, ns, args.name, args.vm, args.yes)
        elif args.command == "delete":
            disk_delete(api, ns, args.name, args.yes)
        elif args.command == "resize":
            disk_resize(api, ns, args.name, args.size, args.yes)
        elif args.command == "retier":
            disk_retier(api, ns, args.name, args.tier, args.yes)
    except APIError as e:
        print(f"ERROR: {e.args[0]}")
        return 1
    return 0


def main():
    argv = sys.argv[1:]
    globals_, rest = split_globals(argv)
    if globals_.get("disk") and globals_.get("vm"):
        raise SystemExit("--disk and --vm don't mix")

    disk_candidate = (len(rest) >= 3 and not rest[0].startswith("-")
                      and rest[1] == "disk"
                      and (rest[2] in DISK_ACTIONS or rest[2] in ("-h", "--help")))
    if disk_candidate:
        inventory = pathlib.Path(rest[0])
        try:
            groups = (yaml.safe_load(inventory.read_text()) or {}).get("groups") or {}
        except (OSError, yaml.YAMLError):
            groups = {}
        ambiguous = "disk" in groups and rest[2] not in ("-h", "--help")
        if globals_.get("vm"):
            pass  # explicit VM selection falls through to the VM path
        elif globals_.get("disk") or not ambiguous:
            return disk_main(inventory, rest[2:], globals_)
        else:
            raise SystemExit(
                f"ambiguous: the inventory has a VM group named 'disk' and "
                f"'{rest[2]}' is also a disk command. Use --disk to manage disks, "
                "or --vm to run the VM groups.")
    elif globals_.get("disk"):
        raise SystemExit("--disk needs: <inventory> disk <action> ...")

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inventory", type=pathlib.Path)
    ap.add_argument("groups", nargs="*", help="limit the run to these groups")
    ap.add_argument("--dry-run", action="store_true", help="print request bodies, send nothing")
    ap.add_argument("--delete", action="store_true", help="tear the VMs and their networks down")
    ap.add_argument("--release-ip", nargs="*", metavar="VM",
                    help="detach and delete the external IPs of these VMs and/or the named "
                         "groups' VMs; the VMs stay")
    ap.add_argument("--no-wait", action="store_true")
    ap.add_argument("--skip-nics", action="store_true",
                    help="reuse existing <vm>-nic0 links; do not create NICs or external IPs")
    ap.add_argument("--vm", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.skip_nics and (args.delete or args.release_ip is not None):
        raise SystemExit("--skip-nics only applies to VM creation")

    if args.release_ip is not None:
        if args.delete:
            raise SystemExit("--release-ip and --delete don't mix")
        if not (args.groups or args.release_ip):
            raise SystemExit("--release-ip needs group or VM names; refusing to touch the whole inventory")
        doc = yaml.safe_load(args.inventory.read_text())
        # A group name after the flag means the group, so word order doesn't matter.
        names = [n for n in args.release_ip if n in (doc.get("groups") or {})]
        vms = [n for n in args.release_ip if n not in names]
        wanted = args.groups + names
        workspace, token, groups = load_inventory(args.inventory, wanted)
        by_region = {(doc.get("vars") or {}).get("region", "thr1"): vms}
        for _, cfg in groups if wanted else ():
            by_region.setdefault(cfg.get("region", "thr1"), []).extend(vm_names(cfg))
        failed = []
        for reg, vms in by_region.items():
            if vms:
                failed += release_ip(API(token, workspace, reg, args.dry_run), vms)
        if failed:
            print(f"PROBLEMS with {len(failed)}: {', '.join(failed)}")
        return 1 if failed else 0
    if args.delete and not args.groups:
        raise SystemExit("--delete needs group names; refusing to tear down the whole inventory")

    workspace, token, groups = load_inventory(args.inventory, args.groups)

    disk_api, disks = (None, {}) if args.delete else inventory_disks(
        args.inventory, workspace, token, groups, args.dry_run)

    failed, waiting, wants_secret = [], [], False
    for name, cfg in groups:
        api = API(token, workspace, cfg.get("region", "thr1"), args.dry_run)
        print(f"[{name}]")
        if args.delete:
            failed += teardown(api, cfg)
            continue
        made, bad = create_group(api, cfg, vm_names(cfg), args.skip_nics, disk_api, disks.get(name))
        failed += bad
        wants_secret |= bool(cfg.get("user")) and bool(made)
        if made:
            waiting.append((api, made))

    if not (args.dry_run or args.no_wait):
        for api, made in waiting:
            if stuck := wait_ready(api, made):
                print(f"not ready in time: {', '.join(stuck)}")
                failed += stuck
    if wants_secret and not args.dry_run:
        print("OS passwords: GET /workspaces/<ws>/secrets/<vm>-login (base64)")
    if failed:
        print(f"PROBLEMS with {len(failed)}: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
