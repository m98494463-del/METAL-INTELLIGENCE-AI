<?php
/**
 * Acceptance-only probe: record whether a new post's lifecycle hook runs
 * while MySQL reports an active transaction.
 */
add_action(
    'wp_after_insert_post',
    function ($post_id, $post, $update, $post_before) {
        if ($update || !$post || $post->post_type !== 'post') {
            return;
        }

        $operation_id = (string) get_post_meta(
            $post_id,
            '_metal_intelligence_operation_id',
            true
        );
        if (!preg_match(
            '/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/',
            $operation_id
        )) {
            return;
        }

        global $wpdb;
        $in_transaction = (int) $wpdb->get_var('SELECT @@in_transaction');
        update_post_meta(
            $post_id,
            '_metal_intelligence_test_hook_in_transaction',
            (string) $in_transaction
        );
    },
    999,
    4
);
