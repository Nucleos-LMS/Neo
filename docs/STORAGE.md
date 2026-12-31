# Storage

Neo makes temporary files: folders of background jobs, copies of code, installed
packages, build output. This page says what Neo deletes by itself and how you
change it.

Look at it and change it in **Settings > Storage** (super admins), with
`neo storage` on the command line, or in the server config.

## The rules

1. **Every background job gets its own temporary folder.** It goes when the job
   ends: done, failed, stopped, or cut off by a restart. The job finds it in
   `TMPDIR` and `NEO_JOB_SCRATCH`. What should stay goes to `NEO_JOB_RESULTS`, to
   the thread's attachments, or is pushed. The job's log always stays.
2. **Temporary files have a budget.** Above the start point Neo deletes the
   leftovers that were unused for longest, and stops at the target. Only files
   that can be made again count, not your documents.
3. **A file that does not fit makes Neo clean first.** The app says "making
   room" and sends the file again by itself. It is refused only if there is
   still no room. The message says what is free, what is needed and where to
   change it.
4. **Threads nobody uses lose their working files.** Neo looks once a day.

Each rule has its own switch. One cleaning runs at a time. When a cleaning cannot
reach its target it stops, says why, and waits longer before each new try.

**Never deleted:** attachments, documents, notes, databases, backups, keys, job
logs and results, files named in a chat, code that is saved nowhere else, and
anything a running job, an app or a link uses. If a setting cannot be read, Neo
deletes nothing.

**After an update:** a server that was set up before this feature keeps its quiet
threads until somebody saves a storage setting or sets rule 4 in the server
config. New servers have it on from the start. The other rules start at once.

## Change a setting

The first of these that has a value counts:

1. what is saved on the page or with the command,
2. the server config,
3. the shipped default.

```bash
neo storage                       # every setting, its value and where it comes from
neo storage set budget="50 GB" start_pct=60
neo storage reset budget
neo storage preview               # what would go; deletes nothing
neo storage clean
```

In the server config (the instance env file, `neo.env`) a setting is called
`NEO_STORAGE_` and its name in capitals, for example `NEO_STORAGE_BUDGET=50 GB`.
A changed line counts at once, without a restart. A line you delete counts after
the next restart. The older names `NEO_UPLOAD_MIN_FREE_GB` and
`NEO_UPLOAD_MIN_FREE_PCT` still work as long as `NEO_STORAGE_KEEP_FREE` is not set.

Values that cannot work, such as a target above the start point, are refused with
the reason.

## The shipped defaults

They are one table, `SHIPPED` in
[`neo/core/storage_settings.py`](../neo/core/storage_settings.py). `neo storage`
shows them. They are **starting values to change, not recommendations**: nobody
measured that they are right for your server. If you ship Neo to others, change
that table; the rules, the page and every message follow it.

## Not covered

- Reading a file counts as using it, whoever reads it. Leftovers in a folder that
  a search or a backup program reads every day are not cleaned as unused.
- Jobs do not share one download cache yet. Each package manager uses the cache
  it finds on the server.
- Temporary folders of jobs that run under another account go when their job
  ends, but they are not part of the measured total.
