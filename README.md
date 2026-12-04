# cosmovisor-prep

[![ci](https://github.com/milakorn69/cosmovisor-prep/actions/workflows/ci.yml/badge.svg)](https://github.com/milakorn69/cosmovisor-prep/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Put the binary for the next Cosmos SDK upgrade in place before the upgrade height, and find
out early when it will not start.

One Python file, standard library only. Built and used by [MrsML](https://mrs-ml.website)
on the Cosmos chains we run (Cosmos Hub, Lava, Axelar and others).

## Why

Most nodes run cosmovisor with `DAEMON_ALLOW_DOWNLOAD_BINARIES=false`, which is the safe
default. Then someone has to put the new binary into `cosmovisor/upgrades/<plan>/bin/` before
the height. If nobody does, the node halts at the upgrade and cosmovisor restarts it in a loop.

Putting the file there is not the whole job. These are the failures we actually had:

- The binary was in place, but it was built against a newer `libwasmvm` than the one on the
  host. At the upgrade height: `libwasmvm version mismatch. got: 2.3.4; expected: v2.3.5`,
  and 30 minutes of crash loop.
- The official build needed a `libwasmvm` that was not public yet (a private fork). The
  project also published a static build, which was the one to use.
- A release asset had been replaced after the plan was written, or the URL in the plan
  pointed to a different file than the release page.

cosmovisor-prep checks all of this hours or days before the upgrade, without running the
downloaded binary.

## What it does

1. Reads the scheduled plan from your node (`/cosmos/upgrade/v1beta1/current_plan`) and
   prints the expected time from the recent block time.
2. Takes the binary URL for your platform from the plan's `info` field (inline JSON or a link
   to a JSON file), or the `--url` you give.
3. Downloads it and checks the `?checksum=sha256:…` from the plan, or your `--sha256`.
   Without a checksum it refuses unless you pass `--allow-unverified`.
4. Finds the daemon in `.zip` / `.tar.gz` archives (read in memory, nothing is unpacked to
   disk).
5. Inspects the ELF file **without executing it**: architecture, static or dynamic, needed
   libraries, Go version, module version, and the `wasmvm` version including `replace`
   directives (read from the Go build info).
6. For a dynamic binary that needs `libwasmvm`, finds the installed library and compares
   versions.
7. Copies the binary to `$DAEMON_HOME/cosmovisor/upgrades/<plan>/bin/<name>` with mode 755.
   If the file is already there and identical it says so; if it differs it stops, unless
   `--force` (the old file is kept as `.bak-<date>`).

## Usage

```sh
# what is scheduled, and would the binary work here? (writes nothing)
python3 cosmovisor_prep.py --rest http://localhost:1317 --name gaiad --dry-run

# install it
python3 cosmovisor_prep.py --rest http://localhost:1317 --home ~/.gaia --name gaiad

# the plan's binary needs a libwasmvm you do not have: use the static build instead
python3 cosmovisor_prep.py --rest http://localhost:1317 --home ~/.axelar --name axelard \
  --url https://example.com/axelard-linux-amd64-v1.6.2-static.zip --sha256 <from the release>

# no plan on chain yet (proposal still in voting): prepare by name
python3 cosmovisor_prep.py --plan v6.3.0 --home ~/.lava --name lavad \
  --url "https://github.com/lavanet/lava/releases/download/v6.3.0/lavad-v6.3.0-linux-amd64?checksum=sha256:<hex>"
```

`--home` and `--name` default to `DAEMON_HOME` and `DAEMON_NAME`, so on a node where
cosmovisor's environment is set you only need `--rest`.

Exit codes: `0` ready (or nothing scheduled), `1` a problem was found or an error happened,
`2` checksum mismatch.

## Example output

The official Axelar v1.6.2 build on a host with libwasmvm 2.3.5 (with `--rest`, two lines
with the plan name, height and expected time come first):

```
Source:   https://axelar-releases.s3.us-east-2.amazonaws.com/axelard/v1.6.2/axelard-linux-amd64-v1.6.2.zip
Checksum: sha256 ok (8d549973c64d98fd…)
Binary:   axelard-linux-amd64-v1.6.2, 171 MB, sha256 c2d09d5a67d6bd2bf16b7ad6f0a5da1947a9665b4756302fab67d64ccc495eb6
ELF:      amd64, dynamic, needs libwasmvm.x86_64.so, libc.so.6
Go:       go1.26.11 github.com/axelarnetwork/axelar-core v1.6.2
wasmvm:   github.com/CosmWasm/wasmvm/v2 v2.3.7-rc.4 => github.com/axelarnetwork/wasmvm-private/v2 v2.3.7-rc.4
          installed /usr/local/lib/libwasmvm.x86_64.so: 2.3.5
          MISMATCH: the binary expects 2.3.7-rc.4; look for a static build or install that libwasmvm
Not installed: libwasmvm 2.3.5 installed, the binary is built with 2.3.7-rc.4. Fix it or pass --force after checking.
```

And the static build of the same release:

```
Checksum: sha256 ok (19a6f5232e5fe3d3…)
Binary:   axelard-linux-amd64-v1.6.2-static, 167 MB, sha256 82cbb705a0cde1291ae85de03c22e2b3dae770eff59be893872655f5b45dcb31
ELF:      amd64, static
Go:       go1.26.10 github.com/axelarnetwork/axelar-core v1.6.2+dirty
wasmvm:   github.com/CosmWasm/wasmvm/v2 v2.3.7-rc.4 => github.com/axelarnetwork/wasmvm-private/v2 v2.3.7-rc.4
Target:   /root/.axelar/cosmovisor/upgrades/v1.6.2/bin/axelard: installed
```

## Notes

- The installed `libwasmvm` version is read from the `cosmwasm-vm-<version>` crate path
  embedded in the library. It matched the release version for every 2.x library we checked,
  but treat it as a strong hint, not a guarantee.
- Go build info is read for binaries built with Go 1.18 or newer.
- The upgrade directory is the plan name, URL-escaped, as current cosmovisor versions use it.
- Your REST endpoint must have the `x/upgrade` and `cosmos.base.tendermint` queries enabled
  (`[api] enable = true` in `app.toml`). A public REST endpoint for the same chain works too.

## Tests

```sh
python3 -m unittest discover -s tests
```

## License

MIT
