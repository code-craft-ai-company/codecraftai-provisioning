"""
    .. module:: bucketmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: AWS S3 Bucket manager for the AWS venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os
import re

from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.runscope import run_scoped_token
from ccai.provisioning.model.cloud.cloudobjectbucket import (
    CloudObjectBucket
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.aws.awsboto3sessionfactory import (
    AwsBoto3SessionFactory
)
from ccai.provisioning.venues.aws.awsidempotency import tag_dict_from_aws
from ccai.provisioning.venues.aws.awstagging import (
    base_resource_tags, to_aws, from_aws, RESOURCE_NAME_TAG_KEY,
    OWNER_TAG_KEY, OWNER_TAG_VALUE, RUN_ID_TAG_KEY
)
from ccai.restclient.aws.awserror import ClientError


# S3 bucket naming rules: 3..63 characters, lowercase letters, digits,
# hyphens and dots, beginning and ending with a letter or digit, no "..".
S3_BUCKET_NAME_MAX: int = 63
_S3_BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_IPV4_LIKE_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")


def _aws_bucket_name(*, run_id: str, name: str) -> str:
    """
        Build the run-scoped S3 bucket name (DNS-safe).

        The historical ``codecraftai-<run>-<name>`` form is kept whenever it
        fits, so buckets of existing runs are still found.  When it would
        exceed S3's 63-character limit (a UUID run id does), the run id is
        replaced by a short hash of it (MYT-402); such names could never
        have been created, so no existing bucket is renamed.

        :param run_id: Run identifier (lowercased).
        :param name: Neutral bucket name.

        :returns: AWS bucket name.
    """
    safe_run = run_id.lower().replace("_", "-")
    safe_name = name.lower().replace("_", "-")
    rtnval = "codecraftai-{}-{}".format(safe_run, safe_name)
    if len(rtnval) > S3_BUCKET_NAME_MAX:
        rtnval = "codecraftai-{}-{}".format(
            run_scoped_token(run_id=run_id), safe_name)
    return rtnval


def bucket_name_error(*, run_id: str, name: str) -> Optional[str]:
    """
        Check the composed S3 bucket name against S3's naming rules.

        :param run_id: Run identifier.
        :param name: Neutral bucket name.

        :returns: An error message, or None when the name is valid.
    """
    aws_name = _aws_bucket_name(run_id=run_id, name=name)
    problem: Optional[str] = None
    if len(aws_name) > S3_BUCKET_NAME_MAX:
        problem = "longer than {} characters".format(S3_BUCKET_NAME_MAX)
    elif _S3_BUCKET_NAME_RE.match(aws_name) is None:
        problem = ("not DNS-safe (lowercase letters, digits, '-' and '.' "
                   "only, starting and ending with a letter or digit)")
    elif ".." in aws_name or _IPV4_LIKE_RE.match(aws_name) is not None:
        problem = "not a valid S3 bucket name"
    if problem is None:
        rtnval: Optional[str] = None
        return rtnval
    rtnval = "S3 bucket name {!r} is {}.".format(aws_name, problem)
    return rtnval


class BucketManager:
    """
        Manager for AWS S3 Buckets.
    """

    KIND: str = "bucket"

    def __init__(self, *, session_factory: AwsBoto3SessionFactory) -> None:
        """
            Construct a BucketManager.

            :param session_factory: AwsBoto3SessionFactory.
        """
        self._session_factory: AwsBoto3SessionFactory = session_factory
        return

    def _s3(self) -> Any:
        rtnval = self._session_factory.client(service_name="s3")
        return rtnval

    def _bucket_tags(self, *, bucket_name: str) -> Optional[List[Dict[str, str]]]:
        """
            Read the tag set of an S3 bucket if any.

            :param bucket_name: AWS bucket name.

            :returns: AWS Tags list or None.
        """
        client = self._s3()
        try:
            response = client.get_bucket_tagging(Bucket=bucket_name)
        except Exception:
            rtnval: Optional[List[Dict[str, str]]] = None
            return rtnval
        rtnval = response.get("TagSet", [])
        return rtnval

    def find(self, *, run_id: str, name: str) -> Optional[Dict[str, Any]]:
        """
            Find an existing owned bucket by tag check.

            :param run_id: Run identifier.
            :param name: Neutral bucket name.

            :returns: ``{"Name": aws_name, "Tags": [...]}`` or None.
        """
        client = self._s3()
        aws_name = _aws_bucket_name(run_id=run_id, name=name)
        try:
            client.head_bucket(Bucket=aws_name)
        except Exception:
            rtnval: Optional[Dict[str, Any]] = None
            return rtnval

        tags = self._bucket_tags(bucket_name=aws_name)
        if tags is None:
            rtnval = {"Name": aws_name, "Tags": []}
            return rtnval
        rtnval = {"Name": aws_name, "Tags": tags}
        return rtnval

    def ensure(self, *, desired: CloudObjectBucket, run_id: str,
               default_tags: List[Dict[str, str]],
               aspects: Any) -> ProvisionedResource:
        """
            Match-then-act create-or-reuse for an S3 bucket.

            :param desired: Desired CloudObjectBucket.
            :param run_id: Run identifier.
            :param default_tags: Venue default tags.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the bucket.
        """
        client = self._s3()
        aws_name = _aws_bucket_name(run_id=run_id, name=desired.name)
        existing = self.find(run_id=run_id, name=desired.name)

        if existing is None:
            create_kwargs: Dict[str, Any] = {"Bucket": aws_name}
            if desired.region != "us-east-1":
                create_kwargs["CreateBucketConfiguration"] = {
                    "LocationConstraint": desired.region
                }
            client.create_bucket(**create_kwargs)

            neutral_tags = base_resource_tags(
                run_id=run_id, resource_name=desired.name,
                resource_kind=self.KIND, extra=dict(desired.tags),
                defaults=default_tags,
            )
            client.put_bucket_tagging(
                Bucket=aws_name,
                Tagging={"TagSet": to_aws(neutral_tags=neutral_tags)},
            )
            existing = {"Name": aws_name, "Tags": self._bucket_tags(
                bucket_name=aws_name
            ) or []}

        if desired.versioning is True:
            self.enable_versioning(bucket_name=aws_name)

        attributes: Dict[str, Any] = {}
        attributes["bucket_name"] = aws_name
        attributes["region"] = desired.region
        attributes["versioning"] = desired.versioning

        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name, venue_id=aws_name,
            attributes=attributes,
            tags=from_aws(aws_tags=existing.get("Tags", [])),
        )
        return rtnval

    def enable_versioning(self, *, bucket_name: str) -> None:
        """
            Enable versioning on a bucket (idempotent).

            :param bucket_name: AWS bucket name.

            :raises: ClientError when S3 refuses PutBucketVersioning.
        """
        self._s3().put_bucket_versioning(
            Bucket=bucket_name,
            VersioningConfiguration={"Status": "Enabled"},
        )
        return

    def empty_and_delete(self, *, bucket_name: str) -> None:
        """
            Empty a bucket, then delete it (MYT-402).

            Every object version and delete marker is listed
            (ListObjectVersions, all pages) and removed by key and version id
            (DeleteObjects), so a versioned bucket is emptied too; an
            unversioned bucket lists its objects with version id ``null``.
            Then the bucket is deleted.

            Nothing is swallowed: a key S3 did not delete raises (restclient-aws
            raises ``ClientError`` code ``DeleteObjectsError`` listing every
            failed key; a client answering with ``Errors`` instead is raised
            here), and an object written after the listing makes
            DeleteBucket fail with ``BucketNotEmpty``.

            :param bucket_name: AWS bucket name.

            :raises: ClientError when listing, deleting objects or deleting
                     the bucket fails.
        """
        client = self._s3()
        listing = client.list_object_versions(Bucket=bucket_name)
        entries = list(listing.get("Versions", None) or []) + \
            list(listing.get("DeleteMarkers", None) or [])
        objects: List[Dict[str, str]] = []
        for entry in entries:
            item = {"Key": entry["Key"]}
            version_id = entry.get("VersionId", None)
            if version_id is not None:
                item["VersionId"] = version_id
            objects.append(item)

        if len(objects) > 0:
            response = client.delete_objects(
                Bucket=bucket_name,
                Delete={"Objects": objects, "Quiet": True},
            )
            failed = (response or {}).get("Errors", None) or []
            if len(failed) > 0:
                err_msg_lines = ["S3 did not delete every object version "
                                 "of the bucket."]
                err_msg_lines.append("BUCKET: {}".format(bucket_name))
                err_msg_lines.append("FAILED KEYS:")
                for error in failed:
                    err_msg_lines.append("    {!r} version={!r}: {} {}".format(
                        error.get("Key", ""), error.get("VersionId", None),
                        error.get("Code", ""), error.get("Message", "")))
                err_msg = os.linesep.join(err_msg_lines)
                raise ClientError(err_msg, code="DeleteObjectsError")

        client.delete_bucket(Bucket=bucket_name)
        return

    def destroy(self, *, run_id: str, aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Destroy every S3 bucket this run owns (owner and run-id tags).

            Each bucket is emptied first, every object version and delete
            marker included, then deleted (:meth:`empty_and_delete`).  A
            bucket that fails to empty or delete is recorded on the sweep,
            never swallowed (MYT-402).

            :param run_id: Run identifier.
            :param aspects: Aspects.
            :param sweep: The destroy sweep collecting failures (D42 P3);
                          when None, failures are raised at the end.

            :returns: List of destroyed bucket names.
        """
        client = self._s3()
        deleted: List[str] = []
        local_sweep = sweep if sweep is not None else DestroySweep(venue_name="aws")
        response = client.list_buckets()
        for entry in response.get("Buckets", []):
            bname = entry.get("Name", "")
            tags = self._bucket_tags(bucket_name=bname)
            flat = tag_dict_from_aws(aws_tags=tags) if tags is not None else {}
            if flat.get(OWNER_TAG_KEY, None) != OWNER_TAG_VALUE:
                continue
            if flat.get(RUN_ID_TAG_KEY, None) != run_id:
                continue
            done = local_sweep.attempt(
                step="bucket {}".format(bname),
                func=lambda bname=bname: self.empty_and_delete(
                    bucket_name=bname))
            if done:
                deleted.append(bname)
        if sweep is None:
            local_sweep.raise_if_failed()
        rtnval = deleted
        return rtnval

    def list_owned(self, *, run_id: str) -> List[ProvisionedResource]:
        """
            Return every owned S3 bucket for the run.

            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries.
        """
        client = self._s3()
        out: List[ProvisionedResource] = []
        try:
            response = client.list_buckets()
        except Exception:
            rtnval = out
            return rtnval
        for entry in response.get("Buckets", []):
            bname = entry.get("Name", "")
            tags = self._bucket_tags(bucket_name=bname)
            flat = tag_dict_from_aws(aws_tags=tags) if tags is not None else {}
            if flat.get(OWNER_TAG_KEY, None) != OWNER_TAG_VALUE:
                continue
            if flat.get(RUN_ID_TAG_KEY, None) != run_id:
                continue
            neutral_name = flat.get(RESOURCE_NAME_TAG_KEY, "")
            if len(neutral_name) == 0:
                continue
            attributes: Dict[str, Any] = {}
            attributes["bucket_name"] = bname
            resource = ProvisionedResource(
                kind=self.KIND, name=neutral_name, venue_id=bname,
                attributes=attributes,
                tags=from_aws(aws_tags=tags),
            )
            out.append(resource)
        rtnval = out
        return rtnval
