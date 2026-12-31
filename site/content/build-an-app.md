---
title: Make your own app
description: Build a small app for Neo 3.7: its record, a script, permissions, and how to test it.
eyebrow: Build an app
heading: Make <em>your own app</em>.
lede: An app teaches Neo one job it can repeat. It has a short record that describes it and, usually, a script that does the work.
---

## The easy way: ask Neo {#ask-neo}

You do not need to write code. Open **Apps**, choose **Add app**, then **Build a Neo app**. This starts a task where you describe what you want, and Neo builds it.

<!-- fact: web/src/pages/IntegrationsPage.tsx :: Describe it and Neo builds it in a task -->

![A thread. Someone asks for an app that picks whose turn it is to make the tea. Neo answers that the app is ready and shows its card.](app-ready.webp) A finished app in the thread where it was asked for. This thread is a made-up example.

![The Tea rota app with a field for names, a field for the week, and the result: this week the tea is made by Bo.](app-open.webp) The app itself.

The rest of this page explains what gets made, so you can check it or write it yourself. The example picks whose turn it is to make the tea.

## 1. The record {#record}

The record says what the app is:

```json
{{file: example/tea_rota.json}}
```

- `slug` is the app's short name. Use 2 to 41 lowercase letters, numbers or underscores, starting with a letter.
- `display_name` is what people see.
- `kind` is `app` for a script of your own. An app that signs in to a service uses another kind, such as `api_key`.
- `identity_mode` says whose connection it uses: `personal`, `org` or `split`.

<!-- fact: neo/domain/org_apps.py :: _SLUG_RE = re\.compile\(r"\^\[a-z\]\[a-z0-9_\]\{1,40\}\$"\) -->

Neo refuses a record with a field it does not know. A new app starts private, so only you can see it. Guests cannot make apps.

If the script needs the internet, list the sites it may reach in `egress_domains`. Each entry covers the whole domain and its subdomains. The service addresses in the record, such as `api_base_url`, are allowed too. The script can reach nothing else.

<!-- fact: neo/domain/org_apps.py :: "egress_domains" -->

## 2. The script {#script}

The script is one Python file with a function called `run`:

```python
{{file: example/tea_rota.py}}
```

- `app.params` holds the values given for this run. They arrive as text, so the example turns the week into a number.
- `app.log` writes a line you can read afterwards.
- What `run` returns is the result.

Scripts can also use `app.read` and `app.write` for temporary files during one run, and `app.card` to show a card. The files are not there in the next run. `app.secret` holds the key of the app's connection. It is empty until one is connected.

<!-- fact: neo/domain/app_harness.py :: def read\( -->
<!-- fact: neo/domain/app_harness.py :: def write\( -->
<!-- fact: neo/domain/app_harness.py :: def card\( -->
<!-- fact: neo/domain/app_harness.py :: self\.secret = identity -->

Neo checks a script before it stores it. The script can be up to 64 KB, and it cannot start other programs, open network sockets directly or use `open()`. Each time you save, Neo keeps a new version. Only the app's owners or a super admin can change the script.

<!-- fact: neo/domain/app_automations.py :: MAX_SOURCE_BYTES = 64 \* 1024 -->
<!-- fact: neo/domain/app_automations.py :: _FORBIDDEN_IMPORTS = \{"subprocess", "ctypes", "socket" -->
<!-- fact: neo/domain/app_automations.py :: or a super admin can change its script -->

## 3. Permissions {#permissions}

Most apps need none. If yours needs more, the record asks for it under `permissions`:

- `files` lets a run use the files attached to that run.
- `device_browser` runs the app in the browser on your own computer. It works only for the kind `browser_session`.
- `voice_events` lets it react while you talk to Neo.
- `home_vm` lets it use the browser in a Neo virtual machine on your Mac.
- `host_loopback` lets an app of the kind `service` reach other programs on the server. Grant it only to an app you trust as much as Neo itself.

<!-- fact: neo/domain/org_apps.py :: "device_browser":\n -->
<!-- fact: neo/domain/org_apps.py :: _PERMISSION_KINDS = \{"device_browser": \("browser_session",\),\s*"host_loopback": \("service",\)\} -->
<!-- fact: neo/domain/app_runner.py :: "login_url", "warm_url", "api_base_url" -->
<!-- fact: neo/domain/app_runner.py :: run_dir = RUNS_ROOT / f"\{slug\}-\{int\(time\.time\(\)\)\}-\{run_id\}" -->
<!-- fact: neo/domain/org_apps.py :: "files":\n -->
<!-- fact: neo/domain/org_apps.py :: "voice_events":\n -->
<!-- fact: neo/domain/org_apps.py :: "home_vm":\n -->
<!-- fact: neo/domain/org_apps.py :: Grant it only to an app you trust as much -->

Asking is not enough. A person has to grant each one on the app's settings page, under **Permissions**.

## 4. Store it and test it {#test}

Ask Neo to do this in the task where you are building the app: "Store this script for the app and run it with Ana, Bo and Cy for week 7." These are the commands Neo uses. They work inside a Neo task, not in your own terminal:

```text
neo app tea_rota --set-script tea_rota.py --kind python --as you@yourcompany.com
neo app tea_rota --task 12 --param names="Ana,Bo,Cy" --param week=7
```

<!-- fact: tools/app_run.py :: "--set-script" -->
<!-- fact: tools/app_run.py :: "--kind", default="playwright-python" -->
<!-- fact: tools/app_run.py :: "--as", dest="actor" -->
<!-- fact: tools/app_run.py :: "--param", action="append" -->
<!-- fact: tools/neo_cli.py :: "app": +\("tools/app_run\.py" -->

`12` stands for the number of your task. The run prints the log, then the result:

```text
{{example-output}}
```

This output comes from running the example when these pages were built. Try bad values too. With a week that is not a number, this script stops with an error, and the run is marked as failed.

### Where a run happens {#sandbox}

A stored script runs in a closed-off space on the server, under its own account. It cannot see Neo's data or other people's files. It can use the internet only for the sites in its record. A run stops after 10 minutes and can use up to 2 GB of memory.

<!-- fact: neo/domain/app_runner.py :: setting\("APP_RUN_TIMEOUT", "600"\) -->
<!-- fact: neo/domain/app_runner.py :: "MemoryMax=2G" -->
<!-- fact: neo/domain/app_runner.py :: "ProtectSystem=strict" -->
<!-- fact: neo/domain/app_runner.py :: "IPAddressDeny=any" -->

## 5. Share it {#share}

Open the app's settings page. Under **Visible to**, choose **Just me**, **My org** or **Org + guests**. You can also share it with single people or groups under **Shared with**.

![The settings page of the Tea rota app with its link, who can see it, who it is shared with and its owners.](app-settings.webp) The settings page of an app.

Seeing an app does not give someone your sign-in. See [who can use a connection](/docs/apps/#who-can-use).

A person who can see the app but does not own it can choose **Make my own copy** or **Suggest a change**.
