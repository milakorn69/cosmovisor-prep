#!/usr/bin/env python3
"""cosmovisor-prep: put the binary for the next Cosmos SDK upgrade in place before the height.

Reads the scheduled upgrade plan from a node's REST API, downloads the binary listed in the
plan (or a URL you pass), verifies its checksum, inspects the ELF file without running it
(static or dynamic, needed libraries, Go and wasmvm versions) and copies it to
$DAEMON_HOME/cosmovisor/upgrades/<plan>/bin/<daemon>.

Standard library only. The downloaded binary is never executed.
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import struct
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zipfile

USER_AGENT = "cosmovisor-prep/1.0 (+https://github.com/milakorn69)"
LIB_DIRS = ["/usr/local/lib", "/usr/lib", "/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu", "/lib", "/lib64"]
ELF_MACHINES = {62: "amd64", 183: "arm64"}


class PrepError(Exception):
    pass


# ---------- chain ----------

def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_json(url):
    return json.loads(fetch(url))


def current_plan(rest):
    """The scheduled x/upgrade plan, or None."""
    return fetch_json(rest.rstrip("/") + "/cosmos/upgrade/v1beta1/current_plan").get("plan")


def eta(rest, height, sample=1000):
    """(current height, seconds per block, expected datetime of `height`)."""
    base = rest.rstrip("/") + "/cosmos/base/tendermint/v1beta1/blocks/"
    latest = fetch_json(base + "latest")["block"]["header"]
    h = int(latest["height"])
    old = fetch_json(base + str(max(1, h - sample)))["block"]["header"]
    t_new, t_old = block_time(latest), block_time(old)
    bt = (t_new - t_old).total_seconds() / max(1, h - int(old["height"]))
    return h, bt, t_new + dt.timedelta(seconds=bt * (height - h))


def block_time(header):
    return dt.datetime.fromisoformat(header["time"][:19]).replace(tzinfo=dt.timezone.utc)


def plan_binaries(info):
    """The `binaries` map from a plan's info field: inline JSON or a URL to a JSON file."""
    info = (info or "").strip()
    if not info:
        return {}
    if info.startswith(("http://", "https://")):
        info = fetch(info).decode()
    try:
        data = json.loads(info)
    except ValueError:
        return {}
    return data.get("binaries", {}) if isinstance(data, dict) else {}


def pick_url(binaries, platform):
    for key in (platform, "any"):
        if binaries.get(key):
            return binaries[key]
    raise PrepError("the plan has no binary for %s (has: %s)" % (platform, ", ".join(binaries) or "none"))


def split_checksum(url):
    """go-getter style URL '...?checksum=sha256:<hex>' -> (clean url, algo, hex) ."""
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    algo = digest = None
    rest = []
    for k, v in query:
        if k == "checksum" and ":" in v:
            algo, digest = v.split(":", 1)
            algo, digest = algo.lower(), digest.lower()
        else:
            rest.append((k, v))
    clean = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(rest)))
    return clean, algo, digest


# ---------- download ----------

def download(url, dest, algo):
    """Stream `url` to `dest`; returns the hex digest with `algo`."""
    h = hashlib.new(algo)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, shown = 0, -1
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if sys.stderr.isatty() and total and done * 10 // total != shown:
                shown = done * 10 // total
                sys.stderr.write("\r  downloading %d%%" % (shown * 10))
        if sys.stderr.isatty() and total:
            sys.stderr.write("\r" + " " * 20 + "\r")
    return h.hexdigest()


def extract_binary(path, url, name):
    """Bytes of the daemon binary. Archives are read in memory, nothing is unpacked to disk."""
    low = urllib.parse.urlsplit(url).path.lower()
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            members = [(m.filename, m) for m in z.infolist() if not m.is_dir()]
            chosen = choose_member([n for n, _ in members], name, lambda n: z.read(n)[:4] == b"\x7fELF")
            return chosen, z.read(chosen)
    if low.endswith((".tar.gz", ".tgz", ".tar", ".tar.xz", ".tar.bz2")) or tarfile.is_tarfile(path):
        with tarfile.open(path) as t:
            files = {m.name: m for m in t.getmembers() if m.isfile()}
            chosen = choose_member(list(files), name, lambda n: t.extractfile(files[n]).read(4) == b"\x7fELF")
            return chosen, t.extractfile(files[chosen]).read()
    with open(path, "rb") as f:
        return os.path.basename(low), f.read()


def choose_member(names, name, is_elf):
    """Prefer bin/<name>, then any <name>, then <name>-<something>, then the only ELF file."""
    def base(n):
        return n.rsplit("/", 1)[-1]

    for test in (lambda n: n.endswith("bin/" + name), lambda n: base(n) == name,
                 lambda n: base(n).startswith(name + "-") or base(n).startswith(name + "_")):
        hits = [n for n in names if test(n)]
        if len(hits) == 1:
            return hits[0]
    elves = [n for n in names if is_elf(n)]
    if len(elves) == 1:
        return elves[0]
    raise PrepError("cannot tell which file in the archive is %s: %s" % (name, ", ".join(names[:10])))


# ---------- ELF inspection (no execution) ----------

def elf_info(data):
    """Architecture, static/dynamic, DT_NEEDED libraries and Go build info of an ELF file."""
    if data[:4] != b"\x7fELF":
        raise PrepError("not an ELF file")
    is64, little = data[4] == 2, data[5] == 1
    end = "<" if little else ">"
    if is64:
        e_machine, = struct.unpack_from(end + "H", data, 18)
        phoff, shoff = struct.unpack_from(end + "QQ", data, 32)
        phentsize, phnum, shentsize, shnum, shstrndx = struct.unpack_from(end + "HHHHH", data, 54)
    else:
        e_machine, = struct.unpack_from(end + "H", data, 18)
        phoff, shoff = struct.unpack_from(end + "II", data, 28)
        phentsize, phnum, shentsize, shnum, shstrndx = struct.unpack_from(end + "HHHHH", data, 42)

    interp = None
    for i in range(phnum):
        off = phoff + i * phentsize
        p_type, = struct.unpack_from(end + "I", data, off)
        if p_type == 3:  # PT_INTERP
            p_offset, p_filesz = (struct.unpack_from(end + "Q", data, off + 8)[0], struct.unpack_from(end + "Q", data, off + 32)[0]) if is64 \
                else (struct.unpack_from(end + "I", data, off + 4)[0], struct.unpack_from(end + "I", data, off + 16)[0])
            interp = data[p_offset:p_offset + p_filesz].rstrip(b"\0").decode(errors="replace")

    sections = {}
    if shoff and shnum:
        raw = []
        for i in range(shnum):
            off = shoff + i * shentsize
            if is64:
                sh_name, sh_type, _, _, sh_offset, sh_size, sh_link = struct.unpack_from(end + "IIQQQQI", data, off)
            else:
                sh_name, sh_type, _, _, sh_offset, sh_size, sh_link = struct.unpack_from(end + "IIIIIII", data, off)
            raw.append((sh_name, sh_type, sh_offset, sh_size, sh_link))
        strtab = raw[shstrndx] if shstrndx < len(raw) else None
        for sh_name, sh_type, sh_offset, sh_size, sh_link in raw:
            nm = ""
            if strtab:
                s = data[strtab[2] + sh_name:strtab[2] + strtab[3]]
                nm = s[:s.find(b"\0")].decode(errors="replace")
            sections[nm] = (sh_type, sh_offset, sh_size, sh_link)

    needed = []
    if ".dynamic" in sections and ".dynstr" in sections:
        _, doff, dsize, _ = sections[".dynamic"]
        _, soff, ssize, _ = sections[".dynstr"]
        step = 16 if is64 else 8
        for off in range(doff, doff + dsize, step):
            tag, val = struct.unpack_from(end + ("qQ" if is64 else "iI"), data, off)
            if tag == 0:
                break
            if tag == 1:  # DT_NEEDED
                s = data[soff + val:soff + ssize]
                needed.append(s[:s.find(b"\0")].decode(errors="replace"))

    return {
        "arch": ELF_MACHINES.get(e_machine, "machine %d" % e_machine),
        # static-pie binaries (e.g. gaiad) keep a .dynamic section for relocations but have no interpreter or DT_NEEDED
        "static": interp is None and not needed,
        "interp": interp,
        "needed": needed,
        "go": go_buildinfo(data, sections.get(".go.buildinfo")),
    }


def _uvarint(b, i):
    x = s = 0
    while True:
        c = b[i]
        i += 1
        x |= (c & 0x7F) << s
        if c < 0x80:
            return x, i
        s += 7


def go_buildinfo(data, section=None):
    """Go version and module list (`go version -m` style) from the .go.buildinfo blob, Go >= 1.18."""
    magic = b"\xff Go buildinf:"
    start = section[1] if section else data.find(magic)
    if start < 0 or data[start:start + len(magic)] != magic:
        return None
    flags = data[start + 15]
    if not flags & 2:  # pre-1.18 pointer format: not supported
        return {"version": "unknown (built before Go 1.18)", "deps": {}}
    i = start + 32
    n, i = _uvarint(data, i)
    version = data[i:i + n].decode(errors="replace")
    i += n
    n, i = _uvarint(data, i)
    mod = data[i:i + n]
    if len(mod) >= 33 and mod[-17:-16] == b"\n":  # strip the 16-byte sentinels around modinfo
        mod = mod[16:-16]
    main, deps = None, {}
    last = None
    for line in mod.decode(errors="replace").splitlines():
        f = line.split("\t")
        if f[0] == "mod" and len(f) > 2:
            main = (f[1], f[2])
        elif f[0] == "dep" and len(f) > 2:
            deps[f[1]] = {"version": f[2]}
            last = f[1]
        elif f[0] == "=>" and last and len(f) > 2:
            deps[last]["replace"] = "%s %s" % (f[1], f[2])
    return {"version": version, "main": main, "deps": deps}


def wasmvm_dep(go):
    for path, d in sorted((go or {}).get("deps", {}).items()):
        if re.fullmatch(r"github\.com/CosmWasm/wasmvm(/v\d+)?", path):
            return path, d
    return None


def installed_libwasmvm(lib):
    """(path, version) of an installed libwasmvm, version guessed from its embedded cosmwasm-vm crate path."""
    dirs = [d for d in os.environ.get("LD_LIBRARY_PATH", "").split(":") if d] + LIB_DIRS
    for d in dirs:
        p = os.path.join(d, lib)
        if os.path.isfile(p):
            with open(p, "rb") as f:
                m = re.search(rb"cosmwasm-vm-(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)/", f.read())
            return p, m.group(1).decode() if m else None
    return None, None


# ---------- install ----------

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def install(blob, target, force):
    """Write `blob` to `target` (mode 755). Returns a short status string."""
    new = hashlib.sha256(blob).hexdigest()
    if os.path.exists(target):
        old = sha256_file(target)
        if old == new:
            return "already in place (same sha256)"
        if not force:
            raise PrepError("%s exists with a different sha256 (%s…); use --force to replace it" % (target, old[:12]))
        bak = target + ".bak-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        os.replace(target, bak)
        status = "replaced, old file kept as " + bak
    else:
        status = "installed"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".cosmovisor-prep-")
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
    os.chmod(tmp, 0o755)
    os.replace(tmp, target)
    return status


# ---------- main ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 epilog="Example: cosmovisor_prep.py --rest http://localhost:1317 --home ~/.gaia --name gaiad --dry-run")
    ap.add_argument("--rest", help="REST (API) endpoint of a node, e.g. http://localhost:1317")
    ap.add_argument("--home", default=os.environ.get("DAEMON_HOME"), help="DAEMON_HOME (default: $DAEMON_HOME)")
    ap.add_argument("--name", default=os.environ.get("DAEMON_NAME"), help="DAEMON_NAME, the binary name (default: $DAEMON_NAME)")
    ap.add_argument("--plan", help="upgrade name, when there is no plan on chain yet or you want another one")
    ap.add_argument("--url", help="binary or archive URL instead of the one in the plan (e.g. a static build)")
    ap.add_argument("--sha256", help="expected sha256 of the downloaded file (overrides the plan's checksum)")
    ap.add_argument("--platform", default="linux/amd64", help="key in the plan's binaries map (default: linux/amd64)")
    ap.add_argument("--dry-run", action="store_true", help="download, verify and inspect, but do not write anything")
    ap.add_argument("--force", action="store_true", help="replace an existing different binary (the old one is kept as .bak-*)")
    ap.add_argument("--allow-unverified", action="store_true", help="install even when no checksum is known")
    a = ap.parse_args(argv)

    if not a.name:
        ap.error("--name (or DAEMON_NAME) is required")
    if not a.dry_run and not a.home:
        ap.error("--home (or DAEMON_HOME) is required unless --dry-run")
    if not a.rest and not (a.plan and a.url):
        ap.error("give --rest, or both --plan and --url")

    plan_name, url = a.plan, a.url
    if a.rest:
        plan = current_plan(a.rest)
        if not plan and not (a.plan and a.url):
            print("No upgrade scheduled on chain.")
            return 0
        if plan:
            height = int(plan["height"])
            h, bt, when = eta(a.rest, height)
            left = height - h
            print("Plan:     %s at height %d" % (plan["name"], height))
            print("Now:      height %d, %.2f s/block -> %s UTC, in ~%s" % (
                h, bt, when.strftime("%Y-%m-%d %H:%M"), "%.1f h" % (left * bt / 3600) if left > 0 else "already passed"))
            plan_name = plan_name or plan["name"]
            if not url:
                url = pick_url(plan_binaries(plan.get("info")), a.platform)
    url, algo, digest = split_checksum(url)
    if a.sha256:
        algo, digest = "sha256", a.sha256.lower()
    if not digest and not a.allow_unverified:
        raise PrepError("no checksum in the plan for this URL; pass --sha256 (from the release page) or --allow-unverified")
    if algo and algo not in hashlib.algorithms_available:
        raise PrepError("unsupported checksum type %s" % algo)
    print("Source:   %s" % url)

    with tempfile.TemporaryDirectory(prefix="cosmovisor-prep-") as tmp:
        path = os.path.join(tmp, "download")
        got = download(url, path, algo or "sha256")
        if digest:
            if got != digest:
                print("Checksum: MISMATCH %s expected %s, got %s" % (algo, digest, got))
                return 2
            print("Checksum: %s ok (%s…)" % (algo, digest[:16]))
        else:
            print("Checksum: NOT VERIFIED (sha256 of the download %s)" % got)
        member, blob = extract_binary(path, url, a.name)

    info = elf_info(blob)
    print("Binary:   %s, %d MB, sha256 %s" % (member, len(blob) // 1_000_000, hashlib.sha256(blob).hexdigest()))
    arch_ok = a.platform.endswith("/" + info["arch"]) or a.platform == "any"
    print("ELF:      %s%s, %s" % (info["arch"], "" if arch_ok else " (does NOT match %s)" % a.platform,
                                  "static" if info["static"] else "dynamic, needs " + (", ".join(info["needed"]) or "?")))
    go = info["go"]
    if go:
        main_mod = " %s %s" % go["main"] if go.get("main") else ""
        print("Go:       %s%s" % (go["version"], main_mod))
    problems = [] if arch_ok else ["wrong architecture"]
    wv = wasmvm_dep(go)
    if wv:
        path, d = wv
        print("wasmvm:   %s %s%s" % (path, d["version"], " => " + d["replace"] if d.get("replace") else ""))
    libs = [n for n in info["needed"] if n.startswith("libwasmvm")]
    for lib in libs:
        p, ver = installed_libwasmvm(lib)
        want = (wv[1].get("replace") or wv[1]["version"]).split()[-1].lstrip("v") if wv else None
        if not p:
            problems.append(lib + " not found")
            print("          %s is NOT installed on this machine" % lib)
        else:
            print("          installed %s: %s" % (p, ver or "version unknown"))
            if want and ver and ver != want:
                problems.append("libwasmvm %s installed, the binary is built with %s" % (ver, want))
                print("          MISMATCH: the binary expects %s; look for a static build or install that libwasmvm" % want)

    if not plan_name:
        raise PrepError("no upgrade name: pass --plan")
    safe = urllib.parse.quote(plan_name, safe="")
    target = os.path.join(os.path.expanduser(a.home or "$DAEMON_HOME"), "cosmovisor", "upgrades", safe, "bin", a.name)
    if a.dry_run:
        print("Target:   %s (dry run, nothing written)" % target)
    elif problems:
        print("Not installed: " + "; ".join(problems) + ". Fix it or pass --force after checking.")
        if not a.force:
            return 1
        print("Target:   %s: %s" % (target, install(blob, target, a.force)))
    else:
        print("Target:   %s: %s" % (target, install(blob, target, a.force)))
    return 1 if problems else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PrepError as e:
        print("Error: %s" % e, file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError) as e:
        print("Error: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        sys.exit(1)
