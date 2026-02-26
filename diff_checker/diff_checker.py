#!/usr/bin/env python

'''
Script-based tool for identifying bucket delta. This tool compares two buckets
and identifies the differences between them. It can be used to identify
objects that are missing in one bucket compared to the other, or to identify
objects that are present in both buckets but have different metadata (e.g.,
ETag, size, last modified date). The tool uses the ListObjectsV2 API to list
all objects in both buckets and compares them.

The tool can be run in two modes:
    - Shallow Check**: Checks for the presence of objects in both buckets and
      compares basic attributes like ETag and size.
    - Deep Check: Compares detailed metadata (e.g. tags, and custom metadata,
      WORM configuration).

The tool uses multiprocessing to process objects in parallel, improving
performance for large datasets. It uses the Boto3 library to interact with the
S3 API.
'''
import argparse, boto3, json, os, tempfile, time
from botocore.config import Config
from multiprocessing import Queue, Process

# Directory for checkpoint and temp files. Keeping both on the same
# filesystem guarantees atomic os.rename().
CHECKPOINT_DIR = '/tmp'

# Stats counters.
stats_counters = {
    'total_objects_listed_src': 0,
    'total_objects_listed_dst': 0,
}

# Define log levels and their priorities.
LOG_LEVELS = {
    'DEBUG': 1,
    'WARN': 2,
    'INFO': 3,
    'ERROR': 4
}

# Global variable to store the user-specified log level.
current_log_level = LOG_LEVELS['INFO']  # Default to INFO.

def log(message, level='INFO'):
    """
    Logs a message if its priority is greater than or equal to the current log
    level.

    Args:
        message (str): The log message. level (str): The log level ('DEBUG',
        'WARN', 'INFO', 'ERROR').
    """
    if LOG_LEVELS[level] >= current_log_level:
        print(f'[{time.asctime()} - {level}] - {message}')

# Helper function to get the S3 client.
def get_client(endpoint_url, access_key, secret_key, num_connections):
    """
    Creates and returns a configured S3 client with the specified parameters.
    """
    config_dict = {
        'retries': {'max_attempts': 3},
        'max_pool_connections': num_connections,
        'parameter_validation': False,
    }

    session = boto3.session.Session()
    config = Config(**config_dict)

    client = session.client(
        service_name='s3',
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        endpoint_url=endpoint_url,
        config=config,
        use_ssl=False
    )

    return client

# Helper function to add keys to the report queue.
def add_to_report_queue(report_item, report_queue):
    """
    Adds the report item to the report queue if it is not None.
    """
    if not report_queue or report_item is None:
        return
    report_queue.put(report_item)

# Helper function to add keys to the work queue for deep check.
def add_to_work_queue(work_item, work_queue):
    """
    Adds the work item to the work queue if it is not None.

    If the queue is full (at its max_queue_size), this function will log a
    warning and block until space becomes available. The blocking behavior is
    handled internally by the Queue implementation.
    """
    if not work_queue or work_item is None:
        return

    # Check if queue is at capacity before attempting put
    if hasattr(work_queue, '_maxsize') and work_queue._maxsize > 0:
        current_size = work_queue.qsize()
        if current_size >= work_queue._maxsize:
            log(f'Work queue is full ({current_size}/{work_queue._maxsize} items). Waiting for space to free up...', 'WARN')
    work_queue.put(work_item)

# Checkpoint functions for resumability.
def get_checkpoint_file_path(source_bucket, dest_bucket):
    """
    Generates checkpoint file path based on bucket names.
    Uses CHECKPOINT_DIR to ensure checkpoint and temp files are on the
    same filesystem for atomic os.rename().
    """
    return os.path.join(CHECKPOINT_DIR,
                        f'diff_checker_{source_bucket}_{dest_bucket}.checkpoint')

def save_checkpoint(checkpoint_file, src_key, dst_key, watermark_objects,
                    total_objects_processed, total_object_differences,
                    elapsed_time, mode='shallow'):
    """
    Saves the current checkpoint to a file.
    Only saves non-None keys (last consumed keys from each bucket).
    Stores the check mode so resume can detect mode mismatches.

    watermark_objects: the number of objects confirmed up to the watermark
                       (safe count for resuming).
    total_objects_processed: total objects seen by the reporter.
    total_object_differences: total objects with differences.
    elapsed_time: total elapsed time since the tool first started listing objects.
    """
    checkpoint_data = {
        'last_src_key': src_key,
        'last_dst_key': dst_key,
        'watermark_objects': watermark_objects,
        'total_objects_processed': total_objects_processed,
        'total_object_differences': total_object_differences,
        'elapsed_time': elapsed_time,
        'mode': mode,
        'timestamp': time.time()
    }
    # Write to temp file first, then atomic rename.
    # Both files are in CHECKPOINT_DIR so os.rename() is atomic.
    tmp_fd, tmp_path = tempfile.mkstemp(dir=CHECKPOINT_DIR)
    with os.fdopen(tmp_fd, 'w') as f:
        json.dump(checkpoint_data, f)
    os.rename(tmp_path, checkpoint_file)
    log(f'Checkpoint saved: watermark_objects={watermark_objects}, '
        f'total_objects_processed={total_objects_processed}, '
        f'total_object_differences={total_object_differences}, '
        f'elapsed_time={elapsed_time}, '
        f'src_key={src_key}, dst_key={dst_key}, mode={mode}', 'DEBUG')

def load_checkpoint(checkpoint_file):
    """
    Loads the checkpoint from a file if it exists.
    Returns None if no checkpoint exists.
    """
    if not os.path.exists(checkpoint_file):
        return None
    try:
        with open(checkpoint_file, 'r') as f:
            checkpoint_data = json.load(f)
        log(f'Checkpoint loaded: {checkpoint_data}', 'INFO')
        return checkpoint_data
    except Exception as e:
        log(f'Error loading checkpoint: {e}', 'WARN')
        return None

def delete_checkpoint(checkpoint_file):
    """
    Deletes the checkpoint file after successful completion.
    """
    if os.path.exists(checkpoint_file):
        os.remove(checkpoint_file)
        log(f'Checkpoint file deleted: {checkpoint_file}', 'INFO')

def merge_completed_index(idx, start_to_end, end_to_start):
    """
    Merges a completed dispatch index into the interval tracking
    dictionaries. Used for watermark-based checkpointing in deep check mode.

    Completed indices are maintained as contiguous ranges (intervals).
    When a new index completes, this function checks for adjacent intervals
    and merges them in O(1) time using two dictionaries:
        - start_to_end: maps interval start → interval end
        - end_to_start: maps interval end → interval start

    Args:
        idx (int): The dispatch index that just completed.
        start_to_end (dict): Maps interval start → interval end.
        end_to_start (dict): Maps interval end → interval start.
    """
    left_exists = (idx - 1) in end_to_start
    right_exists = (idx + 1) in start_to_end

    if left_exists and right_exists:
        # Bridge: [left_start, idx-1] + idx + [idx+1, right_end]
        left_start = end_to_start.pop(idx - 1)
        right_end = start_to_end.pop(idx + 1)
        del start_to_end[left_start]
        del end_to_start[right_end]
        start_to_end[left_start] = right_end
        end_to_start[right_end] = left_start
    elif left_exists:
        # Extend left: [left_start, idx-1] + idx → [left_start, idx]
        left_start = end_to_start.pop(idx - 1)
        del start_to_end[left_start]
        start_to_end[left_start] = idx
        end_to_start[idx] = left_start
    elif right_exists:
        # Extend right: idx + [idx+1, right_end] → [idx, right_end]
        right_end = start_to_end.pop(idx + 1)
        del end_to_start[right_end]
        start_to_end[idx] = right_end
        end_to_start[right_end] = idx
    else:
        # Isolated: [idx, idx]
        start_to_end[idx] = idx
        end_to_start[idx] = idx

# This function performs a HeadObject and GetObjectTagging API call.
# NOTE: This function is only called during the deep check mode of operation.
def fetch_object_details(s3_client, bucket, key, compare_object_tags=True):
    """
    Fetches HeadObject and Object Tags for a given bucket/key.
    Returns a dictionary with ETag, Tags, and basic metadata.
    """
    details = {
        'ETag': None,
        'Tags': {},
        'Metadata': {},
        'ObjectLockEnabled': False,
        'ObjectLockMode': None
    }

    log(f'Fetching details for bucket: {bucket}, key: {key}', 'DEBUG')

    # Perform object head.
    try:
        head_resp = s3_client.head_object(Bucket=bucket, Key=key)
        details['ETag'] = head_resp.get('ETag')
        details['Metadata'] = head_resp.get('Metadata', {})
        details['ObjectLockEnabled'] = head_resp.get('ObjectLockEnabled', False)
        details['ObjectLockMode'] = head_resp.get('ObjectLockMode')
    except Exception as e:
        log(f'Error fetching HeadObject for {key}: {e}', 'ERROR')

    if not compare_object_tags:
        log('Skipping tag fetch as compare_object_tags is False', 'DEBUG')
        return details

    # Get object tags.
    try:
        tag_resp = s3_client.get_object_tagging(Bucket=bucket, Key=key)
        details['Tags'] = {tag['Key']: tag['Value'] for tag in tag_resp.get('TagSet', [])}
    except Exception as e:
        log(f'Error fetching Tags for {key}: {e}', 'ERROR')

    return details

# This function lists all objects in a bucket using ListObjectsV2 API.
def list_all_objects(s3_client, is_source=True, start_after=None):
    """
    Generator to list all objects in a bucket using ListObjectsV2.
    If start_after is provided, listing starts after that key (for resumability).
    """
    paginator = s3_client.get_paginator('list_objects_v2')
    bucket = SOURCE_BUCKET if is_source else DESTINATION_BUCKET

    paginate_params = {'Bucket': bucket}
    if start_after is not None:
        paginate_params['StartAfter'] = start_after
        log(f'Resuming listing from key: {start_after} for bucket: {bucket}', 'INFO')

    page_iterator = paginator.paginate(**paginate_params)

    for page in page_iterator:
        for obj in page.get('Contents', []):
            if is_source:
                stats_counters['total_objects_listed_src'] += 1
            else:
                stats_counters['total_objects_listed_dst'] += 1
            yield {
                'Key': obj['Key'],
                'ETag': obj['ETag'].strip('"'),  # Remove quotes from ETag.
                'Size': obj['Size'],
                'LastModified': obj['LastModified']
            }

# This function compares two sorted iterators (iter_a and iter_b) and writes
# the differences to the output file.
def compare_buckets_merge_diff(iter_a, iter_b, output_file, work_queue,
                               report_queue, src_client, dst_client,
                               compare_object_tags=True, shallow_check=True):
    """
    Performs a merge-like comparison between two sorted generators iter_a and
    iter_b. Identifies and records:
        - Objects only in SOURCE_BUCKET.
        - Objects only in DESTINATION_BUCKET.
        - Objects in both buckets but with differing attributes.
        - If the differences are found:
            - IF shallow_check is False:
                - The object is pushed to the work queue for deep check.
            - IF shallow_check is True:
                - The object is not pushed to the report queue to write to the
                  file.
    Each dispatched item (to work_queue or report_queue) is assigned a
    monotonically increasing dispatch_index for watermark-based checkpointing
    in deep check mode.
    """
    log('Starting bucket comparison', 'INFO')
    log('Initializing iterators for source and destination buckets', 'DEBUG')

    dispatch_counter = 0

    try:
        src_object = next(iter_a)
    except StopIteration:
        src_object = None
        log('Source bucket is empty', 'WARN')
    try:
        dest_object = next(iter_b)
    except StopIteration:
        dest_object = None
        log('Destination bucket is empty', 'WARN')

    while src_object is not None or dest_object is not None:
        if src_object is not None and dest_object is not None:
            src_key = src_object['Key']
            dest_key = dest_object['Key']

            if src_key < dest_key:
                # Object only in source bucket.
                report_item = {
                    'log_message': f'Only in source bucket {SOURCE_BUCKET}',
                    'differences': [f'Key: {src_key}',
                                    f'ETag: {src_object["ETag"]}',
                                    f'Size: {src_object["Size"]} bytes'],
                    'increment_difference_counter': True,
                    'consumed_src_key': src_key,
                    'consumed_dst_key': None,
                    'dispatch_index': dispatch_counter
                }
                dispatch_counter += 1
                add_to_report_queue(report_item, report_queue)
                try:
                    src_object = next(iter_a)
                except StopIteration:
                    src_object = None
            elif src_key > dest_key:
                # Object only in destination bucket.
                report_item = {
                    'log_message': f'Only in destination bucket {DESTINATION_BUCKET}',
                    'differences': [f'Key: {dest_key}',
                                    f'ETag: {dest_object["ETag"]}',
                                    f'Size: {dest_object["Size"]} bytes'],
                    'increment_difference_counter': True,
                    'consumed_src_key': None,
                    'consumed_dst_key': dest_key,
                    'dispatch_index': dispatch_counter
                }
                dispatch_counter += 1
                add_to_report_queue(report_item, report_queue)
                try:
                    dest_object = next(iter_b)
                except StopIteration:
                    dest_object = None
            else:
                # Keys are the same, check for differences in the
                # metadata.
                differences = []
                if src_object['ETag'] != dest_object['ETag']:
                    differences.append('ETag differs')
                if src_object['Size'] != dest_object['Size']:
                    differences.append('Size differs')

                if differences.__len__() > 0:
                    report_item = {
                        'log_message': f'Difference in Key: {src_key}',
                        'differences': differences,
                        'increment_difference_counter': True,
                        'consumed_src_key': src_key,
                        'consumed_dst_key': dest_key,
                        'dispatch_index': dispatch_counter
                    }
                    dispatch_counter += 1
                    add_to_report_queue(report_item, report_queue)
                elif not shallow_check:
                    # If the metadata from the list call is the same and need
                    # to perform deep checks, push the object in the work
                    # queue and fetch object metadata to compare.
                    work_item = {
                        'src_key': src_key,
                        'src_object_etag': src_object['ETag'],
                        'src_object_size': src_object['Size'],
                        'dst_key': dest_key,
                        'dst_object_etag': dest_object['ETag'],
                        'dst_object_size': dest_object['Size'],
                        'output_file': output_file,
                        'compare_object_tags': compare_object_tags,
                        'consumed_src_key': src_key,
                        'consumed_dst_key': dest_key,
                        'dispatch_index': dispatch_counter
                    }
                    dispatch_counter += 1
                    add_to_work_queue(work_item, work_queue)
                else:
                    report_item = {
                        'log_message': '',
                        'differences': [],
                        'increment_difference_counter': False,
                        'consumed_src_key': src_key,
                        'consumed_dst_key': dest_key,
                        'dispatch_index': dispatch_counter
                    }
                    dispatch_counter += 1
                    add_to_report_queue(report_item, report_queue)
                # Move to the next objects in both iterators.
                try:
                    src_object = next(iter_a)
                except StopIteration:
                    src_object = None

                try:
                    dest_object = next(iter_b)
                except StopIteration:
                    dest_object = None
        elif src_object is not None:
            # If we reach here, it means that the remaining objects are
            # only in the source bucket. Add all of them to the report
            # queue.
            report_item = {
                'log_message': f'Only in source bucket: {SOURCE_BUCKET}',
                'differences': [f'Key: {src_object["Key"]}',
                                f'ETag: {src_object["ETag"]}',
                                f'Size: {src_object["Size"]} bytes'],
                'increment_difference_counter': True,
                'consumed_src_key': src_object['Key'],
                'consumed_dst_key': None,
                'dispatch_index': dispatch_counter
            }
            dispatch_counter += 1
            add_to_report_queue(report_item, report_queue)
            try:
                src_object = next(iter_a)
            except StopIteration:
                src_object = None
        elif dest_object is not None:
            # If we reach here, it means that the remaining objects are
            # only in the destination bucket. Add all of them to the report
            # queue.
            report_item = {
                'log_message': f'Only in destination bucket: {DESTINATION_BUCKET}',
                'differences': [f'Key: {dest_object["Key"]}',
                                f'ETag: {dest_object["ETag"]}',
                                f'Size: {dest_object["Size"]} bytes'],
                'increment_difference_counter': True,
                'consumed_src_key': None,
                'consumed_dst_key': dest_object['Key'],
                'dispatch_index': dispatch_counter
            }
            dispatch_counter += 1
            add_to_report_queue(report_item, report_queue)
            try:
                dest_object = next(iter_b)
            except StopIteration:
                dest_object = None

def process_object(src_client, dst_client, work_queue, report_queue):
    """
    Worker function that processes objects requiring deep comparison between
    buckets.

    This function runs as part of a worker process that continuously pulls
    work items from a shared queue. For each item, it performs detailed
    metadata comparisons between equivalent objects in source and destination
    buckets, examining:

    - ETags (content identifiers)
    - Object sizes
    - Object tags
    - Custom metadata
    - Object lock configurations (WORM compliance settings)

    When differences are found, it constructs a report item and adds it to the
    report queue for processing by the reporting thread.

    Note:
        This function is designed to be run in parallel across multiple
        processes, allowing for efficient handling of large datasets. It uses
        the Boto3 library to interact with the S3 API and fetch object
        details. The function will run indefinitely until it receives a
        termination signal (None) in the work queue. The function is designed
        to be thread-safe.
    """
    while True:
        work_item = work_queue.get()
        if work_item is None:
            # No more work items to process.
            return
        # Call fetch_object_details to get the object details.
        # This is only called during the deep check mode of operation.
        src_details = fetch_object_details(src_client, SOURCE_BUCKET,
                                           work_item['src_key'],
                                           work_item['compare_object_tags'])
        dst_details = fetch_object_details(dst_client, DESTINATION_BUCKET,
                                           work_item['dst_key'],
                                           work_item['compare_object_tags'])

        differences = []
        if work_item['src_object_etag'] != work_item['dst_object_etag']:
            differences.append('ETag differs')
        if work_item['src_object_size'] != work_item['dst_object_size']:
            differences.append('Size differs')
        if src_details['Tags'] != dst_details['Tags']:
            differences.append('Tags differ')
        if src_details['Metadata'] != dst_details['Metadata']:
            differences.append('Metadata differs')
        if src_details['ObjectLockEnabled'] != dst_details['ObjectLockEnabled']:
            differences.append('ObjectLockEnabled differs')
        if src_details['ObjectLockMode'] != dst_details['ObjectLockMode']:
            differences.append('ObjectLockMode differs')

        report_item = {}
        if differences.__len__() > 0:
            report_item = {
                'log_message': f'Difference in Key: {work_item["src_key"]}',
                'differences': differences,
                'increment_difference_counter': True,
                'consumed_src_key': work_item['consumed_src_key'],
                'consumed_dst_key': work_item['consumed_dst_key'],
                'dispatch_index': work_item['dispatch_index']
            }
        else:
            report_item = {
                'log_message': '',
                'differences': [],
                'increment_difference_counter': False,
                'consumed_src_key': work_item['consumed_src_key'],
                'consumed_dst_key': work_item['consumed_dst_key'],
                'dispatch_index': work_item['dispatch_index']
            }
        add_to_report_queue(report_item, report_queue)

def report_object(report_queue, periodic_report, output_file, checkpoint_file,
                  shallow_check=True, initial_objects_processed=0,
                  initial_object_differences=0, prior_elapsed_time=0):
    """
    Reporting function that processes report items and generates summary
    statistics. Saves periodic checkpoints for resumability.

    This function runs as a dedicated process that continuously pulls report
    items from the shared report queue. It tracks:

    - Total objects processed
    - Number of objects with differences
    - Processing throughput (objects/second)
    - Elapsed time

    Checkpointing strategy:
    - Shallow check: Items arrive in order (single-process merge-diff). Uses
      simple counter-based checkpointing with consumed key tracking.
    - Deep check: Items may arrive out of order from parallel workers. Uses
      watermark-based interval merging to ensure the checkpoint never advances
      past incomplete items.

    Note:
        This function manages all output file writing operations, ensuring
        thread-safe file access. The output file will contain one line per
        difference found, with details of the specific differences.
    """
    start_time = time.time()
    prev_segment_time = 0
    completed_objects = initial_objects_processed
    watermark_objects_total = initial_objects_processed
    total_object_differences = initial_object_differences
    # The total number of objects with differences that have been confirmed up
    # to the watermark.
    watermark_differences_total = initial_object_differences


    # Track last valid consumed keys for checkpointing.
    last_checkpoint_src = None
    last_checkpoint_dst = None

    # Watermark tracking (deep check only).
    # Intervals represent contiguous ranges of completed dispatch indices.
    start_to_end = {}        # interval start → interval end
    end_to_start = {}        # interval end → interval start
    watermark = None          # farthest all-complete dispatch index
    objects_since_ckpt = 0    # confirmed objects since last checkpoint
    dispatch_map = {}         # dispatch_index → (src_key, dst_key)
    checkpoint_base = 0       # first dispatch index after last checkpoint

    while True:
        report_item = report_queue.get()
        if report_item is None:
            break
        completed_objects += 1

        # --- Track consumed keys (shallow check) ---
        if shallow_check:
            if report_item.get('consumed_src_key') is not None:
                last_checkpoint_src = report_item['consumed_src_key']
            if report_item.get('consumed_dst_key') is not None:
                last_checkpoint_dst = report_item['consumed_dst_key']

        # --- Watermark tracking (deep check) ---
        if not shallow_check:
            idx = report_item['dispatch_index']
            src_key = report_item.get('consumed_src_key')
            dst_key = report_item.get('consumed_dst_key')
            dispatch_map[idx] = (src_key, dst_key, report_item['increment_difference_counter'])

            # Merge completed index into intervals.
            merge_completed_index(idx, start_to_end, end_to_start)

            # Update watermark: end of interval starting at checkpoint_base.
            new_watermark = start_to_end.get(checkpoint_base)
            if new_watermark is not None and new_watermark != watermark:
                old_watermark = watermark
                objects_since_ckpt += (
                    (new_watermark + 1) if old_watermark is None
                    else (new_watermark - old_watermark)
                )
                watermark = new_watermark

            # Checkpoint if enough objects confirmed at watermark.
            if (checkpoint_file and watermark is not None
                    and objects_since_ckpt >= periodic_report):
                # Scan dispatch_map entries up to watermark for last
                # valid (non-None) keys.
                watermark_diffs_this_epoch = 0
                for i in sorted(k for k in dispatch_map if k <= watermark):
                    source_key, destination_key, had_diff = dispatch_map[i]
                    if source_key is not None:
                        last_checkpoint_src = source_key
                    if destination_key is not None:
                        last_checkpoint_dst = destination_key
                    if had_diff:
                        watermark_diffs_this_epoch += 1

                watermark_objects_total += objects_since_ckpt
                watermark_differences_total += watermark_diffs_this_epoch
                current_elapsed = prior_elapsed_time + (time.time() - start_time)
                save_checkpoint(checkpoint_file, last_checkpoint_src,
                                last_checkpoint_dst, watermark_objects_total,
                                completed_objects,
                                watermark_differences_total,
                                current_elapsed, mode='deep')
                objects_since_ckpt = 0

                # Trim: remove dispatch_map entries and intervals
                # at or before watermark.
                for i in [k for k in dispatch_map if k <= watermark]:
                    del dispatch_map[i]
                to_remove = [(s, e) for s, e in start_to_end.items()
                             if e <= watermark]
                for s, e in to_remove:
                    del start_to_end[s]
                    del end_to_start[e]

                # Advance checkpoint_base so watermark lookup uses
                # the correct starting index after trim.
                checkpoint_base = watermark + 1

        if report_item['increment_difference_counter']:
            total_object_differences += 1

        # Write the report item to the output file.
        if report_item['log_message'] != '':
            with open(output_file, 'a') as f:
                f.write(report_item['log_message'] + ',  Differences: ' +
                        report_item['differences'].__str__() + '\n')

        # --- Progress reporting ---
        if (completed_objects % periodic_report) == 0:
            segment_elapsed_time = time.time() - start_time
            elapsed_time = prior_elapsed_time + segment_elapsed_time
            net_elapsed_time = segment_elapsed_time - prev_segment_time
            log(f'Processed {completed_objects} objects '
                f'in {net_elapsed_time:.2f} seconds, '
                f'total elapsed {elapsed_time:.2f} seconds', 'INFO')
            prev_segment_time = segment_elapsed_time
            # Save checkpoint (shallow mode only; deep uses watermark above).
            # In shallow mode watermark_objects == total_objects_processed
            # because items arrive in order.
            if shallow_check and checkpoint_file:
                current_elapsed = prior_elapsed_time + (time.time() - start_time)
                save_checkpoint(checkpoint_file, last_checkpoint_src,
                                last_checkpoint_dst, completed_objects,
                                completed_objects, total_object_differences,
                                current_elapsed, mode='shallow')

    # Output the final report.
    log('------Final report------', 'INFO')
    total_execution_time = prior_elapsed_time + (time.time() - start_time)
    throughput = 0
    if total_execution_time > 0:
        throughput = completed_objects / total_execution_time
    log(f'Total objects processed (identical objects + objects with differences): {completed_objects}', 'INFO')
    log(f'Total objects with differences: {total_object_differences}', 'INFO')
    log(f'Total execution time: {total_execution_time:.2f} seconds', 'INFO')
    log(f'Throughput: {throughput:.2f} objects/second', 'INFO')
    log('------End of report------', 'INFO')

def validate_input(args):
    """
    Validate the input arguments.
    """
    # Validate if the source and destination endpoint urls are valid.
    if not args['source_endpoint_url'].startswith('http'):
        raise ValueError('Source endpoint URL must start with http(s)')
    if not args['destination_endpoint_url'].startswith('http'):
        raise ValueError('Destination endpoint URL must start with http(s)')

    # Validate if the source and destination bucket names are valid.
    if not args['source_bucket_name']:
        raise ValueError('Source bucket name cannot be empty')
    if not args['destination_bucket_name']:
        raise ValueError('Destination bucket name cannot be empty')

    # Validate that the source and destination access keys are valid.
    if not args['source_access_key']:
        raise ValueError('Source access key cannot be empty')
    if not args['destination_access_key']:
        raise ValueError('Destination access key cannot be empty')

    # Validate that the source and destination secret keys are valid.
    if not args['source_secret_key']:
        raise ValueError('Source secret key cannot be empty')
    if not args['destination_secret_key']:
        raise ValueError('Destination secret key cannot be empty')

    # Validate number of processes.
    if args.get('num_processes') <= 0:
        raise ValueError('num_processes must be a positive integer.')

    # Validate number of connections.
    if args.get('num_connections') <= 0:
        raise ValueError('num_connections must be a positive integer.')

    # Validate max_queue_size.
    if args.get('max_queue_size') <= 0:
        raise ValueError('max_queue_size must be a positive integer.')

    # Create the output file directory if it doesn't exist.
    output_dir = os.path.dirname(args['output_file'])
    if output_dir and not os.path.exists(output_dir):
        os.makedirs(output_dir, exist_ok=True)
        log(f'Created output directory: {output_dir}', 'INFO')

def main():
    def str2bool(v):
        """Method to handle bool types passed in."""
        if isinstance(v, bool):
            return v
        if v.lower() in ('yes', 'true', 't', 'y', '1'):
            return True
        elif v.lower() in ('no', 'false', 'f', 'n', '0'):
            return False
        raise argparse.ArgumentTypeError('Boolean value expected.')

    # Parse the args from the command line.
    parser = argparse.ArgumentParser(description='Tool to compute the delta '
                                                 'between two buckets.')
    # Source bucket details.
    parser.add_argument('--source_bucket_name', required=True,
                        metavar='SOURCE_BUCKET',
                        help='Source bucket name')

    parser.add_argument('--source_endpoint_url', required=True,
                        metavar='SOURCE_ENDPOINT_URL',
                        help='Source endpoint URL')

    parser.add_argument('--source_secret_key', required=True,
                        metavar='SOURCE_SECRET_KEY',
                        help='Source secret key')

    parser.add_argument('--source_access_key', required=True,
                        metavar='SOURCE_ACCESS_KEY',
                        help='Source access key')

    # Destination bucket details.
    parser.add_argument('--destination_bucket_name', required=True,
                        metavar='DESTINATION_BUCKET',
                        help='Destination bucket name')

    parser.add_argument('--destination_endpoint_url', required=True,
                        metavar='DESTINATION_ENDPOINT_URL',
                        help='Destination endpoint URL')

    parser.add_argument('--destination_access_key', required=True,
                        metavar='DESTINATION_ACCESS_KEY',
                        help='Destination access key.')

    parser.add_argument('--destination_secret_key', required=True,
                        metavar='DESTINATION_SECRET_KEY',
                        help='Destination secret key.')

    # Output file.
    parser.add_argument('--output_file', required=True,
                        metavar='OUTPUT_FILE',
                        help='Output file for differences')

    # Control flow arguments.
    parser.add_argument('--shallow_check', default=True,
                        required=False,
                        help='If true, the tool will only return object that '
                             'are missing without checking the metadata. If '
                             'false, the tool will check the metadata of the '
                             'objects and return the objects that are '
                             'missing or have different metadata.')

    parser.add_argument('--compare_object_tags', default=True,
                        required=False,
                        help='If true, the tool will compare object tags '
                             'during deep checks.')

    # Concurrency arguments.
    parser.add_argument('--num_connections', default=10, type=int,
                        help='Number of connections for requests')
    parser.add_argument('--num_processes', default=10, type=int,
                        help='Number of worker processes to use for parallel '
                             'processing.')
    parser.add_argument('--num_objects_report', default=1000, type=int,
                        help='Checkpoint for reporting progress. The tool will '
                             'report progress every num_objects_report objects '
                             'processed.')
    parser.add_argument('--max_queue_size', default=100, type=int,
                        help='Maximum number of items in the work queue. If the queue reaches this size, '
                             'the producer will block until space becomes available.')

    # Set the log level.
    parser.add_argument('--log_level',
                        choices=['DEBUG', 'WARN', 'INFO', 'ERROR'],
                        default='INFO',
                        help='Set the log level (DEBUG, WARN, INFO, ERROR)')

    # Resumability argument.
    parser.add_argument('--resume', action='store_true', default=False,
                        help='Resume from last checkpoint if available. '
                             'If no checkpoint exists, starts fresh.')

    # Parse arguments.
    args = vars(parser.parse_args())

    # Validate input args.
    log(f'Validating input arguments: {args}', 'DEBUG')
    validate_input(args)
    log('Input arguments validated successfully', 'INFO')

    # Set global variables.
    global current_log_level
    current_log_level = LOG_LEVELS[args['log_level']]
    log(f'Log level set to {args["log_level"]}', 'INFO')
    global SOURCE_BUCKET
    global DESTINATION_BUCKET
    SOURCE_BUCKET = args['source_bucket_name']
    DESTINATION_BUCKET = args['destination_bucket_name']

    # Set up checkpoint file path and handle resume logic.
    checkpoint_file = get_checkpoint_file_path(SOURCE_BUCKET, DESTINATION_BUCKET)
    log(f'Checkpoint file path: {checkpoint_file}', 'INFO')

    start_after_src = None
    start_after_dst = None
    initial_objects_processed = 0
    initial_object_differences = 0
    prior_elapsed_time = 0

    current_mode = 'shallow' if str2bool(args['shallow_check']) else 'deep'

    if args['resume']:
        checkpoint = load_checkpoint(checkpoint_file)
        if checkpoint:
            # Validate required keys in the checkpoint.
            required_keys = ['last_src_key', 'last_dst_key',
                             'watermark_objects', 'total_objects_processed',
                             'mode']
            missing_keys = [k for k in required_keys if k not in checkpoint]
            if missing_keys:
                log(f'Checkpoint is missing required keys: {missing_keys}. '
                    f'Discarding checkpoint and starting fresh.', 'WARN')
                delete_checkpoint(checkpoint_file)
            elif checkpoint['mode'] != current_mode:
                log(f'Checkpoint mode ({checkpoint["mode"]}) does not match '
                    f'current mode ({current_mode}). '
                    f'Discarding checkpoint and starting fresh.', 'INFO')
                delete_checkpoint(checkpoint_file)
            else:
                log(f'Resuming from checkpoint: '
                    f'watermark_objects={checkpoint["watermark_objects"]}, '
                    f'total_objects_processed='
                    f'{checkpoint["total_objects_processed"]}', 'INFO')
                start_after_src = checkpoint.get('last_src_key')
                start_after_dst = checkpoint.get('last_dst_key')
                initial_objects_processed = checkpoint.get(
                    'watermark_objects', 0)
                initial_object_differences = checkpoint.get(
                    'total_object_differences', 0)
                prior_elapsed_time = checkpoint.get('elapsed_time', 0)
        else:
            log('No checkpoint found, starting fresh', 'INFO')
    else:
        # Fresh start - delete any existing checkpoint to avoid confusion
        if os.path.exists(checkpoint_file):
            log('Starting fresh, removing existing checkpoint', 'INFO')
            delete_checkpoint(checkpoint_file)
        # Fresh run should not append to stale output from a previous run.
        if os.path.exists(args['output_file']):
            log(f'Starting fresh, removing existing output file: '
                f'{args["output_file"]}', 'INFO')
            os.remove(args['output_file'])

    # Set up the source and destination clients.
    src_client = get_client(args['source_endpoint_url'],
                            args['source_access_key'],
                            args['source_secret_key'],
                            args['num_connections'])
    dst_client = get_client(args['destination_endpoint_url'],
                            args['destination_access_key'],
                            args['destination_secret_key'],
                            args['num_connections'])

    '''
    Set up the queues and processes for parallel processing.

    Work Queue: This queue holds the work items to be processed by worker
    processes. Each work item is a dictionary containing details about the object
    requiring a deep check. The queue size is limited to prevent unbounded memory
    growth. When full, the producer will block until space is available.

    Report Queue: This queue holds the report items to be processed by the
    report process. The item in this queue had passed the shallow and deep
    check and the tool has found differences between objects. The report
    process consumes the report_item and outputs it to the file.
    '''
    work_queue = Queue(maxsize=args['max_queue_size'])
    report_queue = Queue()
    process_list = []
    for ii in range(args['num_processes']):
        worker_process = Process(target=process_object,
                                 args=(src_client, dst_client, work_queue,
                                       report_queue))
        process_list.append(worker_process)
        worker_process.start()

    report_process = Process(target=report_object,
                             args=(report_queue, args['num_objects_report'],
                                   args['output_file'], checkpoint_file,
                                   str2bool(args['shallow_check']),
                                   initial_objects_processed,
                                   initial_object_differences,
                                   prior_elapsed_time))
    report_process.start()

    # Start the timer.
    start_time = time.time()

    # List all objects in the source bucket.
    log(f'Listing all objects from source bucket: {SOURCE_BUCKET}', 'INFO')
    iter_a = list_all_objects(src_client, start_after=start_after_src)

    # List all objects in the destination bucket.
    log(f'Listing all objects from destination bucket: {DESTINATION_BUCKET}', 'INFO')
    iter_b = list_all_objects(dst_client, False, start_after=start_after_dst)

    # Start computing the differences in parallel.
    log('Computing differences between source and destination buckets', 'INFO')
    compare_buckets_merge_diff(iter_a, iter_b, args['output_file'],
                               work_queue if str2bool(args['shallow_check']) is not True else None,
                               report_queue,
                               src_client, dst_client,
                               str2bool(args['compare_object_tags']),
                               str2bool(args['shallow_check']))

    # Stop the timer.
    elapsed_time = time.time() - start_time
    check_mode_str = 'shallow' if str2bool(args['shallow_check']) is True else 'deep'
    log(f'Completed listing and performed {check_mode_str} checks in '
        f'{elapsed_time:.2f} seconds ', 'INFO')

    if not str2bool(args['shallow_check']):
        log('Waiting to fetch object metadata to compute the delta', 'INFO')

    # Send the termination signal to the worker processes.
    for _ in range(args['num_processes']):
      work_queue.put(None)

    # Wait for all worker processes to finish.
    for worker_process in process_list:
      worker_process.join()

    # Send the termination signal to the report process.
    report_queue.put(None)

    # Wait for the report thread to finish.
    report_process.join()

    # Delete checkpoint file on successful completion.
    delete_checkpoint(checkpoint_file)

    log(stats_counters, 'INFO')
    log('Bucket delta check complete', 'INFO')

if __name__ == '__main__':
    main()
