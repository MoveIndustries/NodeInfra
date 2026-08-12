#!/usr/bin/env python3
"""
Deployment configuration for Movement validator cluster.

This script intelligently deploys validator, VFN, and optionally fullnode
with correct service type configuration based on the topology.

Supported topologies:
- Validator only: Validator (ClusterIP)
- Validator + VFN: Validator (ClusterIP), VFN (LoadBalancer)
- Validator + VFN + Fullnode: Validator (ClusterIP), VFN (ClusterIP), Fullnode (LoadBalancer)
"""

from __future__ import annotations

import sys
from pathlib import Path

# Add parent directory to path to import tools
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools import ClusterManager, HelmManager, error, info, run_deployment_cli, success

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parents[1]
CHART_DIR = ROOT_DIR / "charts" / "movement-node"
PROMETHEUS_AGENT_CHART_DIR = ROOT_DIR / "charts" / "prometheus-agent"

# Default VFN connection keys (validator's fullnode-network identity)
# These are used for the internal V ↔ VFN private connection
DEFAULT_VFN_VALIDATOR_PEER_ID = "00000000000000000000000000000000e69cd8cc265c49039cd0087df05e2348"
DEFAULT_VFN_VALIDATOR_PRIVATE_KEY = "a1e405b4f75426774d43b3bf2e71424600f35de68fb9f9d7cc3e68bb88e1bf80"
DEFAULT_VFN_VALIDATOR_PUBKEY = "f79b64e7812ce3c903727ba19938cf18731dfa3a3262456be704cd592d5a4f46"


def create_validator_secret_from_aws_sm(
    namespace: str,
    secret_name: str,
    aws_secret_name: str,
    secret_key: str,
    region: str,
    profile: str | None = None,
) -> None:
    """Create Kubernetes secret from AWS Secrets Manager."""
    try:
        import boto3
        from kubernetes import client, config

        info(f"Reading identity from AWS Secrets Manager: {aws_secret_name}")

        if profile:
            session = boto3.Session(profile_name=profile)
            sm_client = session.client("secretsmanager", region_name=region)
        else:
            sm_client = boto3.client("secretsmanager", region_name=region)
        response = sm_client.get_secret_value(SecretId=aws_secret_name)
        secret_data = response["SecretString"]

        config.load_kube_config()
        v1 = client.CoreV1Api()

        try:
            v1.read_namespaced_secret(secret_name, namespace)
            info(f"  Secret '{secret_name}' already exists in namespace '{namespace}'")
            return
        except client.exceptions.ApiException as e:
            if e.status != 404:
                raise

        k8s_secret = client.V1Secret(
            metadata=client.V1ObjectMeta(name=secret_name),
            string_data={secret_key: secret_data},
            type="Opaque",
        )

        v1.create_namespaced_secret(namespace, k8s_secret)
        success(f"✅ Created Kubernetes secret '{secret_name}' from AWS Secrets Manager")

    except Exception as e:
        error(f"Failed to create secret from AWS Secrets Manager: {e}")
        raise


def create_identity_secret_from_local_file(
    namespace: str,
    secret_name: str,
    local_file_path: Path,
    secret_key: str,
) -> bool:
    """Create Kubernetes secret from a local identity file.

    Args:
        namespace: Kubernetes namespace
        secret_name: Name for the Kubernetes secret
        local_file_path: Path to the local identity file
        secret_key: Key name in the secret (e.g., 'validator-identity.yaml')

    Returns:
        True if secret was created or already exists, False if local file not found
    """
    try:
        from kubernetes import client, config

        # Connect to Kubernetes
        config.load_kube_config()
        v1 = client.CoreV1Api()

        # Check if secret already exists
        try:
            v1.read_namespaced_secret(secret_name, namespace)
            info(f"  Secret '{secret_name}' already exists in namespace '{namespace}'")
            return True
        except client.exceptions.ApiException as e:
            if e.status != 404:
                raise

        # Check if local file exists
        if not local_file_path.exists():
            info(f"  Local file not found: {local_file_path}")
            return False

        info(f"Reading identity from local file: {local_file_path}")
        secret_data = local_file_path.read_text()

        # Create Kubernetes secret using string_data (no base64 encoding needed)
        k8s_secret = client.V1Secret(
            metadata=client.V1ObjectMeta(name=secret_name),
            string_data={secret_key: secret_data},
            type="Opaque",
        )

        v1.create_namespaced_secret(namespace, k8s_secret)
        success(f"✅ Created Kubernetes secret '{secret_name}' from local file")
        return True

    except Exception as e:
        error(f"Failed to create secret from local file: {e}")
        raise


def build_terraform_vars(env_vars: dict) -> dict:
    """Map environment variables to Terraform variables."""
    variables = {}

    validator_name = env_vars.get("VALIDATOR_NAME", "validator-01")
    variables["validator_name"] = validator_name
    if "AWS_REGION" in env_vars:
        variables["region"] = env_vars["AWS_REGION"]
    if "VPC_CIDR" in env_vars:
        variables["vpc_cidr"] = env_vars["VPC_CIDR"]

    # DNS configuration
    enable_dns = env_vars.get("ENABLE_DNS", "false").lower() in ("true", "1", "yes")
    variables["enable_dns"] = enable_dns
    if enable_dns and "DNS_ZONE_NAME" in env_vars:
        variables["dns_zone_name"] = env_vars["DNS_ZONE_NAME"]
    else:
        variables["dns_zone_name"] = ""

    # Node configuration
    if "NODE_INSTANCE_TYPES" in env_vars:
        variables["node_instance_types"] = [
            t.strip() for t in env_vars["NODE_INSTANCE_TYPES"].split(",")
        ]

    # Node root disk size (GB). Defaults to 100G if not specified.
    # Parse values like "100Gi" or "100G".
    disk_size_raw = env_vars.get("NODE_DISK_SIZE", "100")
    if disk_size_raw:
        digits = "".join(ch for ch in str(disk_size_raw).strip() if ch.isdigit())
        if digits:
            variables["node_disk_size"] = int(digits)

    # Node sizing based on topology
    deploy_vfn = env_vars.get("DEPLOY_VFN", "true").lower() in ("true", "1", "yes")
    deploy_fullnode = env_vars.get("DEPLOY_FULLNODE", "false").lower() in ("true", "1", "yes")

    # Calculate required nodes
    node_count = 1  # Validator
    if deploy_vfn:
        node_count += 1
    if deploy_fullnode:
        node_count += 1

    variables["node_desired_size"] = node_count
    variables["node_min_size"] = node_count
    variables["node_max_size"] = node_count + 2
    variables["tags"] = {"Validator": validator_name}

    return variables


def normalize_storage_size(size: str) -> str:
    """Normalize storage units for Kubernetes quantities.

    Treat plain `G`/`g` suffix as `Gi` to avoid immutable PVC diffs like 2000Gi -> 2T.
    """
    raw = str(size).strip()
    if raw.lower().endswith("gi") or raw.lower().endswith("ti"):
        return raw
    if raw.lower().endswith("g"):
        return f"{raw[:-1]}Gi"
    if raw.lower().endswith("t"):
        return f"{raw[:-1]}Ti"
    return raw


def normalize_hex(value: str, *, with_0x: bool = False) -> str:
    """Normalize hex strings for Helm values and network addresses."""
    normalized = str(value).strip()
    if normalized.lower().startswith("0x"):
        normalized = normalized[2:]
    return f"0x{normalized}" if with_0x else normalized


def get_required_env(env_vars: dict, key: str) -> str:
    """Fetch a required environment value and fail fast if missing."""
    value = str(env_vars.get(key, "")).strip()
    if not value:
        raise ValueError(f"Missing required env var: {key}")
    return value


def get_required_env_with_fallback(env_vars: dict, key: str, fallback_key: str) -> str:
    """Fetch a required env var with a backward-compatible fallback key."""
    value = str(env_vars.get(key, "")).strip()
    if value:
        return value
    fallback = str(env_vars.get(fallback_key, "")).strip()
    if fallback:
        return fallback
    raise ValueError(f"Missing required env var: {key} (or fallback {fallback_key})")


def deploy_node(
    helm,
    node_type: str,
    node_name: str,
    namespace: str,
    validator_name: str,
    env_vars: dict,
    service_type: str | None = None,
    validator_service: str | None = None,
    vfn_service: str | None = None,
    validator_keys_secret: str | None = None,
    vfn_keys_secret: str | None = None,
) -> None:
    """Deploy a single node with appropriate configuration."""
    info(f"Deploying {node_type}: {node_name}")

    bootstrap_s3_enabled = env_vars.get("BOOTSTRAP_S3_ENABLED", "true").lower() in (
        "true",
        "1",
        "yes",
    )
    bootstrap_s3_bucket = str(env_vars.get("BOOTSTRAP_S3_BUCKET", "")).strip()
    bootstrap_s3_prefix = str(env_vars.get("BOOTSTRAP_S3_PREFIX", "")).strip().strip("/")
    bootstrap_s3_region = str(
        env_vars.get("BOOTSTRAP_S3_REGION", env_vars.get("AWS_REGION", "us-east-1"))
    ).strip()

    # Docker image configuration (defaults match values.yaml)
    docker_image_repo = env_vars.get(
        "DOCKER_IMAGE_REPOSITORY", "ghcr.io/movement-network/aptos-node"
    ).strip()
    docker_image_tag = env_vars.get("DOCKER_IMAGE_TAG", "latest").strip()
    network_name = str(env_vars.get("NETWORK_NAME", "testnet")).strip()
    chain_id = str(env_vars.get("CHAIN_ID", "250")).strip()

    # Base configuration with S3 bootstrap for all nodes
    set_values = {
        "node.type": node_type,
        "node.name": node_name,
        "image.repository": docker_image_repo,
        "image.tag": docker_image_tag,
        "network.name": network_name,
        "network.chainId": chain_id,
        "storage.create": "true" if node_type == "validator" else "false",
        "storage.storageClassName": "gp3",
        "storage.parameters.type": "gp3",
        "storage.parameters.iops": "6000",
        "storage.parameters.throughput": "500",
        # S3 bootstrap can be overridden per validator via .env
        "bootstrap.enabled": "true" if bootstrap_s3_enabled else "false",
        "bootstrap.s3.bucket": bootstrap_s3_bucket,
        "bootstrap.s3.prefix": bootstrap_s3_prefix,
        "bootstrap.s3.region": bootstrap_s3_region,
        "service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-type": "nlb",
        "service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-scheme": "internet-facing",
        "service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-additional-resource-tags": f"Validator={validator_name}",
        "storage.parameters.tagSpecification_1": f"Validator={validator_name}",
    }

    node_env_prefix = {
        "validator": "VALIDATOR",
        "vfn": "VFN",
        "fullnode": "FULLNODE",
    }[node_type]

    # Per-node resource overrides from .env (fallbacks remain chart defaults)
    resource_overrides = {
        f"{node_env_prefix}_CPU_REQUEST": "resources.requests.cpu",
        f"{node_env_prefix}_CPU_LIMIT": "resources.limits.cpu",
        f"{node_env_prefix}_MEMORY_REQUEST": "resources.requests.memory",
        f"{node_env_prefix}_MEMORY_LIMIT": "resources.limits.memory",
    }
    for env_key, helm_key in resource_overrides.items():
        if env_key in env_vars and env_vars[env_key]:
            set_values[helm_key] = str(env_vars[env_key])

    # Per-node PVC size from .env, defaulting to 2000G if unset
    pvc_size_key = f"{node_env_prefix}_STORAGE_SIZE"
    if pvc_size_key in env_vars and env_vars[pvc_size_key]:
        set_values["storage.size"] = normalize_storage_size(str(env_vars[pvc_size_key]))
    else:
        set_values["storage.size"] = "2000Gi"

    # Override service type if specified
    if service_type:
        set_values["service.type"] = service_type
        info(f"  Service type: {service_type}")

    # Node-specific configuration
    if node_type == "validator":
        if not validator_keys_secret:
            raise ValueError("validator_keys_secret required for validator deployment")
        # VFN connection keys (optional, use defaults if not provided)
        vfn_validator_peer_id = normalize_hex(
            env_vars.get("VFN_VALIDATOR_PEER_ID", DEFAULT_VFN_VALIDATOR_PEER_ID)
        )
        vfn_validator_private_key = normalize_hex(
            env_vars.get("VFN_VALIDATOR_PRIVATE_KEY")
            or env_vars.get("VFN_VALIDATOR_PUBKEY")
            or DEFAULT_VFN_VALIDATOR_PRIVATE_KEY
        )
        set_values["validator.identity.existingSecret"] = validator_keys_secret
        set_values["validator.vfn.vfnPeerId"] = vfn_validator_peer_id
        set_values["validator.vfn.vfnPrivateKey"] = vfn_validator_private_key
        set_values["genesis.enabled"] = "true"

    elif node_type == "vfn":
        if not validator_service:
            raise ValueError("validator_service required for VFN deployment")
        if not vfn_keys_secret:
            raise ValueError("vfn_keys_secret required for VFN deployment")
        # VFN connection keys (optional, use defaults if not provided)
        vfn_validator_peer_id = normalize_hex(
            env_vars.get("VFN_VALIDATOR_PEER_ID", DEFAULT_VFN_VALIDATOR_PEER_ID)
        )
        vfn_validator_pubkey = normalize_hex(
            env_vars.get("VFN_VALIDATOR_PUBKEY", DEFAULT_VFN_VALIDATOR_PUBKEY)
        )
        set_values["vfn.identity.existingSecret"] = vfn_keys_secret
        set_values["vfn.validator.serviceName"] = validator_service
        set_values["vfn.validator.namespace"] = namespace
        set_values["vfn.validator.vfnPeerId"] = vfn_validator_peer_id
        set_values["vfn.validator.vfnNetworkPublicKey"] = vfn_validator_pubkey
        set_values["genesis.enabled"] = "true"

    elif node_type == "fullnode":
        vfn_fullnode_peer_id = normalize_hex(get_required_env(env_vars, "VFN_FULLNODE_PEER_ID"))
        vfn_fullnode_pubkey = normalize_hex(get_required_env(env_vars, "VFN_FULLNODE_PUBKEY"))
        if vfn_service:
            # Configure to sync from VFN in same cluster
            info(f"  Upstream: {vfn_service}")
            set_values["fullnode.seeds[0].peerId"] = vfn_fullnode_peer_id
            set_values["fullnode.seeds[0].addresses[0]"] = (
                f"/dns/{vfn_service}.{namespace}.svc.cluster.local/tcp/6182/"
                f"noise-ik/{vfn_fullnode_pubkey}/handshake/0"
            )
        set_values["genesis.enabled"] = "true"

    # Deploy with Helm
    config_file = ROOT_DIR / "charts" / "movement-node" / "files" / f"{node_type}.yaml"

    helm.upgrade_install(
        release_name=node_name,
        namespace=namespace,
        create_namespace=True,
        reset_values=True,
        set_values=set_values,
        set_files={"config.inline": config_file} if config_file.exists() else None,
    )

    success(f"{node_type.upper()} '{node_name}' deployed successfully")


def deploy_prometheus_agent(
    env_vars: dict,
    namespace: str,
    cluster_name: str,
) -> None:
    """Deploy Prometheus Agent for metrics collection and push to Mimir."""
    from tools.helm import HelmManager

    info("Deploying Prometheus Agent for metrics push")

    # Get Mimir configuration
    mimir_url = env_vars.get("MIMIR_URL", "").strip()
    mimir_username = env_vars.get("MIMIR_USERNAME", "").strip()
    mimir_password = env_vars.get("MIMIR_PASSWORD", "").strip()

    if not mimir_url:
        error("MIMIR_URL not set, skipping Prometheus Agent deployment")
        return

    if not mimir_username or not mimir_password:
        error("MIMIR_USERNAME or MIMIR_PASSWORD not set, skipping Prometheus Agent deployment")
        return

    region = env_vars.get("AWS_REGION", "us-east-1")
    environment = env_vars.get("NETWORK_NAME", "testnet")

    set_values = {
        "externalLabels.cluster": cluster_name,
        "externalLabels.environment": environment,
        "externalLabels.region": region,
        "remoteWrite.url": mimir_url,
        "remoteWrite.basicAuth.username": mimir_username,
        "remoteWrite.basicAuth.password": mimir_password,
        "scrape.namespaces": namespace,
    }

    helm = HelmManager(PROMETHEUS_AGENT_CHART_DIR)
    helm.upgrade_install(
        release_name="prometheus-agent",
        namespace=namespace,
        create_namespace=False,
        reset_values=True,
        set_values=set_values,
    )

    success("Prometheus Agent deployed successfully")


def deploy(env_vars: dict, force_create: bool, validate: bool, terraform_dir: Path | None = None) -> None:
    """Deploy validator cluster with intelligent topology handling."""
    tf_dir = terraform_dir or SCRIPT_DIR
    cluster = ClusterManager(tf_dir, CHART_DIR, ROOT_DIR)

    # Get topology configuration
    deploy_vfn = env_vars.get("DEPLOY_VFN", "true").lower() in ("true", "1", "yes")
    deploy_fullnode = env_vars.get("DEPLOY_FULLNODE", "false").lower() in ("true", "1", "yes")

    # Deployment names
    validator_name = env_vars.get("VALIDATOR_NAME", "validator-01")
    vfn_name = env_vars.get("VFN_NAME", "vfn-01")
    fullnode_name = env_vars.get("FULLNODE_NAME", "fullnode-01")
    namespace = env_vars.get("NAMESPACE", "movement-l1")
    validator_keys_secret = env_vars.get("VALIDATOR_KEYS_SECRET", "validator-identity")
    vfn_keys_secret = env_vars.get("VFN_KEYS_SECRET", "vfn-identity")

    # Display deployment plan
    info("Deployment Topology:")
    info(f"  Validator: {validator_name} (ClusterIP - private)")
    if deploy_vfn and deploy_fullnode:
        info(f"  VFN: {vfn_name} (ClusterIP - private)")
        info(f"  Fullnode: {fullnode_name} (LoadBalancer - public)")
        info("  → 3-tier setup: External clients access fullnode")
    elif deploy_vfn:
        info(f"  VFN: {vfn_name} (LoadBalancer - public)")
        info("  → 2-tier setup: External clients access VFN")
    else:
        info("  → Validator-only setup: No public access")

    # Step 1: Provision infrastructure
    terraform_vars = build_terraform_vars(env_vars)
    outputs = cluster.terraform.get_outputs() or {}
    # Check if validator should be public (for cross-cluster validator communication)
    validator_public = env_vars.get("VALIDATOR_PUBLIC", "false").lower() in ("true", "1", "yes")
    validator_service_type = "LoadBalancer" if validator_public else "ClusterIP"

    # Display deployment plan
    info("Deployment Topology:")
    validator_access = "LoadBalancer - public" if validator_public else "ClusterIP - private"
    info(f"  Validator: {validator_name} ({validator_access})")
    if deploy_vfn and deploy_fullnode:
        info(f"  VFN: {vfn_name} (ClusterIP - private)")
        info(f"  Fullnode: {fullnode_name} (LoadBalancer - public)")
        info("  → 3-tier setup: External clients access fullnode")
    elif deploy_vfn:
        info(f"  VFN: {vfn_name} (LoadBalancer - public)")
        info("  → 2-tier setup: External clients access VFN")
    else:
        validator_note = "Public for P2P" if validator_public else "No public access"
        info(f"  → Validator-only setup: {validator_note}")

    # Step 1: Provision infrastructure
    terraform_vars = build_terraform_vars(env_vars)
    outputs = cluster.terraform.get_outputs() or {}

    if not force_create and outputs:
        info("Infrastructure already exists, skipping Terraform")
    else:
        cluster.terraform.init(upgrade=True)
        cluster.terraform.validate()
        var_args = cluster.terraform.build_var_args(terraform_vars)
        cluster.terraform.apply(var_args=var_args, auto_approve=True)
        outputs = cluster.terraform.get_outputs()

    # Update kubeconfig
    cluster_name = outputs.get(
        "cluster_name", f"{env_vars.get('VALIDATOR_NAME', 'validator')}-cluster"
    )
    region = outputs.get("region", env_vars.get("AWS_REGION", "us-east-1"))

    from tools.eks import EKSManager

    profile = env_vars.get("AWS_PROFILE")
    eks = EKSManager(cluster_name, region, profile)
    eks.wait_until_active()
    eks.update_kubeconfig()

    # Step 1.5: Create identity secrets — AWS Secrets Manager first, local file fallback
    info("\n" + "=" * 80)
    info("Creating Kubernetes Identity Secrets")
    info("=" * 80)

    def provision_identity(
        label: str,
        k8s_secret_name: str,
        secret_key: str,
        asm_env: str,
        file_env: str,
    ) -> None:
        asm_name = env_vars.get(asm_env, "").strip()
        local_file = env_vars.get(file_env, "").strip()

        if asm_name:
            create_validator_secret_from_aws_sm(
                namespace=namespace,
                secret_name=k8s_secret_name,
                aws_secret_name=asm_name,
                secret_key=secret_key,
                region=region,
                profile=profile,
            )
            return

        if local_file:
            ok = create_identity_secret_from_local_file(
                namespace=namespace,
                secret_name=k8s_secret_name,
                local_file_path=Path(local_file),
                secret_key=secret_key,
            )
            if not ok:
                error(
                    f"{label}: {file_env}={local_file} but file does not exist. "
                    f"Set {asm_env} to use AWS Secrets Manager or fix the path."
                )
                sys.exit(1)
            return

        error(
            f"{label}: no identity source configured. "
            f"Set {asm_env} (AWS Secrets Manager, preferred) or {file_env} (local file)."
        )
        sys.exit(1)

    provision_identity(
        label="Validator identity",
        k8s_secret_name=validator_keys_secret,
        secret_key="validator-identity.yaml",
        asm_env="VALIDATOR_KEYS_SECRET_NAME",
        file_env="VALIDATOR_IDENTITY_FILE",
    )

    if deploy_vfn:
        provision_identity(
            label="VFN identity",
            k8s_secret_name=vfn_keys_secret,
            secret_key="validator-full-node-identity.yaml",
            asm_env="VFN_KEYS_SECRET_NAME",
            file_env="VFN_IDENTITY_FILE",
        )

    # Step 2: Deploy nodes in order
    from tools.helm import HelmManager

    helm = HelmManager(CHART_DIR)

    # Deploy validator first (ClusterIP or LoadBalancer based on config)
    deploy_node(
        helm=helm,
        node_type="validator",
        node_name=validator_name,
        namespace=namespace,
        validator_name=validator_name,
        env_vars=env_vars,
        service_type=validator_service_type,
        validator_keys_secret=validator_keys_secret,
    )

    # Deploy VFN if requested
    if deploy_vfn:
        # VFN service type depends on whether fullnode is deployed
        vfn_service_type = "ClusterIP" if deploy_fullnode else "LoadBalancer"

        deploy_node(
            helm=helm,
            node_type="vfn",
            node_name=vfn_name,
            namespace=namespace,
            validator_name=validator_name,
            env_vars=env_vars,
            service_type=vfn_service_type,
            validator_service=validator_name,
            vfn_keys_secret=vfn_keys_secret,
        )

    # Deploy fullnode if requested
    if deploy_fullnode:
        deploy_node(
            helm=helm,
            node_type="fullnode",
            node_name=fullnode_name,
            namespace=namespace,
            validator_name=validator_name,
            env_vars=env_vars,
            service_type="LoadBalancer",
            vfn_service=vfn_name if deploy_vfn else None,
        )

    # Deploy Prometheus Agent if monitoring is enabled
    deploy_monitoring = env_vars.get("DEPLOY_MONITORING", "false").lower() in ("true", "1", "yes")
    if deploy_monitoring:
        deploy_prometheus_agent(
            env_vars=env_vars,
            namespace=namespace,
            cluster_name=validator_name,
        )

    # Step 3: Validation (if requested)
    if validate:
        from tools.validation import validate_deployment, wait_for_pods_ready

        info("\n" + "=" * 80)
        info("Validating All Nodes")
        info("=" * 80)

        # Build list of all deployed pods
        pods_to_check = [validator_name]
        if deploy_vfn:
            pods_to_check.append(vfn_name)
        if deploy_fullnode:
            pods_to_check.append(fullnode_name)

        # Wait for all pods and check their API health
        wait_for_pods_ready(
            namespace=namespace,
            pod_names=pods_to_check,
            timeout=3600,
            check_api_health=True,
        )

        # Final validation: check public endpoint if available
        if deploy_fullnode or deploy_vfn:
            validate_service = fullnode_name if deploy_fullnode else vfn_name

            info(f"\nValidating public endpoint: {validate_service}")
            validate_deployment(
                namespace=namespace,
                service_name=validate_service,
                pod_timeout=3600,
                lb_retries=60,
            )

    success("Deployment complete!")

    # Print access information
    info("\n" + "=" * 80)
    info("Access Information:")
    info("=" * 80)

    if deploy_fullnode:
        info("\n🌐 Public Access: Fullnode LoadBalancer")
        info(f"   Service: {fullnode_name}")
        info(f"   kubectl get svc {fullnode_name} -n {namespace}")
    elif deploy_vfn:
        info("\n🌐 Public Access: VFN LoadBalancer")
        info(f"   Service: {vfn_name}")
        info(f"   kubectl get svc {vfn_name} -n {namespace}")

    info("\n📊 Check pod status:")
    info(f"   kubectl get pods -n {namespace}")

    info("\n📝 View logs:")
    info(f"   kubectl logs {validator_name}-0 -n {namespace}")
    if deploy_vfn:
        info(f"   kubectl logs {vfn_name}-0 -n {namespace}")
    if deploy_fullnode:
        info(f"   kubectl logs {fullnode_name}-0 -n {namespace}")
    info("=" * 80 + "\n")

    return True


def destroy(env_vars: dict, terraform_dir: Path | None = None) -> None:
    """Destroy all deployed resources."""
    tf_dir = terraform_dir or SCRIPT_DIR
    cluster = ClusterManager(tf_dir, CHART_DIR, ROOT_DIR)
    helm = HelmManager(CHART_DIR)

    namespace = env_vars.get("NAMESPACE", "movement-l1")
    validator_name = env_vars.get("VALIDATOR_NAME", "validator-01")
    vfn_name = env_vars.get("VFN_NAME", "vfn-01")
    fullnode_name = env_vars.get("FULLNODE_NAME", "fullnode-01")
    deploy_vfn = env_vars.get("DEPLOY_VFN", "true").lower() in ("true", "1", "yes")
    deploy_fullnode = env_vars.get("DEPLOY_FULLNODE", "false").lower() in ("true", "1", "yes")

    # Uninstall Helm releases in reverse order
    deploy_monitoring = env_vars.get("DEPLOY_MONITORING", "false").lower() in ("true", "1", "yes")
    if deploy_monitoring:
        helm.uninstall("prometheus-agent", namespace)
    if deploy_fullnode:
        helm.uninstall(fullnode_name, namespace)
    if deploy_vfn:
        helm.uninstall(vfn_name, namespace)
    helm.uninstall(validator_name, namespace)

    # Destroy Terraform infrastructure
    terraform_vars = build_terraform_vars(env_vars)
    cluster.destroy(terraform_vars)


if __name__ == "__main__":
    sys.exit(run_deployment_cli(deploy, destroy, SCRIPT_DIR / ".env"))
