"""
Lake Formation setup driver for the Semantic Lakehouse Demo.

Idempotent post-deploy script that applies Lake Formation admin/BI grants
and the BI data-cell filter against the ``customer360`` Glue database after
the CloudFormation stack has settled. See
``.kiro/specs/lakeformation-identity-propagation/design.md`` §Components and
Interfaces item 14 for the full module layout.

This module provides:

* the config block (ALLOWED_BI_TABLES, PII_EXCLUDED_COLUMNS, ...);
* the ``LFSetupError`` type and ``EXIT_*`` constants;
* the CLI parser (``parse_cli``) and the ``main`` entry point;
* ``get_stack_outputs`` (landed earlier in task 2.6) as a thin
  ``cloudformation.describe_stacks`` reshape helper;
* the :class:`LFConfig` dataclass and ``load_config`` (task 3.2);
* the LF-mutating helpers — ``ensure_datalake_admin``,
  ``ensure_registered_resource``, ``ensure_admin_permissions``,
  ``ensure_bi_permissions``, ``ensure_bi_data_filter``,
  ``maybe_disable_iam_allowed_principals``;
* the ``run()`` orchestrator (task 3.11) which ``main`` invokes after
  config loads, catching ``botocore.exceptions.ClientError`` to map LF
  API failures to :data:`EXIT_LF_API`;
* the ``run_revoke()`` teardown path (task 3.14) — invoked when
  ``--revoke`` is passed — which inverts every grant this script would
  have issued and deletes the ``bi_customers_no_pii`` data-cell filter,
  tolerating ``EntityNotFoundException`` throughout (design §Teardown:
  best-effort revoke).
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

import boto3
from botocore.exceptions import ClientError

if TYPE_CHECKING:  # pragma: no cover
    from mypy_boto3_cloudformation.client import CloudFormationClient


# === Config block (top of file) =============================================

ALLOWED_BI_TABLES: list[str] = [
    "sales_transactions",
    "customer_profiles",
    "products",
    "promotions",
    "interactions",
]
PII_EXCLUDED_COLUMNS: list[str] = ["email", "first_name", "last_name"]
DENIED_BI_TABLES: list[str] = ["customers_external"]
BI_FILTERED_TABLE: str = "customers"
BI_FILTER_NAME: str = "bi_customers_no_pii"
STACK_OUTPUT_KEYS: dict[str, str] = {
    "admin_role_arn": "AdminRoleArn",
    "bi_role_arn": "BiRoleArn",
    "data_bucket": "DataBucketName",
    "glue_database": "GlueDatabaseName",
    "glue_job_role_arn": "GlueJobRoleArn",
}

# AgentCore CLI-deployed agents get their execution roles via the scaffolded
# CDK app, which names them ``AgentCore-<AgentName>-Application...<suffix>``
# with a CDK-generated random suffix that rotates on every redeploy. We
# therefore cannot surface these ARNs as CloudFormation stack outputs (the
# stack does not own them). Instead, :func:`discover_agentcore_role_arn`
# lists IAM roles and picks the one whose name starts with the expected
# prefix. A missing role is tolerated — the corresponding grant step is
# skipped with a warning, so ``lf_setup`` still succeeds on a fresh account
# where AgentCore has not been deployed yet.
ONTOLOGY_BUILDER_ROLE_PREFIX: str = "AgentCore-OntologyBuilder-"


# === Exceptions / exit codes ================================================

class LFSetupError(Exception):
    """Raised for any failure in the Lake Formation setup pipeline.

    Subclasses and richer context land in later tasks; for now this is the
    umbrella type that ``get_stack_outputs`` raises when CloudFormation
    returns an empty or missing ``Stacks`` list, and that ``load_config``
    (task 3.2) will raise when a required stack output is absent.
    """


EXIT_OK = 0
EXIT_CONFIG = 2  # missing stack outputs, bad flags
EXIT_LF_API = 3  # boto3 ClientError we could not tolerate
EXIT_FILTER_MISMATCH = 4  # existing filter replaced, surfaced via log


# === Module logger ==========================================================

logger = logging.getLogger("lf_setup")


# === Stack output loading ===================================================

def get_stack_outputs(stack_name: str, region: str) -> dict[str, str]:
    """Return the outputs of ``stack_name`` as a flat ``{OutputKey: OutputValue}`` dict.

    Thin boto3 wrapper over ``cloudformation.describe_stacks``. The reshape
    into a dict is what lets the rest of ``lf_setup.py`` read required
    outputs by key (e.g. ``outputs["AdminRoleArn"]``) without poking through
    nested list-of-mappings every time.

    Parameters
    ----------
    stack_name:
        The CloudFormation stack name (or ARN) to describe.
    region:
        The AWS region where the stack lives.

    Returns
    -------
    dict[str, str]
        ``{OutputKey: OutputValue}``. Empty dict if the stack has no outputs.

    Raises
    ------
    LFSetupError
        If ``DescribeStacks`` returns an empty ``Stacks`` list. (A missing
        stack surfaces as a ``botocore.exceptions.ClientError`` from the
        underlying API call, which callers can catch separately.)
    """
    cfn: CloudFormationClient = boto3.client("cloudformation", region_name=region)
    response = cfn.describe_stacks(StackName=stack_name)
    stacks = response.get("Stacks") or []
    if not stacks:
        raise LFSetupError(
            f"describe_stacks returned no Stacks entry for {stack_name!r} "
            f"in region {region!r}"
        )
    outputs = stacks[0].get("Outputs") or []
    return {entry["OutputKey"]: entry["OutputValue"] for entry in outputs}


# === Config dataclass =======================================================


@dataclass(frozen=True)
class LFConfig:
    """Resolved configuration for a single ``lf_setup.py`` run.

    Field names mirror the lowercase keys of ``STACK_OUTPUT_KEYS`` (with
    ``account_id`` derived from ``admin_role_arn``) rather than the mixed-
    case CloudFormation output keys, so downstream code reads
    ``cfg.admin_role_arn`` instead of ``outputs["AdminRoleArn"]`` and can
    rely on frozen/hashable semantics for test fixtures.

    ``account_id`` is not a stack output — it is parsed out of the admin
    role ARN (IAM ARNs have the format
    ``arn:aws:iam::<account>:role/<name>``) and used as the
    ``TableCatalogId`` for the BI data-cell filter (design.md §15 step 5).

    ``ontology_builder_role_arn`` is not a stack output either — the role
    is created by the AgentCore CLI (CDK scaffold) with a name like
    ``AgentCore-OntologyBuilder-Application...<cdk-suffix>`` that rotates
    on every redeploy. :func:`load_config` calls
    :func:`discover_agentcore_role_arn` to resolve it at setup time. May
    be ``None`` when AgentCore has not been deployed yet (fresh account,
    ``lf-setup`` ran before ``agentcore``); in that case
    :func:`ensure_ontology_builder_permissions` is a no-op and logs a
    warning so the operator knows to re-run ``lf-setup`` after the
    ontology builder is deployed.
    """

    admin_role_arn: str
    bi_role_arn: str
    data_bucket: str
    glue_database: str
    glue_job_role_arn: str
    account_id: str
    ontology_builder_role_arn: str | None = None


def discover_agentcore_role_arn(
    iam, name_prefix: str
) -> str | None:
    """Find an AgentCore-managed IAM role by name prefix (fallback only).

    Kept as a last-resort fallback for
    :func:`discover_ontology_builder_role_arn`. IAM prefix matching is
    imprecise because a single AgentCore agent produces multiple roles
    under the same prefix (``Application<name><suffix>`` for the runtime
    execution role, ``ContainerBuildProjectCont-<suffix>`` for the CDK
    CodeBuild project, and so on) — AND previous deploys leave stale
    roles behind. Prefer the ``bedrock-agentcore-control`` API whenever
    it's available; only fall back here when the AgentCore Runtime
    client can't reach the runtime (e.g. the agent hasn't been deployed
    in this region yet).

    Filters out roles that don't look like application/runtime
    execution roles by excluding common CDK-generated non-runtime names
    (``ContainerBuildProject``, ``CustomCDKBucketDeployment``, etc.).
    Returns ``None`` if nothing matches or if every match is
    non-application.

    If more than one application-looking role matches (old CDK suffixes
    left behind by earlier deploys), returns the lexicographically
    largest ARN and logs a WARNING so operators can clean up stale
    roles.
    """
    # Known non-runtime CDK role-name fragments — roles with these
    # substrings are always the scaffolded toolchain (CodeBuild project
    # roles, bucket-deployment helpers) and never the agent's execution
    # role. Anything we haven't seen yet falls through as a candidate.
    NON_APP_FRAGMENTS = (
        "ContainerBuild",
        "CDKBucketDeployment",
        "LogRetention",
        "CustomResourceProvider",
    )

    matches: list[str] = []
    paginator = iam.get_paginator("list_roles")
    for page in paginator.paginate():
        for role in page.get("Roles", []) or []:
            name = role.get("RoleName") or ""
            if not name.startswith(name_prefix):
                continue
            if any(frag in name for frag in NON_APP_FRAGMENTS):
                continue
            arn = role.get("Arn")
            if arn:
                matches.append(arn)

    if not matches:
        return None
    if len(matches) > 1:
        logger.warning(
            "Found %d IAM roles with prefix %r (after filtering "
            "non-application roles); picking %s. Clean up stale "
            "AgentCore roles from previous deploys to silence this "
            "and guarantee the latest is picked.",
            len(matches),
            name_prefix,
            sorted(matches)[-1],
        )
        return sorted(matches)[-1]
    return matches[0]


def discover_ontology_builder_role_arn(region: str) -> str | None:
    """Return the role ARN the ontology builder runtime currently assumes.

    Authoritative source: ``bedrock-agentcore-control`` —
    ``ListAgentRuntimes`` then ``GetAgentRuntime`` on the entry whose
    name contains ``OntologyBuilder``. ``GetAgentRuntime`` surfaces
    ``roleArn`` directly, so there's no guessing about which of the
    several CDK-created roles is the one the running container assumes.

    Falls back to :func:`discover_agentcore_role_arn` if the AgentCore
    API is unavailable in the region or returns no matching runtime —
    useful for accounts where ``bedrock-agentcore`` permissions are
    absent but ``iam:ListRoles`` is available, or where the runtime
    hasn't been deployed yet but someone pre-created the roles.

    Returns ``None`` when both paths fail to find a role;
    :func:`ensure_ontology_builder_permissions` tolerates ``None`` as a
    warning-and-skip no-op.
    """
    # --- primary: ask AgentCore which role the runtime actually uses ---
    try:
        ac = boto3.client("bedrock-agentcore-control", region_name=region)
        paginator_or_listing = None
        try:
            paginator_or_listing = ac.get_paginator("list_agent_runtimes")
            runtimes_iter = (
                r
                for page in paginator_or_listing.paginate()
                for r in page.get("agentRuntimes", []) or []
            )
        except (KeyError, ValueError, AttributeError):
            # Older botocore versions don't paginate this op; fall back
            # to a single-shot call. AgentCore accounts rarely have more
            # than a handful of runtimes so truncation is unlikely.
            response = ac.list_agent_runtimes()
            runtimes_iter = iter(response.get("agentRuntimes", []) or [])

        for summary in runtimes_iter:
            name = (summary.get("agentRuntimeName") or "").lower()
            if "ontology" not in name:
                continue
            rid = summary.get("agentRuntimeId")
            if not rid:
                continue
            detail = ac.get_agent_runtime(agentRuntimeId=rid)
            role_arn = detail.get("roleArn")
            if role_arn:
                logger.info(
                    "Discovered ontology builder role via AgentCore "
                    "GetAgentRuntime(%s): %s",
                    rid,
                    role_arn,
                )
                return role_arn
    except ClientError as exc:
        logger.info(
            "AgentCore GetAgentRuntime unavailable (%s); "
            "falling back to IAM prefix discovery",
            exc.response.get("Error", {}).get("Code", "?"),
        )
    except Exception as exc:  # pragma: no cover - endpoint/SDK/creds error
        # boto3 raises EndpointConnectionError, NoCredentialsError,
        # CredentialRetrievalError etc. when the service or caller
        # credentials aren't available. We log + fall through so the
        # IAM fallback path (or ultimately a ``None`` return) can keep
        # ``lf-setup`` succeeding for the admin/BI grants.
        logger.info(
            "AgentCore client error during role discovery (%s); "
            "falling back to IAM prefix discovery",
            type(exc).__name__,
        )

    # --- fallback: IAM ListRoles + prefix ------------------------------
    try:
        iam = boto3.client("iam", region_name=region)
        return discover_agentcore_role_arn(iam, ONTOLOGY_BUILDER_ROLE_PREFIX)
    except ClientError as exc:
        logger.warning(
            "IAM list_roles also failed (%s); ontology builder role "
            "will be skipped",
            exc.response.get("Error", {}).get("Code", "?"),
        )
        return None
    except Exception as exc:  # pragma: no cover - creds/endpoint error
        # Same rationale as above — never let a credentials lookup or
        # endpoint probe break the admin/BI grant path.
        logger.warning(
            "IAM list_roles unavailable (%s); ontology builder role "
            "will be skipped",
            type(exc).__name__,
        )
        return None


def load_config(stack_outputs: dict[str, str], region: str | None = None) -> LFConfig:
    """Validate stack outputs and build an :class:`LFConfig`.

    Iterates :data:`STACK_OUTPUT_KEYS` and looks each expected CloudFormation
    output key up in ``stack_outputs``. A missing value raises
    :class:`LFSetupError` with a message that names both the missing output
    and the ``LFConfig`` attribute it feeds — enough for an operator to know
    which stack output to fix without reading this source.

    ``account_id`` is parsed from ``admin_role_arn`` (IAM ARN format
    ``arn:aws:iam::<account>:role/<name>`` — the account id is always at
    colon-split index 4). A malformed ARN raises :class:`LFSetupError` with
    an ``account_id``-specific message so the two failure modes (missing
    output vs. malformed output) stay distinguishable in logs.

    ``ontology_builder_role_arn`` is resolved by listing IAM roles and
    matching :data:`ONTOLOGY_BUILDER_ROLE_PREFIX` (see
    :func:`discover_agentcore_role_arn`). The ``region`` argument is
    required for the IAM client — IAM is a global service but boto3 still
    needs a region for signing. When ``region`` is ``None`` (legacy
    callers and older tests), role discovery is skipped and the field is
    left as ``None``; :func:`ensure_ontology_builder_permissions` then
    becomes a no-op with a warning.
    """
    resolved: dict[str, str] = {}
    for attr, output_key in STACK_OUTPUT_KEYS.items():
        value = stack_outputs.get(output_key)
        if not value:
            raise LFSetupError(
                f"Missing required stack output: {output_key} "
                f"(expected for {attr})"
            )
        resolved[attr] = value

    # IAM ARN shape: arn:aws:iam::<account>:role/<name> → 6 colon-separated
    # parts with the account id at index 4. Anything shorter or missing the
    # account segment is a malformed output the operator needs to see.
    admin_role_arn = resolved["admin_role_arn"]
    parts = admin_role_arn.split(":")
    if len(parts) < 5 or not parts[4]:
        raise LFSetupError(
            f"Could not parse account_id from admin_role_arn: {admin_role_arn!r}"
        )
    account_id = parts[4]

    # Discover the AgentCore ontology builder role. Primary path is the
    # AgentCore `GetAgentRuntime` API (authoritative — returns the ARN
    # the running container actually assumes). Falls back to IAM
    # ListRoles + prefix matching if AgentCore isn't reachable. Skipped
    # when ``region`` is None (preserves the old two-arg call shape used
    # by existing tests) and tolerant of missing matches (fresh account,
    # AgentCore not deployed yet). See discover_ontology_builder_role_arn
    # for why stack outputs cannot be used.
    ontology_role_arn: str | None = None
    if region is not None:
        ontology_role_arn = discover_ontology_builder_role_arn(region)

    return LFConfig(
        admin_role_arn=resolved["admin_role_arn"],
        bi_role_arn=resolved["bi_role_arn"],
        data_bucket=resolved["data_bucket"],
        glue_database=resolved["glue_database"],
        glue_job_role_arn=resolved["glue_job_role_arn"],
        account_id=account_id,
        ontology_builder_role_arn=ontology_role_arn,
    )


# === Helpers ================================================================


def log_dry_run(msg: str) -> None:
    """Single-point logger for dry-run plan lines.

    Every dry-run log line in this module routes through here so the
    ``DRY-RUN: `` prefix is impossible to forget or mis-spell. Emits at
    INFO level because the operator who passed ``--dry-run`` explicitly
    asked to see this plan.
    """
    logger.info("DRY-RUN: %s", msg)


def as_iam_principal(arn: str) -> dict:
    """Return the Lake Formation ``Principal`` dict shape for an IAM ARN.

    The boto3 Lake Formation client expects the flat
    ``{"DataLakePrincipalIdentifier": "<arn>"}`` shape as the
    ``Principal=`` argument of ``grant_permissions`` / ``revoke_permissions``
    (see design.md §15 — ``admin = as_iam_principal(cfg.admin_role_arn)``
    flows directly into ``lf.grant_permissions(Principal=admin, ...)``).

    Note: tasks.md §3.3 shows a nested ``{"DataLakePrincipal": {...}}``
    shape, but that is the Lake Formation service-internal representation,
    not what boto3 accepts on the wire. Design §15 and the boto3 Lake
    Formation reference both use the flat shape, so that's what we emit.
    """
    return {"DataLakePrincipalIdentifier": arn}


def grant(
    lf,
    principal: dict,
    resource: dict,
    permissions: list[str],
    grant_option: bool,
    dry_run: bool,
) -> None:
    """Grant Lake Formation ``permissions`` on ``resource`` to ``principal``.

    Thin wrapper over ``lf.grant_permissions`` that centralises two
    concerns every caller would otherwise duplicate:

    * ``grant_option=True`` fans out to ``PermissionsWithGrantOption``
      equal to ``permissions`` (LF's API requires the same permission
      names on both keys to grant "with grant option"). When False, the
      ``PermissionsWithGrantOption`` list is empty.
    * ``dry_run=True`` short-circuits to a :func:`log_dry_run` line and
      returns without calling the mutating API, satisfying Property 7
      (dry-run safety) at a single choke point.

    The normal (non-dry-run) path also emits a DEBUG log line so
    ``--verbose`` deploys can audit every grant issued without turning on
    boto3's own request logging.
    """
    permissions_with_grant_option = list(permissions) if grant_option else []
    if dry_run:
        log_dry_run(
            f"would GrantPermissions principal={principal} resource={resource} "
            f"permissions={permissions} grant_option={grant_option}"
        )
        return
    lf.grant_permissions(
        Principal=principal,
        Resource=resource,
        Permissions=list(permissions),
        PermissionsWithGrantOption=permissions_with_grant_option,
    )
    logger.debug(
        "granted principal=%s resource=%s permissions=%s grant_option=%s",
        principal,
        resource,
        permissions,
        grant_option,
    )


def filter_matches(existing: dict, desired: dict) -> bool:
    """Return True if two LF data-cell filters are semantically equivalent.

    Compares the fields that define what a filter *does* — the row filter,
    the included/excluded columns, and the table/catalog/name triple —
    while ignoring boto3 response metadata and column ordering. Design §16
    defines a match as "same included/excluded columns, same row filter
    expression"; this function is the single point that encodes that rule
    so :func:`ensure_bi_data_filter` can decide between "no-op" and
    "delete + recreate".

    Both arguments may be either:

    * the shape we pass to ``create_data_cells_filter`` —
      ``{"TableData": {...}}``; or
    * the shape ``get_data_cells_filter`` returns — either
      ``{"Cell": {...}}`` in older SDKs or the fields flat at the top
      level in newer ones.

    The normalizer below reaches into ``TableData`` when present and
    otherwise treats the argument as the filter body itself, so callers
    do not have to pre-unwrap the two response shapes.
    """

    def _normalize(spec: dict) -> dict:
        data = spec.get("TableData") or spec
        col_wildcard = data.get("ColumnWildcard") or {}
        excluded = sorted(col_wildcard.get("ExcludedColumnNames", []))
        included = sorted(data.get("ColumnNames", []))
        return {
            "TableCatalogId": data.get("TableCatalogId"),
            "DatabaseName": data.get("DatabaseName"),
            "TableName": data.get("TableName"),
            "Name": data.get("Name"),
            "RowFilter": data.get("RowFilter", {}),
            "ColumnWildcardExcluded": excluded,
            "ColumnNames": included,
        }

    return _normalize(existing) == _normalize(desired)


# === LF operations ==========================================================


def _resolve_caller_admin_arn(region: str) -> str | None:
    """Return the LF-admin ARN form of the current caller identity.

    Lake Formation's ``GrantPermissions`` requires the *caller* to be an
    LF data-lake admin (or the data-lake creator) — plain IAM admin
    access is not enough. This helper shapes ``sts.get_caller_identity``
    into the ARN form LF expects:

    * ``arn:aws:iam::<acct>:user/<name>``   → returned as-is.
    * ``arn:aws:iam::<acct>:role/<name>``   → returned as-is.
    * ``arn:aws:sts::<acct>:assumed-role/<role-name>/<session>``
      → reshaped to ``arn:aws:iam::<acct>:role/<role-name>`` (LF rejects
      the STS-session ARN but accepts the underlying role ARN).
    * Anything else (federated user, service principal, ...) → ``None``,
      and the caller will skip the self-registration step.

    A ``None`` return value is fine: it just means the caller must
    already be an LF admin through some other path (e.g. the operator
    pre-added themselves via the LF console, or is running as a role
    that's in an AWS SSO permission set that's been granted LF admin).
    """
    try:
        ident = boto3.client("sts", region_name=region).get_caller_identity()
    except ClientError as exc:  # pragma: no cover - network/cred failure
        logger.warning(
            "get_caller_identity failed (%s); skipping caller self-registration",
            exc.response.get("Error", {}).get("Code", "?"),
        )
        return None

    arn = ident.get("Arn", "")
    if ":user/" in arn or (":role/" in arn and ":sts::" not in arn):
        return arn
    # STS assumed-role ARN: arn:aws:sts::<acct>:assumed-role/<name>/<session>
    if ":assumed-role/" in arn:
        prefix, _, tail = arn.partition(":assumed-role/")
        account = prefix.split("::")[-1]
        role_name = tail.split("/", 1)[0]
        return f"arn:aws:iam::{account}:role/{role_name}"
    logger.warning(
        "Unrecognized caller ARN shape %r; skipping self-registration",
        arn,
    )
    return None


def ensure_caller_is_datalake_admin(
    lf, region: str, dry_run: bool
) -> str | None:
    """Register the *current caller* as an LF data-lake admin if missing.

    Solves the chicken-and-egg of calling ``GrantPermissions`` from a
    fresh account: LF requires the caller to be an LF admin, but the
    caller is typically the operator (CloudShell console user, Admin EC2
    instance role, CI principal) who has IAM ``lakeformation:*`` but is
    *not* yet on the LF admins list. ``PutDataLakeSettings`` itself is
    authorised by IAM, so any caller with ``lakeformation:PutDataLakeSettings``
    can bootstrap themselves here; subsequent ``GrantPermissions`` calls
    then succeed against the now-admin caller.

    Idempotent: reuses :func:`ensure_datalake_admin` under the hood, so
    if the caller is already in ``DataLakeAdmins`` this is a no-op that
    only emits a "no merge needed" log line.

    Returns the caller's LF-admin ARN (for logging at the call site), or
    ``None`` if :func:`_resolve_caller_admin_arn` couldn't determine a
    usable ARN shape (in which case we skip rather than fail — the real
    ``GrantPermissions`` call will produce a clearer error message).
    """
    caller_arn = _resolve_caller_admin_arn(region)
    if caller_arn is None:
        return None
    ensure_datalake_admin(lf, caller_arn, dry_run)
    return caller_arn


def ensure_datalake_admin(lf, admin_role_arn: str, dry_run: bool) -> None:
    """Ensure ``admin_role_arn`` is listed in the account's DataLakeAdmins.

    Reads current ``DataLakeSettings`` via ``GetDataLakeSettings``; if
    ``admin_role_arn`` is already in ``DataLakeAdmins``, no-op. Otherwise
    merge-writes with the existing admins preserved (design §15 step 1 —
    "append, not replace"; §16 — "Read current settings; if admin ARN is
    already in ``DataLakeAdmins``, no-op. Otherwise merge-write").

    On a fresh account with no LF settings yet, ``GetDataLakeSettings``
    raises ``EntityNotFoundException`` — we treat that as an empty
    settings dict and proceed to register the admin.

    In ``dry_run=True`` mode: logs the plan line via :func:`log_dry_run`
    and returns without calling ``PutDataLakeSettings``. Property 7
    (dry-run safety) depends on this short-circuit.
    """
    try:
        current = lf.get_data_lake_settings().get("DataLakeSettings", {})
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "EntityNotFoundException":
            # First deploy — no settings document yet. Treat as empty and
            # let the merge-write below create the initial admins list.
            current = {}
        else:
            raise

    existing_admins = list(current.get("DataLakeAdmins", []))
    existing_arns = {
        a.get("DataLakePrincipalIdentifier") for a in existing_admins
    }

    if admin_role_arn in existing_arns:
        logger.info(
            "DataLakeAdmins already includes %s; no merge needed",
            admin_role_arn,
        )
        return

    new_admin = as_iam_principal(admin_role_arn)
    merged_admins = [*existing_admins, new_admin]

    if dry_run:
        log_dry_run(
            f"would add {admin_role_arn} to DataLakeAdmins "
            f"(currently {sorted(existing_arns)})"
        )
        return

    # Merge-write: preserve every non-admin setting the account already
    # has (AllowExternalDataFiltering, TrustedResourceOwners, ...) and
    # only replace DataLakeAdmins with the merged list.
    new_settings = dict(current)
    new_settings["DataLakeAdmins"] = merged_admins
    lf.put_data_lake_settings(DataLakeSettings=new_settings)
    logger.info("Added %s to DataLakeAdmins", admin_role_arn)


def ensure_registered_resource(lf, data_bucket: str, dry_run: bool) -> None:
    """Register the data bucket as a Lake Formation resource.

    Idempotent: swallows ``AlreadyExistsException`` (already registered)
    and logs at INFO. In dry-run mode, only logs the planned action.

    Uses ``UseServiceLinkedRole=True`` — LF's service-linked role handles
    S3 access on behalf of principals without requiring per-role S3 perms
    on the bucket itself (design §15 step 2, §16 — "``RegisterResource``:
    ``AlreadyExistsException`` if already registered. Swallow — log at
    INFO").
    """
    resource_arn = f"arn:aws:s3:::{data_bucket}"
    if dry_run:
        log_dry_run(f"would RegisterResource {resource_arn}")
        return
    try:
        lf.register_resource(
            ResourceArn=resource_arn,
            UseServiceLinkedRole=True,
        )
        logger.info("Registered %s with Lake Formation", resource_arn)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "AlreadyExistsException":
            logger.info(
                "%s already registered with Lake Formation", resource_arn
            )
            return
        raise


def ensure_admin_permissions(lf, cfg: LFConfig, dry_run: bool) -> None:
    """Grant the admin role full LF access on ``customer360`` with grant option.

    Two grants per design §15 step 3:

    1. ``Database`` — ``ALL`` with grant option so the admin can
       create/drop/alter any table in the database and delegate those
       permissions to other principals.
    2. ``Table`` with ``TableWildcard: {}`` — ``ALL`` with grant
       option so every existing and future table in the database is
       covered by a single grant, and so the admin can re-delegate
       table-level permissions (e.g. issue the filtered BI grant on
       ``customers``) without needing a separate database-level delegation
       per table.

    Note on key names: the boto3 Lake Formation ``Resource`` dict uses the
    short keys ``Database`` and ``Table`` (verified against
    ``botocore.session.Session().get_service_model("lakeformation")``).
    Earlier iterations of this module used ``DatabaseResource`` /
    ``TableResource``, which matched the verbose names the design doc
    used for illustration but are not recognised by the real service —
    moto surfaced this via Property 6 (see ``test_lf_setup_properties``).

    Both grants route through :func:`grant`, which centralises the
    ``grant_option`` → ``PermissionsWithGrantOption`` fan-out and the
    ``dry_run`` short-circuit required by Property 7.

    Validates Requirements 3.2 (admin has DB-level ALL with grant option),
    3.3 (admin has table-wildcard ALL with grant option), and 3.4 (admin
    can delegate further — the ``PermissionsWithGrantOption=["ALL"]`` on
    both grants is what makes delegation possible).
    """
    admin = as_iam_principal(cfg.admin_role_arn)
    db_resource = {"Database": {"Name": cfg.glue_database}}
    tbl_wildcard_resource = {
        "Table": {
            "DatabaseName": cfg.glue_database,
            "TableWildcard": {},
        }
    }

    logger.info(
        "Granting admin role %s ALL on database %s (with grant option)",
        cfg.admin_role_arn,
        cfg.glue_database,
    )
    grant(
        lf,
        principal=admin,
        resource=db_resource,
        permissions=["ALL"],
        grant_option=True,
        dry_run=dry_run,
    )
    logger.info(
        "Granting admin role %s ALL on all tables in %s (with grant option)",
        cfg.admin_role_arn,
        cfg.glue_database,
    )
    grant(
        lf,
        principal=admin,
        resource=tbl_wildcard_resource,
        permissions=["ALL"],
        grant_option=True,
        dry_run=dry_run,
    )


def ensure_glue_job_role_permissions(lf, cfg: LFConfig, dry_run: bool) -> None:
    """Grant the Iceberg ETL Glue job role LF write access on ``customer360``.

    The ``GlueJobRole`` is used by ``infra/template.yaml::IcebergConvertJob``
    to materialise the seed Parquet files as Iceberg tables in the Glue
    catalog. Once this script has registered the data bucket with Lake
    Formation and granted named-principal permissions to AdminRole / BiRole,
    LF stops honouring the role's raw IAM ``glue:*`` and ``s3:*``
    permissions for catalog operations — every commit now has to go
    through LF authorization. Without an explicit LF grant the job fails
    with::

        Cannot commit glue_catalog.demo_customer360.customers_external
        because Glue cannot access the requested resources

    The grants match the admin-role shape (database ``ALL`` with grant
    option + table-wildcard ``ALL`` with grant option) because the ETL
    job creates, replaces and drops tables across the database as a whole
    — there is no smaller per-operation permission set that covers
    ``CreateTable``, ``UpdateTable``, ``DeleteTable``, file-level
    ``GetDataAccess`` for Iceberg metadata commits, and the partition
    catalog mutations an Iceberg ``RENAME``/``REPLACE`` issues. Grant
    option lets the job role delegate (e.g. ``ALTER TABLE SET
    TBLPROPERTIES`` which re-writes the table entry) without a second
    grant.

    The companion IAM change lives in ``infra/template.yaml`` — the Glue
    job role also needs ``lakeformation:GetDataAccess`` at the IAM level
    so LF can hand it the credentials-vendor tokens it uses to access
    registered S3 resources on the caller's behalf.
    """
    glue_job = as_iam_principal(cfg.glue_job_role_arn)
    db_resource = {"Database": {"Name": cfg.glue_database}}
    tbl_wildcard_resource = {
        "Table": {
            "DatabaseName": cfg.glue_database,
            "TableWildcard": {},
        }
    }

    logger.info(
        "Granting Glue ETL role %s ALL on database %s (with grant option)",
        cfg.glue_job_role_arn,
        cfg.glue_database,
    )
    grant(
        lf,
        principal=glue_job,
        resource=db_resource,
        permissions=["ALL"],
        grant_option=True,
        dry_run=dry_run,
    )
    logger.info(
        "Granting Glue ETL role %s ALL on all tables in %s (with grant option)",
        cfg.glue_job_role_arn,
        cfg.glue_database,
    )
    grant(
        lf,
        principal=glue_job,
        resource=tbl_wildcard_resource,
        permissions=["ALL"],
        grant_option=True,
        dry_run=dry_run,
    )


def ensure_ontology_builder_permissions(
    lf, cfg: LFConfig, dry_run: bool
) -> None:
    """Grant the AgentCore ontology builder DESCRIBE on the DB + table wildcard.

    The ontology builder agent (``agents/ontology_builder/``) scrapes the
    Glue catalog with ``glue:GetTables`` to build a Neptune ontology
    graph. It only reads *metadata* — table names, column names, column
    types — and never reads data. DESCRIBE is the tightest LF permission
    that covers metadata access.

    Why this step exists: once the data bucket is registered with LF and
    ``--disable-iam-allowed-principals`` has been applied to the
    ``customer360`` tables, LF stops honouring the ontology builder's raw
    IAM ``glue:*`` grants for those tables. Without an explicit LF grant,
    ``GetTables`` *silently filters every table out of the response* —
    no error, no exception, just an empty ``TableList``. The ontology
    builder then logs ``"Scraped 0 tables"`` and writes an empty graph
    to Neptune, which is exactly the failure mode this function fixes.

    Why the ARN isn't a stack output: the role is created by the
    AgentCore CLI (CDK scaffold), not by CloudFormation. See
    :func:`discover_agentcore_role_arn` for how we resolve it by prefix,
    and the ``LFConfig.ontology_builder_role_arn`` docstring for the
    rotation semantics.

    When ``cfg.ontology_builder_role_arn`` is ``None`` (role not yet
    deployed, or IAM list-roles failed), this function is a no-op and
    emits a WARNING so the operator knows to re-run ``lf-setup`` after
    ``deploy.sh agentcore ontology`` completes. No grant is issued, no
    exception is raised — ``lf-setup`` still succeeds for admin + BI.
    """
    if cfg.ontology_builder_role_arn is None:
        logger.warning(
            "Ontology builder role not found (prefix %r); skipping LF grant. "
            "Re-run `lf-setup` after `deploy.sh agentcore ontology` completes "
            "so the ontology builder can scrape the Glue catalog.",
            ONTOLOGY_BUILDER_ROLE_PREFIX,
        )
        return

    ontology = as_iam_principal(cfg.ontology_builder_role_arn)
    db_resource = {"Database": {"Name": cfg.glue_database}}
    tbl_wildcard_resource = {
        "Table": {
            "DatabaseName": cfg.glue_database,
            "TableWildcard": {},
        }
    }

    logger.info(
        "Granting ontology builder role %s DESCRIBE on database %s",
        cfg.ontology_builder_role_arn,
        cfg.glue_database,
    )
    grant(
        lf,
        principal=ontology,
        resource=db_resource,
        permissions=["DESCRIBE"],
        grant_option=False,
        dry_run=dry_run,
    )
    logger.info(
        "Granting ontology builder role %s DESCRIBE on all tables in %s",
        cfg.ontology_builder_role_arn,
        cfg.glue_database,
    )
    grant(
        lf,
        principal=ontology,
        resource=tbl_wildcard_resource,
        permissions=["DESCRIBE"],
        grant_option=False,
        dry_run=dry_run,
    )


def ensure_bi_permissions(lf, cfg: LFConfig, dry_run: bool) -> None:
    """Grant the BI role DESCRIBE on the DB + SELECT on each allowed table.

    Design §15 step 4:
      - DESCRIBE on the ``Database`` resource (no grant option) so the BI
        role can see ``customer360`` in Glue / Athena listings.
      - SELECT on each table in :data:`ALLOWED_BI_TABLES`.

    Step 6: log ``"Skipping %s for bi_role (denied)"`` for each table in
    :data:`DENIED_BI_TABLES`. No LF API call is emitted for denied tables —
    the absence of a grant is what denies access. Logging the intent
    keeps the denial auditable from re-reading the script output.

    The BI role's access to ``customers`` is NOT granted here — it is
    granted via the data-cell filter in :func:`ensure_bi_data_filter`
    (task 3.9), so ``customers`` is intentionally not in
    :data:`ALLOWED_BI_TABLES` and must not appear as a direct
    ``Table`` SELECT grant from this function.

    Validates Requirements 4.1 (BI sees DB), 4.2 (BI reads allowed
    business tables), 4.5 (denied tables are denied by omission).
    """
    bi = as_iam_principal(cfg.bi_role_arn)
    db_resource = {"Database": {"Name": cfg.glue_database}}

    logger.info(
        "Granting BI role %s DESCRIBE on database %s",
        cfg.bi_role_arn,
        cfg.glue_database,
    )
    grant(
        lf,
        principal=bi,
        resource=db_resource,
        permissions=["DESCRIBE"],
        grant_option=False,
        dry_run=dry_run,
    )

    for table in ALLOWED_BI_TABLES:
        logger.info(
            "Granting BI role %s SELECT on table %s.%s",
            cfg.bi_role_arn,
            cfg.glue_database,
            table,
        )
        tbl_resource = {
            "Table": {
                "DatabaseName": cfg.glue_database,
                "Name": table,
            }
        }
        grant(
            lf,
            principal=bi,
            resource=tbl_resource,
            permissions=["SELECT"],
            grant_option=False,
            dry_run=dry_run,
        )

    for denied in DENIED_BI_TABLES:
        logger.info("Skipping %s for bi_role (denied)", denied)


def ensure_bi_data_filter(lf, cfg: LFConfig, dry_run: bool) -> None:
    """Create-or-reconcile the BI data-cell filter on ``customers`` and
    grant ``SELECT`` on the filter (not the table) to the BI role.

    Implements design §15 step 5 + §16 idempotency:

    1. Build the desired filter per §Data Models — LF Data Cell Filter:
       all rows, all columns *except* :data:`PII_EXCLUDED_COLUMNS`
       (``email``, ``first_name``, ``last_name``).
    2. Call ``create_data_cells_filter(TableData=desired)``.
    3. On ``AlreadyExistsException``: fetch via ``get_data_cells_filter``
       and compare with :func:`filter_matches`. If it matches, no-op.
       Otherwise ``delete_data_cells_filter`` + re-create, and log at
       WARNING — operators need to see spec drifts, they are the only
       observable signal that someone (or a previous version of this
       script) left a divergent filter in the account.
    4. Grant ``SELECT`` on the ``DataCellsFilter`` resource to
       ``cfg.bi_role_arn``.

    This function deliberately NEVER grants ``SELECT`` on the
    ``customers`` ``Table`` resource directly — the filter is the *only*
    access path the BI role has to that table (Req 4.4). Granting on
    the table would leak the PII columns the filter is designed to hide.

    ``dry_run=True`` routes mutations through :func:`log_dry_run` and
    :func:`grant`'s existing short-circuit, so no ``CreateDataCellsFilter``,
    ``DeleteDataCellsFilter``, or ``GrantPermissions`` call is emitted.

    Validates Requirements 4.3, 4.4, 11.3, 11.4.
    """
    desired_table_data = {
        "TableCatalogId": cfg.account_id,
        "DatabaseName": cfg.glue_database,
        "TableName": BI_FILTERED_TABLE,
        "Name": BI_FILTER_NAME,
        "RowFilter": {"AllRowsWildcard": {}},
        "ColumnWildcard": {
            "ExcludedColumnNames": list(PII_EXCLUDED_COLUMNS),
        },
    }
    filter_label = (
        f"{cfg.glue_database}.{BI_FILTERED_TABLE}.{BI_FILTER_NAME}"
    )

    if dry_run:
        log_dry_run(
            f"would CreateDataCellsFilter {filter_label} "
            f"excluding {PII_EXCLUDED_COLUMNS}"
        )
    else:
        try:
            lf.create_data_cells_filter(TableData=desired_table_data)
            logger.info("Created data-cell filter %s", filter_label)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code != "AlreadyExistsException":
                raise

            existing_response = lf.get_data_cells_filter(
                TableCatalogId=cfg.account_id,
                DatabaseName=cfg.glue_database,
                TableName=BI_FILTERED_TABLE,
                Name=BI_FILTER_NAME,
            )
            # Older SDKs wrap the filter body under "Cell"; newer ones
            # return the fields flat. filter_matches handles both shapes,
            # but we unwrap the outer envelope here so the comparison is
            # between two TableData-shaped dicts.
            existing = (
                existing_response.get("Cell")
                or existing_response.get("TableData")
                or existing_response
            )

            if filter_matches(existing, {"TableData": desired_table_data}):
                logger.info(
                    "Data-cell filter %s already matches desired spec",
                    filter_label,
                )
            else:
                # WARNING (not INFO) because a drift here means the
                # existing filter did not match what the design says we
                # want — operators should be able to grep the deploy log
                # for this line and understand that the filter was
                # replaced. Ties in with EXIT_FILTER_MISMATCH semantics.
                logger.warning(
                    "Replacing data-cell filter %s: desired spec differs "
                    "from existing (excluded=%s)",
                    filter_label,
                    PII_EXCLUDED_COLUMNS,
                )
                lf.delete_data_cells_filter(
                    TableCatalogId=cfg.account_id,
                    DatabaseName=cfg.glue_database,
                    TableName=BI_FILTERED_TABLE,
                    Name=BI_FILTER_NAME,
                )
                lf.create_data_cells_filter(TableData=desired_table_data)
                logger.info("Recreated data-cell filter %s", filter_label)

    bi = as_iam_principal(cfg.bi_role_arn)
    filter_resource = {
        "DataCellsFilter": {
            "TableCatalogId": cfg.account_id,
            "DatabaseName": cfg.glue_database,
            "TableName": BI_FILTERED_TABLE,
            "Name": BI_FILTER_NAME,
        }
    }
    logger.info(
        "Granting BI role %s SELECT on data-cell filter %s",
        cfg.bi_role_arn,
        filter_label,
    )
    grant(
        lf,
        principal=bi,
        resource=filter_resource,
        permissions=["SELECT"],
        grant_option=False,
        dry_run=dry_run,
    )


def maybe_disable_iam_allowed_principals(
    lf, cfg: LFConfig, enabled: bool, dry_run: bool
) -> None:
    """Revoke IAMAllowedPrincipals from each customer360 table if requested.

    When ``enabled`` is False (the default), this function is a no-op —
    never calls ``revoke_permissions``. Property 6 (scope preservation)
    depends on this: the script must not revoke anything outside
    IAMAllowedPrincipals, and must only revoke IAMAllowedPrincipals when
    the operator explicitly asks via ``--disable-iam-allowed-principals``.

    When ``enabled`` is True, iterates over ``[BI_FILTERED_TABLE,
    *DENIED_BI_TABLES, *ALLOWED_BI_TABLES]`` and issues a
    ``revoke_permissions`` call on each table's IAMAllowedPrincipals grant
    with ``Permissions=["ALL"]``. Tolerates ``EntityNotFoundException``
    (idempotent — grant not present means there is nothing to revoke).

    Dry-run routes each planned revoke through :func:`log_dry_run` and
    skips the API call.

    Validates Requirement 11.5.
    """
    if not enabled:
        logger.info(
            "IAMAllowedPrincipals untouched (use --disable-iam-allowed-principals "
            "to revoke)"
        )
        return

    iam_allowed = {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"}
    tables = [BI_FILTERED_TABLE, *DENIED_BI_TABLES, *ALLOWED_BI_TABLES]

    for table in tables:
        resource = {
            "Table": {
                "DatabaseName": cfg.glue_database,
                "Name": table,
            }
        }
        if dry_run:
            log_dry_run(
                f"would RevokePermissions IAMAllowedPrincipals ALL on "
                f"{cfg.glue_database}.{table}"
            )
            continue
        try:
            lf.revoke_permissions(
                Principal=iam_allowed,
                Resource=resource,
                Permissions=["ALL"],
                PermissionsWithGrantOption=[],
            )
            logger.info(
                "Revoked IAMAllowedPrincipals ALL on %s.%s",
                cfg.glue_database,
                table,
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "EntityNotFoundException":
                logger.info(
                    "IAMAllowedPrincipals grant not present on %s.%s; skipping",
                    cfg.glue_database,
                    table,
                )
                continue
            raise


def _revoke_with_tolerance(
    lf,
    principal: dict,
    resource: dict,
    permissions: list[str],
    grant_option: list[str] | None,
    label: str,
    dry_run: bool,
) -> None:
    """Call ``revoke_permissions``, tolerating ``EntityNotFoundException``.

    Helper for :func:`run_revoke` — every revoke issued during teardown is
    best-effort: a missing grant on re-run, after partial teardown, or
    after manual edits should not stop the teardown from proceeding
    (design §Teardown: "best-effort revoke").

    ``label`` is a short human-readable description used in the log line
    so operators can read the teardown log top-to-bottom and see which
    grant each revoke corresponds to without having to decode the raw
    boto3 Resource dicts.

    ``grant_option`` mirrors the ``PermissionsWithGrantOption`` list that
    was passed on the original grant — LF's RevokePermissions takes the
    same argument and uses it to decide whether it's revoking the grant
    option or the underlying permission. Passing ``None`` means "no
    grant option to revoke" (matches ``grant_option=False`` on the
    original grant).
    """
    if dry_run:
        log_dry_run(
            f"would RevokePermissions {label} principal={principal} "
            f"resource={resource} permissions={permissions}"
        )
        return
    try:
        lf.revoke_permissions(
            Principal=principal,
            Resource=resource,
            Permissions=list(permissions),
            PermissionsWithGrantOption=(
                list(grant_option) if grant_option else []
            ),
        )
        logger.info("Revoked %s", label)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "EntityNotFoundException":
            # Tolerate: the grant was already gone (re-run, manual edit,
            # or the resource no longer exists). The teardown still
            # succeeds for every other revoke.
            logger.info("No %s grant to revoke; skipping", label)
            return
        raise


def run_revoke(lf, cfg: LFConfig, dry_run: bool) -> None:
    """Best-effort revoke of every grant this script would have issued.

    Mirrors :func:`ensure_admin_permissions`, :func:`ensure_bi_permissions`,
    and :func:`ensure_bi_data_filter` in reverse, plus deletes the
    ``bi_customers_no_pii`` data-cell filter. Tolerates
    ``EntityNotFoundException`` at every step (design §Teardown: "stack
    deletion does not remove LF grants automatically. Teardown for this
    demo is acceptable as a best-effort revoke step").

    Order mirrors the inverse of ``run``'s ``ensure_*`` sequence:

    1. Admin DB-level ALL grant (with grant option).
    2. Admin Table-wildcard ALL grant (with grant option).
    3. BI DESCRIBE on the database.
    4. BI SELECT on each :data:`ALLOWED_BI_TABLES` table.
    5. BI SELECT on the data-cell filter resource.
    6. Delete the data-cell filter itself.

    Does **not** remove the admin from ``DataLakeAdmins`` — modifying
    account-wide LF settings as part of per-deployment teardown would
    be surprising and potentially hazardous (the admin ARN might still
    be needed by other stacks or ad-hoc queries). Operators who need to
    clear ``DataLakeAdmins`` should do so manually.

    Does **not** re-add IAMAllowedPrincipals grants that
    :func:`maybe_disable_iam_allowed_principals` may have revoked —
    re-granting ``ALL`` to IAMAllowedPrincipals is a policy change the
    operator needs to make consciously, not something a teardown should
    silently undo.

    ``dry_run=True`` routes every mutation through :func:`log_dry_run`
    and emits no mutating LF API calls, matching the Property 7
    guarantee the forward path provides.
    """
    admin = as_iam_principal(cfg.admin_role_arn)
    bi = as_iam_principal(cfg.bi_role_arn)

    # --- Inverse of ensure_admin_permissions -------------------------
    _revoke_with_tolerance(
        lf,
        principal=admin,
        resource={"Database": {"Name": cfg.glue_database}},
        permissions=["ALL"],
        grant_option=["ALL"],
        label=f"admin DB-ALL on {cfg.glue_database}",
        dry_run=dry_run,
    )
    _revoke_with_tolerance(
        lf,
        principal=admin,
        resource={
            "Table": {
                "DatabaseName": cfg.glue_database,
                "TableWildcard": {},
            }
        },
        permissions=["ALL"],
        grant_option=["ALL"],
        label=f"admin Table-wildcard ALL on {cfg.glue_database}",
        dry_run=dry_run,
    )

    # --- Inverse of ensure_glue_job_role_permissions -----------------
    glue_job = as_iam_principal(cfg.glue_job_role_arn)
    _revoke_with_tolerance(
        lf,
        principal=glue_job,
        resource={"Database": {"Name": cfg.glue_database}},
        permissions=["ALL"],
        grant_option=["ALL"],
        label=f"glue-etl DB-ALL on {cfg.glue_database}",
        dry_run=dry_run,
    )
    _revoke_with_tolerance(
        lf,
        principal=glue_job,
        resource={
            "Table": {
                "DatabaseName": cfg.glue_database,
                "TableWildcard": {},
            }
        },
        permissions=["ALL"],
        grant_option=["ALL"],
        label=f"glue-etl Table-wildcard ALL on {cfg.glue_database}",
        dry_run=dry_run,
    )

    # --- Inverse of ensure_ontology_builder_permissions --------------
    # Only run when the role was discovered this invocation. A caller
    # running --revoke on a stack where the ontology builder was never
    # deployed (or has been deleted already) will see
    # ``ontology_builder_role_arn is None`` here; skipping keeps teardown
    # idempotent. Grants issued against a now-deleted role can still be
    # cleaned up by passing the ARN manually via `aws lakeformation
    # revoke-permissions` — they are harmless but cosmetic.
    if cfg.ontology_builder_role_arn is not None:
        ontology = as_iam_principal(cfg.ontology_builder_role_arn)
        _revoke_with_tolerance(
            lf,
            principal=ontology,
            resource={"Database": {"Name": cfg.glue_database}},
            permissions=["DESCRIBE"],
            grant_option=None,
            label=f"ontology-builder DB-DESCRIBE on {cfg.glue_database}",
            dry_run=dry_run,
        )
        _revoke_with_tolerance(
            lf,
            principal=ontology,
            resource={
                "Table": {
                    "DatabaseName": cfg.glue_database,
                    "TableWildcard": {},
                }
            },
            permissions=["DESCRIBE"],
            grant_option=None,
            label=(
                "ontology-builder Table-wildcard DESCRIBE on "
                f"{cfg.glue_database}"
            ),
            dry_run=dry_run,
        )

    # --- Inverse of ensure_bi_permissions ----------------------------
    _revoke_with_tolerance(
        lf,
        principal=bi,
        resource={"Database": {"Name": cfg.glue_database}},
        permissions=["DESCRIBE"],
        grant_option=None,
        label=f"BI DB-DESCRIBE on {cfg.glue_database}",
        dry_run=dry_run,
    )
    for table in ALLOWED_BI_TABLES:
        _revoke_with_tolerance(
            lf,
            principal=bi,
            resource={
                "Table": {
                    "DatabaseName": cfg.glue_database,
                    "Name": table,
                }
            },
            permissions=["SELECT"],
            grant_option=None,
            label=f"BI SELECT on {cfg.glue_database}.{table}",
            dry_run=dry_run,
        )

    # --- Inverse of ensure_bi_data_filter ----------------------------
    # Revoke the filter grant first, then delete the filter itself.
    # Doing it in this order means a subsequent partial-teardown re-run
    # that finds the grant already gone (ENF-tolerated above) still has
    # a chance to delete the filter.
    _revoke_with_tolerance(
        lf,
        principal=bi,
        resource={
            "DataCellsFilter": {
                "TableCatalogId": cfg.account_id,
                "DatabaseName": cfg.glue_database,
                "TableName": BI_FILTERED_TABLE,
                "Name": BI_FILTER_NAME,
            }
        },
        permissions=["SELECT"],
        grant_option=None,
        label=f"BI SELECT on data-cell filter {BI_FILTER_NAME}",
        dry_run=dry_run,
    )

    if dry_run:
        log_dry_run(
            f"would DeleteDataCellsFilter "
            f"{cfg.glue_database}.{BI_FILTERED_TABLE}.{BI_FILTER_NAME}"
        )
    else:
        try:
            lf.delete_data_cells_filter(
                TableCatalogId=cfg.account_id,
                DatabaseName=cfg.glue_database,
                TableName=BI_FILTERED_TABLE,
                Name=BI_FILTER_NAME,
            )
            logger.info("Deleted data-cell filter %s", BI_FILTER_NAME)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "EntityNotFoundException":
                logger.info(
                    "Data-cell filter %s not present; skipping delete",
                    BI_FILTER_NAME,
                )
            else:
                raise

    logger.info("Teardown complete (best-effort revoke)")


# === Top-level orchestration ================================================

def parse_cli(argv: list[str]) -> argparse.Namespace:
    """Parse ``lf_setup.py`` command-line arguments.

    The full flag set mirrors design.md §14 — wrapper-facing flags
    (``--dry-run``, ``--revoke``, ``--disable-iam-allowed-principals``,
    ``--verbose``) plus the two required stack-identifying arguments
    (``--stack-name``, ``--region``) passed through by
    ``scripts/lf-setup.sh``.
    """
    parser = argparse.ArgumentParser(
        prog="lf_setup",
        description=(
            "Apply Lake Formation admin and BI grants to the customer360 "
            "Glue database based on CloudFormation stack outputs. "
            "Idempotent and safe to re-run."
        ),
    )
    parser.add_argument(
        "--stack-name",
        required=True,
        help="CloudFormation stack name (or ARN) whose outputs describe the deployment.",
    )
    parser.add_argument(
        "--region",
        required=True,
        help="AWS region where the stack and Lake Formation resources live.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Log the planned LF mutations but call no mutating API.",
    )
    parser.add_argument(
        "--disable-iam-allowed-principals",
        action="store_true",
        default=False,
        help=(
            "Additionally revoke the default IAMAllowedPrincipals grant on "
            "each customer360 table so only the script-granted principals "
            "can read them."
        ),
    )
    parser.add_argument(
        "--revoke",
        action="store_true",
        default=False,
        help="Best-effort revoke of everything this script would grant (teardown).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Enable DEBUG-level logging.",
    )
    return parser.parse_args(argv)


def run(
    cfg: LFConfig,
    dry_run: bool,
    disable_iam_allowed: bool,
    revoke: bool,
    region: str,
) -> None:
    """Orchestrate the LF setup pipeline.

    Calls each ``ensure_*`` helper in the order defined by design §15 —
    datalake admin → register resource → admin permissions →
    BI permissions → BI data-cell filter → IAMAllowedPrincipals cleanup —
    against a single ``boto3.client("lakeformation")`` constructed from
    ``region``. :func:`main` catches ``botocore.exceptions.ClientError``
    raised from any of these calls and maps it to :data:`EXIT_LF_API` per
    design §17.

    The ``revoke`` teardown path (task 3.14) delegates to
    :func:`run_revoke`, which inverts every grant this script would have
    issued and deletes the ``bi_customers_no_pii`` data-cell filter,
    tolerating ``EntityNotFoundException`` throughout. Stack deletion
    does not remove LF grants automatically, so ``--revoke`` is the
    documented best-effort cleanup path (design §Teardown).

    Parameters
    ----------
    cfg:
        Loaded :class:`LFConfig` (from ``load_config(stack_outputs)``).
    dry_run:
        When True, each helper routes its mutations through
        :func:`log_dry_run` and emits no mutating LF API calls. Property 7
        (dry-run safety) depends on this flag flowing through unchanged.
    disable_iam_allowed:
        Forwarded to :func:`maybe_disable_iam_allowed_principals`. When
        False (the default), IAMAllowedPrincipals grants are left alone.
    revoke:
        When True, runs the best-effort teardown (:func:`run_revoke`)
        instead of the forward ``ensure_*`` pipeline and returns.
    region:
        AWS region for the ``lakeformation`` client — passed through from
        the ``--region`` CLI flag.
    """
    lf = boto3.client("lakeformation", region_name=region)

    if revoke:
        logger.info(
            "Running teardown (--revoke) against %s", cfg.glue_database
        )
        run_revoke(lf, cfg, dry_run)
        return

    ensure_datalake_admin(lf, cfg.admin_role_arn, dry_run)
    # Caller self-registration: LF requires the *running principal* (not
    # just the admin_role_arn we just added) to be an LF admin before it
    # can issue `GrantPermissions`. Fresh accounts often fail the first
    # grant otherwise. See design §Open Questions — caller-privilege boot.
    caller_arn = ensure_caller_is_datalake_admin(lf, region, dry_run)
    if caller_arn:
        logger.info("Caller %s is now an LF data-lake admin", caller_arn)
    ensure_registered_resource(lf, cfg.data_bucket, dry_run)
    ensure_admin_permissions(lf, cfg, dry_run)
    ensure_glue_job_role_permissions(lf, cfg, dry_run)
    ensure_ontology_builder_permissions(lf, cfg, dry_run)
    ensure_bi_permissions(lf, cfg, dry_run)
    ensure_bi_data_filter(lf, cfg, dry_run)
    maybe_disable_iam_allowed_principals(lf, cfg, disable_iam_allowed, dry_run)

    # Summary block — helpful for operators reading the deploy log to
    # confirm at a glance what roles were touched, which tables the BI
    # role can reach, and which filter was reconciled. The dashes are
    # purely cosmetic separators that make the summary easy to grep.
    logger.info("=" * 60)
    logger.info("lf_setup summary (dry_run=%s)", dry_run)
    logger.info("  admin_role:        %s", cfg.admin_role_arn)
    logger.info("  bi_role:           %s", cfg.bi_role_arn)
    logger.info("  glue_etl_role:     %s", cfg.glue_job_role_arn)
    logger.info(
        "  ontology_role:     %s",
        cfg.ontology_builder_role_arn or "(not discovered — skipped)",
    )
    logger.info("  database:          %s", cfg.glue_database)
    logger.info("  bi allowed tables: %s", ", ".join(ALLOWED_BI_TABLES))
    logger.info("  bi denied tables:  %s", ", ".join(DENIED_BI_TABLES))
    logger.info(
        "  bi filter:         %s on %s excluding %s",
        BI_FILTER_NAME,
        BI_FILTERED_TABLE,
        ", ".join(PII_EXCLUDED_COLUMNS),
    )
    logger.info("=" * 60)


def main(argv: list[str]) -> int:
    """Entry point for ``python -m scripts.lf_setup`` and the shell wrapper.

    Parses the CLI, configures logging, reads CloudFormation stack outputs
    into an :class:`LFConfig`, then hands off to :func:`run` which issues
    the LF API calls. Exit code mapping follows design §17:

    * config load failures (missing outputs, malformed ARN,
      ``describe_stacks`` error) → :data:`EXIT_CONFIG`;
    * LF ``ClientError`` surfaced from any ``ensure_*`` helper →
      :data:`EXIT_LF_API`, with the failing operation name logged;
    * everything else → :data:`EXIT_OK`.
    """
    args = parse_cli(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logger.info(
        "lf_setup invoked for stack=%s region=%s "
        "(dry_run=%s, disable_iam_allowed=%s, revoke=%s)",
        args.stack_name,
        args.region,
        args.dry_run,
        args.disable_iam_allowed_principals,
        args.revoke,
    )

    try:
        outputs = get_stack_outputs(args.stack_name, args.region)
        cfg = load_config(outputs, region=args.region)
    except LFSetupError as exc:
        logger.error(str(exc))
        return EXIT_CONFIG
    except ClientError as exc:
        # Stack not found, access denied, etc. all land here. The underlying
        # message is already descriptive; surface it verbatim under the
        # config exit code since load_config never ran.
        logger.error("describe_stacks failed: %s", exc)
        return EXIT_CONFIG

    logger.info(
        "Loaded config: admin=%s bi=%s ontology=%s bucket=%s db=%s",
        cfg.admin_role_arn,
        cfg.bi_role_arn,
        cfg.ontology_builder_role_arn or "(not discovered)",
        cfg.data_bucket,
        cfg.glue_database,
    )

    try:
        run(
            cfg,
            dry_run=args.dry_run,
            disable_iam_allowed=args.disable_iam_allowed_principals,
            revoke=args.revoke,
            region=args.region,
        )
    except ClientError as exc:
        # design §17: "LF API error we cannot tolerate ... Print the
        # boto3 ClientError message and the operation it happened on."
        # ``operation_name`` is a first-class attribute on ClientError in
        # modern botocore; fall back to "?" just in case a future
        # botocore drops it.
        op = getattr(exc, "operation_name", None) or "?"
        logger.error(
            "Lake Formation API call failed on %s: %s", op, exc
        )
        return EXIT_LF_API

    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
