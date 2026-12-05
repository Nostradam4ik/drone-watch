# Second copy of the backups, and failure notifications

## Intent
Make the backup story complete and defensible. Today every copy
sits on one backup machine, and a failure is only visible as an unhealthy container.

## Goals
- A second machine holds its own copy of the backups. Breaking into the backup machine does not let anyone delete or
  change what is already there.
- A failed backup or pull sends a message. A machine that has gone silent can also be noticed.
- Rehearsed on one machine, with automated tests and EN/FR documentation that states the limits.

## Non-goals
Continuous WAL archive, cloud storage, decrypting copies on the second machine, trial restore there.

## Anti-goals
A second copy that the first machine can erase, directly or by tricking the retention rule. Claims of testing on real
servers.

## Approaches
- **A (chosen): the second machine pulls over SSH.** Needs an SSH key and one open port on the backup machine.
- B: push to S3 with object lock. Common in industry, but costs money, adds a dependency and cannot be verified here.
- C: write to a second directory or network share. Little code, but a break-in can wipe both.

## Design
**Export (backup machine).** A separate container serves the backup volume, mounted read-only, over SSH. The only key
allowed is forced into `rrsync -ro`: no shell, no forwarding, no writing. It is optional (its own compose profile).
This changes today's property "the backup machine listens on nothing": it now listens on one port, to be reachable only
by the second machine.

**Pull (second machine).** New subcommand `dronewatch-backup pull`, run in a loop by its own container. The source is
treated as untrusted:
- files are fetched into a staging directory; only the expected backup and manifest names are accepted;
- a copy is accepted only if its size and SHA-256 match its manifest and it is under a size limit;
- an existing file is never overwritten; the same name with different content is an alarm;
- retention is by **age since received**, by the local clock (default 30 days), and the two newest good copies are always
  kept. Retention by count would let a broken-into source push out good copies with new fake ones;
- suspect copies are pulled too and never pruned;
- it fails if the newest good copy on this machine is stale.

**Notifications (both machines).** Two optional settings: a webhook URL that receives a JSON `{"text": ...}` on failure,
and a heartbeat URL requested after each success. A failure to notify is logged and never changes the result of the
backup or pull. URLs and passwords never appear in logs or messages.

**Proof.** Unit tests for the rules above (including a hostile source); a drill script on `sim` showing that the pull
works and that the pull key cannot write, delete or open a shell.

Added after the final review: the first good copy of each month is also kept for a year; a clock behind the recorded
receive times blocks the pull, and a copy arriving after a long gap holds pruning until the operator clears it.

## Limits to document
- The second machine cannot tell whether an encrypted copy is really restorable; only the owner of the private key can.
- A broken-into source can send rubbish as new copies and fill the disk. It cannot remove old ones before their age.
- Noticing silence needs an outside service watching the heartbeat; the project does not provide one.
- Not tried on real servers or a real second site.

## Left to the builder
Variable names, file layout, the exact transfer command.
