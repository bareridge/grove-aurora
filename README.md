# grove-aurora

A [grove](https://github.com/bareridge/grove) plugin for hardware-lab work on [Aurora Silicon](https://github.com/aurora-silicon), Linux on Apple Silicon Macs: kernel, driver and boot testing where an agent has to survive the reboots it causes.

Planned (bareridge/grove#70):

- `grove boot arm | status | disarm | run`: after a reboot, start herdr again, restore the worktree's workspace and hand its agent a resume prompt, once. One-shot and fail-closed, so it can never cause a reboot loop.
- Lab tooling on top: a connectivity dead-man's switch, hung-boot and crash-loop tracking, a multi-boot plan-and-acknowledge runner, and watchdog preflight checks.

It builds on grove's plugin support, `grove approve` (bareridge/grove#50) and `grove notify`. Device-specific values and anything traced from macOS stay in the Aurora repositories that use it, not here.

Status: just started; nothing to install yet.
