# Self-Hosting On Render And Neon

## Purpose And Boundary

The checked-in [`Deploy self-hosted InKCre` workflow](../../.github/workflows/self-host-render-neon.yml) gives a repository owner a browser-only
path from a public `impl-py` fork to their own InKCre deployment. It creates or converges
two Render Docker web services against the owner's Neon project:

- `RENDER_SERVICE_PREFIX-core` runs the Python App as a Peer;
- `RENDER_SERVICE_PREFIX-postgrest` exposes the executable peer database contract.

Forking is only the distribution and onboarding mechanism. It does not make the resulting
deployment a projection of InKCre's canonical production environment, and business code
does not branch on whether a deployment is self-hosted. This profile currently selects
Render Free instances, whose sleep behavior means scheduled work and Peer leases are not
continuously available. Wake the core URL and wait for `/readyz` before an interactive
session. The deployment owner manages provider quotas and any paid plan. Neon compute can sleep separately. See [Neon](neon.md#scale-to-zero-compatibility).

The current HS256 `JWT_SECRET` grants full admitted-Peer authority. Keep it private. Do not
put it in a repository variable, README, deployment profile, App build, issue, log, or
workflow summary. A public read-only experience needs a different admission surface; a
different role name beside the same signing key does not reduce the key holder's authority.

## Browser-Only Onboarding

No local clone is required.

1. Fork this repository and enable GitHub Actions for the fork.
2. Create a Neon project and an API key that can access the project's account or organization.
   Its default branch must retain the standard `neondb` database and `neondb_owner` role.
   Copy the project ID from Neon.
3. Create a Render workspace and API key. Copy the workspace ID from the workspace Settings
   page. The fork must be publicly readable by Render, or the Render workspace must already
   be authorized to access it.
4. In the fork, open **Settings → Secrets and variables → Actions** and add the following
   repository settings.

| Kind | Exact name | Meaning |
| --- | --- | --- |
| Secret | `NEON_API_KEY` | Can resolve and mutate `NEON_PROJECT_ID` in its account or organization |
| Secret | `RENDER_API_KEY` | Can create and configure services in the selected workspace |
| Secret | `JWT_SECRET` | At least 32 bytes; owner-only Peer signing authority |
| Variable | `NEON_PROJECT_ID` | Target Neon project identity |
| Variable | `RENDER_OWNER_ID` | Target Render workspace identity |
| Variable | `RENDER_SERVICE_PREFIX` | Unique 3–40 character lowercase service prefix |

A password manager can generate the JWT value; it does not need to be derived from another
deployment secret. Do not reuse a provider API key or database password as the JWT secret.

5. Open **Actions → Deploy self-hosted InKCre → Run workflow** and select the commit/branch to
   deploy. For an existing populated branch, preserve a backup and quiesce writers before a
   contract-changing deployment. This workflow runs database convergence before either app release.
6. Read the workflow summary for the non-secret core URL, PostgREST URL, Peer ID, and exact
   commit. Keep using the repository's private `JWT_SECRET` when an admitted Peer asks for
   the signing key.

## What The Controller Owns

The [controller](../../scripts/deploy_render_neon.py) applies the exact commit to the two managed services and converges the Neon contract first. It recovers the database role credentials from managed service URLs or generates them for a new deployment. Only GitHub Actions receives the database owner URL. The workflow reports non-secret service coordinates after checking readiness and the PostgREST admission contract.

The anonymous PostgREST availability probe can retry while the new hostname starts routing. The complete authenticated probe remains one-shot because a lost response can follow a partial write.

Rerunning the workflow is convergence, not credential rotation. If an existing managed
service has lost its role-specific URL, the controller stops instead of silently changing
the database credential. A same-name service without the controller's ownership marker is
treated as a collision rather than adopted. The controller also refuses to reuse the same
service prefix for a different database coordinate. Use a different prefix for a second
deployment, or perform an explicit, coordinated rebind outside this workflow. Intentionally
rotating credentials remains an owner operation and must update the database and service
together.

## Free-Host Runtime Limits

- Render Free services can sleep independently. A browser request can wake PostgREST, but an
  expired database-published core lease cannot activate a sleeping core process. Open the
  core `/readyz` endpoint first.
- Missed Cron occurrences remain missed; waking the service does not synthesize catch-up
  jobs.
- The workflow serializes deployments per fork and disables Render auto-deploy. GitHub
  workflow dispatch is the delivery authority for the selected exact commit.
- The deployment controller does not roll back a failed first deployment. It preserves the
  database and service state so a corrected rerun can converge it.

Render documents its Free-instance sleep behavior and quotas in [Free
instances](https://render.com/docs/free), and the service/API fields used here in its
[Infrastructure as Code](https://render.com/docs/infrastructure-as-code) and [public API
reference](https://api-docs.render.com/reference/create-service).

## Cleanup

Delete the two exact Render services when the deployment is no longer wanted. Delete the
Neon project only if it is dedicated to this deployment and its data is disposable. Deleting
either is an owner-controlled destructive action; the workflow intentionally does not infer
cleanup authority from an ordinary deployment run.
