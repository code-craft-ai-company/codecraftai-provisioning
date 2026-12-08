"""
    .. module:: cwsunkkubeapi
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: CwSunkKubeApi — the Kubernetes calls of the SUNK sub-mode
        that interop-kubernetes 1.4.0 has no primitive for: the
        ``SunkCluster`` custom resource, core/v1 Secrets and the run's job
        record ConfigMap.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    interop-kubernetes 1.4.0 offers Job, Deployment, StatefulSet,
    DaemonSet, PVC, Service, Ingress and Namespace primitives only. Until it
    grows Secret and custom-object primitives, these calls go through the
    public ``request`` method of the restclient-kubernetes
    ``KubernetesRestClient`` the interop client is built on
    (``KubernetesClient.api_client``). Paths are the standard API-server
    paths (https://kubernetes.io/docs/reference/using-api/api-concepts/):
    ``/api/v1/namespaces/<ns>/secrets[/<name>]`` and
    ``/apis/<group>/<version>/[namespaces/<ns>/]<plural>[/<name>]``.

    Every call is a single attempt with the aspects' ``timeout_seconds``
    (D31: the default never re-sends a request). Secret values never leave
    this module except from :meth:`read_secret_value`, and an API error on a
    Secret write is re-raised without the response body.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import binascii
import os

from typing import Any, Dict, List, Optional

from ccai.interop.kubernetes.aspectskubernetes import AspectsKubernetes
from ccai.restclient.kubernetes.kubernetesapierror import (
    KubernetesApiRequestError
)

from ccai.provisioning.venues.coreweave.cwsunkrenderer import (
    SUNK_API_GROUP, SUNK_API_VERSION, SUNK_CLUSTER_PLURAL
)


def _plain(value: Any) -> Any:
    """
        Convert an API response (``ApiObject``, a ``dict`` subclass) into
        plain dicts and lists.

        :param value: The decoded response value.

        :returns: The plain value.
    """
    if isinstance(value, dict):
        rtnval: Any = {key: _plain(dict.__getitem__(value, key))
                       for key in dict.keys(value)}
        return rtnval
    if isinstance(value, (list, tuple)):
        rtnval = [_plain(entry) for entry in value]
        return rtnval
    rtnval = value
    return rtnval


def _status_of(error: BaseException) -> int:
    """
        The HTTP status of an API error (0 when it carries none).

        :param error: The raised error.

        :returns: The status code.
    """
    status = getattr(error, "status", 0)
    rtnval = status if isinstance(status, int) else 0
    return rtnval


class CwSunkKubeApi:
    """
        SunkCluster and Secret calls over the cluster's REST client.
    """

    def __init__(self, *, api_client: Any) -> None:
        """
            Construct a :class:`CwSunkKubeApi`.

            :param api_client: The ``KubernetesRestClient`` (anything with
                ``request(method=, path=, params=, body=, timeout_seconds=)``).

            :returns: ``None``.
        """
        self._api = api_client
        return

    # ------------------------------------------------------------ paths

    @staticmethod
    def _sunk_path(*, namespace: Optional[str],
                   name: Optional[str] = None) -> str:
        """
            Build a SunkCluster path.

            :param namespace: The namespace, or ``None`` for the
                cluster-wide collection.
            :param name: Optional object name.

            :returns: The API path.
        """
        base = "/apis/{}/{}".format(SUNK_API_GROUP, SUNK_API_VERSION)
        if namespace is not None:
            base = "{}/namespaces/{}".format(base, namespace)
        base = "{}/{}".format(base, SUNK_CLUSTER_PLURAL)
        if name is not None:
            base = "{}/{}".format(base, name)
        return base

    @staticmethod
    def _secret_path(*, namespace: str, name: Optional[str] = None) -> str:
        """
            Build a core/v1 Secret path.

            :param namespace: The namespace.
            :param name: Optional object name.

            :returns: The API path.
        """
        base = "/api/v1/namespaces/{}/secrets".format(namespace)
        if name is not None:
            base = "{}/{}".format(base, name)
        return base

    def _request(self, *, method: str, path: str, aspects: AspectsKubernetes,
                 params: Optional[Dict[str, Any]] = None,
                 body: Optional[Dict[str, Any]] = None) -> Any:
        """
            Issue one API request.

            :param method: The HTTP method.
            :param path: The API path.
            :param aspects: Supplies ``timeout_seconds``.
            :param params: Optional query parameters.
            :param body: Optional JSON body.

            :returns: The decoded response, as plain dicts.
        """
        response = self._api.request(method=method, path=path, params=params,
                                     body=body,
                                     timeout_seconds=aspects.timeout_seconds)
        rtnval = _plain(response)
        return rtnval

    def _get_or_none(self, *, path: str,
                     aspects: AspectsKubernetes) -> Optional[Dict[str, Any]]:
        """
            GET an object, mapping 404 to ``None``.

            :param path: The object path.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: The object, or ``None`` when absent.
        """
        try:
            rtnval = self._request(method="GET", path=path, aspects=aspects)
        except KubernetesApiRequestError as get_error:
            if _status_of(get_error) == 404:
                rtnval = None
                return rtnval
            raise
        return rtnval

    def _delete_absent_ok(self, *, path: str,
                          aspects: AspectsKubernetes) -> None:
        """
            DELETE an object; an absent one is already deleted.

            :param path: The object path.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: ``None``.
        """
        try:
            self._request(method="DELETE", path=path, aspects=aspects)
        except KubernetesApiRequestError as delete_error:
            if _status_of(delete_error) != 404:
                raise
        return

    # ------------------------------------------------------ SunkCluster

    def get_sunk_cluster(self, *, name: str, namespace: str,
                         aspects: AspectsKubernetes
                         ) -> Optional[Dict[str, Any]]:
        """
            Read a SunkCluster.

            :param name: The SunkCluster name.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: The object, or ``None`` when absent.
        """
        rtnval = self._get_or_none(
            path=self._sunk_path(namespace=namespace, name=name),
            aspects=aspects)
        return rtnval

    def list_sunk_clusters(self, *, aspects: AspectsKubernetes,
                           namespace: Optional[str] = None,
                           label_selector: Optional[str] = None
                           ) -> List[Dict[str, Any]]:
        """
            List SunkClusters, cluster-wide when ``namespace`` is ``None``.

            :param aspects: Supplies ``timeout_seconds``.
            :param namespace: Optional namespace.
            :param label_selector: Optional label selector.

            :returns: The listed objects.
        """
        params = None
        if label_selector is not None:
            params = {"labelSelector": label_selector}
        response = self._request(method="GET",
                                 path=self._sunk_path(namespace=namespace),
                                 aspects=aspects, params=params)
        items = response.get("items", None) if isinstance(response, dict) \
            else None
        rtnval = list(items) if items is not None else []
        return rtnval

    def create_sunk_cluster(self, *, manifest: Dict[str, Any],
                            namespace: str,
                            aspects: AspectsKubernetes) -> Dict[str, Any]:
        """
            Create a SunkCluster.

            :param manifest: The SunkCluster manifest.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: The created object.

            :raises: ``KubernetesApiRequestError`` (409 when it exists).
        """
        rtnval = self._request(method="POST",
                               path=self._sunk_path(namespace=namespace),
                               aspects=aspects, body=manifest)
        return rtnval

    def delete_sunk_cluster(self, *, name: str, namespace: str,
                            aspects: AspectsKubernetes) -> None:
        """
            Delete a SunkCluster (absent is success).

            :param name: The SunkCluster name.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: ``None``.
        """
        self._delete_absent_ok(
            path=self._sunk_path(namespace=namespace, name=name),
            aspects=aspects)
        return

    # -------------------------------------------------------- ConfigMap

    @staticmethod
    def _configmap_path(*, namespace: str, name: Optional[str] = None) -> str:
        """
            Build a core/v1 ConfigMap path.

            :param namespace: The namespace.
            :param name: Optional object name.

            :returns: The API path.
        """
        base = "/api/v1/namespaces/{}/configmaps".format(namespace)
        if name is not None:
            base = "{}/{}".format(base, name)
        return base

    def get_configmap(self, *, name: str, namespace: str,
                      aspects: AspectsKubernetes) -> Optional[Dict[str, Any]]:
        """
            Read a ConfigMap.

            :param name: The ConfigMap name.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: The object, or ``None`` when absent.
        """
        rtnval = self._get_or_none(
            path=self._configmap_path(namespace=namespace, name=name),
            aspects=aspects)
        return rtnval

    def create_configmap(self, *, manifest: Dict[str, Any], namespace: str,
                         aspects: AspectsKubernetes) -> None:
        """
            Create a ConfigMap.

            :param manifest: The ConfigMap manifest.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: ``None``.

            :raises: ``KubernetesApiRequestError`` (409 when it exists).
        """
        self._request(method="POST",
                      path=self._configmap_path(namespace=namespace),
                      aspects=aspects, body=manifest)
        return

    def replace_configmap(self, *, manifest: Dict[str, Any], namespace: str,
                          aspects: AspectsKubernetes) -> None:
        """
            Replace a ConfigMap (PUT; the manifest carries the
            ``resourceVersion`` read, so a concurrent change is a 409
            rather than a lost update).

            :param manifest: The full ConfigMap manifest.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: ``None``.
        """
        name = manifest["metadata"]["name"]
        self._request(method="PUT",
                      path=self._configmap_path(namespace=namespace,
                                                name=name),
                      aspects=aspects, body=manifest)
        return

    def delete_configmap(self, *, name: str, namespace: str,
                         aspects: AspectsKubernetes) -> None:
        """
            Delete a ConfigMap (absent is success).

            :param name: The ConfigMap name.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: ``None``.
        """
        self._delete_absent_ok(
            path=self._configmap_path(namespace=namespace, name=name),
            aspects=aspects)
        return

    # ----------------------------------------------------------- Secret

    def get_secret_metadata(self, *, name: str, namespace: str,
                            aspects: AspectsKubernetes
                            ) -> Optional[Dict[str, Any]]:
        """
            Read a Secret's ``metadata`` only; its data is dropped here.

            :param name: The Secret name.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: The metadata dict, or ``None`` when absent.
        """
        secret = self._get_or_none(
            path=self._secret_path(namespace=namespace, name=name),
            aspects=aspects)
        if secret is None:
            rtnval = None
            return rtnval
        metadata = secret.get("metadata", None) or {}
        rtnval = dict(metadata)
        return rtnval

    def create_secret(self, *, manifest: Dict[str, Any], namespace: str,
                      aspects: AspectsKubernetes) -> None:
        """
            Create a Secret. The response (which echoes the data) is
            dropped; an API error is re-raised without its response body.

            :param manifest: The Secret manifest (holds the value).
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: ``None``.

            :raises: ``KubernetesApiRequestError`` (409 when it exists).
        """
        stripped: Optional[KubernetesApiRequestError] = None
        try:
            self._request(method="POST",
                          path=self._secret_path(namespace=namespace),
                          aspects=aspects, body=manifest)
        except KubernetesApiRequestError as create_error:
            # The transport's message holds method, path, status and reason
            # only; its body attribute may echo the request, so it is not
            # carried over.
            stripped = KubernetesApiRequestError(
                str(create_error), status=_status_of(create_error),
                reason=str(getattr(create_error, "reason", "")), body=None)

        if stripped is not None:
            # Raised outside the except block so the original error (and its
            # body) is not attached as the context.
            raise stripped
        return

    def delete_secret(self, *, name: str, namespace: str,
                      aspects: AspectsKubernetes) -> None:
        """
            Delete a Secret (absent is success).

            :param name: The Secret name.
            :param namespace: The namespace.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: ``None``.
        """
        self._delete_absent_ok(
            path=self._secret_path(namespace=namespace, name=name),
            aspects=aspects)
        return

    def read_secret_value(self, *, name: str, namespace: str, key: str,
                          aspects: AspectsKubernetes) -> bytes:
        """
            Read and decode one value of a Secret.

            :param name: The Secret name.
            :param namespace: The namespace.
            :param key: The data key.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: The decoded value. Never log it.

            :raises: :class:`LookupError` naming the Secret and key (never
                the value) when it is absent, lacks the key or is empty.
        """
        secret = self._get_or_none(
            path=self._secret_path(namespace=namespace, name=name),
            aspects=aspects)

        encoded = None
        if secret is not None:
            data = secret.get("data", None) or {}
            encoded = data.get(key, None)

        decoded = b""
        if encoded is not None:
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError, TypeError):
                decoded = b""

        if len(decoded) == 0:
            err_msg_lines = ["A Secret the SUNK sub-mode needs is missing, "
                             "lacks its key or holds no valid value."]
            err_msg_lines.append("SECRET: {}/{}".format(namespace, name))
            err_msg_lines.append("KEY: {}".format(key))
            err_msg = os.linesep.join(err_msg_lines)
            raise LookupError(err_msg)

        rtnval = decoded
        return rtnval


__all__ = ["CwSunkKubeApi"]
