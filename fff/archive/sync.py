# fff: run as 'fff e621 sync'. The FA sync runs in-process instead of as a subprocess.
import sys
import os
import logging
import argparse
from fff.archive import paths as archive_paths
from fff.archive.config import load_config
from fff.archive.post_files import move_post_files
from fff.archive.logging_setup import setup_logging
from fff.archive.db import connect_to_mysql, create_tables_if_not_exists, get_existing_posts_info, insert_or_update_post, process_artists_and_tags, backfill_missing_file_names, normalize_ratings, backfill_missing_file_types, insert_post_sources, backfill_missing_sources, get_deleted_posts_count, insert_or_update_posts_bulk, process_artists_and_tags_bulk, sync_changed_post_tags, insert_post_sources_bulk, backfill_media_hashes, backfill_missing_file_paths, verify_and_repair_file_paths, backfill_timestamps_from_api, check_and_update_file_artist_names, insert_post_relationships_bulk, insert_post_relationships, process_pools_bulk, process_pools, upsert_pools_metadata_bulk, archive_unfavorited_posts, get_pools_missing_metadata
from fff.archive.metadata_sync import (clear_restored_posts, replace_changed_files, stamp_last_checked,
                                       sync_changed_post_metadata, sync_tag_types)
from fff.archive.api import fetch_favorites, cleanup_temp_responses, load_recent_favorites_from_temp, check_and_cleanup_stale_responses, fetch_pool_metadata
from fff.archive.scripts.database.backfill_deletion_reasons import backfill_deletion_reasons
from fff.archive.ai_processing import run_ai_processing
from fff.archive.fa_unfavorite import retry_pending_fa_unfavorites, unfavorite_fa_sources
from fff.archive.download import ensure_download_folder, download_missing_files, generate_media_hash
from fff.archive.file_verification import verify_and_update_files
from fff.common import run_report

# The daily report lists new favorites by name; a first sync adds the whole collection at once,
# and past this many only the count is reported.
NEW_FAVORITE_ITEMS = 500

def get_unfavorited_posts(conn, current_favorite_ids):
    """Get detailed information about posts in DB but not in current favorites."""
    cursor = conn.cursor()
    try:
        # Get all posts currently in the database
        query = """
        SELECT id, file_name, rating, ingested_at, file_path,
               (CASE WHEN file_path IS NOT NULL AND file_path != '' THEN 1 ELSE 0 END) as has_file
        FROM posts
        ORDER BY ingested_at DESC
        """
        cursor.execute(query)
        all_db_posts = cursor.fetchall()

        logging.info(f"Found {len(all_db_posts)} posts in database")

        # Filter out posts that are still in current favorites
        unfavorited_posts = []
        for row in all_db_posts:
            post_id = row[0]
            if post_id not in current_favorite_ids:
                unfavorited_posts.append({
                    'id': post_id,
                    'file_name': row[1],
                    'rating': row[2],
                    'ingested_at': row[3],
                    'file_path': row[4],
                    'has_file': bool(row[5])
                })

        logging.info(f"Found {len(unfavorited_posts)} posts that are no longer in favorites")
        return unfavorited_posts

    except Exception as e:
        logging.error("Failed to get unfavorited posts: %s", e)
        return []
    finally:
        cursor.close()


def get_deleted_posts_missing_reason(conn):
    """Count deleted posts that have a NULL or empty deletion_reason."""
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM posts
            WHERE deleted = 1 AND (deletion_reason IS NULL OR deletion_reason = '')
            """
        )
        result = cursor.fetchone()
        return result[0] if result else 0
    finally:
        cursor.close()

def delete_posts_from_db(conn, post_ids):
    """Delete posts and all related data from the database."""
    if not post_ids:
        return

    cursor = conn.cursor()
    try:
        placeholders = ','.join(['%s'] * len(post_ids))

        # Delete related data first (foreign key constraints)
        tables_to_clean = [
            'source_links',
            'posts_artists',
            'posts_tags'
        ]

        for table in tables_to_clean:
            delete_query = f"DELETE FROM {table} WHERE post_id IN ({placeholders})"
            cursor.execute(delete_query, post_ids)
            logging.info(f"Deleted {cursor.rowcount} rows from {table}")

        # Delete the posts themselves
        posts_query = f"DELETE FROM posts WHERE id IN ({placeholders})"
        cursor.execute(posts_query, post_ids)
        logging.info(f"Deleted {cursor.rowcount} posts from posts table")

        conn.commit()
        logging.info(f"Successfully deleted {len(post_ids)} posts and all related data")

    except Exception as e:
        logging.error("Failed to delete posts: %s", e)
        conn.rollback()
    finally:
        cursor.close()

def malformed_favorites(posts) -> list:
    """Favorites the sync cannot trust: no integer id, or no ``flags`` object with a ``deleted``
    value. Returns their ids (or their position in the list when the id is missing).

    Everything downstream reads ``flags.deleted`` with "not deleted" as the default, so a response
    without it would un-delete every deleted post and drop its placeholder file URL.
    """
    bad = []
    for index, post in enumerate(posts):
        post_id = post.get("id") if isinstance(post, dict) else None
        flags = post.get("flags") if isinstance(post, dict) else None
        if not isinstance(post_id, int) or isinstance(post_id, bool):
            bad.append(f"#{index}")
        elif not isinstance(flags, dict) or not isinstance(flags.get("deleted"), bool):
            bad.append(post_id)
    return bad


MAX_UNFAVORITED = 100


def unfavorite_limit(conn, e621_config) -> int:
    """How many posts one run may treat as unfavorited: the configured number, else 100 or 1%
    of the posts in the database, whichever is more."""
    configured = e621_config.get("max_unfavorited_per_run")
    if isinstance(configured, int) and configured >= 0:
        return configured
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COUNT(*) FROM posts")
        total = cursor.fetchone()[0]
    finally:
        cursor.close()
    return max(MAX_UNFAVORITED, total // 100)


def handle_unfavorited_posts(conn, current_favorite_ids, e621_config):
    """Handle posts that are no longer in favorites by archiving and deleting them."""
    unfavorited_posts = get_unfavorited_posts(conn, current_favorite_ids)

    if not unfavorited_posts:
        logging.info("No unfavorited posts found. All database posts are still in current favorites.")
        return

    logging.info(f"Found {len(unfavorited_posts)} posts in database that are no longer in favorites.")
    run_report.value("Unfavorited posts found", len(unfavorited_posts))

    # A partial favorites list (a fetch cut short, a bad response) makes every post missing from
    # it look unfavorited. Real unfavorites come a few at a time; refuse an implausible number.
    limit = unfavorite_limit(conn, e621_config)
    if len(unfavorited_posts) > limit:
        logging.error("%d posts are missing from the favorites list, more than the %d a run will remove "
                      "(archive.e621.max_unfavorited_per_run). Nothing was archived, moved or deleted; "
                      "check the favorites fetch, or raise the limit if you really unfavorited that many.",
                      len(unfavorited_posts), limit)
        return

    # First archive the information before deletion
    if archive_unfavorited_posts(conn, unfavorited_posts):
        logging.info("Unfavorited posts information archived to unfavorited_posts_archive table")

        post_ids = [post['id'] for post in unfavorited_posts]

        # Move every local copy (not just posts.file_path, which the sorter leaves stale) out of
        # the library into the unfavorited folder. Kept, not deleted, in case of a mistake.
        if e621_config.get("delete_unfavorited_files", False):
            destination = archive_paths.unfavorited_directory()
            result = move_post_files(conn, post_ids, destination, reason="unfavorited")
            logging.info("Moved %s files of unfavorited posts to %s", result["moved"], destination)
            run_report.count("Files moved to the unfavorited folder", result["moved"])
            run_report.count("Files that could not be moved", result["failed"])
            if result["failed"]:
                logging.warning("Failed to move %s files; their posts stay in the database and are "
                                "retried on the next run", result["failed"])
            post_ids = [pid for pid in post_ids if pid in result["cleared"]]
        else:
            logging.info("Leaving files of unfavorited posts in place (delete_unfavorited_files: false)")

        # Unfavorite their FA sources while source_links still exist, then delete from the database
        fa_unfavorited = unfavorite_fa_sources(conn, post_ids, e621_config)
        run_report.count("FA submissions unfavorited", fa_unfavorited)
        delete_posts_from_db(conn, post_ids)
        logging.info(f"Deleted {len(post_ids)} unfavorited posts from database")
        run_report.count("Unfavorited posts removed", len(post_ids))
        removed = set(post_ids)
        for post in unfavorited_posts:
            if post['id'] in removed:
                run_report.item("Unfavorited", post_id=post['id'], file_name=post.get('file_name'),
                                rating=post.get('rating'))
    else:
        logging.error("Failed to archive unfavorited posts information - skipping deletion for safety")

def generate_media_hash_for_post(post, existing_posts, mysql_config=None):
    """Generate media hash for a post if it has a file path."""
    post_id = post.get("id")

    # Check if we already have the file path
    if post_id in existing_posts:
        file_path = existing_posts[post_id]
        if file_path and os.path.exists(file_path):
            try:
                media_hash = generate_media_hash(file_path, mysql_config)
                if media_hash:
                    post["media_hash"] = media_hash
                    logging.debug(f"Generated media hash for post {post_id}: {media_hash}")
                return media_hash
            except Exception as e:
                logging.warning(f"Could not generate media hash for post {post_id}: {e}")

    return None


def run_external_fa_source_sync():
    """Run the external FurAffinity source sync at the end of processing.

    fff: the original ran "FA Fav Sync/sync_external_fa_sources.py" in a subprocess and
    logged its captured output; it now runs in-process with the same logging.
    """
    import contextlib
    import io

    from fff.fluffle import sync_external_fa_sources

    logging.info("Running external FA source sync")
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            sync_external_fa_sources.main()
        ok = True
    except SystemExit as e:
        ok = not e.code
    except Exception as e:
        logging.error("Failed to run external FA sync: %s", e)
        return False
    finally:
        if out.getvalue():
            logging.info("External FA sync output:\n%s", out.getvalue().strip())
        if err.getvalue():
            logging.warning("External FA sync stderr:\n%s", err.getvalue().strip())

    if not ok:
        logging.error("External FA sync failed")
        return False
    logging.info("External FA sync completed successfully")
    return True


# --- what the sync reports to the ``fff daily`` report (fff.common.run_report) -------------------
# Each of these only reads values the sync already has, and never raises.

_METADATA_CHANGES = {
    "rating": "Ratings changed",
    "md5": "MD5s filled in",
    "file_url": "File URLs changed",
    "updated_at": "Update times changed",
    "sources": "Posts with new sources",
    "pools": "Pool memberships changed",
    "relationships": "Relationships changed",
}


def _report_new_favorite(post) -> None:
    try:
        tags = post.get("tags")
        artists = tags.get("artist") if isinstance(tags, dict) else None
        run_report.item("New favorite", post_id=post.get("id"),
                        artist=", ".join(artists) if isinstance(artists, list) else "",
                        rating=post.get("rating"),
                        deleted=bool((post.get("flags") or {}).get("deleted")))
    except Exception:
        pass


def _report_metadata_changes(metadata) -> None:
    """Counts from sync_changed_post_metadata (restored posts are reported by metadata_sync)."""
    try:
        run_report.value("Posts compared with e621", metadata.get("compared", 0))
        for key, name in _METADATA_CHANGES.items():
            run_report.count(name, metadata.get(key, 0))
        run_report.count("Files changed on e621", len(metadata.get("file_changed") or ()))
    except Exception:
        pass


def _report_replaced_files(stats) -> None:
    try:
        run_report.count("Files replaced", stats.get("replaced", 0))
        run_report.count("Already e621's current file", stats.get("md5_refreshed", 0))
        run_report.count("Replacements skipped", stats.get("skipped", 0))
        run_report.count("Replacements failed", stats.get("failed", 0))
    except Exception:
        pass


def _report_path_repair(stats) -> None:
    try:
        run_report.count("Missing files found", stats.get("missing", 0))
        run_report.count("Broken paths repaired", stats.get("repaired", 0))
        run_report.count("Marked for redownload", stats.get("not_found", 0))
    except Exception:
        pass


def _report_artist_renames(stats) -> None:
    try:
        run_report.count("Filenames updated", stats.get("renamed", 0))
        run_report.count("Filename updates failed", stats.get("failed", 0))
        run_report.count("File name column fixed", stats.get("file_name_column_fixed", 0))
    except Exception:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description='E621 Favorites Archive Manager')
    parser.add_argument('--skip-favorites', action='store_true',
                       help='Skip calling the API to fetch favorite pages')
    parser.add_argument('--skip-ai', action='store_true',
                       help="Skip AI post processing (run it separately with 'fff e621 ai process')")
    args = parser.parse_args(argv)

    config = load_config()
    e621_config = config.get("e621", {})
    download_config = config.get("download", {})
    mysql_config = config.get("mysql", {})
    log_config = config.get("log", {})

    log_dir = log_config.get("directory", "./data/logs")
    setup_logging(log_dir)

    # Clean old temp responses at start (older than 15 minutes)
    try:
        cleanup_temp_responses(e621_config, max_age_minutes=15)
    except Exception as e:
        logging.warning("Temp response cleanup skipped due to error: %s", e)

    # Ensure response folder exists if API response saving is enabled
    if e621_config.get("save_api_responses", False):
        response_folder = e621_config.get("api_response_folder", "fav_response")
        ensure_download_folder(response_folder)

    for key, folder_config in download_config.items():
        if isinstance(folder_config, dict):
            for subfolder in folder_config.values():
                if isinstance(subfolder, str):
                    ensure_download_folder(subfolder)
        elif isinstance(folder_config, str):
            ensure_download_folder(folder_config)

    conn = connect_to_mysql(mysql_config)
    if conn is None:
        sys.exit(1)

    create_tables_if_not_exists(conn)
    # Ensure any legacy short-form ratings are normalized before further processing.
    normalize_ratings(conn)

    # Check if ingest-only mode is enabled
    ingest_only_mode = e621_config.get("ingest_only_mode", False)
    if ingest_only_mode:
        logging.info("Ingest-only mode enabled - file path updates and deletions will be skipped")

    favorite_posts = []
    with run_report.step("Fetch favorites"):
        if args.skip_favorites:
            logging.info("Skipping API call to fetch favorites (--skip-favorites flag set)")
        else:
            # Check if any temp files are stale - if so, delete ALL and force fresh fetch
            stale_cleaned = check_and_cleanup_stale_responses(e621_config, max_age_minutes=15)

            # Try recent cached responses first to avoid extra API calls (unless we just cleaned up)
            if not stale_cleaned:
                cached = load_recent_favorites_from_temp(e621_config, max_age_minutes=15)
                if cached:
                    favorite_posts = cached
                    logging.info("Using cached favorites from temp responses (<=15 minutes old)")
                    run_report.value("Favorites source", "cached responses (<=15 minutes old)")

            # Fetch fresh if no valid cache
            if not favorite_posts:
                try:
                    favorite_posts = fetch_favorites(e621_config)
                except Exception as e:
                    logging.error("Error fetching favorites: %s", e)
                    sys.exit(1)
                run_report.value("Favorites source", "e621 API")

        malformed = malformed_favorites(favorite_posts)
        if malformed:
            logging.error("%d of %d favorites arrived without an id or a deleted flag (first: %s). e621's response "
                          "format may have changed; nothing was written. A missing flag would read as 'not deleted' "
                          "and un-delete posts, and a missing post would look unfavorited.",
                          len(malformed), len(favorite_posts), ", ".join(map(str, malformed[:5])))
            conn.close()
            sys.exit(1)

        # Reverse to process older posts first. A favorite added while the pages were being fetched
        # shifts the list and puts one post on two pages; keep each post once.
        favorite_posts = list({post.get("id"): post for post in reversed(favorite_posts)}.values())
        run_report.value("Favorites fetched", len(favorite_posts))
        existing_posts = get_existing_posts_info(conn)
        logging.info("Existing posts in DB: %s", len(existing_posts))
        run_report.value("Posts in database before sync", len(existing_posts))

    download_files_flag = download_config.get("download_files", True)

    with run_report.step("Ingest new and changed posts"):
        # Process all favorites (including deleted posts with status:any)
        # This will update metadata, deletion status, etc. for all posts
        posts_to_process = []
        skipped_posts = []  # file already on disk: only their tags are refreshed (below)
        new_favorites = 0
        deleted_on_e621 = 0

        for post in favorite_posts:
            post_id = post.get("id")
            post_is_deleted = bool(post.get("flags", {}).get("deleted", False))
            if post_is_deleted:
                deleted_on_e621 += 1
            if post_id in existing_posts:
                if download_files_flag:
                    # When downloading files, check if file already exists
                    stored_path = existing_posts[post_id]
                    if stored_path and os.path.exists(stored_path) and not post_is_deleted:
                        skipped_posts.append(post)
                        continue
            else:
                new_favorites += 1
                if new_favorites <= NEW_FAVORITE_ITEMS:
                    _report_new_favorite(post)
            posts_to_process.append(post)
        skipped_files_exist = len(skipped_posts)

        logging.info("Skipped %s posts with existing files", skipped_files_exist)

        logging.info("Found %s posts to process (including deleted posts).", len(posts_to_process))
        run_report.count("New favorites", new_favorites)
        run_report.value("Favorites deleted on e621", deleted_on_e621)
        run_report.value("Posts already on disk", skipped_files_exist)

        # Process posts in bulk for better performance
        batch_size = e621_config.get("bulk_processing_batch_size", 200)
        total_processed = 0

        logging.info("Using bulk processing with batch size: %s", batch_size)

        for i in range(0, len(posts_to_process), batch_size):
            batch = posts_to_process[i:i + batch_size]

            # Prepare posts for bulk processing and generate media hashes
            for post in batch:
                post["local_file_path"] = None
                # Generate media hash for existing files
                generate_media_hash_for_post(post, existing_posts, mysql_config)

            try:
                # Bulk insert posts
                insert_or_update_posts_bulk(conn, batch, commit=False)

                # Bulk process artists and tags
                process_artists_and_tags_bulk(conn, batch, commit=False)

                # Bulk insert sources
                insert_post_sources_bulk(conn, batch, commit=False)

                # Bulk process pools
                process_pools_bulk(conn, batch, commit=False)

                # Bulk insert relationships
                insert_post_relationships_bulk(conn, batch, commit=False)

                # Commit the entire batch
                conn.commit()

                total_processed += len(batch)
                logging.info("Processed batch of %s posts (%s/%s total)", len(batch), total_processed, len(posts_to_process))

            except Exception as e:
                logging.error("Error processing batch starting at index %s: %s", i, e)
                # Fallback to individual processing for this batch
                logging.info("Falling back to individual processing for batch...")
                for post in batch:
                    post_id = post.get("id")
                    try:
                        # Generate media hash for existing files
                        generate_media_hash_for_post(post, existing_posts, mysql_config)

                        insert_or_update_post(conn, post, commit=False)
                        process_artists_and_tags(conn, post, commit=False)
                        insert_post_sources(conn, post, commit=False)
                        process_pools(conn, post, commit=False)
                        insert_post_relationships(conn, post, commit=False)
                    except Exception as individual_error:
                        logging.error("Error processing post %s: %s", post_id, individual_error)
                conn.commit()
                total_processed += len(batch)
                logging.info("Completed fallback processing for batch (%s/%s total)", total_processed, len(posts_to_process))
        run_report.count("Posts ingested", total_processed)

    with run_report.step("Update post metadata"):
        # A post e621 has restored: the ingest above cleared its deleted flag but kept the old
        # deletion date and reason. (The posts it skipped are checked just below.)
        if posts_to_process:
            try:
                clear_restored_posts(conn, posts_to_process)
            except Exception as e:
                conn.rollback()
                logging.error("Check for posts no longer deleted on e621 failed: %s", e)

        # Posts skipped above still need e621 tag changes (added and removed tags/artists);
        # only the ones whose tags differ from the database are rewritten.
        all_ingested_pool_ids = set()
        if skipped_posts:
            tags_compared = False
            try:
                logging.info("Checking %s already-downloaded posts for tag changes...", len(skipped_posts))
                tags_changed = sync_changed_post_tags(conn, skipped_posts)
                tags_compared = True
                run_report.count("Posts with tag changes", tags_changed)
            except Exception as e:
                conn.rollback()
                logging.error("Tag refresh for already-downloaded posts failed: %s", e)

            # ...and everything else e621 can change after a post was ingested: rating, sources,
            # pools, relationships, a restored post, and the file itself (fff.archive.metadata_sync).
            try:
                logging.info("Checking %s already-downloaded posts for other changes on e621...", len(skipped_posts))
                metadata = sync_changed_post_metadata(conn, skipped_posts)
                _report_metadata_changes(metadata)
                all_ingested_pool_ids.update(metadata["new_pool_ids"])
                with run_report.step("Replaced files"):
                    if ingest_only_mode:
                        logging.info("Skipping files changed on e621 (ingest-only mode)")
                    else:
                        replaced = replace_changed_files(conn, metadata["file_changed"], e621_config,
                                                         compared=metadata["compared"])
                        _report_replaced_files(replaced)
                if tags_compared:
                    stamp_last_checked(conn, skipped_posts)
            except Exception as e:
                conn.rollback()
                logging.error("Metadata refresh for already-downloaded posts failed: %s", e)

        # e621 moves tags between categories; the ingest only writes a tag's category once.
        if favorite_posts:
            try:
                run_report.count("Tag categories updated", sync_tag_types(conn, favorite_posts))
            except Exception as e:
                conn.rollback()
                logging.error("Tag category refresh failed: %s", e)

    # Note: Deletion status is now handled automatically during post processing
    # since we include deleted posts in favorites with status:any parameter

    with run_report.step("Pool metadata"):
        # Fetch and store pool metadata for all pools touched in this run
        for post in posts_to_process:
            all_ingested_pool_ids.update(post.get("pools", []))
        try:
            # ...and any pool still without a name: a run that failed after linking it never fetched it.
            all_ingested_pool_ids.update(get_pools_missing_metadata(conn))
        except Exception as e:
            logging.error("Could not list pools without metadata: %s", e)
        if all_ingested_pool_ids:
            try:
                logging.info("Fetching metadata for %s pools...", len(all_ingested_pool_ids))
                pool_metadata = fetch_pool_metadata(list(all_ingested_pool_ids), e621_config)
                if pool_metadata:
                    upsert_pools_metadata_bulk(conn, list(pool_metadata.values()))
                    logging.info("Updated metadata for %s pools", len(pool_metadata))
                    run_report.count("Pools updated", len(pool_metadata))
            except Exception as e:
                logging.error("Pool metadata fetch failed: %s", e)

    with run_report.step("Backfill missing data"):
        # Backfill timestamps for posts that have NULL values (using cached API responses)
        if not args.skip_favorites:
            try:
                logging.info("Backfilling missing timestamps from API responses...")
                backfilled_timestamps = backfill_timestamps_from_api(conn, e621_config)
                if backfilled_timestamps > 0:
                    logging.info(f"Backfilled timestamps for {backfilled_timestamps} posts")
                    run_report.count("Timestamps backfilled", backfilled_timestamps)
            except Exception as e:
                logging.error("Timestamp backfill failed: %s", e)
        else:
            logging.info("Timestamp backfill skipped (--skip-favorites flag set)")

        # Backfill file_name for any legacy rows missing it (after artists linked)
        backfill_missing_file_names(conn)
        backfill_missing_file_types(conn)

    # Backfill missing file paths from image_sorting_hashes database *before* any downloads
    # Skip in ingest-only mode
    with run_report.step("File path repair"):
        if not ingest_only_mode:
            try:
                logging.info("Checking image_sorting_hashes database for missing file paths before downloading...")
                backfilled_paths = backfill_missing_file_paths(conn, mysql_config)
                if backfilled_paths > 0:
                    logging.info(f"Backfilled file paths for {backfilled_paths} posts from image_sorting_hashes database")
                    run_report.count("File paths backfilled", backfilled_paths)
            except Exception as e:
                logging.error("File path backfill from image_sorting_hashes failed: %s", e)

            # Verify existing file paths and repair broken ones using image_sorting_hashes
            try:
                logging.info("Verifying file paths and repairing broken paths before downloading missing files...")
                repair_stats = verify_and_repair_file_paths(conn, mysql_config)
                _report_path_repair(repair_stats)
                if repair_stats['repaired'] > 0:
                    logging.info(f"Repaired {repair_stats['repaired']} broken file paths from image_sorting_hashes database")
                if repair_stats['missing'] > 0:
                    if repair_stats['repaired'] > 0 and repair_stats['not_found'] > 0:
                        logging.warning(f"Found {repair_stats['missing']} posts with missing files ({repair_stats['repaired']} repaired, {repair_stats['not_found']} marked for redownload)")
                    elif repair_stats['not_found'] > 0:
                        logging.warning(f"Found {repair_stats['missing']} posts with missing files ({repair_stats['not_found']} marked for redownload)")
                    else:
                        logging.info(f"Found {repair_stats['missing']} posts with missing files (all repaired)")
            except Exception as e:
                logging.error("File path verification and repair failed: %s", e)
        else:
            logging.info("Skipping file path backfill and repair (ingest-only mode)")

    # Only verify / download missing files if enabled, *after* we've tried to reuse existing files
    if download_files_flag:
        with run_report.step("Source verification"):
            verify_and_update_files(conn, download_config, e621_config)

    # Backfill media hashes for existing files that don't have them yet
    with run_report.step("Media hash backfill"):
        try:
            media_hash_config = config.get("media_hasher", {})
            if media_hash_config.get("backfill_enabled", True):
                batch_size = media_hash_config.get("backfill_batch_size", 100)
                backfilled_count = backfill_media_hashes(conn, batch_size, mysql_config)
                if backfilled_count > 0:
                    logging.info(f"Backfilled media hashes for {backfilled_count} files")
                    run_report.count("Media hashes backfilled", backfilled_count)
        except Exception as e:
            logging.error("Media hash backfill failed: %s", e)

    # Backfill missing source links (only for posts without any sources stored yet) - done last
    with run_report.step("Source links backfill"):
        try:
            run_report.count("Source links added", backfill_missing_sources(conn, e621_config))
        except Exception as e:
            logging.error("Source links backfill failed: %s", e)

    with run_report.step("Deleted-post check"):
        # Log deleted posts statistics
        deleted_count = get_deleted_posts_count(conn)
        if deleted_count > 0:
            logging.info("Total deleted posts in database: %s", deleted_count)
        run_report.value("Deleted posts in database", deleted_count)

        # Backfill deletion reasons for deleted posts missing them
        missing_reasons = get_deleted_posts_missing_reason(conn)
        if missing_reasons > 0:
            logging.info("Found %s deleted posts missing deletion_reason; running backfill...", missing_reasons)
            run_report.count("Deleted posts missing a reason", missing_reasons)
            try:
                backfill_deletion_reasons(config, max_posts=missing_reasons)
            except Exception as e:
                logging.error("Deletion reason backfill failed: %s", e)

    # Retry FA unfavorites that failed on earlier runs (their e621 posts are already gone)
    with run_report.step("FA unfavorite retries"):
        run_report.count("FA unfavorites retried", retry_pending_fa_unfavorites(conn, e621_config))

    # Check for posts that are no longer in favorites (if enabled)
    # Skip if ingest_only_mode is enabled or if API fetch was skipped
    with run_report.step("Unfavorited posts"):
        if ingest_only_mode:
            logging.info("Skipping unfavorited posts check and deletion (ingest-only mode)")
        elif e621_config.get("check_unfavorited_posts", True) and not args.skip_favorites:
            try:
                current_favorite_ids = {post.get("id") for post in favorite_posts if post.get("id")}
                handle_unfavorited_posts(conn, current_favorite_ids, e621_config)
            except Exception as e:
                logging.error("Failed to handle unfavorited posts: %s", e)
        elif args.skip_favorites:
            logging.info("Unfavorited posts check skipped (--skip-favorites flag set)")
        else:
            logging.info("Unfavorited posts check is disabled in configuration")

    # Download missing files (after all other processes)
    with run_report.step("Download missing files"):
        if download_config.get("download_missing_files", False):
            try:
                logging.info("Starting download of missing files...")
                download_missing_files(conn, download_config, e621_config, mysql_config)
            except Exception as e:
                logging.error("Failed to download missing files: %s", e)
        else:
            logging.info("Missing files download is disabled in configuration")

    # Update artist names in file names (if enabled)
    with run_report.step("Artist filename updates"):
        if e621_config.get("update_artist_filenames", False):
            try:
                logging.info("Checking for files that need artist name updates...")
                artist_update_stats = check_and_update_file_artist_names(conn, batch_limit=None, dry_run=False)
                _report_artist_renames(artist_update_stats)
                if artist_update_stats["renamed"] > 0:
                    logging.info(f"Updated {artist_update_stats['renamed']} file names with correct artist names")
            except Exception as e:
                logging.error("Failed to update artist file names: %s", e)
        else:
            logging.info("Artist filename updates are disabled in configuration")

    # AI post processing (AI-deleted cleanup, AI tags, flagged AI artists); its report step is
    # "AI post processing" (fff.archive.ai_processing)
    if args.skip_ai:
        logging.info("AI post processing skipped (--skip-ai flag set)")
    else:
        run_ai_processing(conn, e621_config)

    conn.close()

    # Run external FA source sync as the final step.
    with run_report.step("External FA source sync"):
        run_external_fa_source_sync()

    logging.info("Processing complete.")
    sys.exit(0)

if __name__ == "__main__":
    main()
