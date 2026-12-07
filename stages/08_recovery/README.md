# Stage 08: Recovery

Everything so far kept the service *running*. This stage is about getting the *data* back when it is damaged anyway, by a bug, a mistaken command, or a deleted database. It covers what RDS backups can restore, how long a restore takes, how much data it loses, and how to prove all of that with a drill before you need it.

## Intuition

Recovery is described by two numbers:

- **RPO** (recovery point objective): how much data you can afford to lose, measured as time. "We can lose at most the last five minutes of writes."
- **RTO** (recovery time objective): how long until the service works again. "Back within an hour."

Redundancy (stage 05) does not help with the most common data disasters, because it copies the damage faithfully. A Multi-AZ standby replicates a `DELETE` within milliseconds. Different failures need different defences:

| Failure | Defence | Stage |
|---|---|---|
| A task, a machine, a zone | More copies, Multi-AZ | 05 |
| A bug or a person damages data | **Point-in-time restore** to just before it | 08 |
| The database is deleted | **Deletion protection**, a final snapshot, retained backups | 08 |
| A region fails, or the account is compromised | Copies in another region or another account | (beyond this repo) |

And a backup that has never been restored is not a backup, just a hope. The restore is the part that fails in practice: the wrong time, the wrong network, a missing password, or a process nobody has run. So this stage practises it.

## Concepts

- **Automated backups.** RDS takes a daily snapshot and continuously copies the database's transaction log, every few minutes. Together they allow a restore to **any second** between the *earliest restorable time* (the retention period ago, here 7 days) and the *latest restorable time* (usually about five minutes ago). This is **point-in-time recovery** (PITR).
- **Manual snapshots** are taken on request (`aws rds create-db-snapshot`) and kept until you delete them, even after the database is gone. They restore to the moment they were taken, not to any second. They can be copied to another region or shared with another account.
- **A restore always creates a new instance**, with a new name and a new endpoint. Nothing is restored in place. So a recovery has two halves: restoring the data, and then a **cutover**. Three ways to cut over:
  1. **Repoint the app** at the new endpoint (here: change the host the app is given).
  2. **Swap names.** Rename the damaged instance, then rename the restored one to the old name: the endpoint's DNS name is derived from the instance name, so the app's configuration stays valid. CloudFormation then manages the restored instance as if it were the old one, so check for drift afterwards (stage 05).
  3. **Copy back only what was lost.** Leave the live database running and copy the missing rows from the restored copy into it. Writes made after the accident survive, and nobody else has downtime. For "someone deleted some rows", this is often the best choice.
- **RTO has parts.** Noticing (stage 04's alarms), deciding what to restore and to when, the restore itself (minutes for a small database, longer for a large one), verifying the copy, and the cutover. The drill measures the middle three; the first is why logs record *when* things happened.
- **What happens when the database leaves the stack.** CloudFormation applies a **deletion policy** when a resource is removed (or the stack destroyed), and an **update-replace policy** when a change forces it to be *replaced*. Some changes cannot be made in place, such as the database name, so CloudFormation creates a new, empty instance and removes the old one. The policies decide what happens to the old one:
  - `DESTROY` (this repository's learning default) deletes it.
  - `SNAPSHOT` keeps a final snapshot.
  - **Deletion protection** makes RDS refuse to delete the instance at all, whoever asks.

  Read every `cdk diff` for the word *replace* next to the database (stage 07's pull-request diff exists for exactly this).
- **Retained automated backups.** With `delete_automated_backups=False`, the point-in-time backups outlive a deleted instance until their retention period runs out.
- **Everything else is code.** The app tasks are stateless (stage 02), so the rest of the stack recovers with a deploy. The database secret is a subtlety: a restored instance keeps the master password it had at the restore time. That matches the secret as long as the secret still exists and was not rotated since.
- **Copies elsewhere.** Backups in the same account can be deleted by whoever controls the account. Against that, and against losing a region, you need copies in another account or region. **AWS Backup** can manage both, and a backup *vault lock* makes copies impossible to delete before they expire, even for administrators.

## The code

`git diff stage-07 stage-08`:

| Change | Why |
|---|---|
| `backup_retention=7 days` (`-c backup_days=N`, 1 to 35) | A week of point-in-time recovery instead of one day |
| `copy_tags_to_snapshot=True` | Snapshots carry the project tag (stage 09's cost reports) |
| `-c protect_data=true` | Deletion protection, `SNAPSHOT` on deletion and on replacement, automated backups kept after deletion. A real database's settings; off by default so `cdk destroy` still cleans up |
| App: `DELETE /notes`, only with `-c chaos=true` | The accident to recover from. Behind the stage 05 switch, never reachable by default |
| [`tools/restore_drill.py`](../../tools/restore_drill.py) | Restores to a point in time as a new instance, verifies both databases from inside the VPC with one-off ECS tasks, reports the timings, deletes the copy |
| Tests | The app tests check `DELETE /notes` is unreachable by default; the infrastructure tests check retention and both deletion behaviours |

**How the drill reaches a private database.** The databases accept connections only from the app's security group, inside the VPC (stage 02). So the drill does not connect from your laptop at all. It starts a **one-off ECS task** (`aws ecs run-task`) from the app's own task definition, in the service's subnets and security group, with the command replaced by a short Python script that counts the notes. The task gets the database credentials exactly as the app does, and prints its result to the log group, where the drill reads it back. One-off tasks are the usual way to run migrations and maintenance jobs on ECS.

## Deploy

Through the pipeline (stage 07): add `-c chaos=true` to the `CDK_CONTEXT` variable for the experiments, then merge this stage. Without the pipeline, deploy as before:

```bash
cd infra
cdk deploy LearningAws $CONTEXT -c chaos=true
```

Raising the retention from 1 to 7 days changes the database in place, without downtime.

## Experiments

**1. Your restore window.**

```bash
aws rds describe-db-instances \
  --query 'DBInstances[?DBName==`notes`].[DBInstanceIdentifier, EarliestRestorableTime, LatestRestorableTime]'
```

Run it a few times over ten minutes. How far behind the current time is the latest restorable time, and how does it move? What does that mean for the RPO of a restore done *right now*?

**2. The accident.** In one terminal, write a note every ten seconds, each saying when it was written:

```bash
while true; do
  curl -s -o /dev/null -X POST $URL/notes -H 'content-type: application/json' \
    -d "{\"text\": \"written at $(date -u +%H:%M:%S)\"}"
  sleep 10
done
```

After a few minutes, in another terminal, note the time and delete everything:

```bash
date -u +%Y-%m-%dT%H:%M:%SZ
curl -s -X DELETE $URL/notes
```

Leave the writer running for two more minutes, then stop it. The live database now holds only the notes written after the accident. Would Multi-AZ have helped? Find the deletion in the logs (the saved query `LearningAWS/recent-errors` won't show it: which level is it logged at?).

**3. The restore drill.** Wait until the latest restorable time (experiment 1) is past the accident, then restore to shortly *before* it:

```bash
python3 tools/restore_drill.py --restore-time 2026-12-07T14:03:00Z --keep   # your time, minus a few seconds
```

Read the result. Which notes does the restored copy have, and which does the live database have? Which notes would each of the three cutovers lose? Note the restore time: that is the largest part of your RTO for a database this size.

Then run the drill once more without `--restore-time`, so it restores to the latest restorable time. Did it bring the notes back? Why not?

**4. Cut over by swapping names** (optional; the app is down for several minutes while the instances are renamed). With the restored copy from experiment 3 still running (`--keep`):

```bash
LIVE=<the live database's identifier>
DRILL=<the drill's identifier>
aws rds modify-db-instance --db-instance-identifier $LIVE --new-db-instance-identifier $LIVE-damaged --apply-immediately
# wait until "$LIVE-damaged" shows as available:
aws rds wait db-instance-available --db-instance-identifier $LIVE-damaged
aws rds modify-db-instance --db-instance-identifier $DRILL --new-db-instance-identifier $LIVE --apply-immediately
aws rds wait db-instance-available --db-instance-identifier $LIVE
```

Run `tools/probe.py` on `/notes` throughout. How long was the outage? Do the old notes come back without the app being changed or redeployed? Then run CloudFormation drift detection (stage 05): what differs between the restored instance and the template? Deploy once to reconcile, and delete `$LIVE-damaged` when you no longer need anything from it.

**5. Deleting the stack, protected and not.** Deploy with `-c protect_data=true`, then try `cdk destroy LearningAws -c protect_data=true`. What stops it, and where do you see why?

Now the trap. The obvious way to "turn the protection off" is to deploy again without the switch, but that also changes the deletion policy back to `DESTROY`, so the destroy that follows keeps nothing. Instead, leave the stack as it is, turn off only the deletion protection by hand, and destroy:

```bash
aws rds modify-db-instance --db-instance-identifier $LIVE --no-deletion-protection --apply-immediately
cdk destroy LearningAws -c protect_data=true
```

What is left?

```bash
aws rds describe-db-snapshots --snapshot-type manual --query 'DBSnapshots[].[DBSnapshotIdentifier, SnapshotCreateTime]'
aws rds describe-db-instance-automated-backups --query 'DBInstanceAutomatedBackups[].[DBInstanceIdentifier, Status]'
```

Both bill for storage until deleted: remove them at the end (see Clean up).

**6. The replacement hazard.** In a pull request, change `database_name="notes"` to `"notes2"`. Read the `cdk diff` in the pull request. What does it say will happen to the database? What would merging do with the default policy, and what with `protect_data`? Close the pull request without merging.

## Cost

A restored copy bills like the database for as long as it exists, so the drill deletes it unless you pass `--keep`. Backup storage up to the database's size is included; longer retention and manual snapshots of a small database cost little, but snapshots and retained backups keep billing after the database is gone.

## Clean up

```bash
# drill copies left with --keep
aws rds describe-db-instances --query 'DBInstances[?starts_with(DBInstanceIdentifier, `notes-drill-`)].DBInstanceIdentifier'
aws rds delete-db-instance --db-instance-identifier <id> --skip-final-snapshot --delete-automated-backups

# final snapshots and retained backups from experiment 5
aws rds delete-db-snapshot --db-snapshot-identifier <id>
aws rds delete-db-instance-automated-backup --dbi-resource-id <resource id>
```

Remove `-c chaos=true` from `CDK_CONTEXT` again: `DELETE /notes` should not outlive the experiment.

## Check yourself

1. Define RPO and RTO. What were they in experiment 3, and which part of the RTO did the drill not measure?
2. Why is a Multi-AZ standby not a backup?
3. Why did restoring to the latest restorable time not bring the deleted notes back?
4. After experiment 2, which cutover would you choose, and why?
5. What survives `cdk destroy` with the default settings, and what with `protect_data`?
6. An attacker gets administrator access to your account. Do the RDS backups protect you?
7. A pull request's diff shows the database being replaced. What happens if you merge it?

<details>
<summary>Answers</summary>

1. RPO: the data lost, as time. RTO: the time until the service works again. In experiment 3, restoring to just before the accident lost no notes from before it (RPO zero for those), but every option loses *something*: the swap loses the notes written after the accident, unless they are copied over. RTO was mostly the restore. Not measured: the time to notice the accident and decide what to do, which in reality is often the largest part.
2. It replicates every change synchronously, including the damaging ones: a deleted row is gone from the standby within milliseconds. It protects against losing hardware or a zone, not against losing data to a bug or a person.
3. The latest restorable time was after the accident, so the restored copy faithfully contained the deletion. A restore has to target a time *before* the damage, which means knowing when the damage happened, from the logs.
4. Here, copying the lost rows back: the notes written after the accident stay, and the app keeps running. A swap is simpler but loses the newer notes and takes the app down while renaming. It is the better choice when the damage is widespread or hard to pin down.
5. Default: nothing. The database and its automated backups are deleted, which suits a learning stack. With `protect_data`: the destroy fails until deletion protection is turned off, and then a final snapshot and the automated backups (until they expire) remain.
6. Not fully: an administrator can delete snapshots and backups (after removing deletion protection). Protection against that needs copies in another account the attacker does not control, or a locked backup vault (AWS Backup vault lock) that nobody can empty before the retention ends.
7. CloudFormation creates a new, empty database and removes the old one according to its update-replace policy: with `DESTROY` the data is gone, with `SNAPSHOT` it can be restored from the final snapshot, but the app is pointed at the new, empty instance either way. The pull-request diff is the moment to catch it.

</details>

**Next:** stage 09 closes the series with cost: what the stack costs per hour and per month and why, reading the bill by service and by tag, budgets and anomaly detection, and which of the earlier stages' choices (NAT gateways, Multi-AZ, task size, log retention) move the number most.
