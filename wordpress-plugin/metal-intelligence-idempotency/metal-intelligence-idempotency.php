<?php
/**
 * Plugin Name: Metal Intelligence Draft Idempotency
 * Description: Authenticated, idempotent REST endpoint that can create WordPress Drafts only.
 * Version: 0.1.0
 */

if (!defined('ABSPATH')) {
    exit;
}

function metal_intelligence_operations_table() {
    global $wpdb;
    return $wpdb->prefix . 'metal_intelligence_operations';
}

function metal_intelligence_activate_plugin() {
    global $wpdb;
    require_once ABSPATH . 'wp-admin/includes/upgrade.php';

    $table = metal_intelligence_operations_table();
    $charset_collate = $wpdb->get_charset_collate();
    $sql = "CREATE TABLE {$table} (
        operation_id char(36) NOT NULL,
        post_id bigint(20) unsigned NULL,
        state varchar(20) NOT NULL,
        created_at datetime NOT NULL,
        updated_at datetime NOT NULL,
        PRIMARY KEY  (operation_id),
        UNIQUE KEY post_id (post_id)
    ) ENGINE=InnoDB {$charset_collate};";

    dbDelta($sql);
}
register_activation_hook(__FILE__, 'metal_intelligence_activate_plugin');

function metal_intelligence_register_routes() {
    register_rest_route(
        'metal-intelligence/v1',
        '/drafts',
        array(
            'methods' => WP_REST_Server::CREATABLE,
            'callback' => 'metal_intelligence_create_draft',
            'permission_callback' => function () {
                if (!current_user_can('edit_posts')) {
                    return new WP_Error(
                        'metal_intelligence_forbidden',
                        'The authenticated user cannot create posts.',
                        array('status' => 403)
                    );
                }
                return true;
            },
            'args' => array(
                'operation_id' => array('required' => true, 'type' => 'string'),
                'title' => array('required' => true, 'type' => 'string'),
                'content' => array('required' => true, 'type' => 'string'),
            ),
        )
    );
}
add_action('rest_api_init', 'metal_intelligence_register_routes');

function metal_intelligence_tables_are_transactional() {
    global $wpdb;

    $required_tables = array(
        $wpdb->posts,
        $wpdb->postmeta,
        metal_intelligence_operations_table(),
    );

    foreach ($required_tables as $table_name) {
        $engine = $wpdb->get_var(
            $wpdb->prepare(
                'SELECT ENGINE FROM information_schema.TABLES '
                . 'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s',
                $table_name
            )
        );
        if (strtoupper((string) $engine) !== 'INNODB') {
            return false;
        }
    }

    return true;
}

function metal_intelligence_draft_response($operation_id, $post_id, $created) {
    $post = get_post($post_id);
    if (!$post || $post->post_status !== 'draft') {
        // برای رسیدگی اپراتور: کدام operation به کدام پست با چه وضعیتی تعارض دارد.
        error_log(sprintf(
            'metal-intelligence: conflict operation_id=%s post_id=%d actual_status=%s',
            $operation_id,
            (int) $post_id,
            $post ? $post->post_status : 'missing'
        ));
        return new WP_Error(
            'metal_intelligence_existing_not_draft',
            'The operation is already associated with a post that is not a Draft.',
            array('status' => 409)
        );
    }

    return new WP_REST_Response(
        array(
            'operation_id' => $operation_id,
            'id' => (int) $post_id,
            'status' => 'draft',
            'link' => get_permalink($post_id),
            'created' => (bool) $created,
        ),
        $created ? 201 : 200
    );
}

function metal_intelligence_create_draft(WP_REST_Request $request) {
    global $wpdb;

    $operation_id = strtolower(trim((string) $request->get_param('operation_id')));
    if (!preg_match('/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/', $operation_id)) {
        return new WP_Error(
            'metal_intelligence_invalid_operation',
            'operation_id must be a UUIDv4.',
            array('status' => 400)
        );
    }

    $title = sanitize_text_field((string) $request->get_param('title'));
    $content = wp_kses_post((string) $request->get_param('content'));
    if ($title === '' || $content === '') {
        return new WP_Error(
            'metal_intelligence_invalid_content',
            'A non-empty title and content are required.',
            array('status' => 400)
        );
    }

    if (!metal_intelligence_tables_are_transactional()) {
        return new WP_Error(
            'metal_intelligence_non_transactional_storage',
            'The posts, postmeta and idempotency tables must use InnoDB.',
            array('status' => 500)
        );
    }

    $table = metal_intelligence_operations_table();
    $now = current_time('mysql', true);

    // All participating WordPress tables must use a transactional engine (InnoDB).
    // The operation reservation, post, post meta and mapping row commit atomically.
    if ($wpdb->query('START TRANSACTION') === false) {
        return new WP_Error(
            'metal_intelligence_transaction_failed',
            'Could not begin the Draft transaction.',
            array('status' => 500)
        );
    }

    try {
        $inserted = $wpdb->insert(
            $table,
            array(
                'operation_id' => $operation_id,
                'state' => 'creating',
                'created_at' => $now,
                'updated_at' => $now,
            ),
            array('%s', '%s', '%s', '%s')
        );

        // A duplicate primary key waits for a concurrent transaction, then the
        // locking read below observes its committed post_id.
        $row = $wpdb->get_row(
            $wpdb->prepare(
                "SELECT operation_id, post_id, state FROM {$table} WHERE operation_id = %s FOR UPDATE",
                $operation_id
            )
        );
        if (!$row) {
            throw new RuntimeException('Could not reserve the operation identifier.');
        }

        if ($row->post_id !== null) {
            // پایان تراکنش پیش از ساختن پاسخ. خواندن‌های سازگار داخل این تراکنش
            // ممکن است با read view قدیمی‌تر از کامیت تراکنش برنده کار کنند و
            // پستِ کامیت‌شده را «یافت‌نشده» ببینند (409 اشتباه). در autocommit
            // خواندن‌ها دادهٔ جاری می‌بینند. تراکنشِ ما در این مسیر تغییری
            // ثبت نکرده است، پس COMMIT فقط قفل‌ها را آزاد می‌کند.
            if ($wpdb->query('COMMIT') === false) {
                throw new RuntimeException('Could not commit the existing Draft result.');
            }
            return metal_intelligence_draft_response(
                $operation_id,
                (int) $row->post_id,
                false
            );
        }

        // Recovery path for a previously interrupted operation. The surrounding
        // transaction ensures post + meta + operation mapping cannot partially commit.
        $existing_ids = get_posts(
            array(
                'post_type' => 'post',
                'post_status' => 'any',
                'numberposts' => 1,
                'fields' => 'ids',
                'meta_key' => '_metal_intelligence_operation_id',
                'meta_value' => $operation_id,
                'suppress_filters' => true,
            )
        );
        if (!empty($existing_ids)) {
            $post_id = (int) $existing_ids[0];
            $updated = $wpdb->update(
                $table,
                array('post_id' => $post_id, 'state' => 'created', 'updated_at' => $now),
                array('operation_id' => $operation_id),
                array('%d', '%s', '%s'),
                array('%s')
            );
            if ($updated === false) {
                throw new RuntimeException('Could not reconcile the existing Draft.');
            }
            // نگاشت پیش از پاسخ کامیت می‌شود؛ پس عملیات حتی وقتی پست بازیابی‌شده
            // دیگر Draft نیست (409) هم به همان پست متصل می‌ماند و پاسخ با
            // خواندن‌های جاری (پس از پایان تراکنش) ساخته می‌شود.
            if ($wpdb->query('COMMIT') === false) {
                throw new RuntimeException('Could not commit the recovered Draft result.');
            }
            return metal_intelligence_draft_response($operation_id, $post_id, false);
        }

        $post_id = wp_insert_post(
            array(
                'post_type' => 'post',
                'post_status' => 'draft',
                'post_title' => $title,
                'post_content' => $content,
                'meta_input' => array(
                    '_metal_intelligence_operation_id' => $operation_id,
                ),
            ),
            true
        );
        if (is_wp_error($post_id) || !$post_id) {
            throw new RuntimeException('WordPress could not create the Draft.');
        }

        $updated = $wpdb->update(
            $table,
            array('post_id' => (int) $post_id, 'state' => 'created', 'updated_at' => $now),
            array('operation_id' => $operation_id),
            array('%d', '%s', '%s'),
            array('%s')
        );
        if ($updated === false) {
            throw new RuntimeException('Could not persist the Draft operation mapping.');
        }
        if ($wpdb->query('COMMIT') === false) {
            throw new RuntimeException('Could not commit the Draft transaction.');
        }

        return metal_intelligence_draft_response($operation_id, (int) $post_id, true);
    } catch (Throwable $error) {
        $wpdb->query('ROLLBACK');
        // ریشهٔ خطا برای اپراتور ثبت می‌شود؛ پاسخ بدون جزئیات داخلی می‌ماند.
        error_log(sprintf(
            'metal-intelligence: draft failed operation_id=%s error_type=%s',
            $operation_id,
            get_class($error)
        ));
        return new WP_Error(
            'metal_intelligence_draft_failed',
            'The Draft operation failed and can be retried with the same operation_id.',
            array('status' => 500)
        );
    }
}
