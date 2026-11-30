# Release helper — Quickly

**Read this before every release; update it after every release.** Cross-check
against the actual repo state (`git log`, `git tag --sort=-v:refname | head`,
`.github/workflows/release.yml`) — evidence from the repo beats this file.

> **Run releases through the super-vibe skill (ship mode).** This file is the
> repo's release contract; super-vibe supplies the method (recon, scoping,
> independent verification, workstream commits, publish + verify). The mapping
> is: helper 1 = ship recon · helper 2 gates = ship gates **plus** the boot
> smoke and the agentic verification (helper step 4 / `.opencode/release-verify.md`)
> = ship's adversarial verification · helper 3 = ship commits · helper 4–7 =
> ship release mechanics · helper 8 = ship helper-doc step. **Super-vibe does
> not replace any step below** — if a ship run reaches tagging without one of
> these having happened, stop and do it.

> Lives at `.opencode/release-helper.md` on purpose: the **super-vibe** ship
> skill looks for exactly this path.

- **Last released version:** `v2.8.2` (tag `v2.8.2`)
- **Version source of truth:** the **git tag** — there is no version file. The
  tag is passed to the image build as `QUICKLY_VERSION` (build arg) and the app
  strips the leading `v` for the wire format; a source/dev build reports
  `unknown` and therefore never sends telemetry.
- **Registry:** Docker Hub, image `azowail/quickly` (also tagged `latest`).
- **Repo:** `origin` = `https://github.com/AbdelftahZowail/Quickly.git` (branch `main`).
- **Committed:** yes — this file is tracked in the repo as of `v2.5.0`. It was
  an untracked working-tree file before that (the release that added it did not
  commit it), so verify with `git ls-files .opencode/` before trusting this line.

## Credentials

- Docker Hub push access for `azowail/quickly` (CI secret `DOCKERHUB_USERNAME` + token).
- `git push origin main --tags` access.
- The hub write key is a **CI secret** (`QUICKLY_TELEMETRY_KEY`), injected as a
  build arg — never committed.

## Release steps (exact)

From the repo root, on `main`, with a clean release scope:

1. **Recon.** `git status`, `git log --oneline -10`, `git tag --sort=-v:refname | head`.
   Stage **explicit paths** — never `git add -A`.
2. **Gates** (all green):
   - `.venv/bin/python -m pytest tests/test_telemetry.py tests/test_email_html.py tests/test_notices.py tests/test_smtp.py tests/test_schedule_body_resolution.py -q`
   - `cd frontend && npm run build`
   - **Boot smoke (release-blocking, runs inside `release.yml`):** the `smoke`
     job boots the freshly pushed `azowail/quickly:<tag>` against a real
     PostgreSQL via `scripts/e2e_boot_smoke.sh` and fails the release if the
     container doesn't serve, or the scheduler silently falls back to
     MemoryJobStore, or credentials leak into the logs. This gate exists
     because #11 (greenlet, crash-loop) and #14 (psycopg, silent memory
     store) both shipped despite green unit tests. The same script runs on
     every PR/push via `.github/workflows/e2e.yml`.
   - (the full suite has known **pre-existing** failures unrelated to a release —
     auth/env isolation — note them, don't be blocked by them; confirm they also
     fail on a pristine `git archive HEAD` export before blaming the release)
3. **Commit** by workstream (conventional subject + a body enumerating the change
   and the gates). Keep unrelated work in separate commits.
4. **Tag:** `git tag -a v{version}` (semver; annotated, with a summary message
   like the earlier releases).
   ⚠️ **Before tagging: run the agentic verification protocol**
   (`.opencode/release-verify.md`) — spawn an independent brother agent with
   the Verifier prompt and only proceed on `VERDICT: SHIP`. v2.5.1 and v2.6.1
   shipped on the releaser's inline judgment alone; this gate is what catches
   the third bug class ("boots, serves, and is *wrong*").
5. **Push:** `git push origin main` then `git push origin v{version}` — push the
   **specific** tag, **not** `--tags` (see Gotchas: stale local tags get swept in).
   ⚠️ **The tag push DOES trigger the Release workflow now** (observed on v2.5.1
   and v2.6.0; the "pushes are suppressed here" note only held up to v2.5.0). That
   run builds + pushes the image and publishes the release with the **static**
   body. Two ways to publish:
   - *Tag push only:* watch the run, then prepend "What's New" with `gh release
     edit` (step 7) — the release is already published, so omit `--draft=false`.
   - *Explicit dispatch (preferred — gives you a draft to finish before it goes
     live):*
     ```bash
     gh workflow run release.yml --ref main \
       -f tag=v{version} -f push_image=true -f create_release=true
     gh run list --workflow=release.yml --limit 3    # find the tag-push duplicate
     gh run cancel <duplicate-id>                    # cancel it NOW, before `merge`
     gh run watch <dispatch-id> --exit-status
     ```
     Dispatch creates the GitHub Release as a **draft** (`release` `needs: merge`,
     which needs `push_image=true`).
   ⚠️ **Never leave both runs alive** — they build the same image and race on the
   manifest push in `merge`.
6. **Verify it landed:** Docker Hub shows the new tags
   (`docker buildx imagetools inspect azowail/quickly:v{version}` and `:latest`
   must share the same digest); the GitHub Release + tag page resolve
   (`git ls-remote --tags origin v{version}`). The `.env.example` asset is
   uploaded as **`default.env.example`** by `ncipollo/release-action`.
7. **Write the "What's New" — REQUIRED, not optional.** The GitHub Release body is
   what feeds the hub's version feed, which is what users see in the in-app
   **notice card** and **Settings**. The workflow ships a **static** body (Docker
   image + setup options) — it is identical every release, so it is **not** a
   changelog. `gh release edit <tag> --notes-file FILE` **replaces** the whole
   body, so concatenate instead of clobbering: keep the static Setup Options and
   put the short user-facing "What's New" on top, e.g.
   ```bash
   gh release view v{version} --json body -q .body > /tmp/body.md
   { cat /tmp/whats-new.md; echo; echo '---'; echo; cat /tmp/body.md; } > /tmp/combined.md
   # workflow_dispatch leaves the release a DRAFT: publish it in the same edit.
   gh release edit v{version} --notes-file /tmp/combined.md --draft=false --latest
   ```
   (or edit the release on github.com). See `## "What's New" is a release artifact`.
8. **Update this file** (last version in the header + a new entry under `## Releases`).

## "What's New" is a release artifact (the hub feed)

The in-app notice card and settings read the hub version feed
(`GET /v1/versions?product=quickly`). The hub sources it from **GitHub Releases**
(the hub's `HUB_GITHUB_REPO` / `HUB_GITHUB_REPOS`). A release body containing
`<!-- security -->` is flagged security-critical and surfaced **more loudly** by
the client — use it for security releases.

Consequence: **the release's notes ARE the product announcement.** So every
release gets a short, user-facing "What's New" (3–6 bullets: what's new, what
changed, anything breaking). There is no `CHANGELOG.md` to maintain — the GitHub
Release is the source of truth.

## Gotchas

- **No version file.** The tag is the version; `QUICKLY_VERSION` is injected at
  build time. Bumping a file is neither needed nor correct.
- **Response shapes are the public API.** A changed default is a major change.
  New shapes must be opt-in (`page`/`page_size`, `fields=lean`) and the old
  default kept; 2.8.0 shipped paged envelopes and lean leads as defaults and
  broke n8n/MCP clients, which 2.8.1 had to restore. `tests/test_api_compat.py`
  pins the default and opt-in shapes of every changed endpoint.
- **Dev DB exposure.** The dev compose publishes Postgres on `0.0.0.0` with
  default creds — development only; do not treat it as production. Ports:
  `docker-compose.dev.yml` → `5433`; `docker-compose-not-host.dev.yml` and
  `docker-compose.no-caddy.dev.yml` → `5434`.
- **Image rollback is a workflow, not a local push.** Docker Hub credentials
  exist only as CI secrets; `docker push`/`imagetools create` from this box
  fails with `insufficient_scope`. Run `retag.yml` (`gh workflow run retag.yml
  -f source=azowail/quickly:vX.Y.Z -f target=azowail/quickly:latest`) and
  confirm both digests match.
- **`brag-output/`-style media must never be committed.** Stage explicit paths.
- **`app/database.py` owns migrations** (`Base.metadata.create_all`; new columns
  are added with idempotent `ALTER TABLE … ADD COLUMN IF NOT EXISTS`). Any schema
  change ships in the release commit.
- ⚠️ **A tag push DOES trigger the Release workflow (as of v2.5.1).** The older
  "pushes are suppressed in this environment" behavior only held up to v2.5.0;
  both v2.5.1 and v2.6.0 produced a `push`-triggered run alongside the dispatch.
  If you dispatch as well, cancel one of the two **immediately** — they race on
  the manifest push in `merge`. (v2.6.0 kept the dispatch run, so the release
  started as a draft, and cancelled the push run.)
- ⚠️ **Use `git push origin v{version}`, not `--tags`.** This checkout carried
  local-only older tags; `--tags` swept them onto the remote (v2.5.0: v1.0.7,
  v1.1.0–v1.1.3, v1.1.5, v1.1.6). Harmless here (their GitHub Releases already
  existed and nothing triggered), but avoid it.
- **Hidden assets get renamed.** `ncipollo/release-action` uploads `.env.example`
  as `default.env.example`.
- **`n8n-node/dist` is gitignored but tracked.** `git add n8n-node/dist` refuses
  the path; stage the tracked file with `git add -f n8n-node/dist/<file>` after
  `npm run build` in `n8n-node`.
- **The hub caches the version feed for 900 s** (`HUB_RELEASES_CACHE_SECONDS`).
  Restart `quickly-hub-hub-1` after publishing to surface the new version in the
  in-app notice without waiting.
- **The telemetry key is baked into the public image by design** (`Dockerfile`
  `ENV QUICKLY_TELEMETRY_KEY`), so `docker`'s `SecretsUsedInArgOrEnv` build
  warnings (`Dockerfile#59`, `#60`) are expected — it is a low-privilege
  ingestion filter, not a credential.

## Releases

- **v2.8.2** (2026-11-30) — lead timeline and campaign table fixes. Lead
  interactions now match synced Gmail/Office 365 mail by address (From/To, Cc
  for Gmail) instead of only threads Quickly started, so mail sent or received
  outside the app appears; a campaign send is skipped when the mailbox copy
  carries the same Message-Id, and mail from a third party with the lead in
  To/Cc stays inbound. Events add `channel`, `inbox_id`, `message_id`,
  `thread_id`. The lead page renders interactions as expandable rows with a
  per-email Unibox deep link (`/unibox?thread=…&inbox=…`); the generic "Open
  Unibox" button is gone. Address matching is an unindexed scan, so unpaginated
  lead lists cap it at 200 leads per response (the single lead endpoint always
  runs it; a participant index is the planned follow-up). `GMAIL_METADATA_HEADERS`
  now includes `Cc`. Campaign leads table truncates long custom values (#25).
  Gates: 137 targeted, full suite 963/34/5, frontend build, boot smoke PASS;
  independent verifier `VERDICT: SHIP`, then two scoped delta re-checks (direction
  classifier, channel field, notes wording, duplicate-email batch mapping, Cc
  header, docs) also SHIP. Dispatch run `46451190242` succeeded; tag-push
  duplicate `46451143847` cancelled. Image digest
  `sha256:cd23d1ff13ae1d7dcb420a433e6364f51d25034299b704689a0eec1f0a1df6d1`
  == `:latest`; hub feed lists 2.8.2 first; #25 closed.
- **v2.8.1** (2026-11-30) — API compatibility patch for v2.8.0. Every changed
  shape defaults to v2.7.0 again: campaigns list and campaign queue are plain
  arrays unless `page`/`page_size` is sent; `/leads` returns full
  `LeadResponse` objects unless `fields=lean` or `limit` is sent;
  `analytics/daily` is global when `campaign_id` is absent and accepts any
  number of ids; schedule `limit` is back to 1000/5000; bulk endpoints chunk
  any explicit-id count; MCP `list_leads` returns the full array unless paged.
  The bundled frontend and n8n node already send the opt-in parameters.
  `latest` was rolled back to v2.7.0 before this release with the new
  `retag.yml` workflow, and v2.8.0's notes carry a compatibility warning.
  Gates: `tests/test_api_compat.py` pins both directions (8), full suite
  954/34/5, boot smoke PASS, frontend build. Independent verifier
  `VERDICT: SHIP` on the patch and again on the delta (MCP default, daily id
  cap, docs). Dispatch run `46423721421` succeeded; tag-push duplicate
  `46423685332` cancelled. Image digest
  `sha256:1b2d8a82345c864ebebd81032e39ff8c5e7e1ff2d02877a3a965b348f1c77a1b`
  == `:latest`; hub feed restarted and lists 2.8.1 first.
- **v2.8.0** (2026-11-30) — queue hardening and fail-safe release. Atomic
  chunked rebuild (never empties the queue, past the 32,767 bind-param limit;
  verified at 120,000 enrollments), 45-day rolling horizon with a daily
  extension job, rule 6 start-day fix (only the next unsent step decides the
  day), reply-scoped repair, queue audit with a scored classic trial and a
  win-based latch, Settings engine switch, `queue`/`errors` telemetry blocks,
  analytics rewrite, paginated campaigns/schedule/campaign-queue, async CSV
  import API, durable webhooks, retention defaults (365/90/30), backup/restore
  hardening. Breaking: campaigns and campaign-queue envelopes, lean
  `/leads` and `/leads/page` items, bulk explicit-id caps, `analytics/daily`
  requires `campaign_id`, schedule limits 200/1000, MCP `list_leads` envelope.
  Gates: targeted 122, full suite 947/34/5 (the five confirmed on a pristine
  v2.7.0 export), frontend build, boot smoke PASS. Independent verification ran
  four passes; the last blocked on two n8n/doc details (getQueue truncation,
  bulk-selection cap wording), fixed and self-checked (tsc outDir diff,
  targeted suites) on the releaser's cost call. Tag push triggered the release
  workflow as documented; the duplicate push run was cancelled and the dispatch
  run published the draft with What's New.
- **v2.7.0** (2026-11-23) — security and setup release. Printed one-time setup
  code gates the first admin (password, Google, Microsoft) and pre-setup restore;
  the login page shows only the code field until verified. Email-or-username
  login with per-IP/per-account throttling and trusted-proxy client IPs
  (`QUICKLY_TRUSTED_PROXIES`). Microsoft app login matches `tid:oid` from the
  id_token (consumer tenants refused, optional tenant pin, legacy subjects
  upgraded in place); Google requires a verified email. SSRF guards on webhooks,
  backup webhooks, Beacon, health/tracking probes and custom verification URLs
  (IPv4-mapped, NAT64, 6to4; no redirects). App sign-in OAuth tokens encrypted at
  rest; quiet logs by default (`QUICKLY_DEBUG_MAIL_LOGS`,
  `QUICKLY_DEBUG_SCHEDULE`). Pre-send decision hook (allow/hold/deny) configured
  in Settings with dispatch-time SSRF re-check and an encrypted signing secret.
  Markdown notices/release notes; independent `QUICKLY_NOTICES` switch; telemetry
  opt-out from Settings sends one anonymous count. PR #18 recorded via
  `git merge -s ours` merge commit `d6192a5` (reimplemented in `0e12943`).
  Gates: targeted + new-change suites passed (the same 6 documented pre-existing
  failures confirmed on a pristine export), `vite build` clean, boot smoke and
  `e2e_setup_flow` PASS, independent verifier `VERDICT: SHIP` (the first attempt
  BLOCKED an overclaimed encryption bullet, corrected in `708ba63`). Dispatch run
  `45202128832` succeeded (build×2, merge, smoke, release); tag-push duplicate
  `45202106565` cancelled. Image `azowail/quickly:v2.7.0` == `:latest`, digest
  `sha256:3da9031bb455a4795c8a64798da725c2f1d7c91d37df98718b0d7ba680155fd7`;
  release https://github.com/AbdelftahZowail/Quickly/releases/tag/v2.7.0
  (published, latest, body carries `<!-- security -->`).
- **v2.6.2** (2026-11-07) — lead-import dedup fixes (#16, #17): the dedup
  existence checks in `bulk_add_leads_to_campaign` / `import_campaign_leads`
  now use `scalars().first()`, so a lead already enrolled in 2+ campaigns is
  skipped as `already_enrolled` instead of raising `MultipleResultsFound`
  (HTTP 200 with `added=0, errors=1`); the Add-leads Single form now sends
  `skip_duplicates`, reports the server outcome instead of always toasting
  "Lead added", and a fully refused bulk paste keeps its text. Bulk toast
  prints real `added`/`already_enrolled` counts (red at `added=0`). Regression
  tests added for both routes and the `skip_duplicates=false` path.
  Release scope note: tag `v2.6.1` (2c17bc7) precedes four docs/CI commits
  (boot-smoke gate, agentic-verification gate, helper binding, v2.6.1 record),
  so `v2.6.1..HEAD` was 6 commits — none user-visible. Gates: 130 targeted
  tests passed (1 documented pre-existing failure), `vite build` clean, and the
  independent verifier built the image, ran `e2e_boot_smoke` (E2E PASS) and
  live-probed both fixes before returning `VERDICT: SHIP`. Dispatch run
  `42338332496` succeeded (build×2, merge, smoke, release); the tag-push
  duplicate `42338317577` was cancelled. Image `azowail/quickly:v2.6.2` ==
  `:latest`, digest `sha256:cec1191a…`; release
  https://github.com/AbdelftahZowail/Quickly/releases/tag/v2.6.2.
  Issues #16/#17 auto-closed by the `Fixes #…` commit lines on main.
- **v2.6.1** (2026-10-28) — fix(scheduler): name the sync job-store driver
  explicitly (#14): since SQLAlchemy 2.1 a bare `postgresql://` URL defaults to
  the psycopg (v3) driver (not installed), so SQLAlchemyJobStore failed to
  build and APScheduler silently fell back to MemoryJobStore on every
  PostgreSQL deployment; also stopped logging `user:password` from the sync
  URL, and added `tests/test_scheduler_jobstores.py` (engine construction
  needs no database). Reproduced in a venv before fixing, like v2.5.1's
  greenlet fix. Dispatch duplication hit AGAIN (one `gh workflow run` call →
  two runs 2s apart; duplicate `40689680453` cancelled, keeper `40689676399`).
  Published via explicit dispatch. Image `azowail/quickly:v2.6.1` == `:latest`,
  digest `sha256:938c284a…`;
  release https://github.com/AbdelftahZowail/Quickly/releases/tag/v2.6.1.
- **v2.6.0** (2026-10-28) — paginated lead management (#13, carried from #8): the
  Leads page and a campaign's Leads tab paginate server-side (100/page) with search
  over email/name/company/domain, "select all N matching" with per-lead exclusions,
  and bulk remove-from-campaign / bulk delete. Ships @tuancrabit's contribution
  unchanged plus fixes for the three blocking review issues (broken CSV export,
  select-all bulk actions that no-opped, campaign select-all removing leads outside
  the active filter — now fails closed with a 400). Gates: 101 targeted tests
  passed, `vite build` clean. Tag push triggered a run AND the dispatch triggered
  one; the push run was cancelled to avoid the manifest race, the dispatch run
  created a draft, then `gh release edit --draft=false --latest` added "What's New"
  and published. Image `azowail/quickly:v2.6.0` == `:latest`, digest
  `sha256:6582103e…`; release
  https://github.com/AbdelftahZowail/Quickly/releases/tag/v2.6.0.
- **v2.5.1** (2026-10-28) — fix(deps): `sqlalchemy[asyncio]` so `greenlet` ships
  in fresh builds — `v2.5.0`/`latest` images crash-looped at startup with
  `ImportError: The SQLAlchemy asyncio module requires that the Python 'greenlet'
  library is installed` (SQLAlchemy 2.1.x no longer installs greenlet
  implicitly). #11 by fsioni, merged after local repro of the failure and the
  fix; the CLA workflow/agreement/store + its bot comments were removed the
  same day, so the PR merged despite an unrecorded signature. Published via
  `gh workflow run` (tag push did not trigger Actions); image
  `azowail/quickly:v2.5.1` == `:latest`, digest `sha256:ff227c84…`;
  release https://github.com/AbdelftahZowail/Quickly/releases/tag/v2.5.1.
  ⚠️ One `gh workflow run` call dispatched THREE concurrent duplicate runs —
  cancel extras fast (`gh run cancel`), duplicate builds race on the manifest
  push in `merge`.
- **v2.5.0** (2026-10-18) — anonymous opt-out usage telemetry (heartbeat + hub),
  in-app notices/version check proxying the public hub feeds, HTML email-spacing
  normalisation shared by previews/sends, `{{random}}` template variable, and a
  test-email provider-credential fix. Also committed this helper doc.
  Published via `gh workflow run` (tag push did not trigger Actions); image
  `azowail/quickly:v2.5.0` == `:latest`, digest `sha256:544e80c0…`;
  release https://github.com/AbdelftahZowail/Quickly/releases/tag/v2.5.0.
