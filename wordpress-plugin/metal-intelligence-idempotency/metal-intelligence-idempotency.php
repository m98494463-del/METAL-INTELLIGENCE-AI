<?php
/**
 * Plugin Name: Metal Intelligence Draft Idempotency
 * Description: Authenticated, idempotent REST endpoint that can create WordPress Drafts only.
 * Version: 0.2.0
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

function metal_intelligence_tables_use_innodb() {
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

/**
 * MySQL named locks serialize a single operation across requests without
 * keeping a SQL transaction open while WordPress lifecycle hooks execute.
 * The lock name is deterministic and stays below MySQL's 64-byte limit.
 */
function metal_intelligence_operation_lock_name($operation_id) {
    return 'mi_draft_' . substr(hash('sha256', $operation_id), 0, 40);
}

function metal_intelligence_acquire_operation_lock($operation_id) {
    global $wpdb;

    $lock_name = metal_intelligence_operation_lock_name($operation_id);
    $acquired = $wpdb->get_var(
        $wpdb->prepare('SELECT GET_LOCK(%s, %d)', $lock_name, 30)
    );

    if ((string) $acquired !== '1') {
        return false;
    }

    return $lock_name;
}

function metal_intelligence_release_operation_lock($lock_name) {
    global $wpdb;

    $released = $wpdb->get_var(
        $wpdb->prepare('SELECT RELEASE_LOCK(%s)', $lock_name)
    );
    if ((string) $released !== '1') {
        error_log('metal-intelligence: operation lock release was not confirmed');
    }
}

function metal_intelligence_operation_row($table, $operation_id) {
    global $wpdb;

    return $wpdb->get_row(
        $wpdb->prepare(
            "SELECT operation_id, post_id, state FROM {$table} WHERE operation_id = %s",
            $operation_id
        )
    );
}

/**
 * Recover a post written before the operation mapping was persisted.
 *
 * The private meta is the primary recovery key. The deterministic slug is a
 * fallback for the narrow failure window after wp_posts was written but
 * before meta_input or the operation mapping completed.
 */
function metal_intelligence_find_orphaned_post($operation_id) {
    $query = array(
        'post_type' => 'post',
        'post_status' => 'any',
        'numberposts' => 2,
        'fields' => 'ids',
        'suppress_filters' => true,
    );

    $existing_ids = get_posts(
        array_merge(
            $query,
            array(
                'meta_key' => '_metal_intelligence_operation_id',
                'meta_value' => $operation_id,
            )
        )
    );

    if (count($existing_ids) > 1) {
        throw new RuntimeException('Multiple posts claim the same operation identifier.');
    }
    if (!empty($existing_ids)) {
        return (int) $existing_ids[0];
    }

    $slug = 'mi-' . str_replace('-', '', $operation_id);
    $slug_ids = get_posts(array_merge($query, array('name' => $slug)));
    if (count($slug_ids) > 1) {
        throw new RuntimeException('Multiple posts claim the operation recovery slug.');
    }
    if (empty($slug_ids)) {
        return 0;
    }

    $post_id = (int) $slug_ids[0];
    $stored_operation_id = (string) get_post_meta(
        $post_id,
        '_metal_intelligence_operation_id',
        true
    );
    if ($stored_operation_id !== '' && $stored_operation_id !== $operation_id) {
        throw new RuntimeException('The operation recovery slug belongs to another operation.');
    }

    update_post_meta($post_id, '_metal_intelligence_operation_id', $operation_id);
    return $post_id;
}

function metal_intelligence_draft_response($operation_id, $post_id, $created) {
    $post = get_post($post_id);
    if (!$post || $post->post_status !== 'draft') {
        // Mapping remains durable after COMMIT/autocommit. A non-Draft is a
        // deterministic conflict; never create a replacement post.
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

    if (!metal_intelligence_tables_use_innodb()) {
        return new WP_Error(
            'metal_intelligence_non_transactional_storage',
            'The posts, postmeta and idempotency tables must use InnoDB.',
            array('status' => 500)
        );
    }

    $lock_name = metal_intelligence_acquire_operation_lock($operation_id);
    if ($lock_name === false) {
        return new WP_Error(
            'metal_intelligence_operation_busy',
            'The Draft operation is busy; retry with the same operation_id.',
            array('status' => 503)
        );
    }

    $table = metal_intelligence_operations_table();
    $now = current_time('mysql', true);

    try {
        // Reservation is autocommitted before wp_insert_post. This ensures
        // WordPress hooks do not run inside a plugin-owned SQL transaction.
        $row = metal_intelligence_operation_row($table, $operation_id);
        if (!$row) {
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
            if ($inserted === false) {
                // A previous attempt or a duplicate request may have reserved
                // this ID. Re-read before deciding that reservation failed.
                $row = metal_intelligence_operation_row($table, $operation_id);
                if (!$row) {
                    throw new RuntimeException('Could not reserve the operation identifier.');
                }
            } else {
                $row = metal_intelligence_operation_row($table, $operation_id);
            }
        }

        if (!$row) {
            throw new RuntimeException('The operation reservation disappeared.');
        }

        if ($row->post_id !== null) {
            return metal_intelligence_draft_response(
                $operation_id,
                (int) $row->post_id,
                false
            );
        }

        // Reconcile a post created before a prior request failed while saving
        // its operation mapping. Do not invoke wp_insert_post a second time.
        $post_id = metal_intelligence_find_orphaned_post($operation_id);
        $created = false;

        if (!$post_id) {
            $slug = 'mi-' . str_replace('-', '', $operation_id);
            $post_id = wp_insert_post(
                array(
                    'post_type' => 'post',
                    'post_status' => 'draft',
                    'post_name' => $slug,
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
            $post_id = (int) $post_id;
            $created = true;
        }

        // Map after wp_insert_post and all synchronous WordPress hooks finish.
        // If this write fails, retry recovers the committed post by meta/slug.
        $updated = $wpdb->update(
            $table,
            array('post_id' => $post_id, 'state' => 'created', 'updated_at' => $now),
            array('operation_id' => $operation_id),
            array('%d', '%s', '%s'),
            array('%s')
        );
        if ($updated === false) {
            throw new RuntimeException('Could not persist the Draft operation mapping.');
        }

        $saved = metal_intelligence_operation_row($table, $operation_id);
        if (!$saved || (int) $saved->post_id !== $post_id || $saved->state !== 'created') {
            throw new RuntimeException('The Draft operation mapping could not be verified.');
        }

        return metal_intelligence_draft_response($operation_id, $post_id, $created);
    } catch (Throwable $error) {
        // No ROLLBACK: all plugin writes are autocommitted and a successful
        // wp_insert_post is recovered on retry by its operation meta/deterministic slug.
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
    } finally {
        metal_intelligence_release_operation_lock($lock_name);
    }
}
