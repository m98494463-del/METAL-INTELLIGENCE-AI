# Metal Intelligence Draft Idempotency plugin

Install this directory as a WordPress plugin and activate **Metal Intelligence Draft Idempotency**.

The Python client intentionally does not use the generic `/wp/v2/posts` create endpoint. It calls:

`POST /wp-json/metal-intelligence/v1/drafts`

The endpoint requires an authenticated WordPress user with `edit_posts` capability and accepts only `operation_id`, `title`, and `content`. The plugin hard-codes `post_status = draft`; callers cannot request publication.

## Idempotency contract

The plugin creates a custom table whose primary key is `operation_id`. It reserves the operation in autocommit mode, then creates the post and persists the operation-to-post mapping. A MySQL named lock derived from the operation ID serializes concurrent requests for the same operation. The plugin does **not** wrap `wp_insert_post` in a manual transaction: WordPress lifecycle hooks and third-party callbacks therefore do not run inside a plugin-owned transaction that may later be rolled back.

A failed request can leave a durable `creating` reservation. Retrying with the same operation ID first looks for a post carrying the private `_metal_intelligence_operation_id` meta; it also checks a deterministic operation-specific post slug to recover the narrow crash window after `wp_posts` was written but before the meta or operation mapping was saved. If a post is recovered, the plugin fills the mapping without invoking `wp_insert_post` again. The lock is released in a `finally` block; if a request dies, MySQL releases the session lock when the connection closes.

The custom table, `wp_posts`, and `wp_postmeta` must report InnoDB through `information_schema`; if an engine cannot be verified, the endpoint fails closed. If an operation is already mapped to a post which an administrator has changed from Draft or deleted, the endpoint returns HTTP 409 and does not silently create a replacement. The mapping is saved before building that response, so a post changed immediately after creation remains tied to the same operation. On the client side, 409 is a deterministic, repeatable conflict and is recorded as a terminal `conflict` status (not `uncertain`).

The plugin uses WordPress `wp_kses_post` and `sanitize_text_field`; the Python service also escapes extracted source text before sending it. Do not expose this endpoint without HTTPS. Configure an Application Password for a dedicated WordPress user that has only the required content permissions.

The plugin source is included in this repository; activation on the actual WordPress instance and a live acceptance test are deployment tasks, not CI claims.


## Acceptance-only lifecycle-hook probe

The acceptance stack mounts a small must-use plugin under `tests/acceptance/mu-plugins`. Its `wp_after_insert_post` hook records MySQL's `@@in_transaction` value for this endpoint's new Draft. The acceptance test requires that value to be `0`, proving the endpoint does not invoke WordPress post hooks inside a plugin-owned SQL transaction. This probe is only mounted in the Docker acceptance stack; it is not part of a production installation.
