"""
    .. module:: test_mythos_partA
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A fixes in the AWS venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


import base64
import fnmatch
import inspect
import os
import uuid

from typing import Any, Dict, List

from ccai.credentials.awsaccesskeycredential import AwsAccessKeyCredential
from ccai.errors.exceptions import ConfigurationError, SkipError
from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.aspects.provisioningaspects import ProvisioningAspects
from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.provisioning.model.cloud.cloudegressrule import CloudEgressRule
from ccai.provisioning.model.cloud.cloudimage import CloudImage
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudobjectbucket import CloudObjectBucket
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.cloudstoragevolume import (
    CloudStorageVolume
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.model.cloud.preemptionpolicy import PreemptionPolicy
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.venues.aws.awscloudprovisioner import (
    AwsCloudProvisioner
)
from ccai.provisioning.venues.aws.awserrors import AwsValidationError
from ccai.provisioning.venues.aws.awsregionconfig import AwsRegionConfig
from ccai.provisioning.venues.aws.awsboto3sessionfactory import (
    AwsBoto3SessionFactory
)
from ccai.provisioning.venues.aws.resources.bucketmanager import (
    BucketManager, _aws_bucket_name
)
from ccai.provisioning.venues.aws.resources.imageresolver import (
    ImageResolver
)
from ccai.provisioning.venues.aws.resources.keypairmanager import (
    KeyPairManager
)
from ccai.provisioning.model.cloud.cloudkeypair import CloudKeyPair
from ccai.restclient.aws.awserror import ClientError
from ccai.restclient.aws.serviceclients import S3Client

from ccai.tests.provisioning.venues.aws._fakeaws import (
    FakeAwsSessionFactory, FakeEc2Client, FakeS3Client
)
from ccai.tests.provisioning.venues.aws._specfactory import basic_spec
from ccai.tests.provisioning.venues._vpncontrolplanedouble import (
    RecordingVPNControlPlane
)


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def _venue() -> CloudVenue:
    rtnval = CloudVenue(name="aws-test", provider="aws",
                        account="test-account", region="us-east-1",
                        credential="aws-test")
    return rtnval


def _credential() -> AwsAccessKeyCredential:
    rtnval = AwsAccessKeyCredential(identifier="aws-test",
                                    categories=["aws-access-key"],
                                    keyid="AKIATEST", secret="secret-value")
    return rtnval


def _region() -> AwsRegionConfig:
    rtnval = AwsRegionConfig(region="us-east-1",
                             availability_zone="us-east-1a",
                             default_tags={"ccai:component": "test"})
    return rtnval


def _aspects(*, runid: Any = "testrun01",
             confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid=runid, confirm=confirm,
                                 verify_timeout=5.0, verify_interval=0.01)
    return rtnval


class _RecordingEc2(FakeEc2Client):
    """
        FakeEc2Client recording calls in order, with optional injected
        failures and instance launch state.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: List[Any] = []
        self.failures: Dict[str, Exception] = {}
        self.launch_state: str = "running"
        self.pending_polls: int = 0
        return

    def _note(self, name: str, kwargs: Dict[str, Any]) -> None:
        self.calls.append((name, dict(kwargs)))
        failure = self.failures.get(name, None)
        if failure is not None:
            raise failure
        return

    def named(self, name: str) -> List[Dict[str, Any]]:
        rtnval = [kw for call, kw in self.calls if call == name]
        return rtnval

    def order(self) -> List[str]:
        rtnval = [call for call, _ in self.calls]
        return rtnval

    def run_instances(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("run_instances", kwargs)
        rtnval = super().run_instances(**kwargs)
        if self.launch_state != "running":
            for entry in self.instances.values():
                entry["State"] = {"Code": 0, "Name": self.launch_state}
        return rtnval

    def describe_instances(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(("describe_instances", dict(kwargs)))
        if self.pending_polls > 0:
            self.pending_polls -= 1
            if self.pending_polls == 0:
                for entry in self.instances.values():
                    entry["State"] = {"Code": 16, "Name": "running"}
        rtnval = super().describe_instances(**kwargs)
        return rtnval

    def terminate_instances(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("terminate_instances", kwargs)
        rtnval = super().terminate_instances(**kwargs)
        return rtnval

    def attach_volume(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("attach_volume", kwargs)
        rtnval = super().attach_volume(**kwargs)
        return rtnval

    def create_volume(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("create_volume", kwargs)
        rtnval = super().create_volume(**kwargs)
        return rtnval

    def delete_volume(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("delete_volume", kwargs)
        rtnval = super().delete_volume(**kwargs)
        return rtnval

    def delete_security_group(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("delete_security_group", kwargs)
        rtnval = super().delete_security_group(**kwargs)
        return rtnval

    def delete_subnet(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("delete_subnet", kwargs)
        rtnval = super().delete_subnet(**kwargs)
        return rtnval

    def delete_vpc(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("delete_vpc", kwargs)
        rtnval = super().delete_vpc(**kwargs)
        return rtnval

    def authorize_security_group_ingress(self, **kwargs: Any
                                         ) -> Dict[str, Any]:
        self._note("authorize_security_group_ingress", kwargs)
        rtnval = super().authorize_security_group_ingress(**kwargs)
        return rtnval

    def revoke_security_group_egress(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("revoke_security_group_egress", kwargs)
        rtnval = super().revoke_security_group_egress(**kwargs)
        return rtnval

    def import_key_pair(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("import_key_pair", kwargs)
        rtnval = super().import_key_pair(**kwargs)
        return rtnval


class _VersioningS3(FakeS3Client):
    """
        FakeS3Client with PutBucketVersioning and injectable delete failure.
    """

    def __init__(self) -> None:
        super().__init__()
        self.versioning_calls: List[Dict[str, Any]] = []
        self.created: List[str] = []
        self.delete_failure: Any = None
        return

    def create_bucket(self, **kwargs: Any) -> Dict[str, Any]:
        self.created.append(kwargs["Bucket"])
        rtnval = super().create_bucket(**kwargs)
        return rtnval

    def put_bucket_versioning(self, **kwargs: Any) -> Dict[str, Any]:
        self.versioning_calls.append(dict(kwargs))
        rtnval = super().put_bucket_versioning(**kwargs)
        return rtnval

    def delete_bucket(self, **kwargs: Any) -> Dict[str, Any]:
        if self.delete_failure is not None:
            raise self.delete_failure
        rtnval = super().delete_bucket(**kwargs)
        return rtnval


def _factory(*, ec2: Any = None, s3: Any = None) -> FakeAwsSessionFactory:
    factory = FakeAwsSessionFactory()
    if ec2 is not None:
        factory.ec2 = ec2
        factory.register_client(service_name="ec2", client=ec2)
    if s3 is not None:
        factory.s3 = s3
        factory.register_client(service_name="s3", client=s3)
    rtnval = factory
    return rtnval


def _provisioner(*, spec: Any, factory: Any,
                 vpn: Any = None) -> AwsCloudProvisioner:
    rtnval = AwsCloudProvisioner(venue=_venue(), credential=_credential(),
                                 region_config=_region(), spec=spec,
                                 vpn_control_plane=vpn,
                                 session_factory=factory)
    return rtnval


def _user_data(ec2: _RecordingEc2) -> str:
    raw = ec2.named("run_instances")[0].get("UserData", "")
    rtnval = base64.b64decode(raw).decode("utf-8")
    return rtnval


# ----------------------------------------------------------------------
# MYT-076 / MYT-768 / MYT-589 / MYT-398 / Twingate
# ----------------------------------------------------------------------

def test_vpn_authkey_is_minted_per_instance() -> None:
    """
        MYT-076: the auth key comes from mint_authkey (single use, the join's
        tags); no PLACEHOLDER reaches the bootstrap.
    """
    ec2 = _RecordingEc2()
    vpn = RecordingVPNControlPlane(authkey_prefix="tskey-auth-MINTED")
    provisioner = _provisioner(spec=basic_spec(with_vpn=True),
                               factory=_factory(ec2=ec2), vpn=vpn)
    provisioner.apply(aspects=_aspects())

    assert len(vpn.mint_calls) == 1
    assert vpn.mint_calls[0]["reusable"] is False
    assert vpn.mint_calls[0]["tags"] == ["tag:ci"]
    user_data = _user_data(ec2)
    assert "PLACEHOLDER" not in user_data
    assert "tskey-auth-MINTED-1" in user_data
    return


def test_vpn_join_without_control_plane_raises() -> None:
    """
        MYT-076: a vpn_join with no control plane fails instead of booting a
        node with a placeholder key.
    """
    provisioner = _provisioner(spec=basic_spec(with_vpn=True),
                               factory=_factory(ec2=_RecordingEc2()))
    with testbase.raises(ConfigurationError):
        provisioner.apply(aspects=_aspects())
    return


def test_hostname_template_renders_run_id_and_index() -> None:
    """
        MYT-768 / MYT-418: hostname tokens go through the shared renderer.
    """
    ec2 = _RecordingEc2()
    spec = basic_spec(with_vpn=True)
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="tailscale", control_plane_credential="ts-cred",
        hostname_template="{name}-{index}-{run_id}")
    provisioner = _provisioner(spec=spec, factory=_factory(ec2=ec2),
                               vpn=RecordingVPNControlPlane())
    provisioner.apply(aspects=_aspects())

    assert "inst-a-0-testrun01" in _user_data(ec2)
    return


def test_unknown_hostname_token_is_rejected() -> None:
    """
        MYT-768: an unknown token fails instead of reaching the node literal.
    """
    spec = basic_spec(with_vpn=True)
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="tailscale", control_plane_credential="ts-cred",
        hostname_template="{venue}-{instance_name}")
    provisioner = _provisioner(spec=spec, factory=_factory(ec2=_RecordingEc2()),
                               vpn=RecordingVPNControlPlane())
    with testbase.raises(SchemaSemanticError):
        provisioner.apply(aspects=_aspects())
    return


def test_missing_run_id_raises() -> None:
    """
        MYT-589 (D42 P6): no "aws-<venue>" fallback run id.
    """
    provisioner = _provisioner(spec=basic_spec(), factory=_factory())
    with testbase.raises(SchemaSemanticError):
        provisioner.plan(aspects=_aspects(runid=None))
    return


def test_validate_rejects_reacquire_and_twingate() -> None:
    """
        MYT-398 / MYT-588 (D42 P4): features the venue cannot honour fail
        validate().
    """
    spec = basic_spec(preemption=PreemptionPolicy.REACQUIRE)
    with testbase.raises(AwsValidationError) as caught:
        _provisioner(spec=spec, factory=_factory()).validate(
            aspects=_aspects())
    assert "REACQUIRE" in str(caught.exception)

    spec = basic_spec()
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="twingate", control_plane_credential="tg-cred",
        hostname_template="{instance_name}", connector_only=True)
    with testbase.raises(AwsValidationError) as caught:
        _provisioner(spec=spec, factory=_factory()).validate(
            aspects=_aspects())
    assert "Twingate" in str(caught.exception)
    return


# ----------------------------------------------------------------------
# MYT-403 / MYT-404 / MYT-158
# ----------------------------------------------------------------------

def test_public_ip_requested_on_primary_interface() -> None:
    """
        MYT-403: every launch goes through NetworkInterfaces[0] carrying
        AssociatePublicIpAddress, SubnetId and Groups.
    """
    ec2 = _RecordingEc2()
    spec = basic_spec()
    spec.instances[0].public_ip = True
    _provisioner(spec=spec, factory=_factory(ec2=ec2)).apply(
        aspects=_aspects())

    call = ec2.named("run_instances")[0]
    assert "SubnetId" not in call
    assert "SecurityGroupIds" not in call
    eni = call["NetworkInterfaces"][0]
    assert eni["DeviceIndex"] == 0
    assert eni["AssociatePublicIpAddress"] is True
    assert eni["SubnetId"].startswith("subnet-")
    assert len(eni["Groups"]) == 1
    assert "InterfaceType" not in eni
    return


def test_volumes_get_distinct_ec2_devices_in_instance_zone() -> None:
    """
        MYT-404: devices come from /dev/sdf.. independent of mount, and the
        volume is created in the instance's subnet AZ.
    """
    ec2 = _RecordingEc2()
    spec = basic_spec()
    spec.subnets[0].zone = "us-east-1c"
    spec.volumes = [
        CloudStorageVolume(name="vol-a", size_gb=10, attached_to="inst-a",
                           mount="/data"),
        CloudStorageVolume(name="vol-b", size_gb=10, attached_to="inst-a",
                           mount="/scratch"),
    ]
    _provisioner(spec=spec, factory=_factory(ec2=ec2)).apply(
        aspects=_aspects())

    devices = [kw["Device"] for kw in ec2.named("attach_volume")]
    assert devices == ["/dev/sdf", "/dev/sdg"]
    zones = {kw["AvailabilityZone"] for kw in ec2.named("create_volume")}
    assert zones == {"us-east-1c"}
    return


def test_validate_rejects_too_many_volumes_per_instance() -> None:
    """
        MYT-404: more volumes than /dev/sdf../dev/sdp fail validate().
    """
    spec = basic_spec()
    spec.volumes = [CloudStorageVolume(name="vol-{}".format(idx), size_gb=1,
                                       attached_to="inst-a")
                    for idx in range(12)]
    with testbase.raises(AwsValidationError):
        _provisioner(spec=spec, factory=_factory()).validate(
            aspects=_aspects())
    return


def test_attach_waits_for_instance_running() -> None:
    """
        MYT-158: the attach happens only after the instance reports running.
    """
    ec2 = _RecordingEc2()
    ec2.launch_state = "pending"
    ec2.pending_polls = 3
    _provisioner(spec=basic_spec(), factory=_factory(ec2=ec2)).apply(
        aspects=_aspects())

    order = ec2.order()
    attach_at = order.index("attach_volume")
    polls_before = [name for name in order[:attach_at]
                    if name == "describe_instances"]
    assert len(polls_before) >= 3
    assert ec2.pending_polls == 0
    return


# ----------------------------------------------------------------------
# MYT-402
# ----------------------------------------------------------------------

def test_bucket_versioning_is_applied() -> None:
    """
        MYT-402: versioning=True reaches PutBucketVersioning.
    """
    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1",
                                      versioning=True)]
    _provisioner(spec=spec, factory=_factory(s3=s3)).apply(aspects=_aspects())

    assert len(s3.versioning_calls) == 1
    assert s3.versioning_calls[0]["VersioningConfiguration"] == {
        "Status": "Enabled"}
    return


def test_bucket_versioning_passes_validate() -> None:
    """
        MYT-402: restclient-aws 1.4.0 sets bucket versioning, so validate()
        accepts ``versioning=True`` (it was rejected while the client could
        not set it).
    """
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1",
                                      versioning=True)]
    provisioner = _provisioner(spec=spec, factory=_factory())
    provisioner.validate(aspects=_aspects())
    return


def test_bucket_versioning_turned_on_at_apply() -> None:
    """
        MYT-402: after apply the bucket reports versioning Enabled.
    """
    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1",
                                      versioning=True)]
    _provisioner(spec=spec, factory=_factory(s3=s3)).apply(aspects=_aspects())

    bucket = _aws_bucket_name(run_id="testrun01", name="bkt-a")
    assert s3.get_bucket_versioning(Bucket=bucket) == {"Status": "Enabled"}
    return


def test_bucket_without_versioning_is_not_versioned() -> None:
    """
        MYT-402: versioning=False sends no PutBucketVersioning.
    """
    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1",
                                      versioning=False)]
    _provisioner(spec=spec, factory=_factory(s3=s3)).apply(aspects=_aspects())

    assert s3.versioning_calls == []
    return


def _versioned_bucket_world() -> Any:
    """
        Apply one versioned bucket and fill it with two versions of one key,
        a delete marker on another, and a live object.
    """
    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1",
                                      versioning=True)]
    provisioner = _provisioner(spec=spec, factory=_factory(s3=s3))
    provisioner.apply(aspects=_aspects())
    bucket = _aws_bucket_name(run_id="testrun01", name="bkt-a")
    s3.put_object(Bucket=bucket, Key="model.bin")
    s3.put_object(Bucket=bucket, Key="model.bin")
    s3.put_object(Bucket=bucket, Key="gone.txt")
    s3.delete_object(Bucket=bucket, Key="gone.txt")
    s3.put_object(Bucket=bucket, Key="dir/readme md")
    rtnval = (s3, provisioner, bucket)
    return rtnval


def test_destroy_empties_versioned_bucket_then_deletes_it() -> None:
    """
        MYT-402: destroy removes every version and delete marker, then the
        bucket itself.
    """
    s3, provisioner, bucket = _versioned_bucket_world()

    provisioner.destroy(aspects=_aspects(confirm=True))

    assert bucket not in s3.buckets
    return


def test_destroy_deletes_by_key_and_version_id() -> None:
    """
        MYT-402: DeleteObjects names each version and delete marker by
        version id (a key-only delete would just add a delete marker).
    """
    s3, provisioner, bucket = _versioned_bucket_world()
    expected = sorted((obj["Key"], obj["VersionId"])
                      for obj in s3.buckets[bucket]["Objects"])

    provisioner.destroy(aspects=_aspects(confirm=True))

    sent = [(item["Key"], item.get("VersionId", None))
            for call in s3.named("delete_objects")
            for item in call["Delete"]["Objects"]]
    assert sorted(sent) == expected
    assert len(expected) == 5
    return


def test_destroy_empties_before_deleting_bucket() -> None:
    """
        MYT-402: the bucket is listed and emptied before DeleteBucket.
    """
    s3, provisioner, bucket = _versioned_bucket_world()

    provisioner.destroy(aspects=_aspects(confirm=True))

    order = [name for name, kwargs in s3.calls
             if kwargs.get("Bucket", None) == bucket]
    assert order[-3:] == ["list_object_versions", "delete_objects",
                          "delete_bucket"]
    return


def test_destroy_empties_unversioned_bucket() -> None:
    """
        MYT-402: an unversioned bucket's objects (version id ``null``) are
        deleted too, so a used bucket no longer survives destroy.
    """
    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1")]
    provisioner = _provisioner(spec=spec, factory=_factory(s3=s3))
    provisioner.apply(aspects=_aspects())
    bucket = _aws_bucket_name(run_id="testrun01", name="bkt-a")
    s3.put_object(Bucket=bucket, Key="a.txt")

    provisioner.destroy(aspects=_aspects(confirm=True))

    assert bucket not in s3.buckets
    assert s3.named("delete_objects")[0]["Delete"]["Objects"] == [
        {"Key": "a.txt", "VersionId": "null"}]
    return


def test_destroy_empty_bucket_sends_no_delete_objects() -> None:
    """
        MYT-402: an empty bucket goes straight to DeleteBucket.
    """
    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1")]
    provisioner = _provisioner(spec=spec, factory=_factory(s3=s3))
    provisioner.apply(aspects=_aspects())

    provisioner.destroy(aspects=_aspects(confirm=True))

    assert s3.named("delete_objects") == []
    assert len(s3.named("delete_bucket")) == 1
    return


def test_destroy_surfaces_per_key_delete_failures() -> None:
    """
        MYT-402: a key S3 refuses to delete is raised by destroy (the bucket
        stays), never swallowed.
    """
    s3, provisioner, bucket = _versioned_bucket_world()
    s3.delete_object_failures["model.bin"] = "AccessDenied"

    with testbase.raises(ProvisioningDestroyError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))

    steps = [step for step, _ in caught.exception.failures]
    assert steps == ["bucket {}".format(bucket)]
    assert "model.bin" in str(caught.exception)
    assert "AccessDenied" in str(caught.exception)
    assert bucket in s3.buckets
    assert s3.named("delete_bucket") == []
    return


class _ErrorsInResponseS3(_VersioningS3):
    """
        S3 fake answering DeleteObjects boto3-style: per-key failures come
        back in ``Errors`` instead of raising.
    """

    def delete_objects(self, **kwargs: Any) -> Dict[str, Any]:
        self._note("delete_objects", kwargs)
        item = kwargs["Delete"]["Objects"][0]
        rtnval = {"Deleted": [], "Errors": [{
            "Key": item["Key"], "VersionId": item.get("VersionId", None),
            "Code": "AccessDenied", "Message": "Access Denied"}]}
        return rtnval


def test_destroy_surfaces_errors_returned_in_response() -> None:
    """
        MYT-402: per-key failures a client returns in ``Errors`` are raised
        too, independent of the client's Quiet default.
    """
    s3 = _ErrorsInResponseS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1")]
    provisioner = _provisioner(spec=spec, factory=_factory(s3=s3))
    provisioner.apply(aspects=_aspects())
    bucket = _aws_bucket_name(run_id="testrun01", name="bkt-a")
    s3.put_object(Bucket=bucket, Key="locked.txt")

    with testbase.raises(ProvisioningDestroyError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))

    error = caught.exception.failures[0][1]
    assert isinstance(error, ClientError)
    assert error.code == "DeleteObjectsError"
    assert "locked.txt" in str(error)
    assert bucket in s3.buckets
    return


def test_destroy_leaves_other_runs_buckets_untouched() -> None:
    """
        MYT-402: only buckets carrying this run's ownership tags are listed
        and emptied.
    """
    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="bkt-a", region="us-east-1")]
    other = _provisioner(spec=spec, factory=_factory(s3=s3))
    other.apply(aspects=_aspects(runid="otherrun"))
    other_bucket = _aws_bucket_name(run_id="otherrun", name="bkt-a")
    s3.put_object(Bucket=other_bucket, Key="keep.txt")
    s3.create_bucket(Bucket="untagged-bucket")
    s3.put_object(Bucket="untagged-bucket", Key="keep.txt")

    mine = _provisioner(spec=spec, factory=_factory(s3=s3))
    mine.apply(aspects=_aspects())
    mine.destroy(aspects=_aspects(confirm=True))

    touched = {kwargs["Bucket"] for name, kwargs in s3.calls
               if name in ("list_object_versions", "delete_objects",
                           "delete_bucket")}
    assert touched == {_aws_bucket_name(run_id="testrun01", name="bkt-a")}
    assert len(s3.buckets[other_bucket]["Objects"]) == 1
    assert len(s3.buckets["untagged-bucket"]["Objects"]) == 1
    return


def test_bucket_calls_bind_to_restclient_aws_signatures() -> None:
    """
        MYT-402: the keywords the venue sends bind to restclient-aws 1.4.0's
        S3Client methods (the fakes accept ``**kwargs`` and would not notice
        a misspelt keyword).
    """
    s3, provisioner, bucket = _versioned_bucket_world()
    provisioner.destroy(aspects=_aspects(confirm=True))

    for name in ("put_bucket_versioning", "list_object_versions",
                 "delete_objects", "delete_bucket"):
        method = getattr(S3Client, name)
        calls = s3.named(name)
        assert len(calls) > 0, name
        for kwargs in calls:
            inspect.signature(method).bind(None, **kwargs)
    return


def test_live_versioned_bucket_destroy() -> None:
    """
        MYT-402 against real S3: apply a versioned bucket, write versions and
        a delete marker, destroy, and check the bucket is gone.  Needs
        RUN_LIVE_AWS_S3=1 and AWS credentials; never runs in the gate.
    """
    if os.environ.get("RUN_LIVE_AWS_S3", "") != "1":
        err_msg = ("Needs real S3: set RUN_LIVE_AWS_S3=1 with "
                   "AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_REGION.")
        raise SkipError(err_msg)

    region = os.environ.get("AWS_REGION", "us-east-1")
    credential = AwsAccessKeyCredential(
        identifier="aws-live", categories=["aws-access-key"],
        keyid=os.environ["AWS_ACCESS_KEY_ID"],
        secret=os.environ["AWS_SECRET_ACCESS_KEY"])
    factory = AwsBoto3SessionFactory(
        credential=credential,
        region_config=AwsRegionConfig(region=region,
                                      availability_zone=region + "a"))
    run_id = "live{}".format(uuid.uuid4().hex[:8])
    manager = BucketManager(session_factory=factory)
    desired = CloudObjectBucket(name="ver", region=region, versioning=True)
    created = manager.ensure(desired=desired, run_id=run_id,
                             default_tags=[], aspects=_aspects())
    bucket = created.venue_id
    assert factory.client(service_name="s3").get_bucket_versioning(
        Bucket=bucket) == {"Status": "Enabled"}

    manager.destroy(run_id=run_id, aspects=_aspects(confirm=True))

    assert manager.find(run_id=run_id, name="ver") is None
    return


def test_uuid_run_id_bucket_name_fits_s3_limit() -> None:
    """
        MYT-402: a UUID run id is hashed so the name stays within 63
        characters; short names keep the historical form.
    """
    run_id = str(uuid.uuid4())
    name = _aws_bucket_name(run_id=run_id, name="training-artifacts")
    assert len(name) <= 63
    assert name.startswith("codecraftai-")
    assert _aws_bucket_name(run_id="run01", name="bkt-a") == \
        "codecraftai-run01-bkt-a"

    s3 = _VersioningS3()
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="training-artifacts",
                                      region="us-east-1")]
    provisioner = _provisioner(spec=spec, factory=_factory(s3=s3))
    provisioner.validate(aspects=_aspects(runid=run_id))
    provisioner.apply(aspects=_aspects(runid=run_id))
    assert s3.created == [name]
    return


def test_invalid_bucket_name_fails_validate() -> None:
    """
        MYT-402: a composed name S3 would reject fails validate().
    """
    spec = basic_spec()
    spec.buckets = [CloudObjectBucket(name="x" * 60, region="us-east-1")]
    with testbase.raises(AwsValidationError) as caught:
        _provisioner(spec=spec, factory=_factory()).validate(
            aspects=_aspects())
    assert "longer than 63" in str(caught.exception)
    return


# ----------------------------------------------------------------------
# MYT-276 / MYT-277
# ----------------------------------------------------------------------

def test_source_sg_rule_becomes_user_id_group_pair() -> None:
    """
        MYT-276: a source_sg rule is authorized against the referenced
        group's id; no permission without a peer is sent.
    """
    ec2 = _RecordingEc2()
    spec = basic_spec()
    web = CloudSecurityGroup(name="sg-web", network="vpc-a", ingress_rules=[
        CloudIngressRule(protocol="tcp", from_port=443, to_port=443,
                         source_sg="sg-a")])
    spec.security_groups = list(spec.security_groups) + [web]
    _provisioner(spec=spec, factory=_factory(ec2=ec2)).apply(
        aspects=_aspects())

    sg_a_id = next(entry["GroupId"] for entry in ec2.security_groups.values()
                   if entry["GroupName"].startswith("sg-a-"))
    perms = [perm for kw in ec2.named("authorize_security_group_ingress")
             for perm in kw["IpPermissions"]]
    for perm in perms:
        assert len(perm.get("IpRanges", [])) > 0 or \
            len(perm.get("UserIdGroupPairs", [])) > 0
    pairs = [perm for perm in perms if "UserIdGroupPairs" in perm]
    assert pairs == [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                      "UserIdGroupPairs": [{"GroupId": sg_a_id}]}]
    return


def test_declared_egress_revokes_default_allow_all() -> None:
    """
        MYT-277: a declared egress list without allow-all replaces EC2's
        default allow-all egress rule.
    """
    ec2 = _RecordingEc2()
    spec = basic_spec()
    spec.security_groups[0].egress_rules = [
        CloudEgressRule(protocol="tcp", from_port=443, to_port=443,
                        dest_cidrs=["10.0.0.0/8"])]
    _provisioner(spec=spec, factory=_factory(ec2=ec2)).apply(
        aspects=_aspects())

    revoked = ec2.named("revoke_security_group_egress")
    assert len(revoked) == 1
    assert revoked[0]["IpPermissions"] == [
        {"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]
    return


def test_no_egress_declared_keeps_default() -> None:
    """
        MYT-277: no declared egress leaves the default untouched.
    """
    ec2 = _RecordingEc2()
    _provisioner(spec=basic_spec(), factory=_factory(ec2=ec2)).apply(
        aspects=_aspects())
    assert ec2.named("revoke_security_group_egress") == []
    return


# ----------------------------------------------------------------------
# MYT-590 / NEW-A1
# ----------------------------------------------------------------------

class _GlobEc2(FakeEc2Client):
    """
        describe_images honouring '*' in the name filter, as EC2 does.
    """

    def __init__(self) -> None:
        super().__init__()
        self.describe_failure: Any = None
        return

    def describe_images(self, *, Filters: Any = None, Owners: Any = None,
                        **kwargs: Any) -> Dict[str, Any]:
        if self.describe_failure is not None:
            raise self.describe_failure
        wanted = [value for flt in (Filters or []) if flt.get("Name") == "name"
                  for value in flt.get("Values", [])]
        found = [dict(img) for img in self.images
                 if any(fnmatch.fnmatchcase(img["Name"], pattern)
                        for pattern in wanted)]
        return {"Images": found}


class _NoParameterSsm:
    def get_parameter(self, *, Name: str, **kwargs: Any) -> Dict[str, Any]:
        raise ClientError("not found", code="ParameterNotFound")


def test_image_resolver_has_no_cross_arch_fallback() -> None:
    """
        MYT-590: an image of another version/architecture is never returned.
    """
    ec2 = _GlobEc2()
    ec2.images = [{"ImageId": "ami-arm-2204",
                   "Name": ("ubuntu/images/hvm-ssd/ubuntu-jammy-22.04-arm64-"
                            "server-20260101"),
                   "CreationDate": "2026-06-01T00:00:00.000Z"}]
    factory = _factory(ec2=ec2)
    factory.register_client(service_name="ssm", client=_NoParameterSsm())
    resolver = ImageResolver(session_factory=factory)
    image = CloudImage(family="ubuntu", version="20.10",
                       architecture="x86_64")
    with testbase.raises(AwsValidationError) as caught:
        resolver.resolve(image=image)
    assert "20.10" in str(caught.exception)
    return


def test_image_resolver_describe_failure_propagates() -> None:
    """
        MYT-590: a describe_images failure is not treated as "no image".
    """
    ec2 = _GlobEc2()
    ec2.describe_failure = ClientError("throttled", code="RequestLimitExceeded")
    resolver = ImageResolver(session_factory=_factory(ec2=ec2))
    image = CloudImage(family="ubuntu", version="22.04",
                       architecture="x86_64")
    with testbase.raises(ClientError):
        resolver.resolve(image=image)
    return


def test_import_key_pair_sends_base64_material() -> None:
    """
        NEW-A1: PublicKeyMaterial is base64 text (a query-API blob).
    """
    ec2 = _RecordingEc2()
    material = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample test@host"
    manager = KeyPairManager(session_factory=_factory(ec2=ec2))
    manager.ensure(desired=CloudKeyPair(name="kp-a",
                                        public_key_material=material),
                   run_id="run01", default_tags={}, aspects=None)

    sent = ec2.named("import_key_pair")[0]["PublicKeyMaterial"]
    assert sent == base64.b64encode(material.encode("utf-8")).decode("ascii")
    return


# ----------------------------------------------------------------------
# MYT-075 / MYT-157
# ----------------------------------------------------------------------

def test_dns_upsert_reported_as_update_and_inventory_kinds() -> None:
    """
        MYT-075: idempotent DNS upserts are updates, and the venue declares
        the kinds its inventory lists.
    """
    factory = _factory()
    spec = basic_spec()
    spec.dns_records = [CloudDnsRecord(zone="example.com", name="api",
                                       record_type="A",
                                       values=["203.0.113.5"],
                                       ttl_seconds=300)]
    result = _provisioner(spec=spec, factory=factory).apply(
        aspects=_aspects())

    assert "dns" not in {res.kind for res in result.created}
    assert "dns" in {res.kind for res in result.updated}
    kinds = AwsCloudProvisioner.inventory_kinds()
    assert "dns" not in kinds and "shared_filesystem" not in kinds
    assert {"instance", "volume", "bucket"} <= kinds
    return


def test_destroy_terminates_instances_before_dependants() -> None:
    """
        MYT-157: instances are terminated (and waited on) before volumes,
        security groups, subnets and VPCs are deleted.
    """
    ec2 = _RecordingEc2()
    provisioner = _provisioner(spec=basic_spec(), factory=_factory(ec2=ec2))
    provisioner.apply(aspects=_aspects())
    ec2.calls.clear()
    provisioner.destroy(aspects=_aspects(confirm=True))

    order = [name for name in ec2.order() if name != "describe_instances"]
    first_terminate = order.index("terminate_instances")
    for dependant in ("delete_volume", "delete_security_group",
                      "delete_subnet", "delete_vpc"):
        assert order.index(dependant) > first_terminate, dependant
    return


def test_destroy_sweeps_every_step_then_raises() -> None:
    """
        MYT-157 / D42 P3: a failed delete does not stop the sweep, and the
        failures are raised together at the end.
    """
    ec2 = _RecordingEc2()
    s3 = _VersioningS3()
    provisioner = _provisioner(spec=basic_spec(),
                               factory=_factory(ec2=ec2, s3=s3))
    provisioner.apply(aspects=_aspects())
    ec2.failures["delete_security_group"] = ClientError(
        "dependency", code="DependencyViolation")
    s3.delete_failure = ClientError("not empty", code="BucketNotEmpty")

    with testbase.raises(ProvisioningDestroyError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))

    steps = [step for step, _ in caught.exception.failures]
    assert any(step.startswith("security group") for step in steps)
    assert any(step.startswith("bucket") for step in steps)
    # Later steps still ran.
    assert len(ec2.named("delete_subnet")) == 1
    assert len(ec2.named("delete_vpc")) == 1
    return
