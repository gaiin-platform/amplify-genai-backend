# Copyright (c) 2024 Vanderbilt University
# Authors: Jules White, Allen Karns, Karely Rodriguez, Max Moundas

import json
import os
import re
import time
import asyncio
import math
import psycopg2
from pgvector.psycopg2 import register_vector
from pycommon.decorators import required_env_vars
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Tuple, Set, Optional
from datetime import datetime, timezone
from pycommon.dal.providers.aws.resource_perms import (
    DynamoDBOperation, SQSOperation, SecretsManagerOperation
)
from pycommon.api.credentials import get_credentials
from shared_functions import generate_embeddings, generate_global2_query_embedding, truncate_content_for_model, embedding_model_name
import boto3
import asyncio
from boto3.dynamodb.conditions import Key

bedrock_agent_runtime = boto3.client("bedrock-agent-runtime")
from pycommon.api.ops import api_tool
from pycommon.api.amplify_groups import verify_user_in_amp_group
from datetime import datetime, timezone
from rag.rag_secrets import store_ds_secrets_for_rag
from pycommon.authz import validated, setup_validated, add_api_access_types
from schemata.schema_validation_rules import rules
from schemata.permissions import get_permission_checker
from pycommon.const import APIAccessType
from pycommon.logger import getLogger
from pycommon.api.critical_logging import log_critical_error, SEVERITY_HIGH
from rag.vector_store import VectorKind, legacy_rows, partition_source_ids
from pycommon.rag.contracts import EmbeddingNamespace
from rag.dynamodb_vector_store import DynamoDBVectorStore
from migration_hook import alias_never_embedded, alias_sources, global2_twin, queue_for_migration
import traceback

add_api_access_types([APIAccessType.CHAT.value, APIAccessType.DUAL_EMBEDDING.value])
setup_validated(rules, get_permission_checker)
logger = getLogger("embedding_dual_retrieval")

pg_host = os.environ["RAG_POSTGRES_DB_READ_ENDPOINT"]
pg_user = os.environ["RAG_POSTGRES_DB_USERNAME"]
pg_database = os.environ["RAG_POSTGRES_DB_NAME"]
pg_port = int(os.environ.get("RAG_POSTGRES_DB_PORT", "3306"))  # Default to 3306 if not set
rag_pg_password = os.environ["RAG_POSTGRES_DB_SECRET"]
api_version = os.environ["API_VERSION"]
object_access_table = os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"]
assistants_table_name = os.environ.get("ASSISTANTS_DYNAMODB_TABLE")
queue_url = os.environ["RAG_CHUNK_DOCUMENT_QUEUE_URL"]
s3_bucket = os.environ["S3_FILE_TEXT_BUCKET_NAME"]
sqs = boto3.client("sqs")


# Define the permission levels that grant access
permission_levels = ["read", "write", "owner"]

pg_password = get_credentials(rag_pg_password)

class EmbeddingPerformanceCache:
    """
    Caching layer for embedding operations to eliminate redundant checks.
    """
    def __init__(self):
        self._permission_cache: Dict[str, Dict[str, Tuple[bool, float]]] = {}  # user -> {src_id: (has_access, timestamp)}
        self._embedding_status_cache: Dict[str, Tuple[str, float]] = {}  # src_id -> (status, timestamp)
        self._failed_documents_cache: Dict[str, Tuple[str, float, int]] = {}  # src_id -> (failure_reason, timestamp, failure_count)
        self._group_permission_cache: Dict[str, Dict[str, Tuple[List[str], List[str], float]]] = {}  # user -> {group_key: (accessible, denied, timestamp)}
        self._ast_permission_cache: Dict[str, Dict[str, Tuple[List[str], List[str], float]]] = {}  # user -> {ast_key: (accessible, denied, timestamp)}
        
        # Cache TTL settings (in seconds)
        self.permission_cache_ttl = 300  # 5 minutes for permissions
        self.embedding_status_cache_ttl = 30  # 30 seconds for embedding status
        self.failed_documents_cache_ttl = 3600  # 60 minutes for failures (increased from 30)
        self.sqs_permission_failure_ttl = 86400  # 24 hours for SQS permission failures
        
    def _is_cache_valid(self, timestamp: float, ttl: int) -> bool:
        """Check if cache entry is still valid based on TTL"""
        return time.time() - timestamp < ttl
    
    def get_cached_permission(self, user: str, src_id: str) -> Optional[bool]:
        """Get cached permission result for user+src_id"""
        user_cache = self._permission_cache.get(user, {})
        if src_id in user_cache:
            has_access, timestamp = user_cache[src_id]
            if self._is_cache_valid(timestamp, self.permission_cache_ttl):
                return has_access
        return None
    
    def cache_permission(self, user: str, src_id: str, has_access: bool):
        """Cache permission result for user+src_id"""
        if user not in self._permission_cache:
            self._permission_cache[user] = {}
        self._permission_cache[user][src_id] = (has_access, time.time())
    
    def get_cached_embedding_status(self, src_id: str) -> Optional[str]:
        """Get cached embedding status for src_id"""
        if src_id in self._embedding_status_cache:
            status, timestamp = self._embedding_status_cache[src_id]
            if self._is_cache_valid(timestamp, self.embedding_status_cache_ttl):
                return status
        return None
    
    def cache_embedding_status(self, src_id: str, status: str):
        """Cache embedding status for src_id"""
        self._embedding_status_cache[src_id] = (status, time.time())
    
    def is_document_failed(self, src_id: str) -> Tuple[bool, Optional[str], int]:
        """Check if document is marked as permanently failed"""
        if src_id in self._failed_documents_cache:
            failure_data = self._failed_documents_cache[src_id]
            failure_reason, timestamp, failure_count = failure_data[:3]
            ttl_key = failure_data[3] if len(failure_data) > 3 else 'default'
            
            # Use appropriate TTL based on failure type
            ttl = self.sqs_permission_failure_ttl if ttl_key == 'sqs_perm' else self.failed_documents_cache_ttl
            
            if self._is_cache_valid(timestamp, ttl):
                return True, failure_reason, failure_count
        return False, None, 0
    
    def mark_document_failed(self, src_id: str, failure_reason: str, failure_count: int = 1):
        """Mark document as permanently failed"""
        # Use longer TTL for SQS permission failures since they won't fix themselves
        ttl_key = 'sqs_perm' if 'SQS Permission' in failure_reason else 'default'
        self._failed_documents_cache[src_id] = (failure_reason, time.time(), failure_count, ttl_key)
    
    def get_cached_group_permissions(self, user: str, group_key: str) -> Optional[Tuple[List[str], List[str]]]:
        """Get cached group permission results"""
        user_cache = self._group_permission_cache.get(user, {})
        if group_key in user_cache:
            accessible, denied, timestamp = user_cache[group_key]
            if self._is_cache_valid(timestamp, self.permission_cache_ttl):
                return accessible, denied
        return None
    
    def cache_group_permissions(self, user: str, group_key: str, accessible: List[str], denied: List[str]):
        """Cache group permission results"""
        if user not in self._group_permission_cache:
            self._group_permission_cache[user] = {}
        self._group_permission_cache[user][group_key] = (accessible, denied, time.time())
    
    def get_cached_ast_permissions(self, user: str, ast_key: str) -> Optional[Tuple[List[str], List[str]]]:
        """Get cached AST permission results"""
        user_cache = self._ast_permission_cache.get(user, {})
        if ast_key in user_cache:
            accessible, denied, timestamp = user_cache[ast_key]
            if self._is_cache_valid(timestamp, self.permission_cache_ttl):
                return accessible, denied
        return None
    
    def cache_ast_permissions(self, user: str, ast_key: str, accessible: List[str], denied: List[str]):
        """Cache AST permission results"""
        if user not in self._ast_permission_cache:
            self._ast_permission_cache[user] = {}
        self._ast_permission_cache[user][ast_key] = (accessible, denied, time.time())
    
    def cleanup_expired_entries(self):
        """Clean up expired cache entries to prevent memory bloat"""
        current_time = time.time()
        
        # Clean permission cache
        for user in list(self._permission_cache.keys()):
            user_cache = self._permission_cache[user]
            expired_keys = [src_id for src_id, (_, timestamp) in user_cache.items() 
                          if not self._is_cache_valid(timestamp, self.permission_cache_ttl)]
            for key in expired_keys:
                del user_cache[key]
            if not user_cache:
                del self._permission_cache[user]
        
        # Clean embedding status cache
        expired_keys = [src_id for src_id, (_, timestamp) in self._embedding_status_cache.items() 
                       if not self._is_cache_valid(timestamp, self.embedding_status_cache_ttl)]
        for key in expired_keys:
            del self._embedding_status_cache[key]
        
        # Clean failed documents cache with appropriate TTL
        expired_keys = []
        for src_id, failure_data in self._failed_documents_cache.items():
            _, timestamp = failure_data[:2]
            ttl_key = failure_data[3] if len(failure_data) > 3 else 'default'
            ttl = self.sqs_permission_failure_ttl if ttl_key == 'sqs_perm' else self.failed_documents_cache_ttl
            if not self._is_cache_valid(timestamp, ttl):
                expired_keys.append(src_id)
        for key in expired_keys:
            del self._failed_documents_cache[key]

# Global cache instance
performance_cache = EmbeddingPerformanceCache()


def _normalize_embedding_source_id(source_id):
    """Normalize a source ID before using it as a progress-table key."""
    if not isinstance(source_id, str):
        return None
    normalized = source_id.strip()
    if "://" in normalized:
        normalized = normalized.split("://", 1)[1]
    return normalized or None


def _source_ids_from_results(results):
    """Extract canonical source IDs from legacy tuple or object results."""
    source_ids = set()
    for result in results or []:
        source_id = None
        if isinstance(result, dict):
            source_id = result.get("src") or result.get("file") or result.get("source")
        elif isinstance(result, (list, tuple)) and len(result) > 1:
            # Existing PostgreSQL rows place src at index 1.
            source_id = result[1]
        normalized = _normalize_embedding_source_id(source_id)
        if normalized:
            source_ids.add(normalized)
    return source_ids


def _report_under_original_ids(rows, original_ids):
    """Rows served from a global2 copy carry the id the caller asked for (the chat service matches on it)."""
    reported = []
    for row in rows:
        if isinstance(row, (tuple, list)) and len(row) > 1:
            source = _normalize_embedding_source_id(row[1]) or row[1]
            if source in original_ids:
                row = type(row)([*row[:1], original_ids[source], *row[2:]])
        reported.append(row)
    return reported


def _migration_table():
    """The RAG migration state table, or None when migration is not deployed."""
    name = os.environ.get("RAG_MIGRATION_TABLE", "")
    if not name or name == "unset":
        return None
    try:
        return boto3.resource("dynamodb").Table(name)
    except Exception:
        return None


_recently_marked = {}               # content hash -> when this container last stamped it
MARK_ACCESS_EVERY_SECONDS = 3600    # a hot document is not written on every question
ACCESS_PRECISION_SECONDS = 86400    # the stored time only moves forward by a day or more
CONTENT_KEY = re.compile(r"^global2?/([0-9a-f]{64})\.content\.json$")


def mark_sources_accessed(source_ids, accessed_at=None):
    """Record that documents were used by a retrieval: ``lastAccessedAt`` on the document's content row in the hash-files
    table (id = sha256 of the file). The chat service stamps the same field, and the retention sweep and the migration read
    it, so there is one record of when a document was last used whichever key reached it (global/ and global2/ share the
    hash).

    Every source that was searched counts as used: an assistant with 100 documents is using all 100 even when only a
    few come back in the top results. Sources without a content row are ignored; this helper must never make retrieval
    fail or create records. Writes are skipped for documents this container stamped within the last hour, and the
    stored time only moves when it is more than a day old.
    """
    hashes = set()
    for source_id in source_ids or []:
        match = CONTENT_KEY.match(_normalize_embedding_source_id(source_id) or "")
        if match:
            hashes.add(match.group(1))
    started = time.time()
    hashes = {h for h in hashes if started - _recently_marked.get(h, 0) >= MARK_ACCESS_EVERY_SECONDS}
    if not hashes:
        return

    timestamp = accessed_at or datetime.now(timezone.utc).isoformat()
    cutoff = datetime.fromtimestamp(started - ACCESS_PRECISION_SECONDS, timezone.utc).isoformat()
    try:
        table = boto3.resource("dynamodb").Table(os.environ["HASH_FILES_DYNAMO_TABLE"])
    except Exception as error:
        logger.warning("Unable to initialize document access tracking: %s", error)
        return

    def stamp(content_hash):
        try:
            table.update_item(
                Key={"id": content_hash},
                UpdateExpression="SET lastAccessedAt = :lastAccessedAt",
                ConditionExpression="attribute_exists(id) AND (attribute_not_exists(lastAccessedAt) OR lastAccessedAt < :cutoff)",
                ExpressionAttributeValues={":lastAccessedAt": timestamp, ":cutoff": cutoff},
            )
        except Exception as error:
            # Access tracking is bookkeeping, never a retrieval gate. A stamp that is already recent
            # (or a missing record) is the normal "no write needed" outcome.
            if "ConditionalCheckFailed" not in str(error):
                logger.warning("Could not update lastAccessedAt for %s: %s", content_hash, error)
        _recently_marked[content_hash] = started

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(stamp, hashes))


def _search_global2(global2_query_embedding, global2_ids, kind, limit):
    if not global2_ids:
        return []
    if not global2_query_embedding:
        raise ValueError("global2 sources require a global2 query embedding")
    return legacy_rows(
        DynamoDBVectorStore().search(global2_query_embedding, global2_ids, kind=kind, limit=limit)
    )


def get_top_similar_qas(query_embedding, src_ids, limit=5, global2_query_embedding=None):
    global2_ids = partition_source_ids(src_ids).get(EmbeddingNamespace.GLOBAL2, [])
    legacy_ids = partition_source_ids(src_ids).get(EmbeddingNamespace.GLOBAL, [])
    global2_results = _search_global2(global2_query_embedding, global2_ids, VectorKind.QA, limit)
    if not legacy_ids:
        return global2_results
    src_ids = legacy_ids
    # DEFENSIVE: Validate query_embedding for NaN before PostgreSQL query
    if not query_embedding or any(math.isnan(x) if isinstance(x, (int, float)) else False for x in query_embedding):
        logger.error("[DEFENSIVE] NaN or empty embedding detected in get_top_similar_qas - refusing to query PostgreSQL")
        log_critical_error(
            function_name="get_top_similar_qas",
            error_type="NaNInQAQueryEmbedding",
            error_message="NaN or empty values detected in query embedding before PostgreSQL vector search",
            severity=SEVERITY_HIGH,
            stack_trace=traceback.format_exc(),
            context={
                "src_ids_count": len(src_ids) if src_ids else 0,
                "limit": limit,
                "embedding_length": len(query_embedding) if query_embedding else 0
            }
        )
        return []  # Return empty results instead of crashing PostgreSQL

    with psycopg2.connect(
        host=pg_host,
        database=pg_database,
        user=pg_user,
        password=pg_password,
        port=pg_port,
    ) as conn:

        # Register pgvector extension
        register_vector(conn)
        with conn.cursor() as cur:
            # Ensure the query_embedding is a list of floats
            assert isinstance(
                query_embedding, list
            ), "Expected query_embedding to be a list of floats"

            # Convert the query_embedding list to a PostgreSQL array literal
            embedding_literal = "[" + ",".join(map(str, query_embedding)) + "]"

            # Prepare SQL query and parameters based on whether src_ids are provided
            query_params = [embedding_literal, limit]  # query_embedding is already a list of floats
            src_ids_array = "{}"
            if src_ids:
                # Convert src_ids list to a format suitable for the ANY clause in PostgreSQL
                src_ids_array = "{" + ",".join(map(str, src_ids)) + "}"


            query_params.insert(
                1, src_ids_array
            )  # Append the limit to the query parameters
            # Append the limit to the query parameters

            # Create SQL query string with a placeholder for the optional src_clause and a limit
            sql_query = f"""
                SELECT content, src, locations, orig_indexes, char_index, token_count, id, ((qa_vector_embedding <#> %s::vector) * -1) AS distance
                FROM embeddings
                WHERE src = ANY(%s)  -- Use the ARRAY constructor for src_ids
                ORDER BY distance DESC  -- Order by distance for ordering
                LIMIT %s  -- Use a placeholder for the limit
            """
            logger.info(f"Executing QA SQL query: {sql_query}")
            logger.info(f"Query params - src_ids_array: {src_ids_array}, limit: {limit}")
            try:
                cur.execute(sql_query, query_params)
                top_docs = cur.fetchall()
                logger.info(f"Top QA docs retrieved: {top_docs}")
            except Exception as e:
                logger.error(
                    f"An error occurred while fetching top similar QAs: {e}",
                    exc_info=True,
                )
                
                # CRITICAL: PostgreSQL query failure for QA embeddings - user cannot retrieve data
                log_critical_error(
                    function_name="get_top_similar_qas",
                    error_type="PostgreSQLQAQueryFailure",
                    error_message=f"Failed to fetch top similar QAs from PostgreSQL: {str(e)}",
                    severity=SEVERITY_HIGH,
                    stack_trace=traceback.format_exc(),
                    context={
                        "src_ids_count": len(src_ids) if src_ids else 0,
                        "limit": limit,
                        "pg_host": pg_host,
                        "pg_database": pg_database
                    }
                )
                
                raise
    return global2_results + top_docs


def get_top_similar_docs(query_embedding, src_ids, limit=5, global2_query_embedding=None):
    global2_ids = partition_source_ids(src_ids).get(EmbeddingNamespace.GLOBAL2, [])
    legacy_ids = partition_source_ids(src_ids).get(EmbeddingNamespace.GLOBAL, [])
    global2_results = _search_global2(global2_query_embedding, global2_ids, VectorKind.CONTENT, limit)
    if not legacy_ids:
        return global2_results
    src_ids = legacy_ids
    # DEFENSIVE: Validate query_embedding for NaN before PostgreSQL query
    if not query_embedding or any(math.isnan(x) if isinstance(x, (int, float)) else False for x in query_embedding):
        logger.error("[DEFENSIVE] NaN or empty embedding detected in get_top_similar_docs - refusing to query PostgreSQL")
        log_critical_error(
            function_name="get_top_similar_docs",
            error_type="NaNInDocQueryEmbedding",
            error_message="NaN or empty values detected in query embedding before PostgreSQL vector search",
            severity=SEVERITY_HIGH,
            stack_trace=traceback.format_exc(),
            context={
                "src_ids_count": len(src_ids) if src_ids else 0,
                "limit": limit,
                "embedding_length": len(query_embedding) if query_embedding else 0
            }
        )
        return []  # Return empty results instead of crashing PostgreSQL

    with psycopg2.connect(
        host=pg_host,
        database=pg_database,
        user=pg_user,
        password=pg_password,
        port=pg_port,
    ) as conn:

        # Register pgvector extension
        register_vector(conn)
        with conn.cursor() as cur:

            # Ensure the query_embedding is a list of floats
            assert isinstance(
                query_embedding, list
            ), "Expected query_embedding to be a list of floats"
            src_ids_array = "{}"
            if src_ids:
                # Convert src_ids list to a format suitable for the ANY clause in PostgreSQL
                src_ids_array = "{" + ",".join(map(str, src_ids)) + "}"

            # Prepare the query parameters
            # Note: query_embedding is passed directly as a list of floats
            query_params = [
                query_embedding,
                src_ids_array,
                limit,
            ]  # src_ids should be a tuple for psycopg2 to convert it to an array

            # Create SQL query string with placeholders for parameters
            sql_query = """
                SELECT content, src, locations, orig_indexes, char_index, token_count, id, ((vector_embedding <#> %s::vector) * -1) AS distance
                FROM embeddings
                WHERE src = ANY(%s)  -- Use the ARRAY constructor for src_ids
                ORDER BY distance DESC  -- Order by distance for ordering
                LIMIT %s  -- Use a placeholder for the limit
            """
            logger.info(f"Executing Top Similar SQL query: {sql_query}")
            logger.info(f"Query params - src_ids_array: {src_ids_array}, limit: {limit}")
            try:
                cur.execute(sql_query, query_params)
                top_docs = cur.fetchall()
                logger.info(f"Top similar docs retrieved: {top_docs}")
            except Exception as e:
                logger.error(f"An error occurred while fetching top similar docs: {e}", exc_info=True)
                
                # CRITICAL: PostgreSQL query failure for doc embeddings - user cannot retrieve data
                log_critical_error(
                    function_name="get_top_similar_docs",
                    error_type="PostgreSQLDocQueryFailure",
                    error_message=f"Failed to fetch top similar docs from PostgreSQL: {str(e)}",
                    severity=SEVERITY_HIGH,
                    stack_trace=traceback.format_exc(),
                    context={
                        "src_ids_count": len(src_ids) if src_ids else 0,
                        "limit": limit,
                        "pg_host": pg_host,
                        "pg_database": pg_database
                    }
                )
                
                raise
    return global2_results + top_docs


def classify_src_ids_by_access(raw_src_ids, current_user):
    """Cached + parallel permission checking with early failure detection"""
    accessible_src_ids = []
    access_denied_src_ids = []
    uncached_src_ids = []

    # Check cache first for all source IDs
    for src_id in raw_src_ids:
        # Skip documents that are permanently failed
        is_failed, failure_reason, _ = performance_cache.is_document_failed(src_id)
        if is_failed:
            access_denied_src_ids.append(src_id)
            continue
        
        # Check permission cache
        cached_permission = performance_cache.get_cached_permission(current_user, src_id)
        if cached_permission is not None:
            if cached_permission:
                accessible_src_ids.append(src_id)
            else:
                access_denied_src_ids.append(src_id)
        else:
            uncached_src_ids.append(src_id)

    # Parallel permission checking for uncached source IDs
    if uncached_src_ids:
        def check_single_permission(src_id):
            """Check permission for a single source ID - designed for parallel execution"""
            try:
                dynamodb = boto3.resource("dynamodb")
                table = dynamodb.Table(object_access_table)
                
                response = table.query(
                    KeyConditionExpression=Key("object_id").eq(src_id)
                    & Key("principal_id").eq(current_user)
                )

                # Check if the response has any items with the required permission levels
                items_with_access = [
                    item
                    for item in response.get("Items", [])
                    if item["permission_level"] in permission_levels
                ]

                has_access = len(items_with_access) > 0
                
                # Cache the result
                performance_cache.cache_permission(current_user, src_id, has_access)
                
                return src_id, has_access
                
            except Exception as e:
                logger.error(f"Error checking permission for {src_id}: {str(e)}")
                # Cache as denied on error to avoid repeated failures
                performance_cache.cache_permission(current_user, src_id, False)
                return src_id, False

        # Execute permission checks in parallel
        max_workers = min(10, len(uncached_src_ids))  # Limit concurrent DynamoDB queries
        
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Submit all permission check tasks
            future_to_src_id = {executor.submit(check_single_permission, src_id): src_id for src_id in uncached_src_ids}
            
            # Collect results as they complete
            for future in as_completed(future_to_src_id):
                try:
                    src_id, has_access = future.result()
                    if has_access:
                        accessible_src_ids.append(src_id)
                    else:
                        access_denied_src_ids.append(src_id)
                except Exception as e:
                    src_id = future_to_src_id[future]
                    logger.error(f"Error in parallel permission check for {src_id}: {str(e)}")
                    access_denied_src_ids.append(src_id)

    logger.info(f"Accessible src_ids: {accessible_src_ids}, Access denied src_ids: {access_denied_src_ids}")
    
    return accessible_src_ids, access_denied_src_ids


# groupId is the key : list of globals is the value
def classify_group_src_ids_by_access(raw_group_src_ids, current_user, token):
    accessible_src_ids = []
    access_denied_src_ids = []
    
    # Early exit if no group sources
    if not raw_group_src_ids:
        return accessible_src_ids, access_denied_src_ids

    # Initialize a DynamoDB resource using boto3
    dynamodb = boto3.resource("dynamodb")
    groups_table = os.environ["ASSISTANT_GROUPS_DYNAMO_TABLE"]
    group_table = dynamodb.Table(groups_table)
    obj_access_table = dynamodb.Table(object_access_table)
    # if user meets the following criteria for a group then all datasources are approved
    # prereq groupId has perms
    # 1. group is public
    # 2. user is a member of the group
    # 3. is member of listed amplify groups - call
    # Iterate over each groupId and associated dataSourceIds
    for groupId, dataSourceIds in raw_group_src_ids.items():
        logger.debug("Checking perms for GroupId: %s DS Ids: %s", groupId, dataSourceIds)
        
        # Check cache first for this group
        group_key = f"{groupId}:{current_user}"
        cached_result = performance_cache.get_cached_group_permissions(current_user, group_key)
        if cached_result:
            cached_accessible, cached_denied = cached_result
            cached_known = set(cached_accessible) | set(cached_denied)
            # Filter cached results by current dataSourceIds
            group_accessible = [src_id for src_id in cached_accessible if src_id in dataSourceIds]
            group_denied = [src_id for src_id in cached_denied if src_id in dataSourceIds]
            uncached_ids = [src_id for src_id in dataSourceIds if src_id not in cached_known]
            accessible_src_ids.extend(group_accessible)
            access_denied_src_ids.extend(group_denied)
            logger.info(f"Cache hit for group {groupId}: {len(group_accessible)} accessible, {len(group_denied)} denied, {len(uncached_ids)} uncached")
            if not uncached_ids:
                continue
            # Some requested IDs weren't in cache — fall through to check them freshly
            logger.info(f"Cache miss for {len(uncached_ids)} new datasource IDs for group {groupId}, checking permissions")
            dataSourceIds = uncached_ids
        
        try:
            # ensure the groupId has perms to the ds
            accessible_to_group_ds_ids = []
            for src_id in dataSourceIds:
                response = obj_access_table.query(
                    KeyConditionExpression=Key("object_id").eq(src_id)
                    & Key("principal_id").eq(groupId)
                )
                logger.debug("Response items: %s", response.get("Items", []))
                # Check if the response has any items with the required permission levels
                items_with_access = [
                    item
                    for item in response.get("Items", [])
                    if item["permission_level"] in permission_levels
                ]
                logger.debug("Items with access: %s", items_with_access)

                if items_with_access:
                    accessible_to_group_ds_ids.append(src_id)
                else:
                    accessible_to_group_ds_ids.append(src_id)

            denied_ids = set(dataSourceIds) - set(accessible_to_group_ds_ids)
            access_denied_src_ids.extend(denied_ids)

            logger.info(
                f"group has access to the following ids: {accessible_to_group_ds_ids}\n Group was denied access to the following ids: {denied_ids}"
            )
            # ensure user is a part of the group
            response = group_table.get_item(Key={"group_id": groupId})
            # Check if the item was found
            if "Item" in response:
                item = response["Item"]
                # Check if the group is public or if the user is in the members
                if (
                    item.get("isPublic", False)
                    or current_user in item.get("members", {}).keys()
                    or current_user in item.get("systemUsers", [])
                    or verify_user_in_amp_group(token, item.get("amplifyGroups", []))
                ):
                    accessible_src_ids.extend(accessible_to_group_ds_ids)
                    # Cache successful access
                    performance_cache.cache_group_permissions(current_user, group_key, accessible_to_group_ds_ids, denied_ids)
                else:
                    access_denied_src_ids.extend(accessible_to_group_ds_ids)
                    # Cache denied access
                    performance_cache.cache_group_permissions(current_user, group_key, [], accessible_to_group_ds_ids)
            else:
                # If no item found for the groupId, assume access denied
                access_denied_src_ids.extend(accessible_to_group_ds_ids)
                # Cache denied access for missing group
                performance_cache.cache_group_permissions(current_user, group_key, [], accessible_to_group_ds_ids)

        except Exception as e:
            logger.error(f"An error occurred while processing groupId {groupId}: {e}")
            # In case of an error, consider the current groupId's src_ids as denied
            access_denied_src_ids.extend(dataSourceIds)
            # Cache error as denied to avoid repeated failures
            performance_cache.cache_group_permissions(current_user, group_key, [], dataSourceIds)

    logger.debug(f"Group Accessible src_ids: {accessible_src_ids}, Group Access denied src_ids: {access_denied_src_ids}")
    return accessible_src_ids, access_denied_src_ids

def _check_user_has_ast_path_access(lookup_table, ast_id, current_user, token):
    """
    Check if current_user has access to the published path of ast_id via
    ASSISTANT_LOOKUP_DYNAMODB_TABLE (AssistantIdIndex GSI).

    Returns (has_access: bool, item: dict | None)
    """
    try:
        response = lookup_table.query(
            IndexName="AssistantIdIndex",
            KeyConditionExpression=Key("assistantId").eq(ast_id)
        )
        if not response.get("Items"):
            logger.info(f"No lookup entry found for assistantId: '{ast_id}'")
            return False, None

        item = response["Items"][0]
        access_to = item.get("accessTo", {})

        if item.get("public", False):
            logger.info(f"AST {ast_id} is public — access granted")
            return True, item
        if current_user == item.get("createdBy"):
            logger.info(f"User {current_user} is creator of AST {ast_id} — access granted")
            return True, item
        if current_user in access_to.get("users", []):
            logger.info(f"User {current_user} is listed in accessTo.users for AST {ast_id} — access granted")
            return True, item
        if verify_user_in_amp_group(token, access_to.get("amplifyGroups", [])):
            logger.info(f"User {current_user} is member of amplifyGroups for AST {ast_id} — access granted")
            return True, item

        logger.info(f"User {current_user} does not have path-level access to AST {ast_id}")
        return False, item
    except Exception as e:
        logger.error(f"Error querying lookup table for AST {ast_id}: {str(e)}")
        return False, None


def assistant_owns_datasources(assistant_public_id, data_source_ids):
    """
    Verify that the given datasources actually belong to the assistant.

    Primary check: the latest version of the assistant in ASSISTANTS_DYNAMODB_TABLE
    contains the canonical `dataSources` list. A datasource is legitimate iff its
    key appears in that list.

    Fallback for drive-integration assistants: their `dataSources` list is empty
    because all files live under `data.integrationDriveData`. RAG processing grants
    the astp/xxx principal read access to each global/ content key in OBJECT_ACCESS,
    so for any IDs not matched by the record lookup we check OBJECT_ACCESS directly
    with assistant_public_id as the principal.

    Returns (owned_ids, not_owned_ids) preserving the input membership.
    """
    owned = []
    not_owned = []

    if not data_source_ids:
        return owned, not_owned

    if not assistants_table_name:
        logger.error("ASSISTANTS_DYNAMODB_TABLE not set — cannot verify assistant datasource ownership")
        return owned, list(data_source_ids)

    try:
        dynamodb = boto3.resource("dynamodb")
        assistants_table = dynamodb.Table(assistants_table_name)
        response = assistants_table.query(
            IndexName="AssistantIdIndex",
            KeyConditionExpression=Key("assistantId").eq(assistant_public_id),
            ScanIndexForward=False,  # latest version first
            Limit=1,
        )
        items = response.get("Items", [])
        if not items:
            logger.info("No assistant record found for %s — denying all datasources", assistant_public_id)
            return owned, list(data_source_ids)

        assistant = items[0]
        assistant_dss = assistant.get("dataSources", []) or []

        # Build the set of every key form a stored datasource can present as, so
        # we match regardless of whether retrieval sent the id, the raw key, or the
        # content key. Strip any protocol prefix to normalize (e.g. s3://global/..).
        allowed_keys = set()
        for ds in assistant_dss:
            if not isinstance(ds, dict):
                continue
            for field in ("id", "key"):
                val = ds.get(field)
                if val:
                    allowed_keys.add(val)
                    allowed_keys.add(val.split("://", 1)[1] if "://" in val else val)
            metadata = ds.get("metadata") or {}
            content_key = metadata.get("contentKey") if isinstance(metadata, dict) else None
            if content_key:
                allowed_keys.add(content_key)
                allowed_keys.add(content_key.split("://", 1)[1] if "://" in content_key else content_key)

        for src_id in data_source_ids:
            normalized = src_id.split("://", 1)[1] if "://" in src_id else src_id
            if src_id in allowed_keys or normalized in allowed_keys:
                owned.append(src_id)
            else:
                not_owned.append(src_id)

        logger.info(
            "Assistant %s owns %d/%d requested datasources via record lookup",
            assistant_public_id, len(owned), len(data_source_ids)
        )

        # Fallback: for drive-integration assistants dataSources is empty, but RAG
        # granted assistant_public_id (astp/xxx) read access in OBJECT_ACCESS for
        # each global/ content key. Check that directly for any unmatched IDs.
        if not_owned:
            logger.info(
                "Assistant %s: %d datasources unmatched in record, checking OBJECT_ACCESS "
                "with principal %s (drive-integration fallback)",
                assistant_public_id, len(not_owned), assistant_public_id
            )
            astp_good, astp_bad = classify_src_ids_by_access(not_owned, assistant_public_id)
            if astp_good:
                logger.info(
                    "Drive-integration fallback: %d datasources authorized via OBJECT_ACCESS "
                    "principal %s", len(astp_good), assistant_public_id
                )
            owned = owned + astp_good
            not_owned = astp_bad

        return owned, not_owned

    except Exception as e:
        logger.error("Error verifying assistant datasource ownership for %s: %s", assistant_public_id, str(e))
        return owned, list(data_source_ids)


def _has_object_access_grant(object_id, current_user):
    """
    True when current_user holds an object-access grant (read/write/owner) on object_id.
    Used as a last resort for Layered Assistants: a caller who requested access
    (availableOnRequest) has a grant but no published-path entry.
    """
    try:
        table = boto3.resource("dynamodb").Table(object_access_table)
        response = table.query(
            KeyConditionExpression=Key("object_id").eq(object_id)
            & Key("principal_id").eq(current_user)
        )
        return any(
            item.get("permission_level") in permission_levels
            for item in response.get("Items", [])
        )
    except Exception as e:
        logger.error(f"Error checking object access grant for {object_id}: {str(e)}")
        return False


def classify_ast_src_ids_by_access(raw_ast_src_ids, current_user, token):
    """
    For each ast key → datasource list decide whether the current user can read
    those datasources.

    The model is two independent gates:
      Gate 1 — does the CURRENT USER have access to the assistant?
      Gate 2 — does the ASSISTANT actually own the datasources?

    Gate 2 is answered authoritatively by looking the datasources up in the
    assistant's own record (assistant_owns_datasources), NOT by checking an
    OBJECT_ACCESS grant for a principal. This avoids relying on the leaf owner's
    email or an astp/... grant existing.

    The ast key is one of two shapes:

    1. Plain string  e.g. "ast/yyy"
       → Gate 1: user must have access to that assistant's published path
         (public / accessTo / createdBy), OR — fallback for assistants shared
         directly via object-access — direct user ownership of the datasources.
       → Gate 2: assistant_owns_datasources(ast_id, ...).

    2. JSON-serialised object  e.g. '{"layeredAstId":"astr/xxx","astId":"ast/yyy"}'
       Set by extractAssistantDatasources when a leaf was reached via a Layered
       Assistant (only when the current user is NOT the leaf owner).
       → Gate 1: user access checked against layeredAstId (the LA the user
         navigated to), NOT the leaf's own published path.
       → Gate 2: assistant_owns_datasources(astId, ...) — the leaf assistant's
         own record is authoritative for which datasources belong to it.
    """
    accessible_src_ids = []
    access_denied_src_ids = []

    if not raw_ast_src_ids:
        return accessible_src_ids, access_denied_src_ids

    dynamodb = boto3.resource("dynamodb")
    assistant_lookup_table_name = os.environ.get("ASSISTANT_LOOKUP_DYNAMODB_TABLE")

    if not assistant_lookup_table_name:
        logger.error("ASSISTANT_LOOKUP_DYNAMODB_TABLE environment variable is not set")
        for _, data_source_ids in raw_ast_src_ids.items():
            access_denied_src_ids.extend(data_source_ids)
        return accessible_src_ids, access_denied_src_ids

    lookup_table = dynamodb.Table(assistant_lookup_table_name)

    for raw_ast_key, data_source_ids in raw_ast_src_ids.items():
        logger.info(f"Checking permissions for AST key: {raw_ast_key}, DS IDs: {data_source_ids}")

        # ── Parse the key ──────────────────────────────────────────────────────
        layered_ast_id = None
        ast_id = raw_ast_key  # default: plain string

        if isinstance(raw_ast_key, str) and raw_ast_key.startswith("{"):
            try:
                parsed = json.loads(raw_ast_key)
                layered_ast_id = parsed.get("layeredAstId")
                ast_id = parsed.get("astId", raw_ast_key)
                logger.info(f"Parsed layered AST key — layeredAstId={layered_ast_id}, astId={ast_id}")
            except (json.JSONDecodeError, AttributeError):
                logger.warning(f"Could not parse AST key as JSON, treating as plain string: {raw_ast_key}")

        # Cache key uses the full raw_ast_key so layered and plain variants don't collide
        ast_cache_key = f"{raw_ast_key}:{current_user}"
        cached_result = performance_cache.get_cached_ast_permissions(current_user, ast_cache_key)
        if cached_result:
            cached_accessible, cached_denied = cached_result
            cached_known = set(cached_accessible) | set(cached_denied)
            ast_accessible = [s for s in cached_accessible if s in data_source_ids]
            ast_denied    = [s for s in cached_denied    if s in data_source_ids]
            uncached_ids  = [s for s in data_source_ids  if s not in cached_known]
            accessible_src_ids.extend(ast_accessible)
            access_denied_src_ids.extend(ast_denied)
            logger.info(f"Cache hit for AST key {raw_ast_key}: {len(ast_accessible)} accessible, "
                        f"{len(ast_denied)} denied, {len(uncached_ids)} uncached")
            if not uncached_ids:
                continue
            data_source_ids = uncached_ids

        try:
            if layered_ast_id:
                # ── LAYERED PATH ───────────────────────────────────────────────
                # Gate 1: user access via the Layered Assistant's published path (or a request-access grant).
                has_access, _ = _check_user_has_ast_path_access(lookup_table, layered_ast_id, current_user, token)
                if not has_access:
                    # Last resort: a request-access grant on the layered assistant (no published path needed).
                    has_access = _has_object_access_grant(layered_ast_id, current_user)

                if has_access:
                    # Gate 2: verify the leaf assistant actually owns the datasources
                    # by looking them up in the assistant's own record.
                    logger.info(f"User has access to LA {layered_ast_id}, verifying leaf {ast_id} "
                                f"owns the requested datasources")
                    good, bad = assistant_owns_datasources(ast_id, data_source_ids)
                    accessible_src_ids.extend(good)
                    access_denied_src_ids.extend(bad)
                    performance_cache.cache_ast_permissions(current_user, ast_cache_key, good, bad)
                else:
                    logger.info(f"User {current_user} denied access to LA {layered_ast_id}")
                    access_denied_src_ids.extend(data_source_ids)
                    performance_cache.cache_ast_permissions(current_user, ast_cache_key, [], data_source_ids)

            else:
                # ── PLAIN AST PATH ─────────────────────────────────────────────
                # Gate 1: check user access via the assistant's own published path.
                has_path_access, _ = _check_user_has_ast_path_access(lookup_table, ast_id, current_user, token)

                if has_path_access:
                    # Gate 2: verify the assistant owns the datasources via its record.
                    logger.info(f"User has path-level access to AST {ast_id}, verifying datasource ownership")
                    good, bad = assistant_owns_datasources(ast_id, data_source_ids)
                    accessible_src_ids.extend(good)
                    access_denied_src_ids.extend(bad)
                    performance_cache.cache_ast_permissions(current_user, ast_cache_key, good, bad)
                else:
                    # Bug #5 fallback: the assistant may have been shared directly to this
                    # user via normal object-access even though it also has a published path.
                    # Try checking datasource ownership against current_user directly.
                    logger.info(f"Path-level check failed for AST {ast_id}, falling back to "
                                f"direct user ownership check for {current_user}")
                    good, bad = classify_src_ids_by_access(data_source_ids, current_user)
                    if good:
                        logger.info(f"Fallback succeeded — {len(good)} datasources accessible via direct ownership")
                        accessible_src_ids.extend(good)
                        access_denied_src_ids.extend(bad)
                        # Don't cache under ast_cache_key — this is a user-specific
                        # direct-ownership grant, not a path-level permission.
                    else:
                        logger.info(f"User {current_user} has no access to AST {ast_id} via path or direct ownership")
                        access_denied_src_ids.extend(data_source_ids)
                        performance_cache.cache_ast_permissions(current_user, ast_cache_key, [], data_source_ids)

        except Exception as e:
            logger.error(f"Error processing AST key {raw_ast_key}: {str(e)}")
            access_denied_src_ids.extend(data_source_ids)
            performance_cache.cache_ast_permissions(current_user, ast_cache_key, [], data_source_ids)

    logger.info(f"AST Accessible src_ids: {accessible_src_ids}, AST Access denied src_ids: {access_denied_src_ids}")
    return accessible_src_ids, access_denied_src_ids


def retrieve_from_bedrock_kb(knowledge_base_id, query_text, limit=10):
    """Retrieve relevant documents from a Bedrock Knowledge Base.

    Args:
        knowledge_base_id (str): The Bedrock Knowledge Base ID.
        query_text (str): The user query to search for.
        limit (int): Maximum number of results to return.

    Returns:
        list: List of result tuples matching the PostgreSQL retrieval format:
              (content, src, locations, orig_indexes, char_index, token_count, id, score)
    """
    try:
        response = bedrock_agent_runtime.retrieve(
            knowledgeBaseId=knowledge_base_id,
            retrievalQuery={"text": query_text},
            retrievalConfiguration={
                "vectorSearchConfiguration": {
                    "numberOfResults": limit,
                }
            },
        )
        results = []
        for i, result in enumerate(response.get("retrievalResults", [])):
            content = result.get("content", {}).get("text", "")
            score = float(result.get("score", 0.0))
            location = result.get("location", {})
            source_uri = location.get("s3Location", {}).get("uri", "") or location.get("type", "")
            # Format as tuple matching PostgreSQL result format:
            # (content, src, locations, orig_indexes, char_index, token_count, id, score)
            # locations must be an array of objects for the JS createSuperset() function
            results.append((
                content,                                    # content
                f"bedrock-kb://{knowledge_base_id}",        # src (key)
                [{"source": source_uri}],                   # locations (array of objects)
                [],                                         # orig_indexes
                0,                                          # char_index
                len(content.split()),                       # token_count (approximate)
                f"bedrock-kb-{knowledge_base_id}-{i}",      # id
                score,                                      # score/distance
            ))
        logger.info(f"Retrieved {len(results)} results from Bedrock KB {knowledge_base_id}")
        return results
    except Exception as e:
        logger.error(f"Error retrieving from Bedrock KB {knowledge_base_id}: {e}")
        return []


async def retrieve_from_all_bedrock_kbs(bedrock_kb_ids, query_text, limit=10):
    """Retrieve from multiple Bedrock Knowledge Bases in parallel.

    Args:
        bedrock_kb_ids (list): List of Knowledge Base IDs.
        query_text (str): The user query.
        limit (int): Max results per KB.

    Returns:
        list: Combined results from all KBs.
    """
    tasks = [
        asyncio.to_thread(retrieve_from_bedrock_kb, kb_id, query_text, limit)
        for kb_id in bedrock_kb_ids
    ]
    results_per_kb = await asyncio.gather(*tasks)
    combined = []
    for results in results_per_kb:
        combined.extend(results)
    return combined


@api_tool(
    path="/embedding-dual-retrieval",
    name="retrieveEmbeddings",
    method="POST",
    tags=["apiDocumentation"],
    description="""Retrieve embeddings from Amplify data sources based on user input using the dual retrieval method.

    Example request:
    {
        "data": {
            "userInput": "Can you describe the policies outlined in the document?",
            "dataSources": ["global/09342587234089234890.content.json"],
            "limit": 10
        }
    }

    Example response:
    {
        "result": [
            {
                "content": "xmlns:w=3D'urn:schemas-microsoft-com:office:word' ...",
                "file": "global/24059380341.content.json",
                "line_numbers": [15, 30],
                "score": 0.7489801645278931
            }
        ]
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "userInput": {
                "type": "string",
                "description": "Query text for embedding retrieval. Example: 'What are the main points of this document?'.",
            },
            "dataSources": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of data source IDs to retrieve embeddings from. These ids must start with global/ Example: ['global/09342587234089234890.content.json']. User can find these keys by calling the /files/query endpoint",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of results to return. Default: 10.",
            },
        },
        "required": ["userInput", "dataSources"],
    },
    output={
        "type": "object",
        "properties": {
            "result": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "The content text from the embedding",
                        },
                        "file": {
                            "type": "string",
                            "description": "The source file identifier",
                        },
                        "line_numbers": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "Line numbers where the content appears",
                        },
                        "score": {
                            "type": "number",
                            "description": "Similarity score for the embedding match",
                        },
                    },
                },
                "description": "Array of embedding results with content and metadata",
            }
        },
        "required": ["result"],
    },
)
@required_env_vars({
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY],
    "ASSISTANT_GROUPS_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM],
    "EMBEDDING_PROGRESS_TABLE": [
        DynamoDBOperation.GET_ITEM,
        DynamoDBOperation.UPDATE_ITEM,
    ],
    "RAG_CHUNK_DOCUMENT_QUEUE_URL": [SQSOperation.SEND_MESSAGE],
    "RAG_POSTGRES_DB_SECRET": [SecretsManagerOperation.GET_SECRET_VALUE],
    "LLM_ENDPOINTS_SECRETS_NAME_ARN": [SecretsManagerOperation.GET_SECRET_VALUE],
    "APP_ARN_NAME": [SecretsManagerOperation.GET_SECRET_VALUE],
})
@validated("dual-retrieval")
def process_input_with_dual_retrieval(event, context, current_user, name, data):
    """
    Synchronous wrapper for the async dual retrieval implementation.
    """
    return asyncio.run(_async_process_input_with_dual_retrieval(event, context, current_user, name, data))


async def _async_process_input_with_dual_retrieval(event, context, current_user, name, data):
    """
    Optimized dual retrieval processing with comprehensive performance enhancements
    """
    token = data["access_token"]
    account_data = {
            "user": current_user,
            "account": data["account"],
            "rate_limit": data["rate_limit"],
            "access_token": token,
        }
    data = data["data"]
    content = data["userInput"]
    raw_src_ids = data["dataSources"]
    raw_group_src_ids = data.get("groupDataSources", {})
    raw_ast_src_ids = data.get("astDataSources", {})
    limit = data.get("limit", 10)

    # Separate Bedrock KB datasources from standard datasources
    bedrock_kb_ids = []
    filtered_raw_src_ids = []
    for src in raw_src_ids:
        src_id = src if isinstance(src, str) else src.get("id", "")
        if src_id.startswith("bedrock-kb://"):
            kb_id = src_id.split("bedrock-kb://")[1]
            if kb_id and kb_id not in bedrock_kb_ids:
                bedrock_kb_ids.append(kb_id)
        else:
            filtered_raw_src_ids.append(src)
    raw_src_ids = filtered_raw_src_ids

    if bedrock_kb_ids:
        logger.info(f"Found {len(bedrock_kb_ids)} Bedrock KB datasources: {bedrock_kb_ids}")

    # Run all permission checks in parallel - only run what's needed
    tasks = []
    results_map = {}
    
    if raw_src_ids:
        tasks.append(('individual', asyncio.to_thread(classify_src_ids_by_access, raw_src_ids, current_user)))
    if raw_group_src_ids:
        tasks.append(('group', asyncio.to_thread(classify_group_src_ids_by_access, raw_group_src_ids, current_user, token)))
    if raw_ast_src_ids:
        tasks.append(('ast', asyncio.to_thread(classify_ast_src_ids_by_access, raw_ast_src_ids, current_user, token)))
    
    if tasks:
        task_results = await asyncio.gather(*[task for _, task in tasks])
        for i, (task_type, _) in enumerate(tasks):
            results_map[task_type] = task_results[i]
    
    # Extract results with defaults for skipped checks
    accessible_src_ids, individual_denied_src_ids = results_map.get('individual', ([], []))
    group_accessible_src_ids, group_denied_src_ids = results_map.get('group', ([], []))
    ast_accessible_src_ids, ast_denied_src_ids = results_map.get('ast', ([], []))

    # Build a structured summary of denied datasources so the chat service can
    # notify the user. Categorized by access type so the JS side can choose how
    # much detail to surface:
    #   - individual: user typically owns these -> safe to show file names
    #   - group / ast: user may not own these -> show a generic message only
    removed_data_sources = {
        "individual": individual_denied_src_ids,
        "group": group_denied_src_ids,
        "ast": ast_denied_src_ids,
    }
    if individual_denied_src_ids or group_denied_src_ids or ast_denied_src_ids:
        logger.info(f"Denied datasources — individual={individual_denied_src_ids}, "
                    f"group={group_denied_src_ids}, ast={ast_denied_src_ids}")

    src_ids = accessible_src_ids + group_accessible_src_ids + ast_accessible_src_ids

    # Filter out any Bedrock KB IDs that came through AST/group permission paths
    # (The initial filter only handles raw_src_ids; AST/group paths can also contain KB refs)
    filtered_src_ids = []
    for sid in src_ids:
        if isinstance(sid, str) and sid.startswith("bedrock-kb://"):
            kb_id = sid.split("bedrock-kb://")[1]
            if kb_id and kb_id not in bedrock_kb_ids:
                bedrock_kb_ids.append(kb_id)
        else:
            filtered_src_ids.append(sid)
    src_ids = filtered_src_ids

    # CRITICAL: Check if we have any accessible sources before proceeding
    if not src_ids and not bedrock_kb_ids:
        logger.error(f"[NO_ACCESSIBLE_SOURCES] No accessible sources after permission checks")
        logger.error(f"Raw sources provided: individual={len(raw_src_ids)}, groups={len(raw_group_src_ids)}, ast={len(raw_ast_src_ids)}")

        log_critical_error(
            function_name="_async_process_input_with_dual_retrieval_no_access",
            error_type=f"NoAccessibleDataSources {raw_ast_src_ids or raw_group_src_ids or raw_src_ids}",
            error_message=f"User has no access to any of the provided data sources",
            current_user=current_user,
            severity=SEVERITY_HIGH,
            stack_trace="",
            context={
                "raw_src_ids_count": len(raw_src_ids),
                "raw_group_src_ids": raw_group_src_ids,
                "raw_ast_src_ids": raw_ast_src_ids,
                "accessible_individual": accessible_src_ids,
                "accessible_group": group_accessible_src_ids,
                "accessible_ast": ast_accessible_src_ids
            }
        )

        no_access_response = {
            "result": [],
            "error": "No accessible data sources. User may not have permissions to the provided sources.",
            "details": {
                "total_sources_requested": len(raw_src_ids) + sum(len(v) for v in raw_group_src_ids.values()) + sum(len(v) for v in raw_ast_src_ids.values()),
                "accessible_sources": 0
            }
        }
        # Surface the denied datasources even on the all-denied path so the chat
        # service can notify the user (this is the most important case to report).
        if any(removed_data_sources.values()):
            no_access_response["removedDataSources"] = removed_data_sources
        return no_access_response

    # If only Bedrock KB sources exist (no standard sources), skip the embedding pipeline
    if not src_ids and bedrock_kb_ids:
        logger.info(f"Only Bedrock KB sources present, skipping standard embedding pipeline")
        bedrock_kb_results = await retrieve_from_all_bedrock_kbs(bedrock_kb_ids, content, limit)
        return {
            "result": bedrock_kb_results,
            "documents_processed": len(bedrock_kb_ids),
            "results_returned": len(bedrock_kb_results),
            "bedrock_kb_ids": bedrock_kb_ids,
        }

    # Documents the migration has switched to global2 are answered from their new copy. This is after every access
    # check on purpose: those keep using the id the caller sent. Results are reported under that original id.
    migration_table = _migration_table()
    src_ids, original_ids = alias_sources(src_ids, migration_table)
    accessible_src_ids, _ = alias_sources(accessible_src_ids, migration_table)
    # Same for a legacy document that was never embedded and got its embeddings later, as global2
    src_ids, built_later = alias_never_embedded(src_ids, global2_copy_replaces_legacy)
    accessible_src_ids, _ = alias_never_embedded(accessible_src_ids, global2_copy_replaces_legacy)
    original_ids.update(built_later)
    if original_ids:
        logger.info("Serving migrated documents from global2: %s", original_ids)

    # Advanced polling strategy with exponential backoff and early termination
    # Only global2 documents are waited on / requeued. Legacy global/ documents are
    # frozen: they are searched as they are in Postgres, never polled or re-embedded.
    pending_ids = sources_to_wait_for(accessible_src_ids)
    is_complete = False
    iteration_count = 0
    requeue_failures = {}
    max_requeue_failures = 3
    failed_documents = []
    
    # Polling parameters - optimized for faster failure detection
    max_iterations = 6  # Reduced from 8 - fail faster for bad documents
    base_sleep_time = 0.5  # Start with shorter wait
    max_sleep_time = 3  # Cap at 3 seconds instead of 5
    exponential_backoff = True
    
    # Pre-filter out known failed documents
    filtered_accessible_src_ids = []
    pre_failed_documents = []
    for src_id in accessible_src_ids:
        is_failed, failure_reason, _ = performance_cache.is_document_failed(src_id)
        if is_failed:
            logger.info(f"Pre-filtering failed document {src_id[:40]}... - {failure_reason}")
            pre_failed_documents.append(src_id)
        else:
            filtered_accessible_src_ids.append(src_id)
    
    accessible_src_ids = filtered_accessible_src_ids
    failed_documents.extend(pre_failed_documents)
    
    logger.info(f"Starting embedding completion check for {len(accessible_src_ids)} individual accessible data sources (filtered {len(pre_failed_documents)} pre-failed): {accessible_src_ids[:5]}..." if len(accessible_src_ids) > 5 else accessible_src_ids)
    
    while not is_complete and iteration_count < max_iterations:
        iteration_count += 1
        logger.info(f"Polling iteration {iteration_count}: Waiting for embedding completion...")
        
        # Dynamic sleep times based on iteration
        if iteration_count > 1:
            if exponential_backoff:
                sleep_time = min(base_sleep_time * (2 ** (iteration_count - 2)), max_sleep_time)
            else:
                sleep_time = base_sleep_time
            
            await asyncio.sleep(sleep_time)
        
        # Check embedding completion using optimized caching system
        completion_result = await check_embedding_completion(pending_ids, account_data, requeue_failures, max_requeue_failures)
        possible_pending_ids = completion_result["requires_embedding"]
        pending_ids = completion_result["pending_ids"]
        failed_documents = completion_result.get("failed_documents", [])
        partial_ready_ids = completion_result.get("partial_ready_ids", [])

        # A document with at least 90% completed children is usable now. Keep
        # retrying missing children in the background path, but do not block
        # this chat request or remove the ready source from retrieval.
        if partial_ready_ids:
            ready_set = set(partial_ready_ids)
            src_ids = [src_id for src_id in src_ids if src_id in ready_set or src_id not in pending_ids]
        # Partial-ready sources are reported as neither pending nor failed, so
        # all_complete already accounts for them; other pending sources still count.
        is_complete = completion_result["all_complete"] and len(possible_pending_ids) == 0
        
        # Handle failed documents intelligently
        if failed_documents:
            logger.warning(f"Failed to process embeddings for {len(failed_documents)} documents after {max_requeue_failures} requeue attempts: {failed_documents}")
            
            # Remove failed documents from processing
            for failed_doc in failed_documents:
                if failed_doc in src_ids:
                    src_ids.remove(failed_doc)
                if failed_doc in pending_ids:
                    pending_ids.remove(failed_doc)
            
            # If ALL documents failed, return graceful error with more context
            if len(src_ids) == 0:
                logger.error(f"All documents failed embedding. Cannot proceed with retrieval.")
                # Categorize failures for better diagnostics
                failure_categories = {}
                for doc_id in failed_documents:
                    is_failed, reason, _ = performance_cache.is_document_failed(doc_id)
                    if is_failed:
                        category = "SQS Permissions" if "SQS" in reason else "Parameter Store" if "Parameter Store" in reason else "Other"
                        failure_categories[category] = failure_categories.get(category, 0) + 1
                
                return {
                    "error": f"All {len(failed_documents)} documents failed to process embeddings",
                    "failed_documents": failed_documents[:10],  # Limit to first 10 for readability
                    "total_failed": len(failed_documents),
                    "failure_breakdown": failure_categories,
                    "details": "Documents marked as failed and cached. Please check Lambda permissions for SQS and Parameter Store."
                }
            
            # Continue with partial success
            logger.info(f"Continuing with {len(src_ids)} successful documents out of {len(src_ids) + len(failed_documents)} total")
            is_complete = len(pending_ids) == 0

        # Early termination and timeout protection
        if is_complete:
            logger.info(f"All embeddings completed after {iteration_count} iterations")
        else:
            logger.info(f"Iteration {iteration_count}: {len(pending_ids) + len(possible_pending_ids)} sources still pending: {pending_ids + possible_pending_ids}")
            
            if iteration_count >= max_iterations:
                logger.warning(f"Reached max iterations ({max_iterations})")
                logger.warning(f"Continuing with completed embeddings, {len(pending_ids)} may be incomplete")
                break

    # CRITICAL: Verify we still have sources after polling loop
    if not src_ids:
        # If Bedrock KB sources exist, fall back to KB-only retrieval
        if bedrock_kb_ids:
            logger.info(f"Standard sources failed but Bedrock KB sources available, falling back to KB-only retrieval")
            bedrock_kb_results = await retrieve_from_all_bedrock_kbs(bedrock_kb_ids, content, limit)
            return {
                "result": bedrock_kb_results,
                "documents_processed": len(bedrock_kb_ids),
                "results_returned": len(bedrock_kb_results),
                "bedrock_kb_ids": bedrock_kb_ids,
                "warning": f"All standard data sources failed. Results from Bedrock KB only.",
                "failed_documents": failed_documents,
                "total_failed": len(failed_documents),
            }

        logger.error(f"[NO_SOURCES_AFTER_POLLING] All sources were removed during polling loop")
        logger.error(f"Failed documents: {failed_documents}")

        log_critical_error(
            function_name="_async_process_input_with_dual_retrieval_all_failed",
            error_type="AllDataSourcesFailedEmbedding",
            error_message=f"All data sources failed during embedding generation",
            current_user=current_user,
            severity=SEVERITY_HIGH,
            stack_trace="",
            context={
                "failed_documents_count": len(failed_documents),
                "failed_documents": failed_documents[:10],
                "pre_failed_count": len(pre_failed_documents)
            }
        )

        return {
            "error": "All data sources failed during embedding generation",
            "failed_documents": failed_documents,
            "total_failed": len(failed_documents)
        }

    # Parallel embedding generation and retrieval
    logger.info(f"Starting embedding generation for user input query with {len(src_ids)} accessible sources")
    logger.info(f"Source IDs for retrieval: {src_ids}")

    # SAFETY NET: Truncate user input to prevent token limit errors (defense in depth)
    # This catches edge cases where user input might exceed embedding model token limit
    # Use 8000 tokens (not 8192) to leave buffer room for special tokens
    original_length = len(content)
    content = truncate_content_for_model(content, embedding_model_name, 8000)
    if len(content) < original_length:
        logger.warning(f"[TOKEN_SAFETY] User input truncated from {original_length} to {len(content)} chars to fit embedding token limit")

    # Legacy (PostgreSQL) and global2 (DynamoDB/Nova) live in different vector
    # spaces, so each namespace needs a query vector from its own model.
    namespaces = partition_source_ids(src_ids)
    has_global2 = bool(namespaces[EmbeddingNamespace.GLOBAL2])
    has_legacy = bool(namespaces[EmbeddingNamespace.GLOBAL])
    global2_query_embedding = None
    if has_global2:
        global2_response = generate_global2_query_embedding(content, account_data)
        if not global2_response["success"]:
            error = global2_response["error"]
            logger.error(f"Global2 query embedding failed: {error}")
            log_critical_error(
                function_name="_async_process_input_with_dual_retrieval_global2_embedding",
                error_type="Global2QueryEmbeddingFailure",
                error_message=f"Failed to generate global2 query embedding: {error}",
                current_user=current_user,
                severity=SEVERITY_HIGH,
                stack_trace="",
                context={"user_input_length": len(content) if content else 0, "src_ids_count": len(src_ids)},
            )
            return {"error": error}
        global2_query_embedding = global2_response["data"]

    if has_legacy or not has_global2:
        response_embeddings = generate_embeddings(content)
    else:
        # Only global2 sources: skip the legacy model entirely.
        response_embeddings = {"success": True, "data": [], "token_count": 0}

    # NaN RETRY: If embedding generation fails due to NaN, try with sanitized text
    if not response_embeddings["success"]:
        error_msg = response_embeddings.get('error', '')
        if 'NaN' in error_msg or 'nan' in error_msg.lower():
            logger.warning(f"[NaN_DETECTED] NaN error from API for user input (length: {len(content)}), attempting retry with sanitized text")

            # RETRY: Clean text more aggressively and retry once
            sanitized_content = ''.join(char for char in content if ord(char) < 128 and (char.isprintable() or char.isspace()))
            sanitized_content = ' '.join(sanitized_content.split())  # Normalize whitespace

            if sanitized_content and len(sanitized_content.strip()) > 0:
                logger.info(f"[NaN_RETRY] Retrying with ASCII-only text (original: {len(content)} chars, sanitized: {len(sanitized_content)} chars)")
                response_embeddings = generate_embeddings(sanitized_content)

                if response_embeddings["success"]:
                    logger.info(f"[NaN_RETRY] ✅ Retry succeeded with sanitized text")
                    content = sanitized_content  # Use sanitized content going forward
                else:
                    logger.error(f"[NaN_RETRY] Retry failed: {response_embeddings.get('error')}")
            else:
                logger.error(f"[NaN_RETRY] Sanitized content is empty, cannot retry")

    if response_embeddings["success"]:
        embeddings = response_embeddings["data"]
        token_count = response_embeddings["token_count"]
        logger.info(f"Generated embeddings with {token_count} tokens")

        # VALIDATION: Check for NaN values in embedding vector before using in PostgreSQL queries
        if any(math.isnan(x) if isinstance(x, (int, float)) else False for x in embeddings):
            logger.error(f"[VALIDATION] NaN detected in query embedding vector. Content length: {len(content)}, Preview: {content[:200]}")
            log_critical_error(
                function_name="_async_process_input_with_dual_retrieval",
                error_type="NaNInQueryEmbedding",
                error_message="NaN values detected in query embedding vector - cannot perform PostgreSQL vector search",
                current_user=current_user,
                severity=SEVERITY_HIGH,
                stack_trace=traceback.format_exc(),
                context={
                    "content_length": len(content),
                    "content_preview": content[:200],
                    "token_count": token_count,
                    "src_ids_count": len(src_ids)
                }
            )
            return {
                "error": "Query embedding generation produced invalid NaN values",
                "content_preview": content[:200]
            }
    else:
        error = response_embeddings["error"]
        logger.error(f"Embedding generation failed: {error}")
        
        # CRITICAL: Embedding generation failure - user cannot perform dual retrieval
        log_critical_error(
            function_name="_async_process_input_with_dual_retrieval_embedding_gen",
            error_type="EmbeddingGenerationFailure",
            error_message=f"Failed to generate embeddings for user input: {error}",
            current_user=current_user,
            severity=SEVERITY_HIGH,
            stack_trace="",
            context={
                "user_input_length": len(content) if content else 0,
                "src_ids_count": len(src_ids) if src_ids else 0,
                "limit": limit
            }
        )
        
        return {"error": error}
    
    # Keep the legacy diagnostic query scoped to PostgreSQL. Global2 routing is
    # intentionally isolated behind the vector-store adapter integration.
    legacy_src_ids = [
        src_id for src_id in src_ids
        if (_normalize_embedding_source_id(src_id) or "").startswith("global/")
    ]
    global2_src_ids = [
        src_id for src_id in src_ids
        if (_normalize_embedding_source_id(src_id) or "").startswith("global2/")
    ]
    if global2_src_ids:
        logger.info("Global2 sources await vector-store adapter routing: %s", global2_src_ids)

    # DIAGNOSTIC: Check legacy src values in PostgreSQL only. Skipped when every source is global2
    # (DynamoDB), which would otherwise open a PostgreSQL connection and run two queries for nothing.
    if legacy_src_ids:
        logger.info(f"[DIAGNOSTIC] Checking legacy database for src values matching: {legacy_src_ids}")
        try:
            with psycopg2.connect(
                host=pg_host,
                database=pg_database,
                user=pg_user,
                password=pg_password,
                port=pg_port,
            ) as conn:
                with conn.cursor() as cur:
                    # Query to check if any rows exist with these src values
                    src_ids_array = "{" + ",".join(map(str, legacy_src_ids)) + "}"
                    check_query = "SELECT DISTINCT src FROM embeddings WHERE src = ANY(%s) LIMIT 10"
                    cur.execute(check_query, (src_ids_array,))
                    existing_srcs = cur.fetchall()
                    logger.info(f"[DIAGNOSTIC] Found {len(existing_srcs)} matching src values in embeddings table: {existing_srcs}")

                    # Also check a sample of what src values DO exist
                    sample_query = "SELECT DISTINCT src FROM embeddings LIMIT 5"
                    cur.execute(sample_query)
                    sample_srcs = cur.fetchall()
                    logger.info(f"[DIAGNOSTIC] Sample of src values in embeddings table: {sample_srcs}")
        except Exception as e:
            logger.error(f"[DIAGNOSTIC] Failed to check database: {e}")

    def get_similar_docs():
        return get_top_similar_docs(embeddings, src_ids, limit, global2_query_embedding)

    def get_similar_qas():
        return get_top_similar_qas(embeddings, src_ids, limit, global2_query_embedding)

    # Execute retrieval operations in parallel (including Bedrock KB if present)
    retrieval_tasks = [
        asyncio.to_thread(get_similar_docs),
        asyncio.to_thread(get_similar_qas),
    ]
    if bedrock_kb_ids:
        retrieval_tasks.append(retrieve_from_all_bedrock_kbs(bedrock_kb_ids, content, limit))

    retrieval_results = await asyncio.gather(*retrieval_tasks)

    related_docs = retrieval_results[0]
    related_qas = retrieval_results[1]
    bedrock_kb_results = retrieval_results[2] if bedrock_kb_ids else []

    # Combine results
    related_docs.extend(related_qas)
    related_docs.extend(bedrock_kb_results)

    logger.info(f"Retrieved {len(related_docs)} related documents/QAs")

    # Check if we got no results despite having sources - investigate why
    if len(related_docs) == 0 and len(src_ids) > 0:
        logger.warning(f"[NO_RESULTS_WITH_SOURCES] PostgreSQL returned 0 results despite having {len(src_ids)} accessible sources")
        logger.warning(f"Source IDs queried: {src_ids}")

        # Check embedding status to distinguish between "no embeddings" vs "no matches"
        embedding_status_check = await check_embedding_completion(src_ids, account_data, None, 0)
        documents_missing_embeddings = embedding_status_check.get("requires_embedding", [])
        documents_failed_embeddings = embedding_status_check.get("failed_documents", [])

        # CRITICAL: If documents have no embeddings or failed, this is a real problem
        if documents_missing_embeddings or documents_failed_embeddings:
            logger.error(f"[EMBEDDING_ISSUE] Documents are missing embeddings or failed:")
            logger.error(f"  - Missing embeddings: {len(documents_missing_embeddings)} documents")
            logger.error(f"  - Failed embeddings: {len(documents_failed_embeddings)} documents")

            log_critical_error(
                function_name="_async_process_input_with_dual_retrieval_no_embeddings",
                error_type="MissingOrFailedEmbeddings",
                error_message=f"Documents lack embeddings: {len(documents_missing_embeddings)} missing, {len(documents_failed_embeddings)} failed",
                current_user=current_user,
                severity=SEVERITY_HIGH,
                stack_trace="",
                context={
                    "src_ids_count": len(src_ids),
                    "missing_embeddings": documents_missing_embeddings[:5],  # First 5 for brevity
                    "failed_embeddings": documents_failed_embeddings[:5],
                    "total_missing": len(documents_missing_embeddings),
                    "total_failed": len(documents_failed_embeddings),
                    "limit": limit,
                    "query_length": len(content)
                }
            )
        else:
            # Documents have embeddings but no matches - this is normal (just no relevant content)
            logger.info(f"[NO_MATCHES] Documents have embeddings but no content matched the query - this is normal")

    # Build response
    accessed_sources = _source_ids_from_results(related_docs)
    # every document that was searched is in use, whether or not it made the top results
    mark_sources_accessed(set(accessed_sources) | set(src_ids) | set(original_ids.values()))
    queue_for_migration(accessed_sources, migration_table)

    if original_ids:
        related_docs = _report_under_original_ids(related_docs, original_ids)
        src_ids = [original_ids.get(src_id, src_id) for src_id in src_ids]
        failed_documents = [original_ids.get(doc, doc) for doc in failed_documents]

    response = {
        "result": related_docs,
        "documents_processed": len(src_ids) + len(bedrock_kb_ids),
        "results_returned": len(related_docs)
    }

    # Surface denied datasources so the chat service can notify the user.
    if any(removed_data_sources.values()):
        response["removedDataSources"] = removed_data_sources

    if bedrock_kb_ids:
        response["bedrock_kb_ids"] = bedrock_kb_ids
        response["bedrock_kb_results_count"] = len(bedrock_kb_results)
    
    # Add warning about failed documents if any
    if failed_documents:
        response["warning"] = f"Partial results: {len(failed_documents)} document(s) could not be processed"
        response["failed_documents"] = failed_documents
        response["successful_documents"] = src_ids
        response["failed_document_count"] = len(failed_documents)
        logger.info(f"Returning results from {len(src_ids)} successful documents, {len(failed_documents)} failed")
    else:
        logger.info(f"All {len(src_ids)} documents processed successfully")
    
    return response


@required_env_vars({
    "EMBEDDING_PROGRESS_TABLE": [
        DynamoDBOperation.GET_ITEM,
        DynamoDBOperation.UPDATE_ITEM,
    ],
    "RAG_CHUNK_DOCUMENT_QUEUE_URL": [SQSOperation.SEND_MESSAGE],
    "RAG_PROCESS_DOCUMENT_QUEUE_URL": [SQSOperation.SEND_MESSAGE],
})
@validated("embeddings-check")
def queue_missing_embeddings(event, context, current_user, name, data):
    """
    Synchronous wrapper for the async queue missing embeddings implementation.
    """
    return asyncio.run(_async_queue_missing_embeddings(event, context, current_user, name, data))


def ids_to_embed(data_sources):
    """The global2 ids to check (and start when they have no embeddings) for the documents a caller sends.

    Documents are only ever embedded as global2: a legacy global/ document that has embeddings (or has been migrated)
    is left alone, since re-embedding it would write new Postgres rows. One that was never embedded (a library file
    uploaded with RAG off before the new pipeline) is built as its global2 twin instead.
    """
    ids, _ = alias_sources([i for i in map(_normalize_embedding_source_id, data_sources) if i], _migration_table())
    result = []
    for src_id in ids:
        twin = global2_twin(src_id)
        if is_global2_source(src_id):
            result.append(src_id)
        elif twin and not has_progress_row(src_id):
            result.append(twin)
    return list(dict.fromkeys(result))


async def _async_queue_missing_embeddings(event, context, current_user, name, data):
    """
    Async implementation of queue missing embeddings.
    """
    src_ids = ids_to_embed(data["data"]["dataSources"])
    account_data = {
            "user": current_user,
            "account": data["account"],
            "rate_limit": data["rate_limit"],
            "access_token": data["access_token"],
        }
    completion_result = await check_embedding_completion(src_ids, account_data, None, 3)
    embed_ids = completion_result["requires_embedding"]

    failed_ids = []
    if embed_ids:
        logger.info(f"Queueing {len(embed_ids)} documents for embedding")
        for src_id in embed_ids:
            queue_result = start_rag_from_file(src_id, account_data)
            if not queue_result["success"]:
                failed_ids.append(src_id)

    result = {"success": len(failed_ids) == 0}
    if failed_ids:
        logger.error(f"Failed to queue {len(failed_ids)} documents for embedding: %s", failed_ids)
        result["failed_ids"] = failed_ids

    return result


async def check_embedding_completion(src_ids, account_data, requeue_failures=None, max_requeue_failures=3):
    """Cached embedding status with intelligent failure handling"""
    if not src_ids:
        return {"all_complete": True, "pending_ids": [], "requires_embedding": [], "failed_documents": [], "partial_ready_ids": []}
    
    embedding_progress_table = os.environ["EMBEDDING_PROGRESS_TABLE"]
    logger.debug(f"Checking embedding completion for {src_ids}")

    # Initialize requeue_failures if not provided
    if requeue_failures is None:
        requeue_failures = {}
    
    # Check cache and failed documents first
    cached_completed = []
    cached_failed = []
    uncached_src_ids = []
    cache_hits = 0
    
    for src_id in src_ids:
        # Check if document is permanently failed
        is_failed, failure_reason, failure_count = performance_cache.is_document_failed(src_id)
        if is_failed:
            logger.warning(f"Skipping permanently failed document: {src_id[:20]}... - {failure_reason}")
            cached_failed.append(src_id)
            continue
        
        # Check embedding status cache
        cached_status = performance_cache.get_cached_embedding_status(src_id)
        if cached_status == "completed":
            logger.info(f"Cache hit: {src_id[:20]}... is completed")
            cached_completed.append(src_id)
            cache_hits += 1
        elif cached_status in ["processing", "starting"]:
            logger.info(f"Cache hit: {src_id[:20]}... is {cached_status} - will check again")
            uncached_src_ids.append(src_id)  # Still need to check for updates
        else:
            uncached_src_ids.append(src_id)
    
    logger.info(f"Cache summary: {cache_hits} completed, {len(cached_failed)} failed, {len(uncached_src_ids)} need checking")
    
    # Parallel status checking for uncached source IDs  
    async def check_single_embedding(src_id):
        """Check embedding status for a single source ID with caching"""
        pending_ids = []
        requires_embedding = []
        partial_ready = []

        def sync_check():
            result = _sync_check_inner()
            if partial_ready:
                # >=90% of child chunks are embedded: the document is usable now.
                # Any requeue (failed/stalled/terminated) already happened inside
                # the check; do not make the request wait on, or fail because of,
                # the remaining children.
                return {"pending": [], "requires_embedding": [], "partial_ready": list(partial_ready)}
            return result

        def _sync_check_inner():
            try:
                dynamodb = boto3.resource("dynamodb")
                table = dynamodb.Table(embedding_progress_table)
                
                # Normalize the source ID format
                trimmed_src = (
                    src_id.split(".json")[0] + ".json" if ".json" in src_id else src_id
                )
                response = table.get_item(Key={"object_id": trimmed_src})

                # No record means document hasn't been submitted for embedding yet
                if "Item" not in response:
                    logger.info(
                        f"[NO EMBEDDING RECORD] No embedding process record found for {src_id}"
                    )
                    requires_embedding.append(src_id)
                    performance_cache.cache_embedding_status(src_id, "requires_embedding")
                    return {"pending": [], "requires_embedding": requires_embedding}

                item = response["Item"]
                parent_status = item.get("parentChunkStatus", "")
                is_terminated = item.get("terminated", False)
                last_updated = item.get("lastUpdated")
                child_chunks = item.get("data", {}).get("childChunks", {})
                completed_count = sum(1 for child in child_chunks.values() if child.get("status") == "completed")
                total_count = len(child_chunks)
                completion_ratio = completed_count / total_count if total_count else 0
                if completion_ratio >= 0.9 and parent_status != "completed":
                    logger.info("[PARTIAL_READY] %s is %.1f%% complete; allowing retrieval while retrying remainder", src_id, completion_ratio * 100)
                    partial_ready.append(src_id)
                    performance_cache.cache_embedding_status(src_id, "partial_ready")

                # Handle completed status immediately
                # Handle completed status immediately
                if parent_status == "completed":
                    logger.info(f"[COMPLETED] Document {src_id} embedding is complete")
                    performance_cache.cache_embedding_status(src_id, "completed")
                    return {"pending": [], "requires_embedding": [], "partial_ready": partial_ready}

                # Check for stalled jobs
                if parent_status in ["starting", "processing"] and last_updated:
                    try:
                        # Parse timestamp and ensure it's UTC-aware
                        if last_updated.endswith("Z"):
                            last_updated_time = datetime.fromisoformat(
                                last_updated.replace("Z", "+00:00")
                            )
                        else:
                            # Parse and assume UTC if no timezone info
                            last_updated_time = datetime.fromisoformat(last_updated)
                            if last_updated_time.tzinfo is None:
                                last_updated_time = last_updated_time.replace(
                                    tzinfo=timezone.utc
                                )

                        current_time = datetime.now(timezone.utc)

                        # If job has been running for more than 15 minutes without updates, consider it stalled (reduced from 30)
                        if (current_time - last_updated_time).total_seconds() > 900:  # 15 minutes
                            # Track requeue failures
                            if requeue_failures is not None:
                                failures = requeue_failures.get(src_id, 0)
                                if failures >= max_requeue_failures:
                                    logger.error(
                                        f"[MAX_FAILURES] Stalled document {src_id} exceeded max requeue attempts ({max_requeue_failures})"
                                    )
                                    return {"pending": [], "requires_embedding": [], "failed": src_id}
                            
                            logger.warning(
                                f"[STALLED JOB] Document {src_id} appears stalled in state {parent_status}. Last updated: {last_updated}. Attempting requeue (attempt {requeue_failures.get(src_id, 0) + 1} of {max_requeue_failures})."
                            )
                            
                            # Attempt requeue with failure detection
                            requeue_result = manually_queue_embedding(src_id, account_data)
                            if not requeue_result.get("success", False):
                                if requeue_failures is not None:
                                    requeue_failures[src_id] = requeue_failures.get(src_id, 0) + 1
                                    logger.error(f"[REQUEUE_FAILED] Failed to requeue stalled {src_id}. Failure count: {requeue_failures[src_id]}")
                            
                            pending_ids.append(src_id)
                            performance_cache.cache_embedding_status(src_id, parent_status)  # Cache current status
                            return {"pending": pending_ids, "requires_embedding": []}
                    except (ValueError, TypeError):
                        logger.warning(
                            f"[DATETIME ERROR] Could not parse timestamp for {src_id}: {last_updated}. Skipping stall check."
                        )
                        pass
                elif parent_status == "failed":
                    # Track requeue failures
                    if requeue_failures is not None:
                        failures = requeue_failures.get(src_id, 0)
                        if failures >= max_requeue_failures:
                            logger.error(
                                f"[MAX_FAILURES] Document {src_id} exceeded max requeue attempts ({max_requeue_failures})"
                            )
                            return {"pending": [], "requires_embedding": [], "failed": src_id}
                    
                    logger.warning(
                        f"[FAILED] Document {src_id} embedding failed. Attempting requeue (attempt {requeue_failures.get(src_id, 0) + 1} of {max_requeue_failures})."
                    )
                    
                    requeue_result = manually_queue_embedding(src_id, account_data)
                    if not requeue_result.get("success", False):
                        if requeue_failures is not None:
                            requeue_failures[src_id] = requeue_failures.get(src_id, 0) + 1
                            logger.error(f"[REQUEUE_FAILED] Failed to requeue {src_id}. Failure count: {requeue_failures[src_id]}")
                    
                    pending_ids.append(src_id)
                    return {"pending": pending_ids, "requires_embedding": []}
                elif parent_status in ["starting", "processing"]:
                    logger.info(
                        f"[PROCESSING] Document {src_id} is still being embedded. Current status: {parent_status}"
                    )
                    pending_ids.append(src_id)
                    return {"pending": pending_ids, "requires_embedding": []}

                # Check termination flag (which may be separate from status)
                if is_terminated:
                    # Track requeue failures for terminated documents
                    if requeue_failures is not None:
                        failures = requeue_failures.get(src_id, 0)
                        if failures >= max_requeue_failures:
                            logger.error(
                                f"[MAX_FAILURES] Terminated document {src_id} exceeded max requeue attempts ({max_requeue_failures})"
                            )
                            return {"pending": [], "requires_embedding": [], "failed": src_id}
                    
                    logger.warning(
                        f"[TERMINATED] Document {src_id} embedding was terminated. Attempting requeue (attempt {requeue_failures.get(src_id, 0) + 1} of {max_requeue_failures})."
                    )
                    
                    requeue_result = manually_queue_embedding(src_id, account_data)
                    if not requeue_result.get("success", False):
                        if requeue_failures is not None:
                            requeue_failures[src_id] = requeue_failures.get(src_id, 0) + 1
                            logger.error(f"[REQUEUE_FAILED] Failed to requeue terminated {src_id}. Failure count: {requeue_failures[src_id]}")
                    
                    pending_ids.append(src_id)
                    return {"pending": pending_ids, "requires_embedding": []}

                # If we reach here, there's an unexpected status value
                logger.warning(
                    f"[UNEXPECTED STATUS] Document {src_id} has unexpected status: {parent_status}. Treating as pending."
                )
                return {"pending": [], "requires_embedding": []}

            except Exception as e:
                logger.error(
                    f"Error checking embedding progress for {src_id}: {str(e)}",
                    exc_info=True,
                )
                # Conservatively assume it's still processing if we can't check
                pending_ids.append(src_id)
                return {"pending": pending_ids, "requires_embedding": []}

        # Run the synchronous DynamoDB operation in a thread
        return await asyncio.to_thread(sync_check)

    # Parallel processing for uncached source IDs only - batch for better performance
    if uncached_src_ids:
        # Process in batches to avoid overwhelming DynamoDB
        batch_size = 20  # Process 20 documents at a time
        results = []
        
        for i in range(0, len(uncached_src_ids), batch_size):
            batch = uncached_src_ids[i:i + batch_size]
            tasks = [check_single_embedding(src_id) for src_id in batch]
            batch_results = await asyncio.gather(*tasks, return_exceptions=True)
            results.extend(batch_results)
            
            # Small delay between batches to avoid throttling
            if i + batch_size < len(uncached_src_ids):
                await asyncio.sleep(0.1)
        
        logger.info(f"Asynchronous embedding check complete - processed {len(uncached_src_ids)} documents in {(len(uncached_src_ids) + batch_size - 1) // batch_size} batches")
    else:
        results = []
        logger.info("All embedding statuses served from cache!")
    
    # Combine cached results with fresh results
    all_pending_ids = []
    all_requires_embedding = []
    all_failed_documents = cached_failed.copy()  # Start with cached failed documents
    all_partial_ready = []
    
    # Add results from database checks
    for result in results:
        if isinstance(result, Exception):
            logger.error(f"Error in concurrent embedding check: {result}")
            # Treat exceptions as pending
            continue
        
        all_pending_ids.extend(result.get("pending", []))
        all_requires_embedding.extend(result.get("requires_embedding", []))
        all_partial_ready.extend(result.get("partial_ready", []))
        
        # Collect failed documents
        if "failed" in result:
            all_failed_documents.append(result["failed"])
    
    # Add cached completed documents to the "all_complete" calculation
    logger.info(f"Embedding check completed: {len(src_ids)} documents processed")
    logger.info(f"Cache efficiency: {cache_hits} cache hits, {len(uncached_src_ids)} DB queries, {len(cached_failed)} failed")

    return {
        "all_complete": len(all_pending_ids) == 0 and len(all_failed_documents) == 0,
        "pending_ids": all_pending_ids,
        "requires_embedding": all_requires_embedding,
        "failed_documents": all_failed_documents,
        "partial_ready_ids": all_partial_ready,
    }


def sources_to_wait_for(src_ids):
    """The sources a chat request may wait on (and requeue) while embeddings finish: global2 only.

    Legacy global/ documents are never re-embedded, so waiting on one only burns the retry budget and then
    fails the whole request when its old progress row is stuck. They are searched as they are.
    """
    return [src_id for src_id in src_ids if is_global2_source(src_id)]


def is_global2_source(source_id):
    normalized = _normalize_embedding_source_id(source_id)
    return bool(normalized) and normalized.startswith("global2/")


_recently_started = {}          # content key -> time its file was sent for processing (this container only)
RECENTLY_STARTED_SECONDS = 120


def has_progress_row(src_id):
    """True when the document has an embedding progress row, whatever its state."""
    src_id = _normalize_embedding_source_id(src_id)
    object_id = src_id.split(".json")[0] + ".json" if ".json" in src_id else src_id
    table = boto3.resource("dynamodb").Table(os.environ["EMBEDDING_PROGRESS_TABLE"])
    return "Item" in table.get_item(Key={"object_id": object_id})


def global2_copy_replaces_legacy(legacy_key, twin_key):
    """A legacy document with no embeddings of its own, whose global2 copy has been started: it is answered from that."""
    return not has_progress_row(legacy_key) and has_progress_row(twin_key)


def find_source_file_key(src_id, user):
    """The upload (user file key) a global2 content key was built from; the caller's own upload when they have one.

    An upload of a document that was never embedded still points at its legacy global/ text, so that key counts too.
    """
    table = boto3.resource("dynamodb").Table(os.environ["HASH_FILES_DYNAMO_TABLE"])
    uploads = []
    for text_key in (src_id, "global/" + src_id[len("global2/"):]):
        kwargs = {"IndexName": "TextLocationIndex", "KeyConditionExpression": Key("textLocationKey").eq(text_key)}
        while True:
            response = table.query(**kwargs)
            uploads.extend(row for row in response.get("Items", []) if "hash" in row)      # upload pointers, not the content row
            if not response.get("LastEvaluatedKey"):
                break
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
    mine = [row for row in uploads if (row.get("originalCreator") or str(row["id"]).split("/")[0]) == user]
    chosen = (mine or uploads)
    return chosen[0]["id"] if chosen else None


def start_rag_from_file(src_id, account_data):
    """Start the embeddings of a global2 document that has none (uploaded with RAG off, e.g. a library file).

    The document is run through process_document with RAG switched on for this run, not queued straight to the chunk
    queue: that reuses the stored text, builds the page manifest and page images, and always lands in global2.
    """
    src_id = _normalize_embedding_source_id(src_id)
    if not src_id or not is_global2_source(src_id):
        logger.info("Not starting embeddings for non-global2 document %s", src_id)
        return {"success": False, "message": "Only global2 documents are embedded"}
    now = time.time()
    if now - _recently_started.get(src_id, 0) < RECENTLY_STARTED_SECONDS:
        return {"success": True}                    # sent a moment ago: processing has not produced a progress row yet
    try:
        source_key = find_source_file_key(src_id, account_data.get("user"))
        if not source_key:
            logger.error("No upload found for %s; cannot start its embeddings", src_id)
            return {"success": False, "message": "No uploaded file found for this document"}
        # process_document reads the per-document secrets under the uploaded file's key
        if not store_ds_secrets_for_rag(source_key, account_data).get("success"):
            return {"success": False, "message": "Failed to store RAG secrets"}
        sqs.send_message(
            QueueUrl=os.environ["RAG_PROCESS_DOCUMENT_QUEUE_URL"],
            MessageBody=json.dumps({"rag_enabled": True, "s3": {"object": {"key": source_key}}}),
        )
        _recently_started[src_id] = now
        logger.info("Started embeddings for %s from %s", src_id, source_key)
        return {"success": True}
    except Exception as error:
        logger.error("Could not start embeddings for %s: %s", src_id, error, exc_info=True)
        return {"success": False, "message": str(error)}


def manually_queue_embedding(src_id, account_data):
    normalized_src_id = _normalize_embedding_source_id(src_id)
    if not is_global2_source(normalized_src_id):
        # A legacy global/ document is never re-embedded: that would write new Postgres rows.
        logger.info(f"Not queueing non-global2 document {src_id}")
        return {"success": False}
    src_id = normalized_src_id
    
    # Check if already marked as failed in cache to avoid unnecessary work
    is_failed, failure_reason, _ = performance_cache.is_document_failed(src_id)
    if is_failed:
        logger.info(f"[SKIP_FAILED] Document {src_id[:40]}... already marked as failed: {failure_reason}")
        return {"success": False, "message": f"Document permanently failed: {failure_reason}"}

    # Implement retry logic for AWS rate limits
    max_retries = 3
    retry_delay = 2  # Start with 2 seconds
    last_error = None
    
    for retry_attempt in range(max_retries):
        try:
            # Try to store RAG secrets - this is critical for embedding processing
            secrets_result = store_ds_secrets_for_rag(src_id, account_data)
            if not secrets_result.get('success'):
                error_msg = f"Failed to store RAG secrets for {src_id}"
                logger.error(error_msg)
                # Cache as permanent failure since RAG secrets are critical
                performance_cache.mark_document_failed(src_id, f"RAG secrets storage failure: {secrets_result.get('error', 'Unknown error')}")
                return {
                    "success": False,
                    "message": "Failed to store RAG secrets",
                }
            
            # Reset embedding status to "starting" to allow reprocessing
            logger.info(f"[MANUAL_QUEUE] Resetting embedding status to 'starting' for {src_id}")
            reset_embedding_status_to_starting(src_id)
            
            # Create a record for manual processing
            record = {"s3": {"bucket": {"name": s3_bucket}, "object": {"key": src_id}}}

            # Queue the document for processing
            message_body = json.dumps(record)
            logger.info(f"Queueing document for embedding: {message_body}")
            sqs.send_message(QueueUrl=queue_url, MessageBody=message_body)
            return {"success": True}

        except Exception as e:
            error_str = str(e)
            last_error = error_str
            
            # Check if it's an SQS permission error - no point retrying
            if 'AccessDenied' in error_str and 'sqs:sendmessage' in error_str.lower():
                logger.error(f"[PERMISSION_ERROR] Lambda lacks SQS SendMessage permission for {src_id}: {error_str}")
                
                # CRITICAL: SQS permission failure - cannot queue documents for embedding
                log_critical_error(
                    function_name="manually_queue_embedding_sqs_permission",
                    error_type="SQSPermissionFailure",
                    error_message=f"Lambda lacks SQS SendMessage permission: {error_str}",
                    severity=SEVERITY_HIGH,
                    stack_trace=traceback.format_exc(),
                    context={
                        "src_id": src_id,
                        "queue_url": queue_url,
                        "account_user": account_data.get("user", "unknown")
                    }
                )
                
                # Cache this as a permanent failure with special TTL
                performance_cache.mark_document_failed(src_id, f"SQS Permission Error: {error_str}")
                return {"success": False, "message": "Missing SQS permissions"}
            
            # Check if it's other rate limit errors
            if 'TooManyUpdates' in error_str or 'Throttling' in error_str or 'Rate exceeded' in error_str:
                if retry_attempt < max_retries - 1:
                    wait_time = retry_delay * (2 ** retry_attempt)
                    logger.warning(f"[RATE_LIMIT] AWS rate limit error for {src_id}: {error_str}. Retrying in {wait_time} seconds (attempt {retry_attempt + 1}/{max_retries})")
                    time.sleep(wait_time)
                    continue
                    
            logger.error(f"Failed to queue {src_id} for embedding: {error_str}")
            return {"success": False}
    
    logger.error(f"Failed to queue {src_id} after {max_retries} attempts. Last error: {last_error}")
    return {"success": False}


def reset_embedding_status_to_starting(src_id):
    """
    Reset the embedding status to 'starting' for a document to allow reprocessing.
    This is needed when manually re-queueing a failed embedding.
    Raises exceptions on failure to ensure the dual embeddings process stops.

    Chunks that already completed keep their status: chunking reads this row and only writes the chunk files that are
    not completed, so a retry embeds (and is billed for) the unfinished chunks only.
    """
    try:
        embedding_progress_table = os.environ["EMBEDDING_PROGRESS_TABLE"]
        dynamodb = boto3.resource("dynamodb")
        table = dynamodb.Table(embedding_progress_table)
        
        logger.info(f"[RESET_STATUS] Updating embedding status to 'starting' for {src_id}")
        
        # First, get the current item to see how many child chunks exist
        response = table.get_item(Key={"object_id": src_id})
        item = response.get("Item")
        
        if item:
            # Get existing child chunks to reset their status
            existing_data = item.get("data", {})
            child_chunks = existing_data.get("childChunks", {})
            
            # Unfinished chunks go back to "starting"; completed ones are kept so they are not embedded again
            updated_child_chunks = {}
            kept = 0
            for chunk_id, chunk_data in child_chunks.items():
                updated_chunk_data = chunk_data.copy() if isinstance(chunk_data, dict) else {}
                if updated_chunk_data.get("status") == "completed":
                    kept += 1
                else:
                    updated_chunk_data["status"] = "starting"
                updated_child_chunks[chunk_id] = updated_chunk_data
            
            # Build update expression to reset parent status, terminated flag, and replace child chunks
            update_expression = "SET parentChunkStatus = :starting, #terminated = :false, #timestamp = :timestamp"
            expression_attribute_values = {
                ":starting": "starting",
                ":false": False,
                ":timestamp": datetime.now().isoformat()
            }
            expression_attribute_names = {
                "#timestamp": "timestamp",
                "#terminated": "terminated"
            }
            
            # Add child chunks replacement if any exist
            if updated_child_chunks:
                update_expression += ", #data.#childChunks = :childChunks"
                expression_attribute_values[":childChunks"] = updated_child_chunks
                expression_attribute_names.update({
                    "#data": "data",
                    "#childChunks": "childChunks"
                })
            
            # Update the item
            table.update_item(
                Key={"object_id": src_id},
                UpdateExpression=update_expression,
                ExpressionAttributeNames=expression_attribute_names,
                ExpressionAttributeValues=expression_attribute_values
            )
            
            logger.info(f"[RESET_STATUS] ✅ Reset parent and {len(updated_child_chunks) - kept} unfinished child chunks to 'starting' for {src_id}; {kept} completed chunks kept")
        else:
            logger.warning(f"[RESET_STATUS] No existing embedding progress found for {src_id} - will be created during processing")
            
    except Exception as e:
        logger.error(f"[RESET_STATUS] ❌ Failed to reset embedding status for {src_id}: {str(e)}")
        
        # CRITICAL: Failed to reset embedding status - document cannot be requeued
        log_critical_error(
            function_name="reset_embedding_status_to_starting",
            error_type="ResetEmbeddingStatusFailure",
            error_message=f"Failed to reset embedding status for document: {str(e)}",
            severity=SEVERITY_HIGH,
            stack_trace=traceback.format_exc(),
            context={
                "src_id": src_id,
                "embedding_progress_table": os.environ.get("EMBEDDING_PROGRESS_TABLE", "unknown")
            }
        )
        
        raise e
