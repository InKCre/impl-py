---
description: Install, configure, and operate the Python Memos Extension.
---

# Memos on Core

The Python Distribution exposes the Memos-compatible backend under the selected Core's `/memos`
route. A configured `personal_access_token` is
`memos_pat_` followed by exactly 32 ASCII letters or digits. A null value does not authorize any
client's protected requests.

Use the `core.extension.management.v2` capability to select an exact Python distribution/version
for `inkcre/memos`, then `patch_config` and `enable` on the intended Core. The selection and
enabled intent belong to that Peer; shared configuration remains available to all Peers.
Configuration can be saved before enablement.
The Core validates the complete resulting config, persists it, and updates the live Extension.
Memos authentication reads the current saved configuration on each protected request, including
valid configuration saved by another admitted Peer through the ordinary Config interface.

The PAT is deployment configuration, not an OAuth session or a user-account token store. Replacing
or revoking it takes effect on subsequent protected requests and affects every connected client.
Keep it out of logs, URLs, screenshots, and public documentation artifacts.

## Attachment storage

Set `attachment_storage_id` to the integer ID of a writable Storage instance in the same
information base. The Core serving Memos must be able to use that Storage. Set the field to
`null` to use the built-in PostgreSQL binary storage. Saving the field changes subsequent
uploads. Existing attachments continue to use their original Storage instance. Keep those
instances available for downloads and deletion.

An upload returns HTTP 409 if the selected instance is missing, read-only, or has no available
handler on that Core. Check the instance configuration and enable its Storage extension on the
serving Core if needed. This Memos distribution requires Host SDK 0.3.7 or newer within the 0.3
series. Update Memos on every Core that serves the same information base before saving the
updated configuration. Earlier Memos versions reject the new field in the shared configuration.

## Client connection

Set Core's `http_public_base_url` to the externally reachable base URL. The client-facing server
address appends `/memos`; a deployment mounted below a base path must retain that path. HTTPS
termination and any necessary forwarding remain deployment responsibilities. The Extension does
not create tunnels or make a private address reachable from a phone.

The Web setup reads the complete address through the Memos-owned `memos.connection.v1` Peer
capability. It does not interpret Core's Peer configuration. That read requires a Peer JWT and
returns only the Server URL; it does not test the phone's connectivity or expose the PAT.

For a non-mutating authentication check, request `GET /memos/api/v1/auth/me` with the PAT as a Bearer
token. This proves the route and token work from that caller, not that every Memos client is
compatible. The public instance profile does not require a PAT and is not an authentication check.

Enablement mounts the Extension's routes; disablement withdraws them. Installation, the per-Peer
enabled intent, and the running process remain separate states. Runtime and graph implementation
details are maintained in the producer's Memos Unit TDD, not duplicated in this operator guide.
