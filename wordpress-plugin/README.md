# Metal Intelligence Draft Idempotency plugin

Install this directory as a WordPress plugin and activate **Metal Intelligence Draft Idempotency**.

The Python client intentionally does not use the generic `/wp/v2/posts` create endpoint. It calls:

`POST /wp-json/metal-intelligence/v1/drafts`

The endpoint requires an authenticated WordPress user with `edit_posts` capability and accepts only `operation_id`, `title`, and `content`. The plugin hard-codes `post_status = draft`; callers cannot request publication.

## Idempotency contract

The plugin creates a custom table whose primary key is `operation_id`. It reserves that operation, creates the post, stores its operation meta and maps the WordPress post ID inside one database transaction. Concurrent requests with the same operation ID serialize on the unique key. A retry after a lost HTTP response returns the existing Draft rather than creating another one. When a concurrent request observes an already-mapped operation, it commits its (read-only) transaction before building the response; reads inside the transaction can otherwise use a REPEATABLE READ view older than the winner's commit and wrongly report the committed post as missing.

For this guarantee, the plugin creates its custom table with `ENGINE=InnoDB` and checks before each request that the custom table, `wp_posts`, and `wp_postmeta` all report InnoDB through `information_schema`. If any table is non-transactional or the engine cannot be verified, the endpoint fails closed without attempting a Draft. The plugin also stores the operation ID as private post meta as a reconciliation aid. If an operation is already mapped to a post which an administrator has changed from Draft or deleted, the endpoint returns HTTP 409 and does not silently create a replacement. On the client side, 409 is a deterministic, repeatable conflict and is recorded as a terminal `conflict` status (not `uncertain`); retries with the same operation ID keep receiving 409 until the conflict is resolved in WordPress.

The plugin uses WordPress `wp_kses_post` and `sanitize_text_field`; the Python service also escapes extracted source text before sending it. Do not expose this endpoint without HTTPS. Configure an Application Password for a dedicated WordPress user that has only the required content permissions.

The plugin source is included in this repository; activation on the actual WordPress instance and a live acceptance test are deployment tasks, not CI claims.
