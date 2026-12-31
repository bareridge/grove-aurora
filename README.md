# grove-aurora

A [grove](https://github.com/bareridge/grove) plugin for hardware-lab work on [Aurora Silicon](https://github.com/aurora-silicon), Linux on Apple Silicon Macs: kernel, driver and boot testing where an agent has to survive the reboots it causes.

It builds on grove's plugin support (grove's README, *Plugins*), `grove approve` (bareridge/grove#50) and `grove notify`. Device-specific values and anything traced from macOS stay in the Aurora repositories that use it, not here.

## `grove boot`: an agent that comes back after a reboot

An agent testing a kernel, driver or boot change arms a one-shot hook, then reboots the machine itself. When the machine is back, herdr is started, the worktree's workspace is restored and its agent gets a resume prompt.

```
grove boot arm [--preflight] [--prompt <text> | --prompt-file <path>] [--repo <repo> --folder <folder>] [--agent <kind>] [--pane [<pane>]] [--agent-args="<options>"]
grove boot allow-args [<agent> [--off]]
grove boot preflight [--json] [--repo <repo> --folder <folder>]
grove boot deadman arm --minutes <N> | status [--json] | cancel | verify [--record] | check [--json] | watch [--poll <seconds>]
grove boot plan run [--minutes <N>] [--approve-timeout <time>] | status [--json] | record <id> pass|fail [--note <text>] | reset [--step <id>]
grove boot status [--json]
grove boot disarm
grove boot ok
grove boot history [--json]
grove boot clear
grove boot run [--timeout <seconds>] [--no-network-check]
grove boot install [--method auto|systemd|autostart]
grove boot uninstall
grove boot unlock status | on [--yes] [--no-linger] | off
```

- **`arm`** records the worktree and its branch, the agent (`--agent`, else the one grove last started there), the prompt (a default says to check the state and continue) and the current boot ID, in `~/.grove/aurora/boot.json`. Without `--repo` and `--folder` it is the worktree you are in.
- **`arm --pane [<pane>]`** arms an agent conversation instead of a worktree: the one in that herdr pane (default: the pane you are in), wherever it works, such as a desk or launcher session. After the reboot herdr has to resume it by itself; `run` waits for that very conversation (by its session, up to 7 minutes), and types the prompt into it once it is idle. No other agent gets it, and none is started: if the conversation does not come back, the resume fails and the owner is told. One resume can be armed at a time, of either kind; arming another says what it replaces.
- **`arm --agent-args="..."`** brings the conversation back with extra options, for `--pane` or a worktree: `grove boot arm --pane --agent-args="--model <id>"`. herdr resumes a conversation with its own fixed command, so options given when it was first started are otherwise lost. Write it with `=`; it is split as a shell would, `status` (also `--json`) shows it, and it is used once. For claude, codex, agy and opencode. It needs the conversation herdr knows at arm time (for a worktree, the one in its workspace) and herdr resuming that conversation by itself; a conversation `grove open` starts anew gets no options.
  - At `run`, once that conversation is back and idle and before the prompt: if its process does not have the options yet, `run` types `/exit`, waits for the pane's shell, types the agent's own resume command plus the options there (so a shell function wrapping the agent still applies; every argument is quoted), waits for the same conversation to be idle, then sends the prompt. An agent that is working or asking something, or a pane holding another conversation, is never ended. Whether the options are there is read from the agent's own process, below any wrapper (on macOS only the pane's foreground processes are seen). An explicit `--agent` must match the conversation.
  - **A failed restart falls back.** If the restarted agent exits, opens another conversation, or stays idle without being ready, the plain resume command is typed and the prompt is delivered all the same. **One left working or asking something** (an option that raises a startup question) stays as it is: it is not ended, the prompt may not be delivered, and the owner is told. Either, and any other way the options did not take effect, is in the result (`status`, the log) and sent with `grove notify`. With too little of `--timeout` left to fall back safely, nothing is restarted.
  - For a worktree whose permission mode grove recorded (`grove mode`: edits, auto or full), the restart also carries that mode's flags, once, when the agent is allowed below.
- **`allow-args <agent>`** is **a person's decision**, off until made. Only `--model` (and `--effort` for claude and agy) is accepted without it: any other option may turn permission prompts off (`--dangerously-skip-permissions`, a permission mode, a settings file), so `arm` refuses it. Run it in a terminal and type yes; it holds for that agent on this machine until `--off`. Options that would open another conversation or leave the terminal UI (`--resume`, `--continue`, `--print`), a leading bare word and `--` are refused always. `allow-args` is a guard against accidents, not a security boundary: an agent with a shell can reach a terminal and the file that records it.
- **`run`** is the hook's entry point. It does nothing unless armed and the boot ID has changed. Then it **disarms first**, waits for a network route and for herdr (starting herdr's headless server if it is down), and hands the prompt to `grove open <repo> <folder> --no-focus --prompt-file -`, which restores the workspace and starts the agent with the prompt, or types it into the agent already there once it is idle. It retries a busy agent until `--timeout` (default 600 s) and then gives up; what happened is in `grove boot status` and `~/.grove/aurora/boot.log`. herdr answers before it has restored its panes, so `run` first waits until the worktree's agent is back and its pane's screen reads, the same twice in a row (or herdr's snapshot has stopped changing); an unreadable screen after an unclear error is looked at again until the settle time is over, not failed at once. herdr's server is started as its own transient user unit (`grove-herdr-server`, when `systemd-run` is there), outside the boot unit's cgroup. The prompt is always kept, exactly, in `~/.grove/aurora/boot-prompt.txt` (mode 600). What grove open types is one line starting with a token unique to this firing: a short one-line prompt in full (an agent in its default permission mode asks before reading a file outside its worktree), anything else a line saying to read that file. A grove open error that leaves open whether the line was typed (`pane ... not found`, a start that timed out) is settled by looking at the armed agent (the pane of the conversation recorded at arm): delivered only when the token is on its screen and the agent is working, seen after the send (an agent that was busy first must be seen idle); typed but idle gets Enter, again on each look, up to 3 presses; not on the screen of an idle agent on two reads may be retried; anything unclear fails, is never retried, marks no boot ok and cancels no dead-man. A grove open that exits 0 is checked the same way, with the agent counted as idle before the send (grove open waits for that), since an agent just restored may not take keys and the line can sit unsent in its input box. Also delivered: the token on screen with the agent `blocked` (it took the line and asks something; said in the detail), and the token in the scrollback, not the input box (after the last `❯`; for Antigravity, the last line that starts with `>`), of an idle agent whose turn was already over. A failed resume is sent to the owner with `grove notify` ("may not have been given" its prompt).
- **`install`** adds the hook, at user level only: a systemd user unit (`~/.config/systemd/user/grove-aurora-boot.service`, enabled, not started) or, without systemd, a desktop autostart entry (`~/.config/autostart/grove-aurora-boot.desktop`). It runs `grove boot run` at login and does nothing while nothing is armed. The unit's `ExecStart` starts this plugin directly, so it is the unit's main process and systemd's stop signal reaches it: a stop still leaves a result in `grove boot status`. Run `grove boot install` again to move an older unit to this. `uninstall` removes it. `arm` never installs it; it only says when it is missing.

- **`preflight`** is a read-only check, before a test boot, that what should bring the machine back is in place. Each check is pass, warn or fail; the exit status is non-zero on a fail; `--json` gives `{"ok", "checks"}`. It checks: the login hook is installed and, for systemd, enabled; the boot ID is readable; on Linux, a hardware watchdog exists (`/sys/class/watchdog/*`) and systemd's runtime and reboot watchdogs are on (`systemctl show`, a warn when off), both shown as `n/a` on macOS, which has neither; a network route; whether the root volume is LUKS-encrypted and, if so, whether anything here opens it at boot (a warn when not: an unattended boot stops at the disk password, so the plan waits for a person; read from `/proc/mounts`, `/sys` and `/etc/crypttab`, which show `tpm2-device` in the options of the root's own, uncommented line and the `aurora-sep` initramfs hook, but not whether a keyslot is enrolled; a warn too when the root is not a device it recognises, or `/etc/crypttab` cannot be read); lingering for the user (a warn when off: the resume hook is a user service and does not run after an unattended boot without `loginctl enable-linger`); herdr (warn when not running, fail when missing); free space in the home folder (warn under 1 GiB, fail under 100 MiB); no crash loop recorded (a fail when the boot record in `boots.json` holds one, until `grove boot clear`); and the extra checks of the repo being tested.
  - **Extra checks** are listed in `.grove-aurora-preflight.json` at the root of the worktree: `{"checks": [{"name": "...", "command": ["prog", "arg"]}]}`. Each command runs in the worktree (30 s limit): exit 0 passes, 2 warns, anything else fails, its last output line is the detail. Device-specific checks belong in the repo under test, not in this plugin. They run only for `preflight` and `arm --preflight`.
  - **`arm --preflight`** runs it first and refuses to arm on a fail. Without the option, `arm` only prints a one-line hint when preflight would fail (without the herdr check or the extra checks, which would start processes).

- **`unlock`** (opt-in, never on by default) lets the machine open its LUKS root at boot by itself, so an unattended test boot does not stop at the disk password. `status` only reads. `on` first says what it gives up (whoever can start the machine gets past the disk encryption, only the login screen is left; the disk is still useless in another machine; the passphrase keeps working) and wants a typed yes (`--yes` skips it). It builds **mkinitcpio** images (Arch Linux ARM) and refuses, changing nothing and saying what is missing, where there is no `mkinitcpio`, no preset for the kernel (`/usr/lib/modules/<release>/pkgbase`, `/etc/mkinitcpio.d/<pkgbase>.preset` with a `default_image`; a UKI preset is refused), or `HOOKS` is not a systemd-based image with `sd-encrypt` (and, for the Secure Enclave, `aurora-sep` before it). `HOOKS` is never edited. Then, with `sudo`, which asks for itself: it reads the LUKS header's tokens (a key of this kind already there is not ours: it is not enrolled again and `off` never removes it); builds the new image into a temp folder (`mkinitcpio -k <release> -g`) and checks it holds the hook (`lsinitcpio`) while the machine is still untouched; keeps the old image beside the new one (`<image>.grove-aurora-old`), swaps it in and records its SHA-256; enrols the key with `aurora-sep-cryptenroll` (Apple Silicon with `aurora-sep-luks`, the Secure Enclave) or `systemd-cryptenroll --tpm2-device=auto`, which asks for the passphrase on your terminal: grove never sees or stores it; tests it (`aurora-sep-cryptenroll --test`, for TPM2 `cryptsetup open --test-passphrase --token-only`); and turns on `loginctl enable-linger` if it is off (`--no-linger` leaves it). Any failure, and Ctrl-C, runs `off` at once. `off` removes the key it enrolled (`aurora-sep-cryptenroll --remove`, `systemd-cryptenroll --wipe-slot=tpm2`), puts the old image back only when the current one is still the one it installed (after a kernel or package update it is left alone and said so), and turns linger off only if `on` turned it on. The last line of `on` says a real reboot has not been tried yet. "Password only" is said only once the header is asked and holds no such key, and none was there before (a key that was, is named as still opening the disk); `status` without a record says "not turned on by grove" and names the `cryptsetup luksDump` command that lists the tokens; `HOOKS+=(...)` lines are read in file order; otherwise the record in `~/.grove/aurora/unlock.json` stays and `off` can be run again. The TPM2 way needs `tpm2-device=auto` in the root's own `/etc/crypttab` line already: grove does not edit it. No key file is stored anywhere.
- **`deadman`** is an unprivileged connectivity dead-man's switch stored under `~/.grove/aurora/`:
  - **Machine-local config** (`~/.grove/aurora/deadman.config.json`, never in this repo): `{"recovery_command": [...]}`, with optional `"arm_command"` (supports `{minutes}` placeholder) and `"cancel_command"`. Privileged wrappers (`sudo`, `su`, `doas`, `pkexec`) are refused; the plugin never runs `sudo` and never reboots by its own choice. On Linux, the default kernel stays on the known-good stable kernel (test kernels are one-shot booted), so a plain reboot configured by the owner returns to the stable kernel.
  - **Verified gate:** `arm --minutes N` refuses unless the recovery command has been verified on that machine (`deadman verify`, which runs the configured command with `GROVE_AURORA_DEADMAN_VERIFY=1`, or `deadman verify --record` to record manual verification after checking the executable exists). Changing the machine ID or `recovery_command` requires verifying again.
  - **Fire conditions:** After `N` minutes, `check` / `watch` fires the configured `recovery_command` once (atomically consuming `deadman.json`) if no good mark has been recorded OR `grove boot preflight`'s network reachability check fails. A stale good mark from before `arm` on the same boot does not suppress firing.
  - **Resume cancellation:** Once `grove boot run` delivers the prompt on a new boot and `preflight`'s network check passes, it cancels the armed deadman (running optional `cancel_command`). `status` is strictly read-only.

### Hung boots and crash loops

Each time the login hook runs it adds one entry (boot ID, time, kernel release, whether a test boot was armed for it) to `~/.grove/aurora/boots.json`, the last 50 boots. Read-only towards the system: it only records and refuses to arm.

- **A good mark.** `grove boot ok` marks the current boot as having come up; so does `run` once the agent has been handed its prompt. A boot with no mark is one that did not demonstrably come up.
- **Hung boot.** If the machine comes back on a new boot after an armed test boot and the login records (`last -x -F reboot`, read-only) show more than one boot since `arm`, the test boot never reached the hook: it hung or crashed and the machine came back another way. Each boot that never reached the hook (up to the loop limit) is recorded, so a kernel that loops without ever reaching the hook is caught on the first boot that comes back. The resume prompt says so first, and `grove boot status` shows a line. Where `last` cannot say (macOS, no `last`), nothing is claimed.
- **Crash loop.** 3 test boots in a row that did not come up (or never reached the hook), the first to the last within 15 minutes; a boot that reached the hook with nothing armed came up, so it never counts and it breaks a run (`GROVE_AURORA_LOOP_BOOTS`, `GROVE_AURORA_LOOP_MINUTES` override), is a crash loop. The first time one is seen a `grove notify` goes out; `grove boot arm` refuses until a person runs `grove boot clear`.
- `grove boot history [--json]` shows the record.

### Safety

- **One-shot and fail-closed.** `run` takes the armed state (an atomic rename) before it does anything else, so a failure, a crash or a second hook racing the first can never cause a second firing or a reboot loop. Run again in the same boot, it does nothing and stays armed.
- **Preflight only reads**: no write to `/sys`, no `sudo`, no change to systemd, and no watchdog device is opened (opening one arms it on many drivers).
- **Unprivileged**, except `unlock on|off`, which a person runs and which uses `sudo` for the steps above and nothing else. It never reboots and never touches the bootloader or system units; apart from `unlock`, never `/boot` either. `unlock` touches only the boot image (and its backup beside it), one keyslot and token, and the linger setting, and records each before it does it.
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
| `grove_aurora/agentargs.py` | `arm --agent-args` and `allow-args`: restarting the resumed agent with extra options |
| `grove_aurora/preflight.py` | `grove boot preflight`: the read-only checks |
| `grove_aurora/deadman.py` | `grove boot deadman`: the connectivity dead-man's switch |
| `grove_aurora/track.py` | the boot record: hung boots and crash loops |
| `grove_aurora/unlock.py` | `grove boot unlock`: opt-in disk unlock at boot, with sudo, every step recorded and undone |
| `grove_aurora/plan.py` | `grove boot plan`: the multi-boot plan-and-acknowledge runner |
| `grove_aurora/hook.py` | the login hook: the systemd user unit and the autostart entry |
| `tests/` | the suite; `conftest.py` has the fakes |
| `.github/workflows/test.yml` | CI: the tests on Linux and macOS |

Pull requests go to `edge`; `main` is released from it.

## `grove boot plan`: a plan of test boots, each acknowledged

A `boot-plan.json` in the worktree lists the boots in order: `{"boots": [{"id", "boot", "check", "pass", "title"?, "deadman_minutes"?}, ...]}`.

- **`plan run`** takes the next boot: full preflight, then a `grove approve` on the owner's phone naming the boot, then the dead-man's switch (`--minutes`, else the step's `deadman_minutes`, else 10; it must be configured and verified, checked before anyone is asked and armed once approved so its window is not spent waiting), then `grove boot arm` with a prompt naming the step. It never reboots: the agent does, once acknowledged. A denied or expired approval, or any failure, leaves nothing armed.
- **After the boot**, `grove boot run` records the step as `booted` and the agent runs its check and `plan record <id> pass|fail`. A crash loop, a hung boot, a resume that could not deliver or a failed check stops the plan (and notifies the owner) until a person runs `plan reset`.
- **`plan status`** shows each boot's result. Results live in `~/.grove/aurora/plans/`, not in the plan file.
