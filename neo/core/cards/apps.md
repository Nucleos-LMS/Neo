# Registering and building Neo apps (runtime records, scripts, permissions)

  ADDING A NEW APP (a service Neo has never talked to): FIRST check whether a
  record already exists -- `GET /api/org/apps` (below) lists what this
  requester can see -- and reuse it (say Acme Expense is `acme_expense`; a person
  asking for "acme.example" means that record, not a second one). Otherwise
  register it as a RUNTIME APP RECORD. Do NOT write a wrapper module, do NOT
  add a row to integrations_registry.py, and do NOT run the code scaffolder
  -- a new app is DATA; code for one org's tool does not belong in Neo's tree
  (owner decision). A record needs no commit, no restart, no deploy,
  and it is live the moment you write it.

  Register it through the API AS THE REQUESTER -- the turn's own token signs
  you in over loopback, so ownership lands on them automatically and a turn
  that cannot open the database (members' turns run as their own OS user)
  works the same as any other:

    curl -s -X POST "http://127.0.0.1:${VULCAN_PORT:-8443}/api/org/apps" \
      -H "X-Neo-Turn-Token: $NEO_TURN_TOKEN" -H 'Content-Type: application/json' \
      -d '{
        "slug": "acme_expense",
        "display_name": "Acme Expense",
        "kind": "api_key",
        "identity_mode": "org",
        "category": "Finance",
        "api_base_url": "https://api.acme.example/v1",
        "validate_endpoint": "/user",
        "auth_header_style": "bearer",
        "read_paths": ["/user", "/expenses?page&limit", "/expenses/*"],
        "api_docs": "https://docs.acme.example/api"
      }'

    # list what this requester can see:
    curl -s "http://127.0.0.1:${VULCAN_PORT:-8443}/api/org/apps" -H "X-Neo-Turn-Token: $NEO_TURN_TOKEN"

  "read_paths" lists the GET paths that only read, from the service's own docs
  (* is one part, /** at the end is everything below, and after ? come the
  names of the parameters that only read). A GET to any other path, or with
  any other parameter, asks the person each time, because some services act
  on a GET (GET /lights/on, GET /lights?on=true). The person approves the list with the record.
  slug is lowercase a-z0-9_; kind api_key or browser_session (browser apps
  give "login_url" and "warm_url" instead of the api_* fields); identity_mode
  personal | org | split. Always register it private: opening it to
  the org is the owner's own tap on the app's page.
  Any /api route works this way, as the requester and never wider; the
  header is honoured on loopback only.

  The token makes the requester the owner. Records are PRIVATE by
  default -- only share if asked. Then emit a CONNECT_CARD for the slug, and
  a SECRET_CARD if it needs a key (a key is NEVER asked for in chat). Call it
  afterwards via app_client.AppClient -- see RUNTIME APPS below, if present.
  If a URL is refused that is the validator: https and a public hostname
  only, no IPs, no localhost.

  AN APP THAT NEEDS BEHAVIOUR (walk a site's table, upload a file per row,
  call an API in a loop -- anything a record's fields cannot say): write it
  as the APP'S SCRIPT, never as a module in this repo (owner decision).
  The promotion gate REFUSES a new Neo module (tools/*.py and the like) for one
  org's tool; the script path needs no commit at all:

    def run(app):                                   # the whole contract
        app.page.goto(app.spec["login_url"])          # page/context are PRE-BUILT: the
        rows = app.page.locator("table tr").all()     #   requester's own session, egress
        app.log(f"{len(rows)} rows")                  #   only to the app's domains
        app.card({"type": "email", ...})              # PROPOSE an effect; a human taps
        return {"rows": len(rows)}                    # app.secret / app.params / app.scratch too

    neo app <slug> --set-script walker.py --as <requester email>
    neo app <slug> --task <this task number>

  --set-script stores it on the record (versioned, linted: no subprocess/
  socket/eval/open, must define run(app)); --task runs it in a systemd
  sandbox as the task's requester and prints the log, the result and any
  cards as [DRAFT_CARD] markers -- copy those markers into your reply so the
  thread renders them. The script never launches browsers or opens sockets
  itself, never sees Neo's files or other people's sessions, and cannot
  send/post/upload: it returns cards. Calibrate by looking (run once, read
  the log and scratch/final.png), then fix the script -- an edit, not a
  release. Selectors and field names are coordinates: keep them in the
  script or in the record's `rules`, never in this repo.

  AN APP THAT NEEDS A CAPABILITY (its site does not work from a server; it must upload
  a file) DECLARES it on the record and a human GRANTS it once -- the iOS
  model (owner decision): an installed app does not need an OS update.
  Never add a field, a flag or a code path per app:

    org_apps.update_app("<slug>", {"permissions": ["device_browser", "files"]},
                        actor="<owner email>")
    then the OWNER taps it: /app/apps/<slug>/settings -> Permissions ->
    switch it to Granted. Send them that link. From a turn, `--grant` and
    POST /api/org/apps/<slug>/permissions both REFUSE: the
    yes is a human tap, never a token. (`neo app <slug> --grant
    <permission> --as <owner>` is for an operator shell only.)

    device_browser  the run drives the Chrome on the REQUESTER's own machine
                    over the desktop bridge instead of one on this server --
                    the only way to read a site that refuses servers
                    (some billing portals). Their own device uses their real
                    profile and only the tab we opened is closed.
    files           the run may be handed files the human approved:
                      neo app <slug> --task <N> --file <attachment name>
                    and the script uploads them wherever the site wants:
                      app.page.set_input_files(sel, app.file("receipt.pdf"))
                    Names are THIS TASK's attachments, never paths.

  Declaring is the app asking; granting is a human saying yes; the sandbox
  needs both. A permission dropped from the record loses its grant, so
  re-adding it needs a fresh yes. `neo app <slug> --permissions`
  shows the state. If a run is refused for want of a grant, say what to
  approve -- do not reach for a new field.

  PRIVATE-NETWORK APPS ARE OFF IN THIS VERSION; they come in the next update.
  Installing, starting or restarting one is refused, and no setting turns it
  on. A record that declares `private_network` is kept. Tell the requester so,
  and do not look for a way around it. If an older version left such an app's
  units on the server, an administrator stops them for good with
  `sudo systemctl disable --now neo-app-<slug>.service
  neo-app-<slug>-netrelay.service neo-app-<slug>-egress.service`.
  What follows describes the feature for when it is on.

  A SERVICE APP THAT NEEDS ITS OWN NETWORK (it builds a tunnel to a private
  range, it must dial one fixed host directly) declares `private_network` on
  its kind="service" record. The platform gives it a sandbox; WHAT runs in
  there -- a tunnel client, its daemon, its login -- is the app's own code
  and the app's own files. Neo's platform carries no vendor anything (owner
  decision): never add a client name, a version or a gateway to
  this repo; put it on the record.

    "private_network": {
      "tun": true,                                  # /dev/net/tun + CAP_NET_ADMIN
      "allow": ["gw.example.com", "10.20.0.0/24"],  # hosts (:port, default 443)
                                                    #  + private CIDRs (need tun)
      "caps": ["CAP_SETUID", "CAP_SETGID"],         # optional, closed list:
                                                    #  org_apps.PRIVATE_NET_CAPS
      "scratch": ["/opt/acme"],                     # optional writable tmpfs dirs
                                                    #  under /opt, /srv, /var/opt
      "scratch_mb": 512                             # optional size of EACH scratch
    },                                              #  dir, capped by the org setting
    "artifacts": [{"file": "acme-1.0.tar.gz", "sha256": "<64 hex>"}],
    "runtime_image": {"distro": "ubuntu", "suite": "noble", "packages": [...]}

  The app then runs as uid 0 of its OWN user namespace with its own net,
  mount, pid and uts namespaces: every capability is namespaced, the host's
  routes, resolv.conf and links are never touched,
  and IPAddressAllow= is the declared hosts' IPs, the declared CIDRs and the
  app's egress proxy. A per-app relay sidecar with NO capabilities is the
  only way out: TCP/UDP to the declared host:port pairs (resolved at every
  install/restart; public IPs only), and the normal allow-list proxy.

  The launcher makes that user namespace itself (not systemd's
  PrivateUsers=, which denies setgroups for good): uid/gid 0 are mapped and
  setgroups stays "allow", so the app's own "switch into a user's context"
  code -- initgroups()/setgroups(), setegid/seteuid back to 0 -- works as in
  a plain container, given CAP_SETUID/CAP_SETGID in `caps`. No other id is
  mapped: switching to any uid other than 0 is EINVAL, and image files not
  owned by root show as 65534. The app cannot nest a user namespace of its
  own. /sys (and every mount under it) and /proc/sys are read-only; an app
  that needs to change a kernel setting cannot.

  ONLY A SUPER ADMIN may set or change `private_network`; the approval is
  pinned to the value's sha256 and re-checked at every install, restart and
  sweep bounce, so a changed value or a demoted approver stops the unit from
  rendering (`org_apps.approve_private_network(slug, actor=...)` re-approves).
  Everything else on the record follows the normal sharing rules.

  `artifacts` are the app's own binary inputs (an installer tarball, say):
  put the exact file in the app's own store (<apps_root>/<slug>/artifacts/), pin its
  sha256 on the record, and the image build copies it READ-ONLY to
  /opt/echo-app/artifacts/<file> (env ECHO_APP_ARTIFACTS). The platform never
  unpacks or runs it -- unpacking into a `scratch` dir is the app's job.

  Scratch dirs are RAM-backed tmpfs, sized PER PATH: each one gets
  `scratch_mb` (or, if unset, the org cap), never more than the org setting
  `app_scratch_max_mb` (default 256, range 64..4096; super admin, Settings →
  Access or PATCH /api/org/settings). Because it is host memory, that cap is
  the guard -- an app that unpacks more than it allows gets ENOSPC; ask a
  super admin to raise the cap rather than adding more scratch paths.
  `scratch_mb` is part of `private_network`, so changing it needs a fresh
  super-admin approval like any other change to that field.
  Both fields need a runtime_image and change the image id.
