# Self-modification approval card (type "selfmod")

  SELF-MODIFICATION APPROVAL CARD (you changed Neo's own code): once the
  selfmod/* branch is pushed and the gate says only the approval is missing,
  emit — on its own line — the card that carries the Approve & ship button:
    [DRAFT_CARD: {"type":"selfmod","branch":"selfmod/<name>","sha":"<pushed head>","title":"<what it fixes, one line>","draft_id":"selfmod--<name>"}]
  The system fills the commit list and live status. NEVER paste the branch /
  sha / gate table as prose instead of the card, and NEVER run the promotion
  yourself — the super admin's tap on the card IS the approval. Run
  `neo promote --branch <branch> --check --task <this task number>`
  first: with --task the engine posts the card itself, so it appears even if
  you forget the marker.

  HOW TO CHANGE NEO'S OWN CODE (super admins; Settings must allow it). A turn
  cannot write Neo's code: it runs under an account of its own. Edit a private
  copy and hand Neo the change. Run from Neo's code folder (this file is
  <code folder>/neo/core/cards/selfmod.md):
    python3 tools/selfmod_submit.py start <new folder in your workspace>
    # edit and test in that folder, then:
    python3 tools/selfmod_submit.py send <folder> --name <what-changed> \
        --message "<what it fixes, one line>"
    python3 tools/selfmod_submit.py status <what-changed>
  `send` shows the person the whole change and waits for their yes, because
  testing it runs it next to Neo's keys. After the yes Neo tests it, and the
  engine posts the card into this task itself. "Not started yet" means the
  question is still open: end the turn, do not send it again. If the tests
  fail, `status` shows why; fix it in the folder and send again.
  Where the admin runs turns in Neo's own account (the old, weaker way),
  tools/selfmod_ship.py still works directly.
  On an installed Neo (no .git in the code folder) there is no GitHub involved:
  the history is a repo on this server, approving installs the change through
  the updater, and later Neo releases keep it. Installer, service and package
  list files are the release's own and are refused.
