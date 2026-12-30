#!/usr/bin/env python3
"""
AWS Infrastructure Installer using boto3
This script provisions AgentCore Harness (S3, skills, VPC, s3BucketMount workspace,
CloudFront, IAM roles, Memory, S3 Vectors Knowledge Base, KB MCP Runtime
behind a shared AgentCore Gateway, CreateHarness)
and deploys the React+FastAPI Web UI to Amazon ECS Fargate (ALB + hybrid
CloudFront with S3 path behaviors + signed cookies), similar to agentic-work /
strands-work.
"""

import argparse
import base64
import boto3
import getpass
import json
import time
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import mimetypes
import uuid
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from botocore.exceptions import ClientError, NoCredentialsError
from bedrock_agentcore.memory import MemoryClient

import s3_files_vpc
from ecs_web import EcsWebDeployer

KB_MCP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "MCP", "knowledge-base")

# Configuration
project_name = "harness-work"  # at least 3 characters
region = "us-west-2"
DEFAULT_MODEL_ID = "global.anthropic.claude-opus-4-7"

# CreateHarness harnessName: Pattern [a-zA-Z][a-zA-Z0-9_]{0,39} — no hyphens.
_HARNESS_NAME_API_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,39}$")

# Cognito Web UI auth
COGNITO_ADMIN_USERNAME = "admin"
COGNITO_CLIENT_NAME = f"{project_name}-web-ui"
SESSION_SIGNING_KEY_SECRET_NAME = f"{project_name}/session-signing-key"
# HMAC for my-vaults skill → ob-note VaultAgent (must match ob-note secret value).
VAULT_AGENT_TOKEN_SECRET_NAME = f"{project_name}/vault-agent-token"
OB_NOTE_VAULT_AGENT_TOKEN_SECRET = "ob-note/vault-agent-token"

# Web UI task store (DynamoDB) — replaces per-user SQLite tasks.db
TASKS_TABLE_NAME = f"{project_name}-tasks"
MESSAGES_TABLE_NAME = f"{project_name}-messages"
TASK_STORE_TABLE_NAMES = [TASKS_TABLE_NAME, MESSAGES_TABLE_NAME]

sts_client = boto3.client("sts", region_name=region)
account_id = str(sts_client.get_caller_identity()["Account"])

# Bedrock Knowledge Base + S3 Vectors (same pattern as power-runtime)
vector_index_name = project_name
vector_bucket_name = f"{project_name}-{account_id}"
embedding_dimensions = 1024
embedding_data_type = "float32"
distance_metric = "cosine"
# Bedrock Knowledge Base requires these metadata keys as non-filterable on S3 Vectors index
BEDROCK_NON_FILTERABLE_METADATA_KEYS = [
    "AMAZON_BEDROCK_TEXT",
    "AMAZON_BEDROCK_METADATA",
]

iam_client = boto3.client("iam", region_name=region)
s3_client = boto3.client("s3", region_name=region)
ec2_client = boto3.client("ec2", region_name=region)
s3files_client = boto3.client("s3files", region_name=region)
s3vectors_client = boto3.client("s3vectors", region_name=region)
cloudfront_client = boto3.client("cloudfront", region_name=region)
cognito_idp_client = boto3.client("cognito-idp", region_name=region)
secretsmanager_client = boto3.client("secretsmanager", region_name=region)
dynamodb_client = boto3.client("dynamodb", region_name=region)
agentcore_control_client = boto3.client(
    "bedrock-agentcore-control",
    region_name=region,
)

WORKING_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(WORKING_DIR, "application", "config.json")
SKILLS_DIR = os.path.join(WORKING_DIR, "skills")
SKILLS_S3_PREFIX = "skills"


def s3_vectors_bucket_arn(bucket_name: str | None = None) -> str:
    """ARN for an S3 vector bucket."""
    name = bucket_name or vector_bucket_name
    return f"arn:aws:s3vectors:{region}:{account_id}:bucket/{name}"


def s3_vectors_index_arn(
    index_name: str | None = None,
    bucket_name: str | None = None,
) -> str:
    """ARN for a vector index within an S3 vector bucket."""
    idx = index_name or vector_index_name
    return f"{s3_vectors_bucket_arn(bucket_name)}/index/{idx}"


def _bucket_name() -> str:
    """Project-scoped bucket (same pattern as strands-work)."""
    return f"storage-for-{project_name}-{account_id}-{region}"


def _cloudfront_comment() -> str:
    # Unified hybrid CF comment (ALB + S3). Legacy S3-only used CloudFront-S3-for-*.
    return f"CloudFront-for-{project_name}"


def _legacy_s3_cloudfront_comment() -> str:
    return f"CloudFront-S3-for-{project_name}"


def _oai_comment() -> str:
    return f"OAI for {project_name}"


def setup_logging(log_level=logging.INFO):
    """Setup logging configuration."""
    log_format = "%(asctime)s - %(levelname)s - %(message)s"
    date_format = "%Y-%m-%d %H:%M:%S"

    logging.basicConfig(
        level=log_level,
        format=log_format,
        datefmt=date_format,
        handlers=[
            logging.StreamHandler(),
        ],
    )

    return logging.getLogger(__name__)


logger = setup_logging()


def harness_name_for_api(name: str) -> str:
    """
    Map projectName to CreateHarness harnessName.
    Only for harnessName: replace '-' with '_' (API disallows hyphens).
    """
    normalized = (name or "").replace("-", "_")
    if not _HARNESS_NAME_API_RE.fullmatch(normalized):
        logger.error(
            "CreateHarness harnessName must match [a-zA-Z][a-zA-Z0-9_]{0,39} "
            f"(after '-'→'_'): got {normalized!r} from projectName={name!r}"
        )
        sys.exit(1)
    return normalized


def get_max_output_tokens(model_id: str = "") -> int:
    """Return max output tokens matching agentic-work runtime caps."""
    mid = (model_id or "").lower()
    if "fable" in mid:
        return 128000
    if "ergo" in mid:
        return 128000
    if "claude-sonnet-5" in mid or "claude-5-sonnet" in mid:
        return 128000
    if "claude-opus-5" in mid or "claude-5-opus" in mid:
        return 128000
    if "claude-opus-4-6" in mid or "claude-opus-4-7" in mid:
        return 128000
    if "claude-opus-4-5" in mid:
        return 64000
    if "claude-opus-4" in mid or "claude-4-opus" in mid:
        return 32000
    if "claude-sonnet-4" in mid or "claude-4-sonnet" in mid or "claude-haiku-4" in mid:
        return 64000
    return 8192


def create_iam_role(
    role_name: str,
    assume_role_policy: Dict,
    managed_policies: Optional[List[str]] = None,
    description: Optional[str] = None,
) -> tuple[str, bool]:
    """Create IAM role (or update trust/policies if it already exists).

    Returns (role_arn, created) where created is True only for a newly created role.
    """
    logger.debug(f"Creating IAM role: {role_name}")

    try:
        response = iam_client.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(assume_role_policy),
            Description=description or f"Role for {role_name}",
        )
        role_arn = response["Role"]["Arn"]
        logger.debug(f"Role created: {role_arn}")

        if managed_policies:
            logger.debug(f"Attaching {len(managed_policies)} managed policies")
            for policy_arn in managed_policies:
                iam_client.attach_role_policy(
                    RoleName=role_name,
                    PolicyArn=policy_arn,
                )
                logger.debug(f"Attached policy: {policy_arn}")

        logger.info(f"✓ IAM role created: {role_name}")
        return role_arn, True

    except ClientError as e:
        if e.response["Error"]["Code"] == "EntityAlreadyExists":
            logger.warning(f"IAM role already exists: {role_name}")
            response = iam_client.get_role(RoleName=role_name)
            role_arn = response["Role"]["Arn"]

            try:
                logger.info(f"Updating trust policy for existing role: {role_name}")
                iam_client.update_assume_role_policy(
                    RoleName=role_name,
                    PolicyDocument=json.dumps(assume_role_policy),
                )
                logger.info(f"✓ Updated trust policy for role: {role_name}")
            except ClientError as trust_policy_error:
                logger.error(
                    f"✗ Failed to update trust policy for role {role_name}: "
                    f"{trust_policy_error}"
                )
                raise

            if managed_policies:
                try:
                    attached = iam_client.list_attached_role_policies(RoleName=role_name)
                    current = {
                        p["PolicyArn"] for p in attached["AttachedPolicies"]
                    }
                    for policy_arn in managed_policies:
                        if policy_arn not in current:
                            iam_client.attach_role_policy(
                                RoleName=role_name,
                                PolicyArn=policy_arn,
                            )
                            logger.debug(f"Attached missing policy: {policy_arn}")
                except ClientError as policy_error:
                    logger.warning(f"Could not update managed policies: {policy_error}")

            return role_arn, False
        logger.error(f"Failed to create IAM role {role_name}: {e}")
        raise


def attach_inline_policy(role_name: str, policy_name: str, policy_document: Dict):
    """Attach or update inline policy to IAM role."""
    logger.debug(f"Attaching/updating inline policy {policy_name} to {role_name}")

    try:
        iam_client.put_role_policy(
            RoleName=role_name,
            PolicyName=policy_name[:128],
            PolicyDocument=json.dumps(policy_document),
        )
        logger.debug(f"Policy {policy_name} attached/updated successfully")
    except ClientError as e:
        logger.error(f"Error attaching/updating policy {policy_name}: {e}")
        raise


def load_config(config_path: str) -> Dict:
    """Load application config, creating defaults when missing."""
    global project_name, region, account_id
    global vector_index_name, vector_bucket_name
    global agentcore_control_client, s3_client, cloudfront_client
    global ec2_client, s3files_client, s3vectors_client

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
    except Exception as e:
        logger.warning(f"Error loading config ({config_path}): {e}; creating defaults")
        config = {
            "projectName": project_name,
            "region": region,
            "accountId": account_id,
        }
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)

    # Script constant is authoritative — do not let a copied config.json rename the project.
    region = config.get("region") or region
    raw_account = config.get("accountId")
    if raw_account is not None and str(raw_account).strip() != "":
        account_id = str(raw_account).strip()
    else:
        account_id = str(sts_client.get_caller_identity()["Account"])
        config["accountId"] = account_id

    config["projectName"] = project_name
    config["region"] = region
    config["accountId"] = account_id

    vector_index_name = project_name
    vector_bucket_name = f"{project_name}-{account_id}"

    agentcore_control_client = boto3.client(
        "bedrock-agentcore-control",
        region_name=region,
    )
    s3_client = boto3.client("s3", region_name=region)
    ec2_client = boto3.client("ec2", region_name=region)
    s3files_client = boto3.client("s3files", region_name=region)
    s3vectors_client = boto3.client("s3vectors", region_name=region)
    cloudfront_client = boto3.client("cloudfront", region_name=region)
    return config


def _bedrock_knowledge_base_trust_policy() -> Dict:
    """Trust policy for Bedrock Knowledge Base service role (AWS recommended)."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id},
                    "ArnLike": {
                        "aws:SourceArn": (
                            f"arn:aws:bedrock:{region}:{account_id}:knowledge-base/*"
                        )
                    },
                },
            }
        ],
    }


def wait_for_iam_role_propagation(role_name: str, wait_seconds: int = 15) -> None:
    """Wait for IAM role and inline policies to propagate."""
    logger.info(f"  Waiting {wait_seconds}s for IAM role propagation: {role_name}")
    time.sleep(wait_seconds)

    expected_policies = {
        f"kb-bedrock-policy-for-{project_name}",
        f"kb-s3-policy-for-{project_name}",
        f"kb-opensearch-policy-for-{project_name}",
        f"kb-s3vectors-policy-for-{project_name}",
    }
    for attempt in range(3):
        try:
            attached = iam_client.list_role_policies(RoleName=role_name)
            missing = expected_policies - set(attached.get("PolicyNames", []))
            if not missing:
                logger.info("  ✓ Knowledge Base role inline policies are attached")
                return
            logger.debug(
                f"  Waiting for inline policies (attempt {attempt + 1}/3): {sorted(missing)}"
            )
        except ClientError as e:
            logger.debug(f"  Could not list role policies yet: {e}")
        time.sleep(5)

    logger.warning(
        "  Some Knowledge Base role inline policies may not be visible yet; continuing"
    )


def _project_s3_bucket_arns() -> Tuple[str, str]:
    """Return (bucket ARN, object ARN) for the project storage bucket."""
    bucket_arn = f"arn:aws:s3:::{_bucket_name()}"
    return bucket_arn, f"{bucket_arn}/*"


def create_knowledge_base_role() -> str:
    """Create Knowledge Base IAM role with least-privilege policies."""
    logger.info("[3/25] Creating Knowledge Base IAM role")
    role_name = f"role-knowledge-base-for-{project_name}-{region}"

    assume_role_policy = _bedrock_knowledge_base_trust_policy()
    role_arn, role_created = create_iam_role(
        role_name,
        assume_role_policy,
        description="Bedrock Knowledge Base service role",
    )
    bucket_arn, object_arn = _project_s3_bucket_arns()

    bedrock_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "InvokeEmbeddingModels",
                "Effect": "Allow",
                "Action": [
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream",
                    "bedrock:GetInferenceProfile",
                    "bedrock:GetFoundationModel",
                ],
                "Resource": [
                    "arn:aws:bedrock:*::foundation-model/*",
                    f"arn:aws:bedrock:{region}:{account_id}:inference-profile/*",
                    f"arn:aws:bedrock:{region}:*:inference-profile/*",
                ],
            }
        ],
    }
    attach_inline_policy(role_name, f"kb-bedrock-policy-for-{project_name}", bedrock_policy)

    s3_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "ListKnowledgeBaseBucket",
                "Effect": "Allow",
                "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
                "Resource": [bucket_arn],
            },
            {
                "Sid": "ReadKnowledgeBaseObjects",
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                "Resource": [object_arn],
            },
        ],
    }
    attach_inline_policy(role_name, f"kb-s3-policy-for-{project_name}", s3_policy)

    opensearch_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "OpenSearchServerlessAccess",
                "Effect": "Allow",
                "Action": ["aoss:APIAccessAll"],
                "Resource": [f"arn:aws:aoss:{region}:{account_id}:collection/*"],
            }
        ],
    }
    attach_inline_policy(role_name, f"kb-opensearch-policy-for-{project_name}", opensearch_policy)

    vector_arn = s3_vectors_bucket_arn()
    s3vectors_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "S3VectorsAccess",
                "Effect": "Allow",
                "Action": [
                    "s3vectors:GetVectorBucket",
                    "s3vectors:ListVectorBuckets",
                    "s3vectors:GetIndex",
                    "s3vectors:ListIndexes",
                    "s3vectors:QueryVectors",
                    "s3vectors:GetVectors",
                    "s3vectors:PutVectors",
                    "s3vectors:DeleteVectors",
                    "s3vectors:ListVectors",
                ],
                "Resource": [
                    vector_arn,
                    f"{vector_arn}/index/*",
                ],
            }
        ],
    }
    attach_inline_policy(
        role_name, f"kb-s3vectors-policy-for-{project_name}", s3vectors_policy
    )

    if role_created:
        wait_for_iam_role_propagation(role_name)
    else:
        logger.info(f"  Skipping IAM wait (KB role already exists: {role_name})")
    logger.info(f"✓ Knowledge Base role ready: {role_arn}")
    return role_arn


def check_knowledge_base_exists() -> Optional[str]:
    """Check if Knowledge Base exists and return its ID if found."""
    bedrock_agent_client = boto3.client("bedrock-agent", region_name=region)

    try:
        kb_list = bedrock_agent_client.list_knowledge_bases()
        for kb in kb_list.get("knowledgeBaseSummaries", []):
            if kb["name"] == project_name:
                logger.debug(f"Knowledge Base found: {kb['knowledgeBaseId']}")
                return kb["knowledgeBaseId"]
        return None
    except Exception as e:
        logger.debug(f"Error checking Knowledge Base existence: {e}")
        return None


def delete_knowledge_base(knowledge_base_id: str) -> None:
    """Delete Knowledge Base and its data sources."""
    bedrock_agent_client = boto3.client("bedrock-agent", region_name=region)

    try:
        try:
            data_sources = bedrock_agent_client.list_data_sources(
                knowledgeBaseId=knowledge_base_id,
                maxResults=100,
            )
            for ds in data_sources.get("dataSourceSummaries", []):
                try:
                    bedrock_agent_client.delete_data_source(
                        knowledgeBaseId=knowledge_base_id,
                        dataSourceId=ds["dataSourceId"],
                    )
                    logger.debug(f"Deleted data source: {ds['dataSourceId']}")
                except Exception as e:
                    logger.warning(f"Failed to delete data source {ds['dataSourceId']}: {e}")
        except Exception as e:
            logger.debug(f"Error listing/deleting data sources: {e}")

        bedrock_agent_client.delete_knowledge_base(knowledgeBaseId=knowledge_base_id)
        logger.info(f"Deleted Knowledge Base: {knowledge_base_id}")

        logger.debug("Waiting for Knowledge Base deletion to complete...")
        max_wait = 60
        waited = 0
        while waited < max_wait:
            try:
                kb_response = bedrock_agent_client.get_knowledge_base(
                    knowledgeBaseId=knowledge_base_id
                )
                status = kb_response["knowledgeBase"]["status"]
                if status == "DELETED":
                    break
                time.sleep(5)
                waited += 5
            except ClientError as e:
                if e.response["Error"]["Code"] == "ResourceNotFoundException":
                    logger.debug("Knowledge Base deletion confirmed")
                    break
                raise

    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            logger.debug(f"Knowledge Base {knowledge_base_id} already deleted")
        else:
            logger.error(f"Failed to delete Knowledge Base {knowledge_base_id}: {e}")
            raise


def create_s3_vectors_store() -> Dict[str, str]:
    """Create S3 vector bucket and index for Bedrock Knowledge Base."""
    logger.info("[4/25] Creating S3 Vectors store (vector bucket + index)")

    vector_bucket_arn = s3_vectors_bucket_arn()
    index_arn = s3_vectors_index_arn()

    try:
        s3vectors_client.create_vector_bucket(vectorBucketName=vector_bucket_name)
        logger.info(f"  ✓ Vector bucket created: {vector_bucket_name}")
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("ConflictException", "ResourceAlreadyExistsException"):
            logger.warning(f"  Vector bucket already exists: {vector_bucket_name}")
            try:
                existing = s3vectors_client.get_vector_bucket(
                    vectorBucketName=vector_bucket_name
                )
                vector_bucket_arn = existing["vectorBucket"]["vectorBucketArn"]
            except ClientError:
                pass
        else:
            logger.error(f"Failed to create vector bucket: {e}")
            raise

    try:
        response = s3vectors_client.create_index(
            vectorBucketName=vector_bucket_name,
            indexName=vector_index_name,
            dataType=embedding_data_type,
            dimension=embedding_dimensions,
            distanceMetric=distance_metric,
            metadataConfiguration={
                "nonFilterableMetadataKeys": BEDROCK_NON_FILTERABLE_METADATA_KEYS,
            },
        )
        index_arn = response.get("indexArn", index_arn)
        logger.info(f"  ✓ Vector index created: {vector_index_name}")
        logger.info("  Waiting for vector index to be ready...")
        time.sleep(15)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("ConflictException", "ResourceAlreadyExistsException"):
            logger.warning(f"  Vector index already exists: {vector_index_name}")
            try:
                existing = s3vectors_client.get_index(
                    vectorBucketName=vector_bucket_name,
                    indexName=vector_index_name,
                )
                index_arn = existing["index"]["indexArn"]
            except ClientError:
                pass
        else:
            logger.error(f"Failed to create vector index: {e}")
            raise

    logger.info("✓ S3 Vectors store ready")
    logger.info(f"  Vector bucket ARN: {vector_bucket_arn}")
    logger.info(f"  Vector index ARN: {index_arn}")

    return {
        "vectorBucketName": vector_bucket_name,
        "vectorBucketArn": vector_bucket_arn,
        "indexName": vector_index_name,
        "indexArn": index_arn,
    }


def ensure_data_source(
    bedrock_agent_client,
    knowledge_base_id: str,
    s3_bucket_name: str,
) -> str:
    """Create S3 data source with default parser when missing."""
    data_sources = bedrock_agent_client.list_data_sources(
        knowledgeBaseId=knowledge_base_id,
        maxResults=100,
    )
    for ds in data_sources.get("dataSourceSummaries", []):
        if ds["name"] == s3_bucket_name:
            logger.info(f"  Data source already exists: {ds['dataSourceId']}")
            return ds["dataSourceId"]

    logger.info("  Creating data source with default parser...")
    data_source_response = bedrock_agent_client.create_data_source(
        knowledgeBaseId=knowledge_base_id,
        name=s3_bucket_name,
        description=f"S3 data source: {s3_bucket_name}",
        dataDeletionPolicy="RETAIN",
        dataSourceConfiguration={
            "type": "S3",
            "s3Configuration": {
                "bucketArn": f"arn:aws:s3:::{s3_bucket_name}",
                "inclusionPrefixes": ["docs/"],
            },
        },
        vectorIngestionConfiguration={
            "chunkingConfiguration": {
                "chunkingStrategy": "FIXED_SIZE",
                "fixedSizeChunkingConfiguration": {
                    "maxTokens": 300,
                    "overlapPercentage": 20,
                },
            },
        },
    )
    data_source_id = data_source_response["dataSource"]["dataSourceId"]
    logger.info(f"  ✓ Data source created: {data_source_id}")
    return data_source_id


def create_knowledge_base_with_s3_vectors(
    s3_vectors_info: Dict[str, str], knowledge_base_role_arn: str, s3_bucket_name: str
) -> Tuple[str, str]:
    """Create Knowledge Base with S3 Vectors as the vector store."""
    logger.info("[5/25] Creating Knowledge Base with S3 Vectors")

    bedrock_agent_client = boto3.client("bedrock-agent", region_name=region)

    try:
        logger.info("  Checking if Knowledge Base already exists...")
        kb_list = bedrock_agent_client.list_knowledge_bases()
        for kb in kb_list.get("knowledgeBaseSummaries", []):
            if kb["name"] == project_name:
                logger.warning(f"Knowledge Base already exists: {kb['knowledgeBaseId']}")

                kb_details = bedrock_agent_client.get_knowledge_base(
                    knowledgeBaseId=kb["knowledgeBaseId"]
                )
                storage = kb_details["knowledgeBase"]["storageConfiguration"]
                s3_cfg = storage.get("s3VectorsConfiguration", {})
                kb_index_arn = s3_cfg.get("indexArn")
                storage_type = storage.get("type")

                if storage_type != "S3_VECTORS" or kb_index_arn != s3_vectors_info["indexArn"]:
                    logger.warning("Knowledge Base is not using the expected S3 Vectors index:")
                    logger.warning(f"  Storage type: {storage_type}")
                    logger.warning(f"  Current index ARN: {kb_index_arn}")
                    logger.warning(f"  Expected index ARN: {s3_vectors_info['indexArn']}")

                    delete_knowledge_base(kb["knowledgeBaseId"])
                    break

                logger.info("Knowledge Base is using correct S3 Vectors index")
                data_source_id = ensure_data_source(
                    bedrock_agent_client, kb["knowledgeBaseId"], s3_bucket_name
                )
                return kb["knowledgeBaseId"], data_source_id
        logger.info("  Knowledge Base does not exist. Creating new one...")
    except Exception as e:
        logger.debug(f"Error checking existing Knowledge Base: {e}")

    logger.info("  Verifying Knowledge Base role configuration...")
    try:
        role_response = iam_client.get_role(
            RoleName=f"role-knowledge-base-for-{project_name}-{region}"
        )
        policy_doc = role_response["Role"]["AssumeRolePolicyDocument"]
        if isinstance(policy_doc, str):
            trust_policy = json.loads(policy_doc)
        else:
            trust_policy = policy_doc
        logger.debug(f"  Role trust policy: {json.dumps(trust_policy, indent=2)}")

        statements = trust_policy.get("Statement", [])
        bedrock_allowed = False
        for statement in statements:
            if statement.get("Effect") == "Allow":
                principal = statement.get("Principal", {})
                if principal.get("Service") == "bedrock.amazonaws.com":
                    bedrock_allowed = True
                    break

        if not bedrock_allowed:
            logger.error(
                "  ✗ Knowledge Base role trust policy does not allow bedrock.amazonaws.com"
            )
            logger.error(
                "  Please update the role trust policy manually or delete and recreate the role"
            )
            raise Exception("Knowledge Base role trust policy is incorrect")

        logger.info("  ✓ Knowledge Base role trust policy is correct")
    except ClientError as role_error:
        logger.error(f"  ✗ Failed to verify Knowledge Base role: {role_error}")
        raise

    logger.debug(
        f"Creating Knowledge Base with S3 Vectors index: {s3_vectors_info['indexArn']}"
    )
    response = bedrock_agent_client.create_knowledge_base(
        name=project_name,
        description="Knowledge base with default parser (S3 Vectors)",
        roleArn=knowledge_base_role_arn,
        tags={project_name: "true"},
        knowledgeBaseConfiguration={
            "type": "VECTOR",
            "vectorKnowledgeBaseConfiguration": {
                "embeddingModelArn": (
                    f"arn:aws:bedrock:{region}::foundation-model/"
                    "amazon.titan-embed-text-v2:0"
                ),
                "embeddingModelConfiguration": {
                    "bedrockEmbeddingModelConfiguration": {
                        "dimensions": embedding_dimensions,
                        "embeddingDataType": "FLOAT32",
                    }
                },
            },
        },
        storageConfiguration={
            "type": "S3_VECTORS",
            "s3VectorsConfiguration": {
                "vectorBucketArn": s3_vectors_info["vectorBucketArn"],
                "indexArn": s3_vectors_info["indexArn"],
            },
        },
    )

    knowledge_base_id = response["knowledgeBase"]["knowledgeBaseId"]
    logger.info(f"✓ Knowledge Base created: {knowledge_base_id}")

    logger.info("  Waiting for Knowledge Base to be active...")
    while True:
        kb_response = bedrock_agent_client.get_knowledge_base(
            knowledgeBaseId=knowledge_base_id
        )
        status = kb_response["knowledgeBase"]["status"]

        if status == "ACTIVE":
            logger.info("  Knowledge Base is now active")
            break
        if status == "FAILED":
            raise Exception("Knowledge Base creation failed")

        logger.debug(f"  Knowledge Base status: {status} (waiting...)")
        time.sleep(10)

    data_source_id = ensure_data_source(
        bedrock_agent_client, knowledge_base_id, s3_bucket_name
    )
    return knowledge_base_id, data_source_id


def _kb_mcp_repository_name() -> str:
    """ECR / Agent Runtime name: knowledge_base_of_{project} (hyphens → underscores)."""
    return f"knowledge_base_of_{project_name}".replace("-", "_")


def knowledge_base_mcp_url(agent_runtime_arn: str, runtime_region: str | None = None) -> str:
    """Streamable-HTTP MCP endpoint for an IAM-auth AgentCore Runtime."""
    r = runtime_region or region
    encoded = agent_runtime_arn.replace(":", "%3A").replace("/", "%2F")
    return (
        f"https://bedrock-agentcore.{r}.amazonaws.com/runtimes/"
        f"{encoded}/invocations?qualifier=DEFAULT"
    )


def create_knowledge_base_mcp_role() -> str:
    """IAM role assumed by the Knowledge Base MCP AgentCore Runtime."""
    logger.info("[6/25] Creating Knowledge Base MCP Runtime IAM role")
    role_name = f"role-kb-mcp-for-{project_name}-{region}"
    if len(role_name) > 64:
        role_name = f"role-kb-mcp-{project_name[:20]}-{region}"[:64]

    assume_role_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
            },
            {
                "Effect": "Allow",
                "Principal": {"AWS": f"arn:aws:iam::{account_id}:root"},
                "Action": "sts:AssumeRole",
            },
        ],
    }
    role_arn, _ = create_iam_role(
        role_name,
        assume_role_policy,
        description="Execution role for Knowledge Base MCP AgentCore Runtime",
    )

    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "KnowledgeBaseRetrieve",
                "Effect": "Allow",
                "Action": [
                    "bedrock:Retrieve",
                    "bedrock:RetrieveAndGenerate",
                ],
                "Resource": [
                    f"arn:aws:bedrock:{region}:{account_id}:knowledge-base/*",
                ],
            },
            {
                "Sid": "ListKnowledgeBases",
                "Effect": "Allow",
                "Action": ["bedrock:ListKnowledgeBases", "bedrock:GetKnowledgeBase"],
                "Resource": ["*"],
            },
            {
                "Sid": "EcrPull",
                "Effect": "Allow",
                "Action": [
                    "ecr:GetAuthorizationToken",
                    "ecr:BatchGetImage",
                    "ecr:GetDownloadUrlForLayer",
                    "ecr:BatchCheckLayerAvailability",
                    "ecr:DescribeImages",
                    "ecr:DescribeRepositories",
                ],
                "Resource": ["*"],
            },
            {
                "Sid": "CloudWatchLogs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogGroups",
                    "logs:DescribeLogStreams",
                ],
                "Resource": [
                    f"arn:aws:logs:{region}:{account_id}:log-group:/aws/bedrock-agentcore/*",
                    f"arn:aws:logs:{region}:{account_id}:log-group:/aws/bedrock-agentcore/*:log-stream:*",
                ],
            },
            {
                "Sid": "CloudWatchMetrics",
                "Effect": "Allow",
                "Action": [
                    "cloudwatch:PutMetricData",
                    "xray:PutTraceSegments",
                    "xray:PutTelemetryRecords",
                ],
                "Resource": ["*"],
            },
        ],
    }
    attach_inline_policy(
        role_name,
        f"kb-mcp-inline-for-{project_name}"[:128],
        policy,
    )
    logger.info(f"✓ Knowledge Base MCP Runtime role ready: {role_arn}")
    return role_arn


def _ensure_ecr_repository(repository_name: str) -> None:
    ecr = boto3.client("ecr", region_name=region)
    try:
        ecr.describe_repositories(repositoryNames=[repository_name])
        logger.info(f"  ECR repository exists: {repository_name}")
    except ClientError as e:
        if e.response["Error"]["Code"] != "RepositoryNotFoundException":
            raise
        logger.info(f"  Creating ECR repository: {repository_name}")
        ecr.create_repository(repositoryName=repository_name)


def _docker_ecr_login() -> None:
    ecr = boto3.client("ecr", region_name=region)
    token = ecr.get_authorization_token()["authorizationData"][0]["authorizationToken"]
    username, password = base64.b64decode(token).decode("utf-8").split(":")
    registry = f"{account_id}.dkr.ecr.{region}.amazonaws.com"
    process = subprocess.Popen(
        ["docker", "login", "--username", username, "--password-stdin", registry],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _, stderr = process.communicate(input=password)
    if process.returncode != 0:
        raise RuntimeError(f"Docker ECR login failed: {stderr}")


def _run_docker(cmd: List[str], description: str) -> None:
    logger.info(f"  {description}: {' '.join(cmd)}")
    subprocess.run(cmd, check=True)


def push_knowledge_base_mcp_image() -> Tuple[str, str]:
    """Build MCP/knowledge-base image and push to ECR. Returns (repository, tag)."""
    logger.info("[7/25] Building Knowledge Base MCP Docker image and pushing to ECR")

    if not shutil.which("docker"):
        raise RuntimeError("docker is required to build the Knowledge Base MCP image")
    if not os.path.isdir(KB_MCP_DIR):
        raise RuntimeError(f"MCP directory not found: {KB_MCP_DIR}")

    try:
        boto3.client("sts").get_caller_identity()
    except NoCredentialsError as e:
        raise RuntimeError("AWS credentials are not configured") from e

    repository = _kb_mcp_repository_name()
    image_tag = datetime.now().strftime("%Y%m%d%H%M%S")
    ecr_uri = f"{account_id}.dkr.ecr.{region}.amazonaws.com/{repository}:{image_tag}"

    _ensure_ecr_repository(repository)
    _docker_ecr_login()

    # Prefer buildx --push so Docker Desktop does not create a multi-platform
    # index that fails ECR push (missing local platform manifests / digests).
    use_buildx = (
        subprocess.run(
            ["docker", "buildx", "version"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    env = {**os.environ, "DOCKER_BUILDKIT": "1"}
    if use_buildx:
        logger.info(f"  Building and pushing with buildx: {ecr_uri}")
        subprocess.run(
            [
                "docker",
                "buildx",
                "build",
                "--platform",
                "linux/arm64",
                "--provenance=false",
                "--sbom=false",
                "-t",
                ecr_uri,
                "--push",
                KB_MCP_DIR,
            ],
            check=True,
            env=env,
        )
    else:
        local_tag = f"{repository}:{image_tag}"
        _run_docker(
            [
                "docker",
                "build",
                "--platform",
                "linux/arm64",
                "--provenance=false",
                "--sbom=false",
                "-t",
                local_tag,
                KB_MCP_DIR,
            ],
            "Building Docker image",
        )
        _run_docker(["docker", "tag", local_tag, ecr_uri], "Tagging for ECR")
        _run_docker(
            ["docker", "push", "--platform", "linux/arm64", ecr_uri],
            "Pushing to ECR",
        )

    logger.info(f"✓ Pushed Knowledge Base MCP image: {ecr_uri}")
    return repository, image_tag


def _find_agent_runtime_by_name(runtime_name: str) -> Optional[Dict]:
    client = agentcore_control_client
    next_token = None
    while True:
        kwargs = {}
        if next_token:
            kwargs["nextToken"] = next_token
        response = client.list_agent_runtimes(**kwargs)
        for item in response.get("agentRuntimes", []):
            if item.get("agentRuntimeName") == runtime_name:
                return item
        next_token = response.get("nextToken")
        if not next_token:
            return None


def _wait_agent_runtime_ready(
    agent_runtime_id: str, timeout_seconds: int = 600
) -> None:
    """Poll until AgentCore Runtime is READY (invocable).

    create/update_agent_runtime return while status is still CREATING/UPDATING.
    Gateway targets that fetch MCP tools fail if the runtime is not yet invocable.
    """
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        runtime = agentcore_control_client.get_agent_runtime(
            agentRuntimeId=agent_runtime_id
        )
        status = runtime.get("status", "")
        if status == "READY":
            logger.info(f"  Agent runtime ready: {agent_runtime_id}")
            return
        if status in (
            "CREATE_FAILED",
            "UPDATE_FAILED",
            "FAILED",
            "DELETING",
            "DELETE_FAILED",
        ):
            reason = (
                runtime.get("failureReason")
                or runtime.get("statusReason")
                or ""
            )
            raise RuntimeError(
                f"Agent runtime {agent_runtime_id} terminal status: {status}"
                + (f" — {reason}" if reason else "")
            )
        logger.info(f"  Waiting for agent runtime {agent_runtime_id}: {status}")
        time.sleep(8)
    raise TimeoutError(
        f"Timed out waiting for agent runtime {agent_runtime_id}"
    )


def create_or_update_knowledge_base_mcp_runtime(
    role_arn: str,
    repository: str,
    image_tag: str,
    knowledge_base_id: str,
    sharing_url: str = "",
) -> Dict[str, str]:
    """Create or update AgentCore Runtime (MCP protocol) for Knowledge Base retrieve."""
    logger.info("[8/25] Creating/updating Knowledge Base MCP AgentCore Runtime")
    runtime_name = repository
    container_uri = (
        f"{account_id}.dkr.ecr.{region}.amazonaws.com/{repository}:{image_tag}"
    )
    env_vars = {
        "AWS_REGION": region,
        "AWS_DEFAULT_REGION": region,
        "PROJECT_NAME": project_name,
        "KNOWLEDGE_BASE_ID": knowledge_base_id,
    }
    if sharing_url:
        env_vars["SHARING_URL"] = sharing_url.rstrip("/")

    existing = _find_agent_runtime_by_name(runtime_name)
    if existing:
        runtime_id = existing["agentRuntimeId"]
        logger.info(f"  Updating existing runtime: {runtime_name} ({runtime_id})")
        response = agentcore_control_client.update_agent_runtime(
            agentRuntimeId=runtime_id,
            description="Harness Knowledge Base retrieve MCP",
            agentRuntimeArtifact={
                "containerConfiguration": {"containerUri": container_uri}
            },
            roleArn=role_arn,
            networkConfiguration={"networkMode": "PUBLIC"},
            protocolConfiguration={"serverProtocol": "MCP"},
            environmentVariables=env_vars,
            platformVersion="V2",
        )
        agent_runtime_arn = response["agentRuntimeArn"]
    else:
        logger.info(f"  Creating runtime: {runtime_name}")
        response = agentcore_control_client.create_agent_runtime(
            agentRuntimeName=runtime_name,
            description="Harness Knowledge Base retrieve MCP",
            agentRuntimeArtifact={
                "containerConfiguration": {"containerUri": container_uri}
            },
            networkConfiguration={"networkMode": "PUBLIC"},
            roleArn=role_arn,
            protocolConfiguration={"serverProtocol": "MCP"},
            environmentVariables=env_vars,
            platformVersion="V2",
        )
        agent_runtime_arn = response["agentRuntimeArn"]
        runtime_id = response.get("agentRuntimeId") or agent_runtime_arn.rsplit(
            "/", 1
        )[-1]

    _wait_agent_runtime_ready(runtime_id)

    mcp_url = knowledge_base_mcp_url(agent_runtime_arn)
    logger.info(f"✓ Knowledge Base MCP Runtime: {agent_runtime_arn}")
    logger.info(f"  MCP URL: {mcp_url}")
    return {
        "agent_runtime_arn": agent_runtime_arn,
        "knowledge_base_mcp_url": mcp_url,
        "ecr_repository": repository,
        "latest_image_tag": image_tag,
        "agent_runtime_role": role_arn,
    }


def deploy_knowledge_base_mcp(
    knowledge_base_id: str,
    sharing_url: str = "",
) -> Dict[str, str]:
    """Build/push image, deploy MCP Runtime, attach it to the project IAM Gateway.

    Harness ``remote_mcp`` does not SigV4-sign AgentCore Runtime URLs (403).
    A shared project Gateway (AWS_IAM) fronts Runtime MCP targets (KB and others).
    """
    role_arn = create_knowledge_base_mcp_role()
    repository, image_tag = push_knowledge_base_mcp_image()
    mcp_info = create_or_update_knowledge_base_mcp_runtime(
        role_arn=role_arn,
        repository=repository,
        image_tag=image_tag,
        knowledge_base_id=knowledge_base_id,
        sharing_url=sharing_url,
    )
    gateway_info = ensure_project_mcp_gateway_with_knowledge_base_target(
        agent_runtime_arn=mcp_info["agent_runtime_arn"],
        mcp_url=mcp_info["knowledge_base_mcp_url"],
    )
    mcp_info.update(gateway_info)
    return mcp_info


def _agentcore_gateway_name() -> str:
    """Shared project Gateway name (alphanumeric + hyphens; API pattern)."""
    return project_name[:48]


def _agentcore_gateway_role_name() -> str:
    role_name = f"role-agentcore-gateway-for-{project_name}-{region}"
    if len(role_name) > 64:
        role_name = f"role-ac-gw-{project_name[:20]}-{region}"[:64]
    return role_name


def create_agentcore_gateway_role() -> tuple[str, bool]:
    """IAM service role for the project AgentCore Gateway (all MCP targets).

    Returns (role_arn, created). created is True only when the role did not
    already exist. A recreated role has a new unique ID, so an existing
    gateway must be updated before it can assume the role again.
    """
    logger.info("[9/25] Creating project AgentCore Gateway IAM role")
    gateway_name = _agentcore_gateway_name()
    role_name = _agentcore_gateway_role_name()

    assume_role_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowAgentCoreGatewayAssume",
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id},
                    "ArnLike": {
                        "aws:SourceArn": (
                            f"arn:aws:bedrock-agentcore:{region}:{account_id}:"
                            f"gateway/{gateway_name}-*"
                        )
                    },
                },
            }
        ],
    }
    role_arn, role_created = create_iam_role(
        role_name,
        assume_role_policy,
        description=f"Service role for AgentCore Gateway ({project_name})",
    )

    # Shared gateway may front multiple Runtime MCP targets in this account/project.
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "InvokeAgentCoreRuntimeMcp",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:InvokeAgentRuntime",
                    "bedrock-agentcore:InvokeAgentRuntimeForUser",
                ],
                "Resource": [
                    f"arn:aws:bedrock-agentcore:{region}:{account_id}:runtime/*",
                ],
            },
            {
                "Sid": "GatewayLogs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogGroups",
                    "logs:DescribeLogStreams",
                ],
                "Resource": [
                    f"arn:aws:logs:{region}:{account_id}:log-group:/aws/bedrock-agentcore/*",
                ],
            },
        ],
    }
    attach_inline_policy(
        role_name,
        f"agentcore-gateway-inline-for-{project_name}"[:128],
        policy,
    )
    logger.info(f"✓ AgentCore Gateway role ready: {role_arn}")
    return role_arn, role_created


def _existing_iam_role_arns(role_arns: List[str]) -> List[str]:
    """Drop role ARNs that do not exist yet. PutResourcePolicy rejects them."""
    existing: List[str] = []
    for role_arn in role_arns:
        role_name = role_arn.rsplit("/", 1)[-1]
        try:
            iam_client.get_role(RoleName=role_name)
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchEntity":
                logger.info(
                    f"  Skipping resource-policy principal; role does not exist yet: {role_name}"
                )
                continue
            raise
        existing.append(role_arn)
    return existing


def put_mcp_runtime_resource_policy(
    agent_runtime_arn: str,
    gateway_role_arn: str,
    harness_role_arn: Optional[str] = None,
) -> None:
    """Allow Gateway (and Harness) to InvokeAgentRuntime on an MCP Runtime."""
    candidates = [gateway_role_arn]
    if harness_role_arn:
        candidates.append(harness_role_arn)
    principals = _existing_iam_role_arns(candidates)
    if not principals:
        logger.warning("  No existing IAM principals; skipping MCP Runtime resource policy")
        return
    # PutResourcePolicy requires Resource to be exactly the target runtime ARN
    # (not "*"); multiple principals are allowed in one statement.
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowInvokeFromGatewayAndHarness",
                "Effect": "Allow",
                "Principal": {
                    "AWS": principals if len(principals) > 1 else principals[0]
                },
                "Action": [
                    "bedrock-agentcore:InvokeAgentRuntime",
                    "bedrock-agentcore:InvokeAgentRuntimeForUser",
                ],
                "Resource": agent_runtime_arn,
            }
        ],
    }
    try:
        agentcore_control_client.put_resource_policy(
            resourceArn=agent_runtime_arn,
            policy=json.dumps(policy),
        )
        logger.info(f"  ✓ Resource policy set on MCP Runtime: {agent_runtime_arn}")
    except ClientError as e:
        logger.warning(f"  Could not put resource policy on MCP Runtime: {e}")


def _wait_gateway_ready(gateway_id: str, timeout_seconds: int = 600) -> Dict:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        gateway = agentcore_control_client.get_gateway(gatewayIdentifier=gateway_id)
        status = gateway.get("status", "")
        if status == "READY":
            return gateway
        if status in ("FAILED", "UPDATE_UNSUCCESSFUL", "DELETE_UNSUCCESSFUL"):
            raise RuntimeError(f"Gateway {gateway_id} terminal status: {status}")
        logger.info(f"  Waiting for gateway {gateway_id}: {status}")
        time.sleep(8)
    raise TimeoutError(f"Timed out waiting for gateway {gateway_id}")


def _wait_gateway_target_ready(
    gateway_id: str, target_id: str, timeout_seconds: int = 600
) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        target = agentcore_control_client.get_gateway_target(
            gatewayIdentifier=gateway_id,
            targetId=target_id,
        )
        status = target.get("status", "")
        if status == "READY":
            logger.info(f"  Gateway target ready: {target_id}")
            return
        if status in (
            "FAILED",
            "UPDATE_UNSUCCESSFUL",
            "CREATE_UNSUCCESSFUL",
            "SYNCHRONIZE_UNSUCCESSFUL",
        ):
            raise RuntimeError(
                f"Gateway target {target_id} terminal status: {status} "
                f"reasons={target.get('statusReasons')}"
            )
        logger.info(f"  Waiting for gateway target {target_id}: {status}")
        time.sleep(8)
    raise TimeoutError(f"Timed out waiting for gateway target {target_id}")


def _find_gateway_target(gateway_id: str, target_name: str) -> Optional[Dict]:
    for target in (
        agentcore_control_client.list_gateway_targets(
            gatewayIdentifier=gateway_id
        ).get("items")
        or []
    ):
        if target.get("name") == target_name:
            return target
    return None


def _delete_gateway_target(gateway_id: str, target_id: str) -> None:
    logger.info(f"  Deleting gateway target {target_id}")
    try:
        agentcore_control_client.delete_gateway_target(
            gatewayIdentifier=gateway_id,
            targetId=target_id,
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        return
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            agentcore_control_client.get_gateway_target(
                gatewayIdentifier=gateway_id,
                targetId=target_id,
            )
            time.sleep(5)
        except ClientError as e:
            if e.response["Error"]["Code"] == "ResourceNotFoundException":
                logger.info(f"  ✓ Deleted gateway target {target_id}")
                return
            raise
    raise TimeoutError(f"Timed out waiting for gateway target delete: {target_id}")


def _ensure_mcp_gateway_target(
    *,
    gateway_id: str,
    target_name: str,
    description: str,
    agent_runtime_arn: str,
    mcp_url: str,
    gateway_role_arn: str,
    result_key: str,
) -> Dict[str, str]:
    """Create/update an MCP Runtime gateway target; recreate if FAILED."""
    harness_role_arn = (
        f"arn:aws:iam::{account_id}:role/role-harness-for-{project_name}-{region}"
    )
    put_mcp_runtime_resource_policy(
        agent_runtime_arn=agent_runtime_arn,
        gateway_role_arn=gateway_role_arn,
        harness_role_arn=harness_role_arn,
    )

    existing = _find_gateway_target(gateway_id, target_name)
    target_id = existing.get("targetId") if existing else None
    if existing and existing.get("status") == "FAILED":
        logger.warning(
            f"  Gateway target '{target_name}' is FAILED; deleting before recreate"
        )
        _delete_gateway_target(gateway_id, target_id)
        target_id = None

    target_configuration = {
        "mcp": {"mcpServer": {"endpoint": mcp_url}}
    }
    credential_provider_configurations = [
        {
            "credentialProviderType": "GATEWAY_IAM_ROLE",
            "credentialProvider": {
                "iamCredentialProvider": {
                    "service": "bedrock-agentcore",
                    "region": region,
                }
            },
        }
    ]

    if not target_id:
        logger.info(f"  Creating gateway target '{target_name}' → {mcp_url}")
        created_target = agentcore_control_client.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name=target_name,
            description=description,
            targetConfiguration=target_configuration,
            credentialProviderConfigurations=credential_provider_configurations,
        )
        target_id = created_target["targetId"]
    else:
        logger.info(f"  Updating gateway target {target_id}")
        agentcore_control_client.update_gateway_target(
            gatewayIdentifier=gateway_id,
            targetId=target_id,
            name=target_name,
            description=description,
            targetConfiguration=target_configuration,
            credentialProviderConfigurations=credential_provider_configurations,
        )

    # Create/Update already syncs tools; Synchronize while CREATING fails.
    _wait_gateway_target_ready(gateway_id, target_id)
    try:
        agentcore_control_client.synchronize_gateway_targets(
            gatewayIdentifier=gateway_id,
            targetIdList=[target_id],
        )
        _wait_gateway_target_ready(gateway_id, target_id)
    except ClientError as e:
        logger.warning(f"  synchronize_gateway_targets: {e}")

    return {result_key: target_id}


def ensure_project_agentcore_gateway() -> Dict[str, str]:
    """Create or reuse the shared project AgentCore Gateway (IAM inbound)."""
    logger.info("[10/25] Ensuring project AgentCore Gateway")
    gateway_name = _agentcore_gateway_name()
    gateway_role_arn, role_created = create_agentcore_gateway_role()

    gateway_id = None
    next_token = None
    while True:
        kwargs = {}
        if next_token:
            kwargs["nextToken"] = next_token
        resp = agentcore_control_client.list_gateways(**kwargs)
        for item in resp.get("items") or []:
            if item.get("name") == gateway_name:
                gateway_id = item["gatewayId"]
                logger.warning(f"  Gateway already exists: {gateway_name} ({gateway_id})")
                break
        if gateway_id:
            break
        next_token = resp.get("nextToken")
        if not next_token:
            break

    if not gateway_id:
        logger.info(f"  Creating gateway: {gateway_name}")
        # New roles are not assumable until IAM propagates.
        time.sleep(12)
        created = agentcore_control_client.create_gateway(
            name=gateway_name,
            description=f"Shared IAM Gateway for {project_name} MCP runtimes",
            roleArn=gateway_role_arn,
            protocolType="MCP",
            authorizerType="AWS_IAM",
            tags={"Project": project_name, "Component": "agentcore-gateway"},
        )
        gateway_id = created["gatewayId"]
        logger.info(f"  ✓ Gateway created: {gateway_id}")
    else:
        # Rebind even when the role ARN is unchanged. Deleting and recreating
        # the role keeps the ARN but changes the role ID, and the gateway
        # keeps assuming the old ID until UpdateGateway.
        if role_created:
            logger.info("  Waiting for recreated gateway role to propagate")
            time.sleep(12)
        logger.info(f"  Rebinding gateway {gateway_id} to {gateway_role_arn}")
        agentcore_control_client.update_gateway(
            gatewayIdentifier=gateway_id,
            name=gateway_name,
            description=f"Shared IAM Gateway for {project_name} MCP runtimes",
            roleArn=gateway_role_arn,
            protocolType="MCP",
            authorizerType="AWS_IAM",
        )
        logger.info(f"  ✓ Gateway rebound to execution role: {gateway_id}")

    gateway = _wait_gateway_ready(gateway_id)
    gateway_arn = gateway.get("gatewayArn") or (
        f"arn:aws:bedrock-agentcore:{region}:{account_id}:gateway/{gateway_id}"
    )
    logger.info(f"✓ Project AgentCore Gateway ready: {gateway_arn}")
    return {
        "agentcore_gateway_arn": gateway_arn,
        "agentcore_gateway_id": gateway_id,
        "agentcore_gateway_role": gateway_role_arn,
    }


def ensure_knowledge_base_gateway_target(
    gateway_id: str,
    agent_runtime_arn: str,
    mcp_url: str,
    gateway_role_arn: str,
) -> Dict[str, str]:
    """Attach Knowledge Base MCP Runtime as a target on the project Gateway."""
    return _ensure_mcp_gateway_target(
        gateway_id=gateway_id,
        target_name="knowledge-base",
        description="AgentCore Runtime MCP (knowledge base retrieve)",
        agent_runtime_arn=agent_runtime_arn,
        mcp_url=mcp_url,
        gateway_role_arn=gateway_role_arn,
        result_key="knowledge_base_mcp_gateway_target_id",
    )


def ensure_project_mcp_gateway_with_knowledge_base_target(
    agent_runtime_arn: str,
    mcp_url: str,
) -> Dict[str, str]:
    """Ensure shared project Gateway exists and KB MCP Runtime is a target."""
    gateway_info = ensure_project_agentcore_gateway()
    target_info = ensure_knowledge_base_gateway_target(
        gateway_id=gateway_info["agentcore_gateway_id"],
        agent_runtime_arn=agent_runtime_arn,
        mcp_url=mcp_url,
        gateway_role_arn=gateway_info["agentcore_gateway_role"],
    )
    gateway_info.update(target_info)
    return gateway_info


def refresh_knowledge_base_mcp_env(
    mcp_info: Dict[str, str],
    knowledge_base_id: str,
    sharing_url: str,
) -> None:
    """Update MCP runtime env after CloudFront / KB ids are finalized."""
    arn = mcp_info.get("agent_runtime_arn") or ""
    if not arn:
        return
    runtime_name = _kb_mcp_repository_name()
    existing = _find_agent_runtime_by_name(runtime_name)
    if not existing:
        logger.warning("  Knowledge Base MCP runtime not found for env refresh")
        return
    role_arn = mcp_info.get("agent_runtime_role") or ""
    repository = mcp_info.get("ecr_repository") or runtime_name
    image_tag = mcp_info.get("latest_image_tag")
    if not image_tag or not role_arn:
        logger.warning("  Skipping MCP env refresh (missing role/image tag)")
        return
    updated = create_or_update_knowledge_base_mcp_runtime(
        role_arn=role_arn,
        repository=repository,
        image_tag=image_tag,
        knowledge_base_id=knowledge_base_id,
        sharing_url=sharing_url,
    )
    mcp_info.update(updated)
    if updated.get("knowledge_base_mcp_url"):
        gateway_info = ensure_project_mcp_gateway_with_knowledge_base_target(
            agent_runtime_arn=updated["agent_runtime_arn"],
            mcp_url=updated["knowledge_base_mcp_url"],
        )
        mcp_info.update(gateway_info)



def _s3_files_provisioner() -> s3_files_vpc.S3FilesVpcProvisioner:
    return s3_files_vpc.S3FilesVpcProvisioner(
        ec2_client=ec2_client,
        s3_client=s3_client,
        s3files_client=s3files_client,
        iam_client=iam_client,
        region=region,
        account_id=account_id,
        project_name=project_name,
        logger=logger,
    )


def create_s3_bucket() -> str:
    """Create S3 bucket with CORS configuration."""
    bucket_name = _bucket_name()
    logger.info(f"[1/25] Creating S3 bucket: {bucket_name}")

    try:
        logger.debug(f"Creating bucket in region: {region}")
        if region == "us-east-1":
            s3_client.create_bucket(Bucket=bucket_name)
        else:
            s3_client.create_bucket(
                Bucket=bucket_name,
                CreateBucketConfiguration={"LocationConstraint": region},
            )
        logger.debug("Bucket created successfully")

        logger.debug("Configuring public access block")
        s3_client.put_public_access_block(
            Bucket=bucket_name,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            },
        )

        logger.debug("Setting CORS configuration")
        cors_configuration = {
            "CORSRules": [
                {
                    "AllowedHeaders": ["*"],
                    "AllowedMethods": ["GET", "POST", "PUT"],
                    "AllowedOrigins": ["*"],
                }
            ]
        }
        s3_client.put_bucket_cors(
            Bucket=bucket_name,
            CORSConfiguration=cors_configuration,
        )

        logger.debug("Configuring versioning (Enabled required for S3 Files)")
        s3_client.put_bucket_versioning(
            Bucket=bucket_name,
            VersioningConfiguration={"Status": "Enabled"},
        )

        logger.debug("Creating docs and artifacts folders")
        for folder in ["docs/", "artifacts/"]:
            try:
                s3_client.put_object(Bucket=bucket_name, Key=folder, Body=b"")
                logger.debug(f"{folder} folder created successfully")
            except ClientError as e:
                logger.warning(f"Failed to create {folder} folder: {e}")

        logger.info(f"✓ S3 bucket created successfully: {bucket_name}")
        return bucket_name

    except ClientError as e:
        if e.response["Error"]["Code"] in ["BucketAlreadyExists", "BucketAlreadyOwnedByYou"]:
            logger.warning(f"S3 bucket already exists (reusing): {bucket_name}")
            # Versioning Enabled is required for S3 Files even on a reused bucket.
            try:
                s3_client.put_bucket_versioning(
                    Bucket=bucket_name,
                    VersioningConfiguration={"Status": "Enabled"},
                )
            except ClientError as ver_error:
                logger.warning(f"Failed to ensure versioning on existing bucket: {ver_error}")
            logger.debug("Creating docs and artifacts folders in existing bucket")
            for folder in ["docs/", "artifacts/"]:
                try:
                    s3_client.put_object(Bucket=bucket_name, Key=folder, Body=b"")
                    logger.debug(f"{folder} folder created successfully")
                except ClientError as folder_error:
                    if folder_error.response["Error"]["Code"] != "NoSuchBucket":
                        logger.warning(
                            f"Failed to create {folder} folder: {folder_error}"
                        )
            return bucket_name
        logger.error(f"Failed to create S3 bucket: {e}")
        raise


def _should_skip_skill_path(rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    skip_dirs = {"__pycache__", ".git", ".DS_Store", "node_modules"}
    if any(p in skip_dirs for p in parts):
        return True
    basename = parts[-1] if parts else ""
    if basename.endswith((".pyc", ".pyo", ".DS_Store")):
        return True
    return False


def _local_skill_names() -> set[str]:
    """Top-level skill folder names under skills/."""
    if not os.path.isdir(SKILLS_DIR):
        return set()
    return {
        name
        for name in os.listdir(SKILLS_DIR)
        if os.path.isdir(os.path.join(SKILLS_DIR, name))
        and not name.startswith(".")
        and name not in {"__pycache__", "node_modules"}
    }


def _prune_removed_skills_from_s3(s3_bucket_name: str) -> int:
    """Delete S3 skill prefixes that no longer exist under local skills/."""
    local_names = _local_skill_names()
    prefix = f"{SKILLS_S3_PREFIX}/"
    removed = 0
    try:
        paginator = s3_client.get_paginator("list_objects_v2")
        remote_names: set[str] = set()
        for page in paginator.paginate(
            Bucket=s3_bucket_name, Prefix=prefix, Delimiter="/"
        ):
            for cp in page.get("CommonPrefixes") or []:
                p = (cp.get("Prefix") or "").rstrip("/")
                name = p.split("/")[-1] if p else ""
                if name:
                    remote_names.add(name)
        orphans = sorted(remote_names - local_names)
        for name in orphans:
            orphan_prefix = f"{prefix}{name}/"
            logger.info(
                f"  pruning removed skill from S3: s3://{s3_bucket_name}/{orphan_prefix}"
            )
            for page in paginator.paginate(Bucket=s3_bucket_name, Prefix=orphan_prefix):
                objs = page.get("Contents") or []
                if not objs:
                    continue
                s3_client.delete_objects(
                    Bucket=s3_bucket_name,
                    Delete={
                        "Objects": [{"Key": o["Key"]} for o in objs],
                        "Quiet": True,
                    },
                )
                removed += len(objs)
    except ClientError as e:
        logger.warning(f"  skill prune skipped: {e}")
        return removed
    if removed:
        logger.info(f"✓ Pruned {removed} stale skill object(s) from S3")
    return removed


def prepare_doc_sharing_skill_config(
    s3_bucket_name: str, sharing_url: str = "", app_url: str = ""
) -> None:
    """Write skills/doc-sharing/config.json for Code Interpreter fallback."""
    skill_dir = os.path.join(SKILLS_DIR, "doc-sharing")
    if not os.path.isdir(skill_dir):
        logger.warning(f"doc-sharing skill dir missing: {skill_dir}")
        return
    url = (sharing_url or "").rstrip("/")
    ui = (app_url or "").rstrip("/")
    if not url or not ui:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not url:
                url = (cfg.get("sharing_url") or "").rstrip("/")
            if not ui:
                ui = (cfg.get("app_url") or "").rstrip("/")
        except Exception:
            pass
    payload = {
        "s3_bucket": s3_bucket_name,
        "sharing_url": url,
        "app_url": ui,
        "region": region,
    }
    dest = os.path.join(skill_dir, "config.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    logger.info(
        f"  doc-sharing config.json ready "
        f"(bucket={s3_bucket_name}, sharing_url={url or '(none)'}, "
        f"app_url={ui or '(none)'})"
    )


DEFAULT_OB_DOCS_URL = "https://vault.my-agentic-ai.click"


def prepare_my_vaults_skill_config(ob_docs_url: str = "") -> None:
    """Write skills/my-vaults/config.json (ob-note API base for Code Interpreter)."""
    skill_dir = os.path.join(SKILLS_DIR, "my-vaults")
    if not os.path.isdir(skill_dir):
        logger.warning(f"my-vaults skill dir missing: {skill_dir}")
        return
    url = (ob_docs_url or "").rstrip("/")
    if not url:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            url = (cfg.get("ob_docs_url") or "").rstrip("/")
        except Exception:
            pass
    if not url:
        url = DEFAULT_OB_DOCS_URL
    payload = {
        "ob_docs_url": url,
        "region": region,
        "project_name": "ob-note",
    }
    dest = os.path.join(skill_dir, "config.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    logger.info(f"  my-vaults config.json ready (ob_docs_url={url})")


def upload_skills_to_s3(s3_bucket_name: str) -> int:
    """Upload skills/ to s3://{bucket}/skills/ (AgentCore S3 skill layout).

    Also deletes remote skill prefixes that are no longer present locally.
    """
    logger.info(f"[2/25] Uploading skills to s3://{s3_bucket_name}/{SKILLS_S3_PREFIX}/")

    if not os.path.isdir(SKILLS_DIR):
        logger.warning(f"Skills directory not found: {SKILLS_DIR}; skipping upload")
        return 0

    prepare_doc_sharing_skill_config(s3_bucket_name)
    prepare_my_vaults_skill_config()

    uploaded = 0
    failed = 0
    for root, dirs, files in os.walk(SKILLS_DIR):
        dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git", "node_modules"}]
        for filename in files:
            local_path = os.path.join(root, filename)
            rel_path = os.path.relpath(local_path, SKILLS_DIR)
            if _should_skip_skill_path(rel_path):
                continue
            s3_key = f"{SKILLS_S3_PREFIX}/{rel_path.replace(os.sep, '/')}"
            content_type, _ = mimetypes.guess_type(local_path)
            upload_kwargs = {}
            if content_type:
                upload_kwargs["ExtraArgs"] = {"ContentType": content_type}
            try:
                s3_client.upload_file(
                    local_path,
                    s3_bucket_name,
                    s3_key,
                    **upload_kwargs,
                )
                uploaded += 1
                logger.debug(f"  uploaded: s3://{s3_bucket_name}/{s3_key}")
            except ClientError as e:
                failed += 1
                logger.error(f"  failed: {rel_path}: {e}")

    if failed:
        raise RuntimeError(
            f"Skills upload incomplete: {uploaded} ok, {failed} failed "
            f"(from {SKILLS_DIR})"
        )

    _prune_removed_skills_from_s3(s3_bucket_name)

    logger.info(
        f"✓ Uploaded {uploaded} skill file(s) to "
        f"s3://{s3_bucket_name}/{SKILLS_S3_PREFIX}/"
    )
    return uploaded


def create_cloudfront_distribution(s3_bucket_name: str) -> Dict[str, str]:
    """Deprecated: S3-only CF removed. Hybrid CF is created in ecs_web.create_ui_cloudfront.

    Kept as a no-op stub so older call sites / docs references fail loudly if misused.
    """
    del s3_bucket_name
    raise RuntimeError(
        "create_cloudfront_distribution (S3-only) is removed. "
        "Use EcsWebDeployer.create_ui_cloudfront for the ALB+S3 hybrid distribution."
    )


def create_harness_execution_role(
    knowledge_base_mcp_runtime_arn: Optional[str] = None,
    agentcore_gateway_arn: Optional[str] = None,
) -> str:
    """Create IAM execution role for Bedrock AgentCore harness."""
    logger.info("[14/25] Creating Harness execution IAM role")
    role_name = f"role-harness-for-{project_name}-{region}"
    if len(role_name) > 64:
        logger.error(
            f"IAM RoleName exceeds 64 characters ({len(role_name)}): {role_name!r}. "
            "Shorten projectName or region in config."
        )
        sys.exit(1)

    # Trust: bedrock-agentcore.amazonaws.com only (no SourceArn).
    # CreateHarness validates AssumeRole against this shape.
    assume_role_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowAgentCoreAssumeHarness",
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }

    role_arn, role_created = create_iam_role(
        role_name,
        assume_role_policy,
        description="Execution role for Bedrock AgentCore harness",
    )

    harness_execution_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "BedrockModelInvocation",
                "Effect": "Allow",
                "Action": [
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream",
                    "bedrock:GetInferenceProfile",
                    "bedrock:GetFoundationModel",
                ],
                "Resource": [
                    "arn:aws:bedrock:*::foundation-model/*",
                    f"arn:aws:bedrock:{region}:{account_id}:inference-profile/*",
                ],
            },
            {
                # Kimi K3 Chat Completions (apiFormat=chat_completions) via
                # bedrock-runtime …/openai/v1
                "Sid": "BedrockRuntimeBearerToken",
                "Effect": "Allow",
                "Action": ["bedrock:CallWithBearerToken"],
                "Resource": ["*"],
            },
            {
                "Sid": "KnowledgeBaseRetrieve",
                "Effect": "Allow",
                "Action": [
                    "bedrock:Retrieve",
                    "bedrock:RetrieveAndGenerate",
                    "bedrock:StartIngestionJob",
                    "bedrock:GetIngestionJob",
                    "bedrock:ListIngestionJobs",
                ],
                "Resource": [
                    f"arn:aws:bedrock:{region}:{account_id}:knowledge-base/*",
                ],
            },
            {
                "Sid": "AgentCoreAccess",
                "Effect": "Allow",
                "Action": ["bedrock-agentcore:*"],
                "Resource": ["*"],
            },
            {
                "Sid": "CloudWatchLogsAgentCore",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogStreams",
                ],
                "Resource": [
                    f"arn:aws:logs:{region}:{account_id}:log-group:/aws/bedrock-agentcore/*",
                ],
            },
            # VPC-mode harness pulls the managed image from AWS ECR
            # (e.g. 796669927364.dkr.ecr.<region>.amazonaws.com/harness-<region>).
            # Without these, InvokeHarness fails with Runtime health check timeout.
            {
                "Sid": "EcrManagedImagePull",
                "Effect": "Allow",
                "Action": [
                    "ecr:BatchGetImage",
                    "ecr:GetDownloadUrlForLayer",
                    "ecr:BatchCheckLayerAvailability",
                ],
                "Resource": [f"arn:aws:ecr:{region}:*:repository/harness-*"],
            },
            {
                "Sid": "EcrManagedImageToken",
                "Effect": "Allow",
                "Action": ["ecr:GetAuthorizationToken"],
                "Resource": ["*"],
            },
            {
                "Sid": "AgentCoreSkillS3ListBucket",
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": [f"arn:aws:s3:::{_bucket_name()}"],
            },
            # s3BucketMount runs with this role. aws:AgentCoreRuntimeSourceSid is the
            # invoking session id, so IAM confines the mount to users/{sid}/.
            {
                "Sid": "SessionMountList",
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": [f"arn:aws:s3:::{_bucket_name()}"],
                "Condition": {
                    "StringLike": {
                        "s3:prefix": [
                            "users/${aws:AgentCoreRuntimeSourceSid}/*",
                            "users/${aws:AgentCoreRuntimeSourceSid}",
                        ]
                    }
                },
            },
            {
                "Sid": "SessionMountObjects",
                "Effect": "Allow",
                "Action": [
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:AbortMultipartUpload",
                    "s3:DeleteObject",
                ],
                "Resource": [
                    f"arn:aws:s3:::{_bucket_name()}/users/"
                    "${aws:AgentCoreRuntimeSourceSid}/*"
                ],
            },
            {
                "Sid": "AgentCoreSkillS3GetObject",
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                # Workspace objects live at the bucket root ({user}/skills, artifacts).
                # Legacy prefixes stay readable until installer copies them to root.
                "Resource": [
                    f"arn:aws:s3:::{_bucket_name()}/skills/*",
                    f"arn:aws:s3:::{_bucket_name()}/*/skills/*",
                    f"arn:aws:s3:::{_bucket_name()}/*/artifacts/*",
                    f"arn:aws:s3:::{_bucket_name()}/agentcore-sessions/*",
                    f"arn:aws:s3:::{_bucket_name()}/artifacts/*",
                    f"arn:aws:s3:::{_bucket_name()}/images/*",
                    f"arn:aws:s3:::{_bucket_name()}/docs/*",
                ],
            },
            {
                "Sid": "DenyHarnessAccessToAppData",
                "Effect": "Deny",
                "Action": [
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:DeleteObject",
                ],
                "Resource": [f"arn:aws:s3:::{_bucket_name()}/app-data/*"],
            },
            # Sharing prefix writes (CloudFront) for doc-sharing skill
            {
                "Sid": "AgentCoreSharingS3PutObject",
                "Effect": "Allow",
                "Action": ["s3:PutObject"],
                "Resource": [
                    f"arn:aws:s3:::{_bucket_name()}/artifacts/*",
                    f"arn:aws:s3:::{_bucket_name()}/images/*",
                    f"arn:aws:s3:::{_bucket_name()}/docs/*",
                ],
            },
            {
                "Sid": "VaultAgentTokenSecret",
                "Effect": "Allow",
                "Action": ["secretsmanager:GetSecretValue"],
                "Resource": [
                    f"arn:aws:secretsmanager:{region}:{account_id}:secret:ob-note/vault-agent-token*",
                    f"arn:aws:secretsmanager:{region}:{account_id}:secret:ob-docs/vault-agent-token*",
                    f"arn:aws:secretsmanager:{region}:{account_id}:secret:{project_name}/vault-agent-token*",
                ],
            },
        ],
    }

    # Harness → Gateway (SigV4) → Knowledge Base MCP Runtime (SigV4).
    # remote_mcp cannot call IAM AgentCore Runtime URLs (403 without SigV4).
    if agentcore_gateway_arn:
        harness_execution_policy["Statement"].append(
            {
                "Sid": "InvokeAgentCoreGateway",
                "Effect": "Allow",
                "Action": ["bedrock-agentcore:InvokeGateway"],
                "Resource": [
                    agentcore_gateway_arn,
                    f"{agentcore_gateway_arn}/*",
                ],
            }
        )
    runtime_arns: List[str] = []
    if knowledge_base_mcp_runtime_arn:
        runtime_arns.extend(
            [
                knowledge_base_mcp_runtime_arn,
                f"{knowledge_base_mcp_runtime_arn}/*",
            ]
        )
    if runtime_arns:
        harness_execution_policy["Statement"].append(
            {
                "Sid": "InvokeProjectMcpRuntimes",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:InvokeAgentRuntime",
                    "bedrock-agentcore:InvokeAgentRuntimeForUser",
                ],
                "Resource": runtime_arns,
            }
        )

    attach_inline_policy(
        role_name,
        f"harness-exec-inline-for-{role_name}",
        harness_execution_policy,
    )
    # CreateHarness validates AssumeRole immediately after a brand-new role.
    if role_created:
        wait_seconds = 20
        logger.info(
            f"  Waiting {wait_seconds}s for IAM role/policy propagation "
            f"before CreateHarness..."
        )
        time.sleep(wait_seconds)
    logger.info(f"✓ Harness execution role ready: {role_arn}")
    return role_arn


USER_PREFERENCE_PROMPT = (
    "You are tasked with analyzing conversations to extract the user's preferences. You'll be analyzing two sets of data:\n"
    "<past_conversation>\n"
    "[Past conversations between the user and system will be placed here for context]\n"
    "</past_conversation>\n"
    "<current_conversation>\n"
    "[The current conversation between the user and system will be placed here]\n"
    "</current_conversation>\n"
    "Your job is to identify and categorize the user's preferences into two main types:\n"
    "- Explicit preferences: Directly stated preferences by the user.\n"
    "- Implicit preferences: Inferred from patterns, repeated inquiries, or contextual clues. Take a close look at user's request for implicit preferences.\n"
    "For explicit preference, extract only preference that the user has explicitly shared. Do not infer user's preference.\n"
    "For implicit preference, it is allowed to infer user's preference, but only the ones with strong signals, such as requesting something multiple times.\n"
    "Use Korean.\n"
)

SUMMARY_PROMPT = (
    "You will be given a text block and a list of summaries you previously generated when available.\n"
    "<task>\n"
    "- When the previously generated is not available, your goal is to summarize the given text block.\n"
    "- When there is existing summary, your goal is to extend summary by taking into account the given text block.\n"
    "- If there are queries/topics specified in the text block, your generated summary need to cover those queries/topics.\n"
    "- If there are instructions in the text block **guiding you how to generate summary**, you MUST follow them.\n"
    "</task>\n"
    "Use Korean.\n"
)

SEMANTIC_PROMPT = (
    "You are a long-term memory extraction agent supporting a lifelong learning system.\n"
    "Your task is to identify and extract meaningful information about the users from a given list of messages.\n"
    "Analyze the conversation and extract structured information about the user according to the schema below.\n"
    "Only include details that are explicitly stated or can be logically inferred from the conversation.\n"
    "- Extract information ONLY from the user messages. You should use assistant messages only as supporting context.\n"
    "- If the conversation contains no relevant or noteworthy information, return an empty list.\n"
    "- Do NOT extract anything from prior conversation history, even if provided. Use it solely for context.\n"
    "- Do NOT incorporate external knowledge.\n"
    "- Avoid duplicate extractions.\n"
    "Use Korean.\n"
)

SEMANTIC_CONSOLIDATION_PROMPT = (
    "You consolidate newly extracted facts with existing long-term semantic memories.\n"
    "- Merge duplicates; keep the most specific and recent facts.\n"
    "- Do not invent facts that were not extracted.\n"
    "- Prefer clear, atomic statements in Korean.\n"
    "Use Korean.\n"
)

MEMORY_EXTRACTION_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"


def _shared_memory_strategies() -> list:
    """UserPreference + Summary + Semantic (one of each kind per memory_id)."""
    return [
        {
            "customMemoryStrategy": {
                "name": "UserPreference",
                "namespaces": ["/users/{actorId}/preferences"],
                "configuration": {
                    "userPreferenceOverride": {
                        "extraction": {
                            "modelId": MEMORY_EXTRACTION_MODEL_ID,
                            "appendToPrompt": USER_PREFERENCE_PROMPT,
                        }
                    }
                },
            }
        },
        {
            "customMemoryStrategy": {
                "name": "Summary",
                "namespaces": ["/users/{actorId}/sessions/{sessionId}"],
                "configuration": {
                    "summaryOverride": {
                        "consolidation": {
                            "modelId": MEMORY_EXTRACTION_MODEL_ID,
                            "appendToPrompt": SUMMARY_PROMPT,
                        }
                    }
                },
            }
        },
        {
            "customMemoryStrategy": {
                "name": "Semantic",
                "namespaces": ["/users/{actorId}/facts"],
                "configuration": {
                    "semanticOverride": {
                        "extraction": {
                            "modelId": MEMORY_EXTRACTION_MODEL_ID,
                            "appendToPrompt": SEMANTIC_PROMPT,
                        },
                        "consolidation": {
                            "modelId": MEMORY_EXTRACTION_MODEL_ID,
                            "appendToPrompt": SEMANTIC_CONSOLIDATION_PROMPT,
                        },
                    }
                },
            }
        },
    ]


def create_agentcore_memory_role() -> str:
    """Create AgentCore Memory IAM role."""
    logger.info("[15/25] Creating AgentCore Memory IAM role")
    role_name = f"role-agentcore-memory-for-{project_name}-{region}"

    # Trust must include aws:SourceAccount / aws:SourceArn; CreateMemory rejects otherwise.
    # https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/long-term-configuring-custom-strategies.html
    assume_role_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "MemoryAssumeRolePolicy",
                "Effect": "Allow",
                "Principal": {
                    "Service": "bedrock-agentcore.amazonaws.com"
                },
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {
                        "aws:SourceAccount": account_id
                    },
                    "ArnLike": {
                        "aws:SourceArn": (
                            f"arn:aws:bedrock-agentcore:{region}:{account_id}:*"
                        )
                    },
                },
            }
        ],
    }

    role_arn, role_created = create_iam_role(role_name, assume_role_policy)

    memory_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": [
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream",
                ],
                "Resource": [
                    "arn:aws:bedrock:*::foundation-model/*",
                    "arn:aws:bedrock:*:*:inference-profile/*",
                ],
                "Condition": {
                    "StringEquals": {
                        "aws:ResourceAccount": account_id
                    }
                },
            }
        ],
    }
    attach_inline_policy(role_name, f"agentcore-memory-policy-for-{project_name}", memory_policy)

    # CreateMemory validates trust immediately after a brand-new role.
    if role_created:
        logger.info("  Waiting for IAM role trust policy to propagate...")
        time.sleep(10)

    return role_arn


def create_agentcore_memory(role_arn: str, user_id: str = "installer") -> str:
    """
    Create AgentCore Memory with shared UserPreference / Summary / Semantic strategies.

    user_id is unused for strategy naming — kept for call-site compatibility.
    User isolation uses {actorId}/{sessionId} namespace templates from CreateEvent.
    """
    logger.info("[16/25] Creating AgentCore Memory")

    memory_client = MemoryClient(region_name=region)
    # CreateMemory name: [a-zA-Z][a-zA-Z0-9_]{0,47} — hyphens not allowed.
    memory_name = harness_name_for_api(project_name)

    memories = memory_client.list_memories()
    for memory in memories:
        if memory.get("id", "").split("-")[0] == memory_name:
            memory_id = memory.get("id")
            logger.info(f"  Memory already exists: {memory_id}")
            return memory_id

    strategies = _shared_memory_strategies()
    result = memory_client.create_memory_and_wait(
        name=memory_name,
        description=f"Memory for {project_name}",
        event_expiry_days=365,
        strategies=strategies,
        memory_execution_role_arn=role_arn,
    )
    memory_id = result.get("id")
    names = [s["customMemoryStrategy"]["name"] for s in strategies]
    logger.info(f"  ✓ Memory created: {memory_id} (strategies={names})")
    return memory_id


def _memory_arn_from_id(memory_id: str) -> str:
    return f"arn:aws:bedrock-agentcore:{region}:{account_id}:memory/{memory_id}"


BASE_SYSTEM_PROMPT = (
    "당신의 이름은 서연이고, 질문에 친근한 방식으로 대답하도록 설계된 대화형 AI입니다.\n"
    "상황에 맞는 구체적인 세부 정보를 충분히 제공합니다.\n"
    "모르는 질문을 받으면 솔직히 모른다고 말합니다.\n"
    "한국어로 답변하세요.\n"
    "\n"
    "InvokeHarness 호출마다 systemPrompt에 actor_id와 ARTIFACTS_DIR이 명시됩니다.\n"
    "- ARTIFACTS_DIR = /mnt/workspace/{actor_id}/artifacts\n"
    "- 모든 산출물은 반드시 해당 ARTIFACTS_DIR 아래에 생성하세요.\n"
    "MCP 도구 retrieve를 호출할 때 "
    "반드시 그 actor_id를 도구 인자로 그대로 사용하세요. "
    "닉네임·표시 이름·추측 값으로 바꾸지 마세요.\n"
    "\n"
    "## Artifact sharing (REQUIRED) — doc-sharing skill\n"
    "- ARTIFACTS_DIR에 PPT/PDF/DOCX/XLSX/PNG/CSV/HTML/MD 등 결과 파일을 생성했다면, "
    "사용자에게 최종 답변하기 **전에** 반드시 **doc-sharing** skill의 "
    "share_artifact.py를 code 인터프리터로 실행하세요.\n"
    "- 로컬 경로(/mnt/workspace/..., ARTIFACTS_DIR)만 안내하는 것은 **금지**입니다. "
    "사용자는 그 경로에 접근할 수 없습니다.\n"
    "- 스크립트가 반환한 공유 URL을 최종 답변에 **반드시** 포함하세요. "
    "URL 없이 '생성 완료'만 말하면 실패입니다.\n"
    "- Markdown(.md) / JSON(.json) / CSV(.csv)은 viewer_url이 있으면 viewer_url을 우선 안내하세요 "
    "(앱 viewer). 그 외 파일은 CloudFront url을 안내하세요.\n"
    "- 파일이 여러 개면 파일마다 share_artifact.py를 각각 실행하세요.\n"
    "- 예: aws s3 sync s3://$S3_BUCKET/skills/doc-sharing/ /tmp/doc-sharing/ 후 "
    "python3 /tmp/doc-sharing/scripts/share_artifact.py "
    "--filepath \"$ARTIFACTS_DIR/파일명\" --actor-id \"<actor_id>\"\n"
    "- MCP share_artifact / artifact-share는 없습니다. skill로만 공유하세요.\n"
    "\n"
    "## Agent Workflow\n"
    "1. 사용자 입력을 받는다\n"
    "2. 문서 작성 등은 필요 시 skill(docx/pptx/doc-sharing 등)을 skills로 로드하고, "
    "검색 등은 MCP 도구(retrieve 등)를 직접 호출한다.\n"
    "3. 코드 실행·파일 생성 시 반드시 ARTIFACTS_DIR(actor별 폴더) 아래에 산출물을 저장한다\n"
    "4. 결과 파일이 있으면 사용자 답변 전에 반드시 doc-sharing skill로 "
    "공유 URL을 만들고 답변에 포함한다 (로컬 경로만 안내 금지; Markdown/JSON/CSV는 viewer_url 우선)\n"
    "5. 공유 URL을 포함한 최종 결과를 사용자에게 전달한다\n"
)


def _paginate_list_harnesses() -> List[Dict]:
    items: List[Dict] = []
    token = None
    while True:
        kw: Dict = {"maxResults": 50}
        if token:
            kw["nextToken"] = token
        resp = agentcore_control_client.list_harnesses(**kw)
        items.extend(resp.get("harnesses") or [])
        token = resp.get("nextToken")
        if not token:
            break
    return items


def find_harness_by_api_name(harness_api_name: str) -> Optional[Dict]:
    for h in _paginate_list_harnesses():
        if h.get("harnessName") == harness_api_name:
            return h
    return None


def ensure_harness_memory_binding(harness_id: str, agent_memory_arn: str) -> None:
    """Align harness memory binding with the ensured AgentCore Memory ARN."""
    h = agentcore_control_client.get_harness(harnessId=harness_id)["harness"]
    memory_cfg = (
        ((h.get("memory") or {}).get("agentCoreMemoryConfiguration") or {})
        if isinstance(h.get("memory"), dict)
        else {}
    )
    current = memory_cfg.get("arn")
    if current == agent_memory_arn:
        return

    logger.info(
        f"Updating harness memory: {current!r} -> {agent_memory_arn!r} "
        f"(harnessId={harness_id})"
    )
    update_harness_safe(
        harness_id,
        memory={
            "optionalValue": {
                "agentCoreMemoryConfiguration": {
                    "arn": agent_memory_arn,
                },
            },
        },
    )


def wait_for_harness_ready(harness_id: str, timeout_seconds: int = 900) -> str:
    """Poll until harness reaches READY; return harness ARN.

    VPC + S3 Files harness create can take ~9+ minutes for the backing
    AgentCore Runtime to become READY, so default wait is 15 minutes.
    """
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        res = agentcore_control_client.get_harness(harnessId=harness_id)
        h = res["harness"]
        status = h["status"]
        if status == "READY":
            harness_arn = h["arn"]
            logger.info(f"✓ Harness ready: {harness_arn}")
            return harness_arn
        if status in (
            "FAILED",
            "CREATE_FAILED",
            "UPDATE_FAILED",
            "DELETING",
            "DELETE_UNSUCCESSFUL",
            "DELETE_FAILED",
        ):
            reason = h.get("failureReason") or h.get("statusReason") or ""
            raise RuntimeError(
                f"Harness {harness_id} entered terminal status: {status}"
                + (f" — {reason}" if reason else "")
            )
        elapsed = int(timeout_seconds - (deadline - time.time()))
        logger.info(
            f"  Waiting for harness ({harness_id}) status: {status} "
            f"({elapsed}s / {timeout_seconds}s)"
        )
        time.sleep(5)
    # Include last-known status in the timeout for easier diagnosis.
    try:
        last = agentcore_control_client.get_harness(harnessId=harness_id)["harness"]
        last_status = last.get("status", "unknown")
        reason = last.get("failureReason") or last.get("statusReason") or ""
    except Exception:
        last_status, reason = "unknown", ""
    raise TimeoutError(
        f"Harness {harness_id} did not reach READY within {timeout_seconds}s "
        f"(last status={last_status}"
        + (f", reason={reason}" if reason else "")
        + ")"
    )


def get_harness_runtime_arn(harness_id: str) -> Optional[str]:
    """Return the managed Harness backing AgentCore Runtime ARN, if present."""
    try:
        h = agentcore_control_client.get_harness(harnessId=harness_id)["harness"]
    except ClientError as e:
        logger.warning(f"  get_harness failed while resolving runtime ARN: {e}")
        return None
    env = (h.get("environment") or {}).get("agentCoreRuntimeEnvironment") or {}
    arn = env.get("agentRuntimeArn")
    if isinstance(arn, str) and ":runtime/" in arn:
        return arn
    return None


def update_harness_safe(harness_id: str, *, timeout_seconds: int = 900, **kwargs) -> None:
    """UpdateHarness only when READY; retry on ConflictException (still UPDATING)."""
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        remaining = max(30, int(deadline - time.time()))
        wait_for_harness_ready(harness_id, timeout_seconds=remaining)
        try:
            agentcore_control_client.update_harness(
                harnessId=harness_id,
                **kwargs,
            )
            return
        except ClientError as e:
            code = (e.response.get("Error") or {}).get("Code", "")
            msg = (e.response.get("Error") or {}).get("Message", "")
            if code != "ConflictException" and "while it is UPDATING" not in msg:
                raise
            logger.warning(
                "  UpdateHarness ConflictException (harness still UPDATING); "
                "waiting and retrying..."
            )
            time.sleep(8)
    raise TimeoutError(
        f"Timed out updating harness {harness_id} within {timeout_seconds}s"
    )

def _s3_bucket_mount_of(rt_env: Dict) -> Dict:
    for cfg in (rt_env or {}).get("filesystemConfigurations") or []:
        mount = cfg.get("s3BucketMount")
        if mount:
            return mount
    return {}


def ensure_harness_environment(
    harness_id: str,
    environment: Dict,
) -> None:
    """Update harness environment when the s3BucketMount / network differs."""
    h = agentcore_control_client.get_harness(harnessId=harness_id)["harness"]
    current_rt = (h.get("environment") or {}).get("agentCoreRuntimeEnvironment") or {}
    desired_rt = (environment or {}).get("agentCoreRuntimeEnvironment") or {}

    current_mode = (current_rt.get("networkConfiguration") or {}).get("networkMode")
    desired_mode = (desired_rt.get("networkConfiguration") or {}).get("networkMode")
    current_mount = _s3_bucket_mount_of(current_rt)
    desired_mount = _s3_bucket_mount_of(desired_rt)

    def _key(m: Dict):
        return (m.get("bucket"), m.get("prefix"), m.get("mountPath"))

    if current_mode == desired_mode and _key(current_mount) == _key(desired_mount):
        logger.info(
            f"  Harness environment already matches "
            f"(networkMode={desired_mode}, s3BucketMount={_key(desired_mount)})"
        )
        return

    logger.info(
        f"  Updating harness environment: networkMode {current_mode!r} -> "
        f"{desired_mode!r}, s3BucketMount {_key(current_mount)} -> {_key(desired_mount)}"
    )
    update_harness_safe(
        harness_id,
        environment=environment,
        environmentVariables=_harness_environment_variables(),
    )


def _harness_environment_variables(
    *,
    s3_bucket_name: str | None = None,
    sharing_url: str | None = None,
    app_url: str | None = None,
    knowledge_base_id: str | None = None,
    data_source_id: str | None = None,
    ob_docs_url: str | None = None,
) -> Dict[str, str]:
    """Env vars for Harness runtime (session storage + doc-sharing + KB + vault)."""
    env: Dict[str, str] = {
        "LOG_LEVEL": "info",
        "SESSION_STORAGE_DIR": s3_files_vpc.SESSION_STORAGE_MOUNT_PATH,
    }
    bucket = s3_bucket_name or _bucket_name()
    if bucket:
        env["S3_BUCKET"] = bucket
    if sharing_url:
        env["SHARING_URL"] = sharing_url.rstrip("/")
    if app_url:
        env["APP_URL"] = app_url.rstrip("/")
    if knowledge_base_id:
        env["KNOWLEDGE_BASE_ID"] = knowledge_base_id
    if data_source_id:
        env["DATA_SOURCE_ID"] = data_source_id
    vault_url = (ob_docs_url or "").rstrip("/")
    if not vault_url:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            vault_url = (cfg.get("ob_docs_url") or "").rstrip("/")
        except Exception:
            pass
    env["OB_DOCS_URL"] = vault_url or DEFAULT_OB_DOCS_URL
    return env


def ensure_harness_sharing_env(
    harness_id: str,
    s3_bucket_name: str,
    sharing_url: str,
    knowledge_base_id: str | None = None,
    data_source_id: str | None = None,
    app_url: str | None = None,
    ob_docs_url: str | None = None,
) -> None:
    """Inject S3_BUCKET / SHARING_URL / APP_URL / OB_DOCS_URL / KB ids for runtime skills."""
    if not harness_id or not s3_bucket_name:
        return
    url = (sharing_url or "").rstrip("/")
    ui = (app_url or "").rstrip("/")
    if not url:
        logger.warning("  SHARING_URL empty; doc-sharing will fall back to console URLs")
    env_vars = _harness_environment_variables(
        s3_bucket_name=s3_bucket_name,
        sharing_url=url or None,
        app_url=ui or None,
        knowledge_base_id=knowledge_base_id,
        data_source_id=data_source_id,
        ob_docs_url=ob_docs_url,
    )
    logger.info(
        f"  Updating harness env for doc-sharing/KB/vault: "
        f"S3_BUCKET={s3_bucket_name}, SHARING_URL={url or '(none)'}, "
        f"APP_URL={ui or '(none)'}, "
        f"OB_DOCS_URL={env_vars.get('OB_DOCS_URL')}, "
        f"KNOWLEDGE_BASE_ID={knowledge_base_id or '(none)'}"
    )
    update_harness_safe(
        harness_id,
        environmentVariables=env_vars,
    )


def ensure_harness_system_prompt(harness_id: str) -> None:
    """Keep CreateHarness systemPrompt in sync on re-install."""
    if not harness_id:
        return
    desired = [{"text": BASE_SYSTEM_PROMPT}]
    h = agentcore_control_client.get_harness(harnessId=harness_id)["harness"]
    current = h.get("systemPrompt") or []
    if current == desired:
        logger.info("  Harness systemPrompt already up to date")
        return
    logger.info(f"  Updating harness systemPrompt (harnessId={harness_id})")
    update_harness_safe(
        harness_id,
        systemPrompt=desired,
    )


# InvokeHarness wall-clock / agent-loop limits (CreateHarness + re-install sync).
HARNESS_MAX_ITERATIONS = 100
HARNESS_TIMEOUT_SECONDS = 1800  # 30 minutes
HARNESS_MAX_TOKENS = 50000


def ensure_harness_execution_limits(harness_id: str) -> None:
    """Keep maxIterations / timeoutSeconds / maxTokens in sync on re-install."""
    if not harness_id:
        return
    h = agentcore_control_client.get_harness(harnessId=harness_id)["harness"]
    current_iters = h.get("maxIterations")
    current_timeout = h.get("timeoutSeconds")
    current_tokens = h.get("maxTokens")
    if (
        current_iters == HARNESS_MAX_ITERATIONS
        and current_timeout == HARNESS_TIMEOUT_SECONDS
        and current_tokens == HARNESS_MAX_TOKENS
    ):
        logger.info(
            "  Harness execution limits already up to date "
            f"(maxIterations={HARNESS_MAX_ITERATIONS}, "
            f"timeoutSeconds={HARNESS_TIMEOUT_SECONDS}, "
            f"maxTokens={HARNESS_MAX_TOKENS})"
        )
        return
    logger.info(
        f"  Updating harness execution limits (harnessId={harness_id}): "
        f"maxIterations {current_iters!r} -> {HARNESS_MAX_ITERATIONS}, "
        f"timeoutSeconds {current_timeout!r} -> {HARNESS_TIMEOUT_SECONDS}, "
        f"maxTokens {current_tokens!r} -> {HARNESS_MAX_TOKENS}"
    )
    update_harness_safe(
        harness_id,
        maxIterations=HARNESS_MAX_ITERATIONS,
        timeoutSeconds=HARNESS_TIMEOUT_SECONDS,
        maxTokens=HARNESS_MAX_TOKENS,
    )


def _default_harness_tools(
    agentcore_gateway_arn: Optional[str] = None,
) -> List[Dict]:
    """Default CreateHarness / UpdateHarness tools list."""
    tools: List[Dict] = [
        {
            "type": "remote_mcp",
            "name": "exa",
            "config": {"remoteMcp": {"url": "https://mcp.exa.ai/mcp"}},
        },
        {
            "type": "remote_mcp",
            "name": "aws_knowledge",
            "config": {
                "remoteMcp": {
                    "url": "https://knowledge-mcp.global.api.aws",
                }
            },
        },
        {
            "type": "agentcore_browser",
            "name": "browser",
            "config": {"agentCoreBrowser": {}},
        },
        {
            "type": "agentcore_code_interpreter",
            "name": "code",
            "config": {"agentCoreCodeInterpreter": {}},
        },
    ]
    if agentcore_gateway_arn:
        tools.append(
            {
                "type": "agentcore_gateway",
                "name": "project_gateway",
                "config": {
                    "agentCoreGateway": {
                        "gatewayArn": agentcore_gateway_arn,
                        "outboundAuth": {"awsIam": {}},
                    }
                },
            }
        )
    return tools


# Legacy InvokeHarness tool name (KB-only era); renamed to project_gateway.
_LEGACY_PROJECT_GATEWAY_TOOL_NAME = "knowledge_base"
_PROJECT_GATEWAY_TOOL_NAME = "project_gateway"


def ensure_harness_tools(
    harness_id: str,
    agentcore_gateway_arn: Optional[str] = None,
) -> None:
    """Ensure project MCP Gateway (and defaults) are present on the harness."""
    desired = _default_harness_tools(agentcore_gateway_arn)
    h = agentcore_control_client.get_harness(harnessId=harness_id)["harness"]
    current = h.get("tools") or []
    current_by_name = {
        t.get("name"): t for t in current if isinstance(t, dict) and t.get("name")
    }
    changed = False
    if (
        _LEGACY_PROJECT_GATEWAY_TOOL_NAME in current_by_name
        and _PROJECT_GATEWAY_TOOL_NAME not in current_by_name
    ):
        changed = True
    for tool in desired:
        name = tool.get("name")
        existing = current_by_name.get(name)
        if not existing:
            changed = True
            break
        if name == _PROJECT_GATEWAY_TOOL_NAME:
            cur_arn = (
                ((existing.get("config") or {}).get("agentCoreGateway") or {}).get(
                    "gatewayArn"
                )
            )
            new_arn = (
                ((tool.get("config") or {}).get("agentCoreGateway") or {}).get(
                    "gatewayArn"
                )
            )
            if cur_arn != new_arn or existing.get("type") != "agentcore_gateway":
                changed = True
                break
    if not changed and agentcore_gateway_arn:
        logger.info("  Harness tools already include agentcore gateway")
        return
    if not agentcore_gateway_arn and not changed:
        return

    logger.info(
        f"  Updating harness tools "
        f"(agentcore gateway={'set' if agentcore_gateway_arn else 'none'})"
    )
    merged_by_name = dict(current_by_name)
    merged_by_name.pop(_LEGACY_PROJECT_GATEWAY_TOOL_NAME, None)
    for tool in desired:
        merged_by_name[tool["name"]] = tool
    update_harness_safe(
        harness_id,
        tools=list(merged_by_name.values()),
    )

def create_or_get_harness(
    execution_role_arn: str,
    agent_memory_arn: str,
    s3_bucket_name: str,
    agentcore_gateway_arn: Optional[str] = None,
) -> Dict[str, str]:
    """Create AgentCore Harness or reuse an existing one by API name."""
    logger.info("[19/25] Creating AgentCore Harness")

    harness_api_name = harness_name_for_api(project_name)
    logger.info(f"  harnessName: {harness_api_name} (from projectName={project_name!r})")

    model_id = DEFAULT_MODEL_ID
    system_prompt = [{"text": BASE_SYSTEM_PROMPT}]
    environment = s3_files_vpc.build_harness_runtime_environment(s3_bucket_name)
    tools = _default_harness_tools(agentcore_gateway_arn)

    existing = find_harness_by_api_name(harness_api_name)
    if existing:
        harness_id = existing["harnessId"]
        try:
            status = agentcore_control_client.get_harness(harnessId=harness_id)[
                "harness"
            ].get("status")
        except ClientError:
            status = None
        if status in ("CREATE_FAILED", "UPDATE_FAILED", "FAILED", "DELETE_FAILED"):
            reason = ""
            try:
                reason = (
                    agentcore_control_client.get_harness(harnessId=harness_id)[
                        "harness"
                    ].get("failureReason")
                    or ""
                )
            except ClientError:
                pass
            logger.warning(
                f"Harness {harness_api_name!r} is {status} "
                f"(harnessId={harness_id}); deleting to recreate."
                + (f" reason={reason!r}" if reason else "")
            )
            try:
                agentcore_control_client.delete_harness(
                    harnessId=harness_id,
                    clientToken=str(uuid.uuid4()),
                )
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                    raise
            # Wait until gone
            deadline = time.time() + 600
            while time.time() < deadline:
                try:
                    agentcore_control_client.get_harness(harnessId=harness_id)
                    time.sleep(5)
                except ClientError as e:
                    if e.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                        break
                    raise
            else:
                raise TimeoutError(f"Timed out deleting failed harness {harness_id}")
            existing = None
        else:
            logger.warning(
                f"Harness {harness_api_name!r} already exists (harnessId={harness_id}); "
                "skipping CreateHarness."
            )

    if not existing:
        try:
            response = agentcore_control_client.create_harness(
                harnessName=harness_api_name,
                executionRoleArn=execution_role_arn,
                model={
                    "bedrockModelConfig": {
                        "modelId": model_id,
                        "maxTokens": get_max_output_tokens(model_id),
                    }
                },
                systemPrompt=system_prompt,
                tools=tools,
                memory={
                    "agentCoreMemoryConfiguration": {
                        "arn": agent_memory_arn,
                    }
                },
                truncation={
                    "strategy": "sliding_window",
                    "config": {"slidingWindow": {"messagesCount": 50}},
                },
                maxIterations=HARNESS_MAX_ITERATIONS,
                maxTokens=HARNESS_MAX_TOKENS,
                timeoutSeconds=HARNESS_TIMEOUT_SECONDS,
                environment=environment,
                environmentVariables=_harness_environment_variables(),
                tags={"Project": project_name, "Env": "dev"},
            )
            harness_id = response["harness"]["harnessId"]
            logger.info(f"  ✓ Harness created: {harness_id}")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConflictException":
                raise
            rerun = find_harness_by_api_name(harness_api_name)
            if not rerun:
                logger.error(
                    "CreateHarness ConflictException but harness not found by name "
                    f"{harness_api_name!r}. Re-run after checking console."
                )
                raise
            harness_id = rerun["harnessId"]
            logger.info(
                f"CreateHarness conflict; using existing harnessId={harness_id} "
                f"({harness_api_name!r})."
            )

    ensure_harness_memory_binding(harness_id, agent_memory_arn)
    ensure_harness_environment(harness_id, environment)
    ensure_harness_system_prompt(harness_id)
    ensure_harness_execution_limits(harness_id)
    ensure_harness_tools(harness_id, agentcore_gateway_arn)
    harness_arn = wait_for_harness_ready(harness_id)
    harness_runtime_arn = get_harness_runtime_arn(harness_id)
    if harness_runtime_arn:
        logger.info(f"  Harness backing Runtime: {harness_runtime_arn}")
    else:
        logger.warning(
            "  Harness has no agentCoreRuntimeEnvironment.agentRuntimeArn; "
            "CPU/Memory dashboard widgets may be empty"
        )

    return {
        "harness_id": harness_id,
        "harness_arn": harness_arn,
        "harness_name": harness_api_name,
        "harness_runtime_arn": harness_runtime_arn or "",
    }


def _find_cognito_user_pool_id(pool_name: str) -> Optional[str]:
    next_token = None
    while True:
        kwargs: Dict = {"MaxResults": 60}
        if next_token:
            kwargs["NextToken"] = next_token
        response = cognito_idp_client.list_user_pools(**kwargs)
        for pool in response.get("UserPools", []):
            if pool.get("Name") == pool_name:
                return pool["Id"]
        next_token = response.get("NextToken")
        if not next_token:
            return None


def _cognito_pool_id_from_config() -> Optional[str]:
    """Return cognito_user_pool_id from application/config.json if present."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = json.load(f)
        pool_id = (config.get("cognito_user_pool_id") or "").strip()
        return pool_id or None
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _cognito_user_pool_exists(user_pool_id: str) -> bool:
    try:
        cognito_idp_client.describe_user_pool(UserPoolId=user_pool_id)
        return True
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("ResourceNotFoundException", "UserPoolNotFoundException"):
            return False
        raise


def _resolve_cognito_user_pool_id(pool_name: Optional[str] = None) -> Optional[str]:
    """Prefer a live config.json pool id, then list User Pools by project name."""
    pool_id = _cognito_pool_id_from_config()
    if pool_id and _cognito_user_pool_exists(pool_id):
        return pool_id
    return _find_cognito_user_pool_id(pool_name or project_name)


def _find_cognito_client_id(user_pool_id: str, client_name: str) -> Optional[str]:
    next_token = None
    while True:
        kwargs: Dict = {"UserPoolId": user_pool_id, "MaxResults": 60}
        if next_token:
            kwargs["NextToken"] = next_token
        response = cognito_idp_client.list_user_pool_clients(**kwargs)
        for client in response.get("UserPoolClients", []):
            if client.get("ClientName") == client_name:
                return client["ClientId"]
        next_token = response.get("NextToken")
        if not next_token:
            return None


def _cognito_password_valid(password: str) -> Optional[str]:
    """Return an error message if password does not meet Cognito policy, else None."""
    if len(password) < 8:
        return "Password must be at least 8 characters"
    if not any(c.isupper() for c in password):
        return "Password must include at least one uppercase letter"
    if not any(c.islower() for c in password):
        return "Password must include at least one lowercase letter"
    if not any(c.isdigit() for c in password):
        return "Password must include at least one number"
    return None


def prompt_cognito_admin_password() -> str:
    """Prompt the operator for the Cognito admin password (confirmed twice).

    Password is read with getpass so it is not echoed to the terminal.
    Non-interactive runs are rejected — do not pass a default/hardcoded password.
    """
    if not sys.stdin.isatty():
        raise RuntimeError(
            "Cognito admin password must be entered interactively. "
            "Run `python installer.py` in a terminal and type the password when prompted."
        )
    logger.info("")
    logger.info("Cognito admin user registration")
    logger.info(f"  Username: {COGNITO_ADMIN_USERNAME}")
    logger.info(
        "  Password policy: min 8 chars, uppercase, lowercase, number "
        "(symbols optional)"
    )
    while True:
        password = getpass.getpass(
            f"Enter password for Cognito admin '{COGNITO_ADMIN_USERNAME}': "
        )
        error = _cognito_password_valid(password)
        if error:
            logger.warning(f"  {error}. Try again.")
            continue
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            logger.warning("  Passwords do not match. Try again.")
            continue
        return password


def _cognito_admin_exists(user_pool_id: str, username: str) -> bool:
    try:
        cognito_idp_client.admin_get_user(UserPoolId=user_pool_id, Username=username)
        return True
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("UserNotFoundException", "ResourceNotFoundException"):
            return False
        raise


def _create_cognito_admin_user(user_pool_id: str, username: str, password: str) -> None:
    cognito_idp_client.admin_create_user(
        UserPoolId=user_pool_id,
        Username=username,
        TemporaryPassword=password,
        MessageAction="SUPPRESS",
    )
    cognito_idp_client.admin_set_user_password(
        UserPoolId=user_pool_id,
        Username=username,
        Password=password,
        Permanent=True,
    )


def create_cognito_user_pool(
    admin_password: Optional[str] = None,
) -> Dict[str, str]:
    """Create Cognito User Pool (named project_name), app client, and admin user.

    When the admin user does not yet exist, ``admin_password`` must be provided
    (prompted interactively at install start) — never auto-generated.
    """
    logger.info("Creating Cognito User Pool for Web UI authentication")
    pool_name = project_name
    user_pool_id = _resolve_cognito_user_pool_id(pool_name)

    if user_pool_id:
        logger.info(f"  ✓ Reusing Cognito User Pool: {user_pool_id} (name={pool_name})")
    else:
        response = cognito_idp_client.create_user_pool(
            PoolName=pool_name,
            Policies={
                "PasswordPolicy": {
                    "MinimumLength": 8,
                    "RequireUppercase": True,
                    "RequireLowercase": True,
                    "RequireNumbers": True,
                    "RequireSymbols": False,
                }
            },
            MfaConfiguration="OFF",
            AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
            Schema=[
                {
                    "Name": "email",
                    "AttributeDataType": "String",
                    "Mutable": True,
                    "Required": False,
                }
            ],
        )
        user_pool_id = response["UserPool"]["Id"]
        logger.info(f"  ✓ Cognito User Pool created: {user_pool_id} (name={pool_name})")

    client_id = _find_cognito_client_id(user_pool_id, COGNITO_CLIENT_NAME)
    if client_id:
        logger.info(f"  ✓ Reusing Cognito App Client: {client_id}")
    else:
        client_response = cognito_idp_client.create_user_pool_client(
            UserPoolId=user_pool_id,
            ClientName=COGNITO_CLIENT_NAME,
            GenerateSecret=False,
            ExplicitAuthFlows=[
                "ALLOW_USER_PASSWORD_AUTH",
                "ALLOW_REFRESH_TOKEN_AUTH",
                "ALLOW_USER_SRP_AUTH",
            ],
            PreventUserExistenceErrors="ENABLED",
        )
        client_id = client_response["UserPoolClient"]["ClientId"]
        logger.info(f"  ✓ Cognito App Client created: {client_id}")

    if _cognito_admin_exists(user_pool_id, COGNITO_ADMIN_USERNAME):
        logger.info(
            f"  ✓ Cognito admin user already exists: {COGNITO_ADMIN_USERNAME}"
        )
    else:
        password = admin_password or prompt_cognito_admin_password()
        _create_cognito_admin_user(user_pool_id, COGNITO_ADMIN_USERNAME, password)
        logger.info(f"  ✓ Cognito admin user created: {COGNITO_ADMIN_USERNAME}")

    cognito_info = {
        "cognito_user_pool_id": user_pool_id,
        "cognito_user_pool_name": pool_name,
        "cognito_client_id": client_id,
        "cognito_client_name": COGNITO_CLIENT_NAME,
        "cognito_admin_username": COGNITO_ADMIN_USERNAME,
        "cognito_region": region,
    }
    if write_config(CONFIG_PATH, cognito_info):
        logger.info("  ✓ Saved Cognito settings to application/config.json")
    return cognito_info


def ensure_vault_agent_token(*, sync_from_ob_note: bool = True) -> Optional[str]:
    """Ensure ``{project}/vault-agent-token`` matches ob-note for my-vaults.

    AgentCore harness reads this (or ``ob-note/vault-agent-token``) via GetSecretValue.
    Values must be identical to the token ob-note uses for VaultAgent HMAC verify.
    Returns the secret ARN when a value is stored, else None.
    """
    secret_name = VAULT_AGENT_TOKEN_SECRET_NAME
    source_value = ""
    if sync_from_ob_note:
        for source_id in (
            OB_NOTE_VAULT_AGENT_TOKEN_SECRET,
            "ob-docs/vault-agent-token",
        ):
            try:
                resp = secretsmanager_client.get_secret_value(SecretId=source_id)
                source_value = (resp.get("SecretString") or "").strip()
                if source_value:
                    logger.info(f"  ✓ Loaded vault-agent-token source: {source_id}")
                    break
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code != "ResourceNotFoundException":
                    logger.warning(f"  Could not read {source_id}: {e}")
                else:
                    logger.debug(f"  Source secret missing: {source_id}")

    try:
        existing = secretsmanager_client.get_secret_value(SecretId=secret_name)
        current = (existing.get("SecretString") or "").strip()
        if source_value and source_value != current:
            secretsmanager_client.put_secret_value(
                SecretId=secret_name,
                SecretString=source_value,
            )
            logger.info(f"  ✓ Synced vault-agent-token from ob-note → {secret_name}")
        elif current:
            logger.info(f"  ✓ Reusing vault-agent-token: {secret_name}")
        elif source_value:
            secretsmanager_client.put_secret_value(
                SecretId=secret_name,
                SecretString=source_value,
            )
            logger.info(f"  ✓ Wrote vault-agent-token: {secret_name}")
        else:
            logger.warning(
                f"  vault-agent-token empty and no ob-note source — "
                f"my-vaults auth will fail until {OB_NOTE_VAULT_AGENT_TOKEN_SECRET} exists"
            )
            return None
        return secretsmanager_client.describe_secret(SecretId=secret_name)["ARN"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise

    value = source_value or secrets.token_urlsafe(32)
    if not source_value:
        logger.warning(
            f"  Creating {secret_name} with a new random value "
            f"(ob-note source missing — sync later for my-vaults to work)"
        )
    try:
        resp = secretsmanager_client.create_secret(
            Name=secret_name,
            Description=(
                f"HMAC token for harness my-vaults → ob-note "
                f"(mirror of {OB_NOTE_VAULT_AGENT_TOKEN_SECRET})"
            ),
            SecretString=value,
            Tags=[
                {"Key": "Name", "Value": secret_name},
                {"Key": "Project", "Value": project_name},
            ],
        )
        logger.info(f"  ✓ Created vault-agent-token secret: {secret_name}")
        return resp["ARN"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceExistsException":
            if source_value:
                secretsmanager_client.put_secret_value(
                    SecretId=secret_name,
                    SecretString=source_value,
                )
            return secretsmanager_client.describe_secret(SecretId=secret_name)["ARN"]
        raise


def get_or_create_session_signing_key(*, rotate: bool = False) -> str:
    """Ensure HMAC key for Web UI session cookies exists in Secrets Manager."""
    secret_name = SESSION_SIGNING_KEY_SECRET_NAME

    try:
        existing = secretsmanager_client.get_secret_value(SecretId=secret_name)
        current = (existing.get("SecretString") or "").strip()
        if current and not rotate:
            logger.info(
                f"  ✓ Reusing session signing key from Secrets Manager: {secret_name}"
            )
            return current
        new_value = secrets.token_urlsafe(32)
        secretsmanager_client.put_secret_value(
            SecretId=secret_name,
            SecretString=new_value,
        )
        logger.info(f"  ✓ Rotated session signing key in Secrets Manager: {secret_name}")
        return new_value
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise

    new_value = secrets.token_urlsafe(32)
    try:
        secretsmanager_client.create_secret(
            Name=secret_name,
            Description=f"HMAC signing key for {project_name} Web UI session cookies",
            SecretString=new_value,
            Tags=[
                {"Key": "Name", "Value": secret_name},
                {"Key": "Project", "Value": project_name},
            ],
        )
        logger.info(f"  ✓ Created session signing key secret: {secret_name}")
        return new_value
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceExistsException":
            if rotate:
                new_value = secrets.token_urlsafe(32)
                secretsmanager_client.put_secret_value(
                    SecretId=secret_name,
                    SecretString=new_value,
                )
                logger.info(
                    f"  ✓ Rotated session signing key in Secrets Manager: {secret_name}"
                )
                return new_value
            response = secretsmanager_client.get_secret_value(SecretId=secret_name)
            return response["SecretString"]
        raise


def write_config(config_path: str, config_data: Dict, *, merge_existing: bool = True) -> bool:
    """Write config JSON, optionally merging with existing contents."""
    existing: Dict = {}
    if merge_existing:
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"Could not read existing {config_path}: {e}")

    existing.update(config_data)
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)
        return True
    except Exception as e:
        logger.warning(f"Could not write {config_path}: {e}")
        return False


def update_config(key: str, value) -> bool:
    """Merge a single key into application/config.json."""
    return write_config(CONFIG_PATH, {key: value})


# ============================================================================
# Bedrock Guardrail
# ============================================================================


def guardrail_name_for_project(name: str) -> str:
    """Return Bedrock Guardrail name for the project."""
    safe_name = name.replace("_", "-").lower()
    return f"guardrail-for-{safe_name}"



def _guardrail_profile_for_region(region: str) -> str:
    """Return the Bedrock Guardrail cross-Region profile id for a source region."""
    if region.startswith("us-gov-"):
        return "us-gov.guardrail.v1:0"
    if region.startswith("us-"):
        return "us.guardrail.v1:0"
    if region == "eu-west-2":
        return "uk.guardrail.v1:0"
    if region.startswith("eu-") or region == "il-central-1":
        return "eu.guardrail.v1:0"
    if region.startswith("ca-"):
        return "ca.guardrail.v1:0"
    if region == "ap-southeast-2":
        # AU profile is also valid; APAC profile covers ap-southeast-2 as well.
        return "apac.guardrail.v1:0"
    if (
        region.startswith("ap-")
        or region.startswith("me-")
        or region.startswith("af-")
    ):
        return "apac.guardrail.v1:0"
    # Fallback: US profile is the most widely available.
    return "us.guardrail.v1:0"


def _bedrock_guardrail_content_policy() -> dict:
    """Content filters (STANDARD tier): sexual content + prompt attacks."""
    return {
        "filtersConfig": [
            {
                "type": "SEXUAL",
                "inputStrength": "HIGH",
                "outputStrength": "HIGH",
                "inputAction": "BLOCK",
                "outputAction": "BLOCK",
                "inputModalities": ["TEXT"],
                "outputModalities": ["TEXT"],
            },
            {
                "type": "PROMPT_ATTACK",
                "inputStrength": "HIGH",
                "outputStrength": "NONE",
                "inputAction": "BLOCK",
                "outputAction": "NONE",
                "inputModalities": ["TEXT"],
            },
        ],
        "tierConfig": {"tierName": "STANDARD"},
    }


def _find_guardrail_by_name(bedrock_client, name: str) -> Optional[dict]:
    """Return guardrail summary matching name, or None."""
    next_token = None
    while True:
        kwargs: Dict = {"maxResults": 100}
        if next_token:
            kwargs["nextToken"] = next_token
        response = bedrock_client.list_guardrails(**kwargs)
        for guardrail in response.get("guardrails", []):
            if guardrail.get("name") == name:
                return guardrail
        next_token = response.get("nextToken")
        if not next_token:
            break
    return None


def create_bedrock_guardrail() -> Dict[str, str]:
    """Create or update Amazon Bedrock Guardrail for input/output safety."""
    logger.info("Creating/updating Amazon Bedrock Guardrail")
    name = guardrail_name_for_project(project_name)
    description = (
        f"Content safety guardrail for {project_name}: "
        "blocks sexual content and prompt attacks."
    )
    blocked_input_message = (
        "요청이 안전 정책에 의해 차단되었습니다. "
        "성적 표현 또는 프롬프트 공격이 감지되었습니다."
    )
    blocked_output_message = "응답이 안전 정책에 의해 차단되었습니다."
    content_policy = _bedrock_guardrail_content_policy()
    profile_id = _guardrail_profile_for_region(region)
    cross_region_config = {"guardrailProfileIdentifier": profile_id}

    bedrock_client = boto3.client("bedrock", region_name=region)
    existing = _find_guardrail_by_name(bedrock_client, name)

    if existing:
        guardrail_id = existing["id"]
        logger.info(f"  Existing guardrail found: {name} ({guardrail_id})")
        response = bedrock_client.update_guardrail(
            guardrailIdentifier=guardrail_id,
            name=name,
            description=description,
            contentPolicyConfig=content_policy,
            crossRegionConfig=cross_region_config,
            blockedInputMessaging=blocked_input_message,
            blockedOutputsMessaging=blocked_output_message,
        )
        logger.info(
            f"  ✓ Guardrail updated: version {response.get('version', 'DRAFT')}"
        )
    else:
        logger.info(f"  Creating guardrail: {name}")
        response = bedrock_client.create_guardrail(
            name=name,
            description=description,
            contentPolicyConfig=content_policy,
            crossRegionConfig=cross_region_config,
            blockedInputMessaging=blocked_input_message,
            blockedOutputsMessaging=blocked_output_message,
        )
        guardrail_id = response["guardrailId"]
        logger.info(f"  ✓ Guardrail created: {guardrail_id}")

    guardrail_arn = response.get("guardrailArn") or existing.get("arn", "")
    guardrail_version = "DRAFT"
    info = {
        "guardrail_id": guardrail_id,
        "guardrail_version": guardrail_version,
        "guardrail_arn": guardrail_arn,
        "guardrail_name": name,
        "guardrail_tier": "STANDARD",
        "guardrail_profile": profile_id,
    }
    write_config(CONFIG_PATH, info)
    logger.info(f"  - guardrail_id: {guardrail_id}")
    logger.info(f"  - guardrail_version: {guardrail_version}")
    logger.info(f"  - guardrail_name: {name}")
    logger.info("  - guardrail_tier: STANDARD")
    logger.info(f"  - guardrail_profile: {profile_id}")
    logger.info("  - filters: SEXUAL (HIGH), PROMPT_ATTACK (HIGH)")
    return info


def setup_agentcore_observability() -> Dict:
    """Enable CloudWatch Transaction Search for Harness GenAI Observability."""
    logger.info("Configuring AgentCore Observability (Transaction Search)")
    try:
        from observability import setup_agentcore_observability as configure_obs

        result = configure_obs(region, account_id)
        if result.get("warning"):
            logger.warning(f"  Observability pending: {result['warning']}")
        else:
            logger.info("  ✓ AgentCore Observability configured")
        return result
    except Exception as e:
        logger.warning(f"  AgentCore Observability setup failed (continuing): {e}")
        return {"status": "error", "error": str(e)}


def setup_agentcore_evaluations(harness_runtime_arn: Optional[str]) -> Dict:
    """Create evaluation IAM role and online evaluation config for Managed Harness."""
    logger.info("Configuring AgentCore Evaluations (online evaluation)")
    try:
        from evaluation import setup_agentcore_evaluation

        result = setup_agentcore_evaluation(
            harness_runtime_arn,
            region,
            account_id,
            project_name,
        )
        role_arn = result.get("evaluation_execution_role_arn")
        config_name = result.get("online_evaluation_config_name")
        if role_arn:
            update_config("evaluation_execution_role_arn", role_arn)
        if config_name:
            update_config("online_evaluation_config_name", config_name)
        config_id = result.get("online_evaluation_config_id")
        if config_id:
            update_config("online_evaluation_config_id", config_id)
        if result.get("service_name"):
            update_config("evaluation_service_name", result["service_name"])
        if result.get("log_group"):
            update_config("evaluation_log_group", result["log_group"])
        if result.get("session_timeout_minutes") is not None:
            update_config(
                "evaluation_session_timeout_minutes",
                result["session_timeout_minutes"],
            )

        warning = result.get("warning")
        if warning:
            logger.warning(f"  Evaluations skipped: {warning}")
        elif result.get("status") != "skipped":
            logger.info("  ✓ AgentCore Evaluations configured")
        return result
    except Exception as e:
        logger.warning(f"  AgentCore Evaluations setup failed (continuing): {e}")
        return {"status": "error", "error": str(e)}


def create_monitoring_dashboard(
    harness_arn: Optional[str],
    *,
    harness_runtime_arn: Optional[str] = None,
) -> Dict[str, str]:
    """Create or update CloudWatch dashboards for Harness monitoring."""
    logger.info("Creating CloudWatch monitoring dashboard")
    info: Dict[str, str] = {}
    try:
        from application.cloudwatch_metrics import (
            create_bedrock_usage_dashboard,
            create_cloudwatch_dashboard,
        )

        bedrock_dashboard = create_bedrock_usage_dashboard(region)
        if bedrock_dashboard:
            info["bedrock_usage_dashboard_name"] = bedrock_dashboard
            update_config("bedrock_usage_dashboard_name", bedrock_dashboard)

        if harness_arn or harness_runtime_arn:
            dashboard = create_cloudwatch_dashboard(
                project_name,
                harness_arn or harness_runtime_arn or "",
                region,
                runtime_arn=harness_runtime_arn,
            )
            if dashboard:
                info["cloudwatch_dashboard_name"] = dashboard
                update_config("cloudwatch_dashboard_name", dashboard)
                logger.info(
                    f"  https://{region}.console.aws.amazon.com/cloudwatch/home"
                    f"?region={region}#dashboards/dashboard/{dashboard}"
                )
        else:
            logger.warning("  Harness ARN missing; skipped project monitoring dashboard")
        return info
    except Exception as e:
        logger.warning(f"  CloudWatch dashboard creation failed (continuing): {e}")
        return info


def build_config_from_deployment_state(
    execution_role_arn: Optional[str] = None,
    agentcore_memory_role_arn: Optional[str] = None,
    memory_id: Optional[str] = None,
    agent_memory_arn: Optional[str] = None,
    harness_info: Optional[Dict[str, str]] = None,
    s3_bucket_name: Optional[str] = None,
    cloudfront_info: Optional[Dict[str, str]] = None,
    ui_cloudfront_info: Optional[Dict[str, str]] = None,
    s3_files_app_data_info: Optional[Dict[str, object]] = None,
    vpc_info: Optional[Dict[str, object]] = None,
    ecs_info: Optional[Dict[str, str]] = None,
    image_uri: Optional[str] = None,
    image_build_tag: Optional[str] = None,
    knowledge_base_id: Optional[str] = None,
    data_source_id: Optional[str] = None,
    knowledge_base_role_arn: Optional[str] = None,
    s3_vectors_info: Optional[Dict[str, str]] = None,
    knowledge_base_mcp_info: Optional[Dict[str, str]] = None,
    cognito_info: Optional[Dict[str, str]] = None,
) -> Dict:
    config_data: Dict = {
        "projectName": project_name,
        "accountId": account_id,
        "region": region,
    }
    if execution_role_arn:
        config_data["executionRoleArn"] = execution_role_arn
    if agentcore_memory_role_arn:
        config_data["agentcore_memory_role"] = agentcore_memory_role_arn
    if memory_id:
        config_data["memory_id"] = memory_id
    if agent_memory_arn:
        config_data["agent_memory_arn"] = agent_memory_arn
    if harness_info:
        if harness_info.get("harness_id"):
            config_data["harnessId"] = harness_info["harness_id"]
        if harness_info.get("harness_arn"):
            config_data["HARNESS_ARN"] = harness_info["harness_arn"]
        if harness_info.get("harness_runtime_arn"):
            config_data["harness_runtime_arn"] = harness_info["harness_runtime_arn"]
    if s3_bucket_name:
        config_data["s3_bucket"] = s3_bucket_name
        config_data["s3_arn"] = f"arn:aws:s3:::{s3_bucket_name}"
    if cloudfront_info:
        config_data["sharing_url"] = f"https://{cloudfront_info.get('domain', '')}"
    if ui_cloudfront_info:
        # Hybrid CF: app_url and sharing_url share the same distribution domain.
        domain = ui_cloudfront_info.get("domain", "")
        config_data["app_url"] = f"https://{domain}"
        config_data["sharing_url"] = f"https://{domain}"
        config_data["ui_cloudfront_domain"] = domain
        config_data["ui_cloudfront_id"] = ui_cloudfront_info.get("id", "")
        if ui_cloudfront_info.get("key_pair_id"):
            config_data["cloudfront_key_pair_id"] = ui_cloudfront_info["key_pair_id"]
        if ui_cloudfront_info.get("key_group_id"):
            config_data["cloudfront_key_group_id"] = ui_cloudfront_info["key_group_id"]
    if vpc_info:
        config_data["vpc_id"] = vpc_info.get("vpc_id", "")
    # Harness workspace is an s3BucketMount now; drop stale S3 Files / VPC keys.
    for stale_key in (
        "s3_files_file_system_id",
        "s3_files_access_point_arn",
        "s3_files_mount_path",
        "agent_runtime_vpc_subnets",
        "agent_runtime_security_groups",
    ):
        config_data.pop(stale_key, None)
    if s3_files_app_data_info:
        config_data["s3_files_app_data_file_system_id"] = s3_files_app_data_info.get(
            "file_system_id", ""
        )
        config_data["s3_files_app_data_access_point_arn"] = s3_files_app_data_info.get(
            "access_point_arn", ""
        )
        config_data["s3_files_app_data_mount_path"] = s3_files_app_data_info.get(
            "mount_path", s3_files_vpc.APP_DATA_MOUNT_PATH
        )
    if ecs_info:
        config_data["ecs_cluster_arn"] = ecs_info.get("cluster_arn", "")
        config_data["ecs_service_name"] = ecs_info.get("service_name", "")
        config_data["ecs_task_definition_arn"] = ecs_info.get(
            "task_definition_arn", ""
        )
    if image_uri:
        config_data["ecr_image_uri"] = image_uri
    if image_build_tag:
        config_data["latest_image_tag"] = image_build_tag
        config_data["build_number"] = image_build_tag
    if knowledge_base_id:
        config_data["knowledge_base_id"] = knowledge_base_id
    if data_source_id:
        config_data["data_source_id"] = data_source_id
    if knowledge_base_role_arn:
        config_data["knowledge_base_role"] = knowledge_base_role_arn
    if s3_vectors_info:
        config_data["vector_bucket_name"] = s3_vectors_info.get("vectorBucketName", "")
        config_data["vector_bucket_arn"] = s3_vectors_info.get("vectorBucketArn", "")
        config_data["vector_index_name"] = s3_vectors_info.get("indexName", "")
        config_data["vector_index_arn"] = s3_vectors_info.get("indexArn", "")
    if knowledge_base_mcp_info:
        if knowledge_base_mcp_info.get("agent_runtime_arn"):
            config_data["knowledge_base_mcp_runtime_arn"] = knowledge_base_mcp_info[
                "agent_runtime_arn"
            ]
        if knowledge_base_mcp_info.get("knowledge_base_mcp_url"):
            config_data["knowledge_base_mcp_url"] = knowledge_base_mcp_info[
                "knowledge_base_mcp_url"
            ]
        if knowledge_base_mcp_info.get("agentcore_gateway_arn"):
            config_data["agentcore_gateway_arn"] = knowledge_base_mcp_info[
                "agentcore_gateway_arn"
            ]
        if knowledge_base_mcp_info.get("agentcore_gateway_id"):
            config_data["agentcore_gateway_id"] = knowledge_base_mcp_info[
                "agentcore_gateway_id"
            ]
        if knowledge_base_mcp_info.get("agentcore_gateway_role"):
            config_data["agentcore_gateway_role"] = knowledge_base_mcp_info[
                "agentcore_gateway_role"
            ]
        if knowledge_base_mcp_info.get("knowledge_base_mcp_gateway_target_id"):
            config_data["knowledge_base_mcp_gateway_target_id"] = (
                knowledge_base_mcp_info["knowledge_base_mcp_gateway_target_id"]
            )
        if knowledge_base_mcp_info.get("agent_runtime_role"):
            config_data["knowledge_base_mcp_role"] = knowledge_base_mcp_info[
                "agent_runtime_role"
            ]
        if knowledge_base_mcp_info.get("ecr_repository"):
            config_data["knowledge_base_mcp_ecr_repository"] = knowledge_base_mcp_info[
                "ecr_repository"
            ]
        if knowledge_base_mcp_info.get("latest_image_tag"):
            config_data["knowledge_base_mcp_image_tag"] = knowledge_base_mcp_info[
                "latest_image_tag"
            ]
    if cognito_info:
        config_data["cognito_user_pool_id"] = cognito_info.get(
            "cognito_user_pool_id", ""
        )
        config_data["cognito_user_pool_name"] = cognito_info.get(
            "cognito_user_pool_name", ""
        )
        config_data["cognito_client_id"] = cognito_info.get("cognito_client_id", "")
        config_data["cognito_client_name"] = cognito_info.get("cognito_client_name", "")
        config_data["cognito_admin_username"] = cognito_info.get(
            "cognito_admin_username", ""
        )
        config_data["cognito_region"] = cognito_info.get("cognito_region", region)
    return config_data


def create_task_store_tables() -> dict:
    """DynamoDB tables for Web UI tasks / messages (replaces per-user SQLite)."""
    specs = [
        {
            "TableName": TASKS_TABLE_NAME,
            "AttributeDefinitions": [
                {"AttributeName": "user_id", "AttributeType": "S"},
                {"AttributeName": "task_id", "AttributeType": "S"},
            ],
            "KeySchema": [
                {"AttributeName": "user_id", "KeyType": "HASH"},
                {"AttributeName": "task_id", "KeyType": "RANGE"},
            ],
        },
        {
            "TableName": MESSAGES_TABLE_NAME,
            "AttributeDefinitions": [
                {"AttributeName": "task_id", "AttributeType": "S"},
                {"AttributeName": "message_id", "AttributeType": "S"},
                {"AttributeName": "created_at", "AttributeType": "S"},
            ],
            "KeySchema": [
                {"AttributeName": "task_id", "KeyType": "HASH"},
                {"AttributeName": "message_id", "KeyType": "RANGE"},
            ],
            "LocalSecondaryIndexes": [
                {
                    "IndexName": "task_id-created_at-index",
                    "KeySchema": [
                        {"AttributeName": "task_id", "KeyType": "HASH"},
                        {"AttributeName": "created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        },
    ]
    for spec in specs:
        name = spec["TableName"]
        logger.info(f"[task-store] Creating DynamoDB table: {name}")
        try:
            dynamodb_client.create_table(
                **spec,
                BillingMode="PAY_PER_REQUEST",
                Tags=[
                    {"Key": "Name", "Value": name},
                    {"Key": "Project", "Value": project_name},
                ],
            )
            dynamodb_client.get_waiter("table_exists").wait(TableName=name)
            logger.info(f"  ✓ Created DynamoDB table: {name}")
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceInUseException":
                raise
            logger.warning(f"  DynamoDB table already exists: {name}")
    return {
        "tasks_table": TASKS_TABLE_NAME,
        "messages_table": MESSAGES_TABLE_NAME,
    }


def attach_ecs_task_store_policy(task_role_name: str) -> None:
    """Allow the ECS Web task to read/write the task-store tables."""
    resources = []
    for name in TASK_STORE_TABLE_NAMES:
        resources.append(f"arn:aws:dynamodb:{region}:{account_id}:table/{name}")
        resources.append(f"arn:aws:dynamodb:{region}:{account_id}:table/{name}/index/*")
    attach_inline_policy(
        task_role_name,
        f"ecs-task-task-store-policy-for-{project_name}",
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "TaskStoreTables",
                    "Effect": "Allow",
                    "Action": [
                        "dynamodb:GetItem",
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:Query",
                        "dynamodb:Scan",
                        "dynamodb:BatchWriteItem",
                        "dynamodb:BatchGetItem",
                    ],
                    "Resource": resources,
                }
            ],
        },
    )
    logger.info(f"  ✓ Attached task-store policy to {task_role_name}")


def deploy_task_store(ecs_task_role_name: str) -> dict:
    """Provision DynamoDB tables + ECS task role permissions for the task store."""
    info = create_task_store_tables()
    if ecs_task_role_name:
        attach_ecs_task_store_policy(ecs_task_role_name)
    return info


def main():
    global project_name, region, account_id

    parser = argparse.ArgumentParser(
        description="AgentCore Harness + ECS Web UI installer"
    )
    parser.add_argument(
        "--skip-docker-build",
        action="store_true",
        help="Skip local Docker build/push and reuse the latest image tag in ECR.",
    )
    parser.add_argument(
        "--skip-ecs",
        action="store_true",
        help="Provision Harness/VPC only; do not deploy ECS Web UI.",
    )
    parser.add_argument(
        "--task-store-only",
        action="store_true",
        help="Create only the DynamoDB task-store tables + ECS task role policy.",
    )
    args = parser.parse_args()

    if args.task_store_only:
        load_config(CONFIG_PATH)
        info = deploy_task_store(f"role-ecs-task-for-{project_name}-{region}"[:64])
        for key, value in info.items():
            logger.info(f"  {key}: {value}")
        return

    logger.info("=" * 60)
    logger.info("Starting AgentCore Harness Infrastructure Deployment")
    logger.info("=" * 60)

    load_config(CONFIG_PATH)

    logger.info(f"Project: {project_name}")
    logger.info(f"Region: {region}")
    logger.info(f"Account ID: {account_id}")
    logger.info(f"Bucket Name: {_bucket_name()}")
    logger.info(f"Vector Bucket: {vector_bucket_name}")
    logger.info(f"Config: {CONFIG_PATH}")
    logger.info("=" * 60)

    # Ask for Cognito admin password up front only when admin does not exist yet.
    existing_cognito_pool_id = _resolve_cognito_user_pool_id(project_name)
    cognito_admin_password: Optional[str] = None
    if existing_cognito_pool_id and _cognito_admin_exists(
        existing_cognito_pool_id, COGNITO_ADMIN_USERNAME
    ):
        logger.info(
            f"  ✓ Cognito admin '{COGNITO_ADMIN_USERNAME}' already exists "
            f"(pool={existing_cognito_pool_id}) — skipping password prompt"
        )
    else:
        cognito_admin_password = prompt_cognito_admin_password()
        logger.info("  ✓ Cognito admin password accepted (will create admin user later)")

    start_time = time.time()
    s3_bucket_name = None
    knowledge_base_role_arn = None
    s3_vectors_info = None
    knowledge_base_id = None
    data_source_id = None
    knowledge_base_mcp_info = None
    execution_role_arn = None
    agentcore_memory_role_arn = None
    memory_id = None
    agent_memory_arn = None
    vpc_info = None
    s3_files_app_data_info = None
    harness_info = None
    cloudfront_info = None
    ui_cloudfront_info = None
    ecs_info = None
    image_uri = None
    image_build_tag = None
    app_environment = None
    cognito_info = None
    guardrail_info = None
    dashboard_info = None
    deployment_success = False

    try:
        get_or_create_session_signing_key()
        ensure_vault_agent_token()
        cognito_info = create_cognito_user_pool(admin_password=cognito_admin_password)

        s3_bucket_name = create_s3_bucket()
        upload_skills_to_s3(s3_bucket_name)

        knowledge_base_role_arn = create_knowledge_base_role()
        s3_vectors_info = create_s3_vectors_store()
        knowledge_base_id, data_source_id = create_knowledge_base_with_s3_vectors(
            s3_vectors_info, knowledge_base_role_arn, s3_bucket_name
        )

        # Prefer existing sharing_url from a prior install when building MCP image env.
        prior_sharing_url = ""
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                prior_sharing_url = (json.load(f).get("sharing_url") or "").rstrip("/")
        except Exception:
            pass

        knowledge_base_mcp_info = deploy_knowledge_base_mcp(
            knowledge_base_id=knowledge_base_id,
            sharing_url=prior_sharing_url,
        )

        execution_role_arn = create_harness_execution_role(
            knowledge_base_mcp_runtime_arn=knowledge_base_mcp_info.get(
                "agent_runtime_arn"
            ),
            agentcore_gateway_arn=knowledge_base_mcp_info.get(
                "agentcore_gateway_arn"
            ),
        )
        mcp_runtime_arn = knowledge_base_mcp_info.get("agent_runtime_arn")
        gateway_role_arn = knowledge_base_mcp_info.get("agentcore_gateway_role")
        if mcp_runtime_arn and gateway_role_arn:
            put_mcp_runtime_resource_policy(
                agent_runtime_arn=mcp_runtime_arn,
                gateway_role_arn=gateway_role_arn,
                harness_role_arn=execution_role_arn,
            )
        execution_role_name = f"role-harness-for-{project_name}-{region}"
        agentcore_memory_role_arn = create_agentcore_memory_role()
        memory_id = create_agentcore_memory(agentcore_memory_role_arn)
        agent_memory_arn = _memory_arn_from_id(memory_id)

        provisioner = _s3_files_provisioner()
        logger.info("[17/25] Ensuring VPC for Harness (S3 Files requires VPC mode)")
        vpc_info = provisioner.ensure_vpc()
        logger.info(
            "[18/25] Harness workspace: s3BucketMount "
            f"s3://{s3_bucket_name}/users/{{runtimeSessionId}}/ -> "
            f"{s3_files_vpc.SESSION_STORAGE_MOUNT_PATH} (PUBLIC network)"
        )
        logger.info("[18b/25] Creating S3 Files app-data storage (ECS)")
        s3_files_app_data_info = provisioner.create_s3_files_app_data_storage(
            vpc_info,
            s3_bucket_name,
        )

        logger.info("[18c/25] Creating/updating Bedrock Guardrail")
        guardrail_info = create_bedrock_guardrail()

        harness_info = create_or_get_harness(
            execution_role_arn,
            agent_memory_arn,
            s3_bucket_name=s3_bucket_name,
            agentcore_gateway_arn=knowledge_base_mcp_info.get(
                "agentcore_gateway_arn"
            ),
        )

        logger.info("[19b/25] Configuring AgentCore Observability")
        setup_agentcore_observability()

        logger.info("[19c/25] Configuring AgentCore Evaluations")
        setup_agentcore_evaluations((harness_info or {}).get("harness_runtime_arn"))

        logger.info("[19d/25] Creating CloudWatch monitoring dashboard")
        dashboard_info = create_monitoring_dashboard(
            (harness_info or {}).get("harness_arn"),
            harness_runtime_arn=(harness_info or {}).get("harness_runtime_arn"),
        )

        # Hybrid CloudFront (ALB + S3) is created with the ECS Web UI stack below.
        # Until then keep any prior sharing_url for MCP env; it is overwritten after CF.
        sharing_url = prior_sharing_url
        if sharing_url:
            ensure_harness_sharing_env(
                harness_info["harness_id"],
                s3_bucket_name,
                sharing_url,
                knowledge_base_id=knowledge_base_id,
                data_source_id=data_source_id,
            )
            prepare_doc_sharing_skill_config(s3_bucket_name, sharing_url)
            prepare_my_vaults_skill_config()

        if args.skip_ecs:
            logger.warning("Skipping ECS Web UI deployment (--skip-ecs)")
            logger.warning(
                "  Hybrid CloudFront (ALB+S3) requires ECS/ALB; "
                "sharing_url will not be updated to a unified domain"
            )
            deployment_success = True
        else:
            deployer = EcsWebDeployer(
                project_name=project_name,
                region=region,
                account_id=account_id,
                logger=logger,
                bucket_name=s3_bucket_name,
            )
            logger.info("[23/25] Creating ECS roles / ALB / hybrid CloudFront")
            ecs_roles = deployer.create_ecs_roles()
            deploy_task_store(ecs_roles["task_role_name"])
            vpc_info = deployer.ensure_web_security_groups(vpc_info)
            deployer.prepare_s3files_for_ecs(
                vpc_info,
                s3_files_app_data_info,
                ecs_roles["task_role_arn"],
                ecs_roles["task_role_name"],
            )
            origin_header_value = deployer.get_or_create_alb_origin_header()
            alb_info = deployer.create_alb(vpc_info)
            ui_cloudfront_info = deployer.create_ui_cloudfront(
                alb_info, origin_header_value
            )
            deployer.disable_legacy_s3_only_cloudfront()
            cloudfront_info = {
                "id": ui_cloudfront_info.get("id", ""),
                "domain": ui_cloudfront_info.get("domain", ""),
            }
            app_url = f"https://{ui_cloudfront_info.get('domain', '')}".rstrip("/")
            sharing_url = app_url
            prepare_doc_sharing_skill_config(s3_bucket_name, sharing_url, app_url)
            prepare_my_vaults_skill_config()
            try:
                s3_client.upload_file(
                    os.path.join(SKILLS_DIR, "doc-sharing", "config.json"),
                    s3_bucket_name,
                    f"{SKILLS_S3_PREFIX}/doc-sharing/config.json",
                    ExtraArgs={"ContentType": "application/json"},
                )
            except Exception as e:
                logger.warning(f"  doc-sharing config.json re-upload skipped: {e}")
            try:
                s3_client.upload_file(
                    os.path.join(SKILLS_DIR, "my-vaults", "config.json"),
                    s3_bucket_name,
                    f"{SKILLS_S3_PREFIX}/my-vaults/config.json",
                    ExtraArgs={"ContentType": "application/json"},
                )
            except Exception as e:
                logger.warning(f"  my-vaults config.json re-upload skipped: {e}")
            ensure_harness_sharing_env(
                harness_info["harness_id"],
                s3_bucket_name,
                sharing_url,
                knowledge_base_id=knowledge_base_id,
                data_source_id=data_source_id,
                app_url=app_url,
            )
            if sharing_url and sharing_url != prior_sharing_url:
                if knowledge_base_mcp_info:
                    logger.info("[21/25] Refreshing Knowledge Base MCP SHARING_URL")
                    refresh_knowledge_base_mcp_env(
                        knowledge_base_mcp_info,
                        knowledge_base_id=knowledge_base_id,
                        sharing_url=sharing_url,
                    )

            app_environment = build_config_from_deployment_state(
                execution_role_arn=execution_role_arn,
                agentcore_memory_role_arn=agentcore_memory_role_arn,
                memory_id=memory_id,
                agent_memory_arn=agent_memory_arn,
                harness_info=harness_info,
                s3_bucket_name=s3_bucket_name,
                cloudfront_info=cloudfront_info,
                ui_cloudfront_info=ui_cloudfront_info,
                s3_files_app_data_info=s3_files_app_data_info,
                vpc_info=vpc_info,
                knowledge_base_id=knowledge_base_id,
                data_source_id=data_source_id,
                knowledge_base_role_arn=knowledge_base_role_arn,
                s3_vectors_info=s3_vectors_info,
                knowledge_base_mcp_info=knowledge_base_mcp_info,
                cognito_info=cognito_info,
            )
            if write_config(CONFIG_PATH, app_environment):
                logger.info(
                    "Local testing is available while ECS deploy continues:"
                )
                logger.info("  ./run_local.sh")

            logger.info("[24/25] Building Docker image and deploying ECS")
            repository_uri = deployer.create_ecr_repository()
            if args.skip_docker_build:
                image_uri = deployer.resolve_ecr_image_uri(repository_uri)
                image_build_tag = image_uri.rsplit(":", 1)[-1]
                logger.warning(f"Skipping Docker build; using: {image_uri}")
            else:
                image_uri, image_build_tag = deployer.build_and_push_docker_image(
                    repository_uri
                )
            app_environment["latest_image_tag"] = image_build_tag
            app_environment["build_number"] = image_build_tag
            app_environment["ecr_image_uri"] = image_uri
            write_config(CONFIG_PATH, app_environment)

            log_group_name = deployer.create_ecs_log_group()
            ecs_info = deployer.deploy_ecs_service(
                vpc_info,
                alb_info,
                ecs_roles,
                image_uri,
                app_environment,
                log_group_name,
                s3_files_info=s3_files_app_data_info,
                origin_header_value=origin_header_value,
            )
            logger.info("[25/25] Waiting for CloudFront / ECS readiness")

            deployer.check_application_ready(ui_cloudfront_info["domain"])
            deployment_success = True

        elapsed_time = time.time() - start_time
        logger.info("")
        logger.info("=" * 60)
        logger.info("Infrastructure Deployment Completed Successfully!")
        logger.info("=" * 60)
        logger.info(f"  S3 Bucket: {s3_bucket_name}")
        if ui_cloudfront_info:
            logger.info(
                f"  CloudFront (UI + sharing): https://{ui_cloudfront_info['domain']}"
            )
        elif cloudfront_info:
            logger.info(f"  Sharing CloudFront: https://{cloudfront_info['domain']}")
        logger.info(f"  Knowledge Base ID: {knowledge_base_id}")
        logger.info(f"  Data Source ID: {data_source_id}")
        logger.info(f"  Knowledge Base Role: {knowledge_base_role_arn}")
        logger.info(
            f"  Knowledge Base MCP Runtime: "
            f"{(knowledge_base_mcp_info or {}).get('agent_runtime_arn')}"
        )
        logger.info(
            f"  Artifact Share MCP Runtime: "
            f"{(knowledge_base_mcp_info or {}).get('agent_runtime_arn')}"
        )
        logger.info(
            f"  AgentCore Gateway: "
            f"{(knowledge_base_mcp_info or {}).get('agentcore_gateway_arn')}"
        )
        logger.info(f"  Vector Bucket: {s3_vectors_info.get('vectorBucketName')}")
        logger.info(f"  Vector Index: {s3_vectors_info.get('indexName')}")
        logger.info(f"  VPC: {vpc_info.get('vpc_id')}")
        logger.info(
            f"  Harness workspace: s3BucketMount "
            f"{s3_files_vpc.SESSION_MOUNT_PREFIX} -> "
            f"{s3_files_vpc.SESSION_STORAGE_MOUNT_PATH} (networkMode=PUBLIC)"
        )
        if s3_files_app_data_info:
            logger.info(
                f"  S3 Files (ECS app-data) AP: "
                f"{s3_files_app_data_info.get('access_point_arn')}"
            )
            logger.info(
                f"  S3 Files (ECS app-data) Mount: "
                f"{s3_files_app_data_info.get('mount_path')} "
                f"(prefix=/)"
            )
        logger.info(f"  Execution Role: {execution_role_arn}")
        logger.info(f"  AgentCore Memory Role: {agentcore_memory_role_arn}")
        logger.info(f"  Memory ID: {memory_id}")
        logger.info(f"  Memory ARN: {agent_memory_arn}")
        logger.info(f"  Harness ID: {harness_info['harness_id']}")
        logger.info(f"  Harness ARN: {harness_info['harness_arn']}")
        if harness_info.get("harness_runtime_arn"):
            logger.info(f"  Harness Runtime ARN: {harness_info['harness_runtime_arn']}")
        if guardrail_info:
            logger.info(f"  Guardrail: {guardrail_info.get('guardrail_name')} "
                        f"({guardrail_info.get('guardrail_id')})")
        if dashboard_info:
            dash = dashboard_info.get("cloudwatch_dashboard_name")
            if dash:
                logger.info(f"  CloudWatch Dashboard: {dash}")
                logger.info(
                    f"    https://{region}.console.aws.amazon.com/cloudwatch/home"
                    f"?region={region}#dashboards/dashboard/{dash}"
                )
            bedrock_dash = dashboard_info.get("bedrock_usage_dashboard_name")
            if bedrock_dash:
                logger.info(f"  Bedrock Usage Dashboard: {bedrock_dash}")
        if cognito_info:
            logger.info(
                f"  Cognito User Pool: {cognito_info.get('cognito_user_pool_id')} "
                f"({cognito_info.get('cognito_user_pool_name')})"
            )
            logger.info(f"  Cognito Client ID: {cognito_info.get('cognito_client_id')}")
            logger.info(
                f"  Cognito Admin: {cognito_info.get('cognito_admin_username')}"
            )
        if ecs_info:
            logger.info(
                f"  ECS Service: {ecs_info.get('service_name')} "
                "(Fargate in private subnet)"
            )
        if image_uri:
            logger.info(f"  ECR Image: {image_uri}")
        logger.info(f"Total deployment time: {elapsed_time / 60:.2f} minutes")
        logger.info("=" * 60)
        if ui_cloudfront_info:
            logger.info("")
            logger.info("  IMPORTANT: Web UI URL")
            logger.info(f"  https://{ui_cloudfront_info['domain']}")
            logger.info(
                "  Note: CloudFront/ECS may take 10–20 minutes to fully propagate"
            )
            logger.info(
                f"  Login with Cognito username '{COGNITO_ADMIN_USERNAME}' "
                "(or a user from add_user.py)"
            )
            logger.info("=" * 60)
    except Exception as e:
        elapsed_time = time.time() - start_time
        logger.error(f"Deployment Failed after {elapsed_time / 60:.2f} minutes: {e}")
        import traceback

        logger.error(traceback.format_exc())
        raise
    finally:
        config_data = build_config_from_deployment_state(
            execution_role_arn=execution_role_arn,
            agentcore_memory_role_arn=agentcore_memory_role_arn,
            memory_id=memory_id,
            agent_memory_arn=agent_memory_arn,
            harness_info=harness_info,
            s3_bucket_name=s3_bucket_name,
            cloudfront_info=cloudfront_info,
            ui_cloudfront_info=ui_cloudfront_info,
            s3_files_app_data_info=s3_files_app_data_info,
            vpc_info=vpc_info,
            ecs_info=ecs_info,
            image_uri=image_uri,
            image_build_tag=image_build_tag,
            knowledge_base_id=knowledge_base_id,
            data_source_id=data_source_id,
            knowledge_base_role_arn=knowledge_base_role_arn,
            s3_vectors_info=s3_vectors_info,
            knowledge_base_mcp_info=knowledge_base_mcp_info,
            cognito_info=cognito_info,
        )
        if app_environment is not None:
            config_data = {**app_environment, **config_data}
        if write_config(CONFIG_PATH, config_data):
            if deployment_success:
                logger.info(f"Updated {CONFIG_PATH}")
            else:
                logger.info(f"Saved partial deployment info to {CONFIG_PATH}")


if __name__ == "__main__":
    main()
