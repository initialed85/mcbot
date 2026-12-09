# mcbot maintenance notes

Operational notes for whoever runs this bot. Everything here is written for a stranger's cluster: replace your
own service names and addresses, and never copy a value out of somebody else's deployment.

## Answering in game: what has to be true

An in-game ask is two independent wires, and each one fails on its own.

1. **Capture** - `kubectl logs -f` on the server pod, filtered by `CHAT_LINE_RE`. Needs `pods/log` in the
   server's namespace, `MCBOT_INGAME_POD` naming a pod that exists, and `MCBOT_INGAME_CONTAINER` naming a
   **container id** - which is not inferable from the other names in a deployment. On the server this was written
   against, the app directory, ConfigMap, PVC and volume are all `minecraft` while the pod's single container is
   `server`, so `kubectl logs -c minecraft` is the natural wrong guess and kubectl refuses it
   outright, naming the containers that pod really has. Ask the pod which containers it has.
   The failure is quiet - `ingame.tailing: false` in `/healthz`, every ask silently unanswered, and the Discord
   half still looking perfectly healthy. Check `tailing` before anything else.
2. **Answer** - RCON `say`. Needs `MCBOT_RCON_HOST` / `MCBOT_RCON_PORT` / `MCBOT_RCON_PASSWORD` to reach the
   server, and the password to equal the server's own RCON secret. Two namespaces cannot share one Secret, so
   on a split deployment the value is duplicated and the two copies have to be rotated together.

`/healthz` reports both halves: `tailing`, `rcon_configured`, `rcon_connected`, and `error`. Note
`rcon_connected` is lazy and honest: the RCON client connects when an answer is actually sent, so a bot that has
never been asked in game reports `false` while everything is configured correctly. Ask it something in game and
it becomes `true` (and stays true until the connection drops, at which point the client reconnects).

## Proving the in-game path without a player in the game

The obvious test - broadcast a line and see whether the bot answers it - does not work, and not for a flaky
reason. A console or RCON `say` is printed as `<[Server]> ...`, and the chat pattern refuses `<[Server]>`
on purpose, because accepting it would mean the tail answering its own broadcasts. There is no way to write a
line that looks like a player typed it without a player.

So prove it one level in. Run a throwaway pod in the bot's own namespace, with the bot's image, ConfigMap,
Secret and service account, that:

- calls `load_config()` (importing `bot.py` is not enough - the deployment's values are read inside that call);
- authenticates with the real `Rcon` client against the real RCON service;
- starts the real `_watch_game` task, with `MCBOT_KUBECTL_REAL` pointed at a stub that prints **one**
  Paper-shaped chat line (`[13:50:29 INFO]: <Probe0> !mcbot what is the ip?`) and then execs the image's real
  `kubectl` binary. The tailer invokes `MCBOT_KUBECTL_REAL` directly rather than the wrapper, because the
  wrapper's wall-clock ceiling on streaming calls would kill the tail every N seconds and drop whatever chat
  the players typed in the gap. Every other kubectl call - including whatever Pi decides to run - still goes
  through the gate. The tail is `_watch_game`'s own; the gate exists for the Pi agent, not for the process that
  owns the resource;
- records what the bot broadcasts, then exits.

Everything after the injected line is the real pipeline: the gate records the ask as read-only, Pi answers (in
the run that checked this, it looked the address up with `kubectl get service` and replied `Java: <lb-ip>:25565`),
and the answer lands in the server's console as `[Rcon] mcbot: <answer>` - which is visible in the server pod's
own log, so the proof does not depend on the probe's output.

Two things to keep the probe from contaminating the running bot: give it its own `MCBOT_DATA` (its SQLite
store, session directory, turn record and audit log must not be the ones on the live pod's volume), and delete
the pod afterwards. Do not run a second copy of `bot.py` itself: two Discord gateway clients on one token is not
a thing the gateway tolerates.

## Rotating the RCON password

1. Generate one password. `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`.
2. Update the server's Secret and the bot's Secret with the same value. Both are applied out of band (gitignored
   `___secret/` files in this deployment), because Argo prunes anything in git that carries a Secret value.
3. Restart the server pod, then the bot pod. Minecraft reads `RCON_PASSWORD` at start, and Paper logs the value
   in clear text on the way up - which is why the password is a Secret and why this file does not quote it.
4. Confirm from the bot's pod that the new password authenticates (`Rcon.list()`), and that the old one does not:
   a wrong password makes RCON close the socket without a message, so `EOFError` is the *expected* result of a
   wrong password, not a network fault.

## Keeping RCON off the public wire

The game port is published because players need it. RCON is not.

- The server's published Service carries the Java and Bedrock ports only.
- A second, ClusterIP Service carries RCON, so it has no external address and is reachable only inside the
  cluster (and only from pods whose service account can reach it).
- `RCON_PORT` on the server is set to the internal Service's port rather than the conventional 25575, so a stale
  firewall rule or an old LoadBalancer cannot leave the old port open by accident.
- Verify from outside your cluster, not from inside: `socket.connect_ex` against your public addresses on both
  the old and new RCON ports. Both should refuse, while the game port still answers. That measurement is the
  only thing distinguishing "internal" from "in a Service I never look at".

## Web search: turning it on, and why it is a wrapper

`mc-search` is the pod's only route to the public web. It queries one SearXNG instance named by
`MCBOT_SEARXNG_URL`; unset, it refuses with that variable's name and mcbot answers lookups from memory or says
it cannot look them up. To enable: set the variable in the deployment's ConfigMap (optionally
`MCBOT_SEARXNG_TIMEOUT`, default 15s), roll out, then verify from inside the pod:

    kubectl exec -n <namespace> <mcbot-pod> -- mc-search "paper plugin 1.21"

Exit 0 with numbered results means the path works end to end; exit 1 is a configuration refusal and the message
names what is wrong; exit 2 is the instance itself failing - status, timeout, or a response that was not JSON,
which usually means SearXNG's settings do not allow `format=json`.

This is a PATH wrapper and not pi's MCP integration because of what was measured on the pi build this image
ships (1.5.2): it connects `mcp.json` servers but surfaces them as *codemode* servers - "invoked from within
bash via codemode scripts, not directly callable" - and under the `--no-extensions` flag mcbot always runs
with, they do not appear at all. Dropping that flag to get a declared tool would re-enable extension discovery,
which loads `.pi/extensions/` from whatever repository the pod clones; a search feature is not worth handing
somebody a script that runs inside the pod. The wrapper needs no change to how pi starts, works on any pi
version, and is asserted by `test-search.py` against a stub instance.

## The CI lane, and what it needs from you

`.woodpecker/build.yaml` is the whole path from a push to a rollout: `test-policy` runs the stdlib suites on the
clone, `build-and-push` builds and publishes `:$CI_COMMIT_SHA` and `:latest`, and `deploy-manifests` runs the
`wp-kustomize-deploy` plugin, which stamps the commit sha into the manifests repository and pushes. That commit
*is* the deploy - Argo CD reconciles it, and `git revert` of the one `newTag` line is the rollback.

Two things about that file are easy to get wrong:

- **The registry credentials and the write key are not per-repository.** They are Secrets in the CI's own
  namespace one for the registry, one for the manifests repository's write key),
  which every lane in this deployment reaches through the workflow's `backend_options.kubernetes.secrets`. So
  moving a pipeline to a new repository needs no secret work; the deploy key being repository-scoped is the blast
  radius, not a per-pipeline setup step.
- **Activating a repository does not build the commit it was activated on.** The lane is gated to
  `event: push, branch: master`, so a pipeline that did not exist when the push happened will not retroactively
  run. The first build needs another commit.
- **A lane that publishes nothing is not necessarily a lane that never ran.** The first build of this repository
  looked exactly like an inactive repository: no tag, no bump, and a badge route that answers with the SPA. It had
  in fact run and failed in `test-policy` in 13 seconds. Without UI access the ground truth is one read-only query
  against the CI's own Postgres (`kubectl -n <ci namespace> exec deploy/<postgres> -- psql -U $POSTGRES_USER -d
  $POSTGRES_DB`): `pipelines` joined to `steps` says which step died, and `log_entries.data` (bytea, ordered by
  `line`) is the step's full output. The server's own log only carries `level=error` events, so a failed lane is
  not in it.

- **The gate step's image has almost nothing in it.** `test-policy` runs in `python:3.12-slim` on purpose - no
  dependencies, no secrets, no image - so a suite that shells out to `git` or `kubectl` fails there and passes on
  a workstation, which is an assertion about the machine rather than about the code. Any wrapper test must name
  its own real binary through `MCBOT_GIT_REAL` / `MCBOT_KUBECTL_REAL` and point it at a stub. `test-config.py` is
  in the image step for the same reason: it imports `bot.py`, which imports `discord.py`.

The one thing worth checking by hand after a build: the tag the pin lands on is `$CI_COMMIT_SHA`, so the pushed
image tag and the manifest `newTag` are the same 40 characters, and the pod's `.status.containerStatuses[].imageID`
digest should match what the build step logged. A `:latest` alone proves nothing about which commit is running.

## Private artefacts, and the two strengths of the check

`python3 hygiene.py` walks the repository looking for anything that identifies one person's deployment: a private
address, a hostname that only resolves somewhere private, a cluster-specific service suffix, a real Discord id, a
real name. It runs in the CI gate step against the clone (every tracked file, including the documents nobody
installs) and again inside the build against what the image ships. `AGENTS.md` explains the design; the part that
matters for maintenance is that it is built out of *shapes*, and the *names* live in `hygiene.private.txt` -
gitignored, owner-only.

That split is deliberate and it is not complete. A public repository whose blocklist spells out one family's names,
one cluster's names and one tailnet range is publishing the thing the blocklist exists to prevent, so CI runs the
shapes and the owner's machine runs the shapes **plus** the names. Concretely: the shapes alone could not have
caught a pod name, because a pod name is just a word. Two real examples from the same day:

- A docstring that quoted a live `kubectl` error, pod name included. The scanner refused the build. The useful part
  of that error was its shape, and the pod name in it was noise - so the docstring was rewritten to say what the
  failure looks like rather than to quote one cluster.
- An assertion written as "make sure the old hardcoded pod name is not in the command", which contained the pod
  name it was hunting for. Replaced by a stronger assertion that every name in the command came from the
  configuration the test injected - which catches the defaults nobody thought to name.

A third thing the check caught was itself: an exemption that had outlived its reason. `hygiene.py` proves its own
exemptions are still earning their place before it reports anything.

## Open items

- **Getting the names into CI.** The gate step enforces shapes only, because `hygiene.private.txt` is not in the
  repository and must not be. The way to close it is to hand that file to the gate step as a CI secret (a
  Woodpecker Secret, mounted or written to the workspace before `python3 hygiene.py` runs). That is a change to
  the CI deployment rather than to this code, and it is worth doing before this repository is genuinely public
  rather than public-and-ignored.
- **Whether the confirm button should be a whitelist.** `MCBOT_APPROVER_MODE` is `anyone` in the live deployment on
  purpose - the boys run their own server and the parent only hosts it - which means the configured approver ids
  are inert and anyone who can post in a permitted channel can approve a manifest change or a restart. Parked
  2026-11-17; it is a decision about the family, not a defect.


## Where the security decisions are written

`docs/security.md` - what the wrappers, the RBAC, the turn record and the capability switches are for. The
in-game ask path is read-only by three independent facts: `_run` re-derives `readonly` from the channel being an
in-game one, the kubectl wrapper refuses the write verbs for that turn, and an in-game chat window proves only
that the speaker can join the server, which is not an approval, so `approved` stays false there whatever
`MCBOT_APPROVER_MODE` says.
