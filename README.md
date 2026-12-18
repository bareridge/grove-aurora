# grove-aurora

A [grove](https://github.com/bareridge/grove) plugin for hardware-lab work on [Aurora Silicon](https://github.com/aurora-silicon), Linux on Apple Silicon Macs: kernel, driver and boot testing where an agent has to survive the reboots it causes.

It builds on grove's plugin support (grove's README, *Plugins*), `grove approve` (bareridge/grove#50) and `grove notify`. Device-specific values and anything traced from macOS stay in the Aurora repositories that use it, not here.

## `grove boot`: an agent that comes back after a reboot

An agent testing a kernel, driver or boot change arms a one-shot hook, then reboots the machine itself. When the machine is back, herdr is started, the worktree's workspace is restored and its agent gets a resume prompt.

```
grove boot arm [--preflight] [--prompt <text> | --prompt-file <path>] [--repo <repo> --folder <folder>] [--agent <kind>]
grove boot preflight [--json] [--repo <repo> --folder <folder>]
grove boot status [--json]
grove boot disarm
grove boot run [--timeout <seconds>] [--no-network-check]
grove boot install [--method auto|systemd|autostart]
grove boot uninstall
```

- **`arm`** records the worktree and its branch, the agent (`--agent`, else the one grove last started there), the prompt (a default says to check the state and continue) and the current boot ID, in `~/.grove/aurora/boot.json`. Without `--repo` and `--folder` it is the worktree you are in.
- **`run`** is the hook's entry point. It does nothing unless armed and the boot ID has changed. Then it **disarms first**, waits for a network route and for herdr (starting herdr's headless server if it is down), and hands the prompt to `grove open <repo> <folder> --no-focus --prompt-file -`, which restores the workspace and starts the agent with the prompt, or types it into the agent already there once it is idle. It retries a busy agent until `--timeout` (default 600 s) and then gives up; what happened is in `grove boot status` and `~/.grove/aurora/boot.log`.
- **`install`** adds the hook, at user level only: a systemd user unit (`~/.config/systemd/user/grove-aurora-boot.service`, enabled, not started) or, without systemd, a desktop autostart entry (`~/.config/autostart/grove-aurora-boot.desktop`). It runs `grove boot run` at login and does nothing while nothing is armed. The unit's `ExecStart` starts this plugin directly, so it is the unit's main process and systemd's stop signal reaches it: a stop still leaves a result in `grove boot status`. Run `grove boot install` again to move an older unit to this. `uninstall` removes it. `arm` never installs it; it only says when it is missing.

- **`preflight`** is a read-only check, before a test boot, that what should bring the machine back is in place. Each check is pass, warn or fail; the exit status is non-zero on a fail; `--json` gives `{"ok", "checks"}`. It checks: the login hook is installed and, for systemd, enabled; the boot ID is readable; on Linux, a hardware watchdog exists (`/sys/class/watchdog/*`) and systemd's runtime and reboot watchdogs are on (`systemctl show`, a warn when off), both shown as `n/a` on macOS, which has neither; a network route; herdr (warn when not running, fail when missing); free space in the home folder (warn under 1 GiB, fail under 100 MiB); no crash loop recorded (read from `crashloop.json` in the state folder, left out while there is no such record); and the extra checks of the repo being tested.
  - **Extra checks** are listed in `.grove-aurora-preflight.json` at the root of the worktree: `{"checks": [{"name": "...", "command": ["prog", "arg"]}]}`. Each command runs in the worktree (30 s limit): exit 0 passes, 2 warns, anything else fails, its last output line is the detail. Device-specific checks belong in the repo under test, not in this plugin. They run only for `preflight` and `arm --preflight`.
  - **`arm --preflight`** runs it first and refuses to arm on a fail. Without the option, `arm` only prints a one-line hint when preflight would fail (without the herdr check or the extra checks, which would start processes).

### Safety

- **One-shot and fail-closed.** `run` takes the armed state (an atomic rename) before it does anything else, so a failure, a crash or a second hook racing the first can never cause a second firing or a reboot loop. Run again in the same boot, it does nothing and stays armed.
- **Preflight only reads**: no write to `/sys`, no `sudo`, no change to systemd, and no watchdog device is opened (opening one arms it on many drivers).
- **Unprivileged.** It never uses `sudo`, never reboots, never touches `/boot`, the bootloader or system units.
- **Nothing happens unless armed**, and nothing is installed without `grove boot install`.
- If the boot ID cannot be read (`/proc/sys/kernel/random/boot_id` on Linux, `kern.boottime` on macOS), `arm` refuses and `run` does nothing.

## Install

Needs a grove with plugin support (bareridge/grove#72, in grove's `edge` until released), Python 3.9 or later, and herdr. Linux and macOS.

1. Put the program on `PATH`: `uv tool install git+https://github.com/bareridge/grove-aurora` (or `--editable` from a clone).
2. Declare it in your pack's `pack.json`:

   ```json
   "plugins": [{
     "id": "aurora", "name": "Aurora", "command": ["grove-aurora"], "contract": 1,
     "commands": {"boot": "resume an agent after a reboot (arm, status, disarm, run, install)"}
   }]
   ```

   `grove info` shows whether it is available; `grove boot --help` is the command's own help.
3. Once, `grove boot install`.

A client such as Grove Mobile also shows a badge on the armed worktree's row and a panel with a *Disarm* action (`grove-aurora grove-plugin status --json`).

## Develop

The plugin is the standard library only. The tests run against a fake boot ID, a fake herdr, a fake grove and a fake systemctl, each in a sandbox with its own HOME and a PATH that holds only those: they never reboot anything, install a real unit or arm a real hook.

```
uv run pytest            # -n 2 by default
```

| Path | |
|---|---|
| `grove_aurora/cli.py` | the plugin protocol: `grove-plugin info`, `status`, `action`, `run` |
| `grove_aurora/boot.py` | `grove boot`: state, `arm`, `run`, `status`, `disarm` |
| `grove_aurora/preflight.py` | `grove boot preflight`: the read-only checks |
| `grove_aurora/hook.py` | the login hook: the systemd user unit and the autostart entry |
| `tests/` | the suite; `conftest.py` has the fakes |
| `.github/workflows/test.yml` | CI: the tests on Linux and macOS |

Pull requests go to `edge`; `main` is released from it.

## Planned

Lab tooling on top of `grove boot`: a connectivity dead-man's switch, hung-boot and crash-loop tracking, a multi-boot plan-and-acknowledge runner.
