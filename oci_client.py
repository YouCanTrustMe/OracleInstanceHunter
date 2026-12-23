import time

import oci
import config

_image = {"id": None, "at": 0.0}
IMAGE_CACHE_S = 24 * 3600


def _read_ssh_public_key() -> str:
    with open(config.SSH_PUBLIC_KEY_PATH, "r") as f:
        return f.read().strip()


def _build_oci_config() -> dict:
    return {
        "user": config.OCI_USER,
        "fingerprint": config.OCI_FINGERPRINT,
        "tenancy": config.OCI_TENANCY,
        "region": config.OCI_REGION,
        "key_file": config.OCI_KEY_FILE,
    }


def _find_ubuntu_arm_image(compute: oci.core.ComputeClient) -> str:
    images = compute.list_images(
        compartment_id=config.COMPARTMENT_ID,
        operating_system="Canonical Ubuntu",
        operating_system_version="22.04",
        shape=config.SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise RuntimeError("No Ubuntu 22.04 image found for shape " + config.SHAPE)
    return images[0].id


def _image_id(compute: oci.core.ComputeClient) -> str:
    """Image to launch: IMAGE_ID, or the newest Ubuntu ARM image, looked up once a day
    (not on every attempt — fewer API calls, fewer 429 TooManyRequests)."""
    if config.IMAGE_ID:
        return config.IMAGE_ID
    if not _image["id"] or time.time() - _image["at"] > IMAGE_CACHE_S:
        _image.update(id=_find_ubuntu_arm_image(compute), at=time.time())
    return _image["id"]


def running_instance_names() -> set[str]:
    """Names of all instances currently RUNNING/PROVISIONING/STARTING."""
    oci_config = _build_oci_config()
    compute = oci.core.ComputeClient(oci_config)
    instances = compute.list_instances(compartment_id=config.COMPARTMENT_ID).data
    return {i.display_name for i in instances
            if i.lifecycle_state in ("RUNNING", "PROVISIONING", "STARTING")}


def find_existing_instance(instance_name: str = None) -> dict | None:
    instance_name = instance_name or config.INSTANCE_NAME
    oci_config = _build_oci_config()
    compute = oci.core.ComputeClient(oci_config)
    network = oci.core.VirtualNetworkClient(oci_config)

    instances = compute.list_instances(
        compartment_id=config.COMPARTMENT_ID,
        display_name=instance_name,
    ).data

    for inst in instances:
        if inst.lifecycle_state in ("RUNNING", "PROVISIONING", "STARTING"):
            vnic_attachments = compute.list_vnic_attachments(
                compartment_id=config.COMPARTMENT_ID,
                instance_id=inst.id,
            ).data
            public_ip = None
            if vnic_attachments:
                vnic = network.get_vnic(vnic_attachments[0].vnic_id).data
                public_ip = vnic.public_ip
            return {
                "name": inst.display_name,
                "public_ip": public_ip or "unknown",
                "region": config.OCI_REGION,
                "state": inst.lifecycle_state,
            }
    return None


_report_client = None


def capacity_status(availability_domain: str) -> str:
    """Compute capacity report for our shape and size in one AD: "AVAILABLE",
    "OUT_OF_HOST_CAPACITY", ... Read-only and on its own (generous) rate limit, not
    LaunchInstance's. One client, reused (built once: called every few seconds);
    no SDK retry, so a 429 reaches the scout and slows it down."""
    global _report_client
    if _report_client is None:
        _report_client = oci.core.ComputeClient(
            _build_oci_config(), retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(10, 25))
    m = oci.core.models
    details = m.CreateComputeCapacityReportDetails(
        compartment_id=config.OCI_TENANCY,  # the report wants the root compartment
        availability_domain=availability_domain,
        shape_availabilities=[m.CreateCapacityReportShapeAvailabilityDetails(
            instance_shape=config.SHAPE,
            instance_shape_config=m.CapacityReportInstanceShapeConfig(
                ocpus=config.OCPUS, memory_in_gbs=config.MEMORY_GB))])
    report = _report_client.create_compute_capacity_report(details).data
    return report.shape_availabilities[0].availability_status


def wait_for_public_ip(instance_id: str) -> str | None:
    """Best-effort: wait for RUNNING (up to 5 min) and fetch the public IP. Never
    raises. Not part of launch_instance: the hunter goes on to the next slot meanwhile."""
    try:
        oci_config = _build_oci_config()
        compute = oci.core.ComputeClient(oci_config)
        network = oci.core.VirtualNetworkClient(oci_config)
        oci.wait_until(
            compute,
            compute.get_instance(instance_id),
            "lifecycle_state",
            "RUNNING",
            max_wait_seconds=300,
        )
        vnic_attachments = compute.list_vnic_attachments(
            compartment_id=config.COMPARTMENT_ID,
            instance_id=instance_id,
        ).data
        if vnic_attachments:
            vnic = network.get_vnic(vnic_attachments[0].vnic_id).data
            return vnic.public_ip
    except Exception:
        pass
    return None


def launch_instance(instance_name: str = None, availability_domain: str = None) -> dict:
    """One LaunchInstance call. Returns as soon as OCI accepted it (the VM is still
    starting, no IP yet: wait_for_public_ip)."""
    instance_name = instance_name or config.INSTANCE_NAME
    availability_domain = availability_domain or config.AVAILABILITY_DOMAINS[0]
    oci_config = _build_oci_config()
    compute = oci.core.ComputeClient(oci_config)

    ssh_key = _read_ssh_public_key()
    image_id = _image_id(compute)

    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=availability_domain,
        compartment_id=config.COMPARTMENT_ID,
        display_name=instance_name,
        shape=config.SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=config.OCPUS,
            memory_in_gbs=config.MEMORY_GB,
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id,
            source_type="image",
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=config.SUBNET_ID,
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": ssh_key},
    )

    try:
        response = compute.launch_instance(details)
    except oci.exceptions.ServiceError as e:
        if e.status in (400, 404) and not config.IMAGE_ID and "image" in str(e.message).lower():
            _image["id"] = None  # the cached image was withdrawn — look it up again next time
        raise
    # The instance now exists: nothing below may raise, or the caller would retry
    # and create a duplicate.
    return {
        "name": instance_name,
        "id": response.data.id,
        "region": config.OCI_REGION,
    }
