import copy
import json
import os
import time
from pycommon.api.secrets import store_secret_parameter, get_secret_parameter, delete_secret_parameter
from pycommon.encoders import SmartDecimalEncoder

from pycommon.logger import getLogger
logger = getLogger("embedding_rag_secrets")

# Every chunk file of a document reads the same secret, and a large document has hundreds of them, all arriving within
# minutes. Parameter Store has a low shared request rate, so a warm Lambda container keeps what it read for a few minutes
# instead of asking again. Short, because a reprocess stores a new secret under the same name.
SECRET_CACHE_SECONDS = 300
SECRET_CACHE_MAX_ENTRIES = 256
_secret_cache = {}   # ds_key -> (monotonic time read, user_details)


def get_parameter_name(ds_key):
    """
    Get the parameter name for the RAG secrets.
    """
    safe_key = ds_key.replace("/", "_").replace("@", "_at_").replace(".", "_")
    return f"rag-ds/{os.environ['STAGE']}/{safe_key}"

def store_ds_secrets_for_rag(ds_key, user_details):
    """
    Store RAG-related secrets for a document using Parameter Store.
    
    Args:
        ds_key (str): The S3 key/document identifier (e.g., "user@example.com/2024/document.pdf")
        user_details (dict): Dictionary containing user, account, and api_key information
    
    Returns:
        dict: Dictionary with success status
        
    Raises:
        Exception: If storing secrets fails, terminates Lambda execution
    """
    try:
        # Create a safe parameter name from the S3 key
        parameter_name = get_parameter_name(ds_key)
        
        # Convert user_details to JSON string for storage
        secrets_json = json.dumps(user_details, cls=SmartDecimalEncoder)
        
        logger.debug(f"Storing RAG secrets for document: {ds_key} as parameter: {parameter_name}")
        
        # Store the secrets using the existing store_secret_parameter function
        response = store_secret_parameter(parameter_name, secrets_json)
        
        if response:
            logger.info(f"Successfully stored RAG secrets for document: {ds_key}")
            return {"success": True}
        else:
            error_msg = f"Failed to store RAG secrets for document: {ds_key} - store_secret_parameter returned False"
            logger.error(error_msg)
            raise Exception(error_msg)
            
    except Exception as e:
        error_msg = f"Critical error storing RAG secrets for document {ds_key}: {str(e)}"
        logger.error(error_msg)
        raise Exception(error_msg)


def get_rag_secrets_for_document(ds_key):
    """
    Retrieve RAG-related secrets for a document from Parameter Store.
    
    Args:
        ds_key (str): The S3 key/document identifier (e.g., "user@example.com/2024/document.pdf")
    
    Returns:
        dict: Dictionary containing user details, or success status if not found
        
    Raises:
        Exception: If retrieving secrets fails, terminates Lambda execution
    """
    cached = _secret_cache.get(ds_key)
    if cached and time.monotonic() - cached[0] < SECRET_CACHE_SECONDS:
        return {"success": True, "data": copy.deepcopy(cached[1])}   # a copy: callers add usage to it while they work

    try:
        parameter_name = get_parameter_name(ds_key)
        
        logger.debug(f"Retrieving RAG secrets for document: {ds_key} from parameter: {parameter_name}")
        
        # Retrieve the secrets using the existing get_secret_parameter function
        secrets_json = get_secret_parameter(parameter_name)
        
        if secrets_json:
            # Parse the JSON string back to dictionary
            user_details = json.loads(secrets_json)

            # DEFENSIVE: Validate that parsed JSON is a dict, not a string or other type
            if not isinstance(user_details, dict):
                error_msg = f"Invalid RAG secrets format for {ds_key}: expected object/dict, got {type(user_details).__name__}. Value: {str(user_details)[:200]}"
                logger.error(error_msg)
                raise Exception(error_msg)

            logger.debug(f"Successfully retrieved RAG secrets for document: {ds_key}")
            if len(_secret_cache) >= SECRET_CACHE_MAX_ENTRIES:
                _secret_cache.clear()
            _secret_cache[ds_key] = (time.monotonic(), copy.deepcopy(user_details))
            return {"success": True, "data": user_details}
        else:
            error_msg = f"No RAG secrets found for document: {ds_key} - document processing cannot continue without credentials"
            logger.error(error_msg)
            raise Exception(error_msg)
            
    except json.JSONDecodeError as e:
        error_msg = f"Critical error parsing RAG secrets JSON for document {ds_key}: {str(e)}"
        logger.error(error_msg)
        raise Exception(error_msg)
    except Exception as e:
        error_msg = f"Critical error retrieving RAG secrets for document {ds_key}: {str(e)}"
        logger.error(error_msg)
        raise Exception(error_msg)


def delete_rag_secrets_for_document(ds_key):
    """
    Delete RAG-related secrets for a document from Parameter Store.
    
    Args:
        ds_key (str): The S3 key/document identifier (e.g., "user@example.com/2024/document.pdf")
    
    Returns:
        dict: Dictionary with success status
        
    Raises:
        Exception: If deleting secrets fails, terminates Lambda execution
    """
    try:
        parameter_name = get_parameter_name(ds_key)
        _secret_cache.pop(ds_key, None)
        
        logger.debug(f"Deleting RAG secrets for document: {ds_key} from parameter: {parameter_name}")
        
        # Delete the secrets using the existing delete_secret_parameter function
        success = delete_secret_parameter(parameter_name)
        logger.debug(f"Rag secret deleted: {success}")
        
        if success:
            return {"success": True}
        else:
            error_msg = f"Failed to delete RAG secrets for document: {ds_key} - delete_secret_parameter returned False"
            logger.error(error_msg)
            raise Exception(error_msg)
            
    except Exception as e:
        error_msg = f"Critical error deleting RAG secrets for document {ds_key}: {str(e)}"
        logger.error(error_msg)
        raise Exception(error_msg)

