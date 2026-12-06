"""
    .. module:: pverawapi
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Proxmox VE API calls that restclient-proxmox 1.3.0 does not
               offer (ISO upload / delete, VM config read and write, VM
               firewall options), sent through ``ProxmoxClient.request``
               (D42: raw calls from the venue until the upstream API exists).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import uuid

from typing import Any, Dict, List

from ccai.restclient.proxmox.apigroups.groupsupport import (
    compose_leaf, extract_data, raise_for_status
)
from ccai.restclient.proxmox.apigroups.qemugroup import build_task_handle


def _wait_for_task(*, client: Any, node_name: str, response: Any, data: Any,
                   action: str, aspects: Any) -> None:
    """
        Wait for the task a call started, when the call returned a UPID.

        :param client: The Proxmox client.
        :param node_name: The node the call was sent to.
        :param response: The call's response.
        :param data: The response's ``data`` member.
        :param action: A short description of the call.
        :param aspects: Behaviour control for the client.

        :returns: ``None``.
    """
    if isinstance(data, str) and data.startswith("UPID:"):
        handle = build_task_handle(client=client, node_name=node_name,
                                   response=response, action=action)
        handle.wait(aspects=aspects)
    return


def _multipart_body(*, fields: Dict[str, str], file_field: str,
                    filename: str, payload: bytes) -> tuple:
    """
        Build a ``multipart/form-data`` body.

        :param fields: Plain form fields.
        :param file_field: The name of the file field.
        :param filename: The uploaded file name.
        :param payload: The file content.

        :returns: ``(body, content_type)``.
    """
    boundary = "ccai-{}".format(uuid.uuid4().hex)
    parts: List[bytes] = []
    for name, value in fields.items():
        parts.append("--{}\r\nContent-Disposition: form-data; "
                     "name=\"{}\"\r\n\r\n{}\r\n".format(
                         boundary, name, value).encode("utf-8"))
    parts.append("--{}\r\nContent-Disposition: form-data; name=\"{}\"; "
                 "filename=\"{}\"\r\nContent-Type: application/octet-stream"
                 "\r\n\r\n".format(boundary, file_field,
                                   filename).encode("utf-8"))
    parts.append(payload)
    parts.append("\r\n--{}--\r\n".format(boundary).encode("utf-8"))
    body = b"".join(parts)
    content_type = "multipart/form-data; boundary={}".format(boundary)
    rtnval = (body, content_type)
    return rtnval


def upload_iso(*, client: Any, node_name: str, storage: str, filename: str,
               payload: bytes, aspects: Any) -> str:
    """
        Upload an ISO image to a storage as ``iso`` content
        (``POST /nodes/<node>/storage/<storage>/upload``).

        :param client: The Proxmox client.
        :param node_name: The node the storage is on.
        :param storage: The storage that accepts ``iso`` content.
        :param filename: The ISO file name.
        :param payload: The ISO image.
        :param aspects: Behaviour control for the client.

        :returns: The volume id ``<storage>:iso/<filename>``.
    """
    body, content_type = _multipart_body(fields={"content": "iso"},
                                         file_field="filename",
                                         filename=filename, payload=payload)
    leaf = compose_leaf(parts=["nodes", node_name, "storage", storage,
                               "upload"])
    response = client.request(method="POST", leaf=leaf, form_body=body,
                              headers={"Content-Type": content_type},
                              aspects=aspects)
    data = extract_data(response=response, action="upload iso")
    _wait_for_task(client=client, node_name=node_name, response=response,
                   data=data, action="upload iso", aspects=aspects)
    rtnval = "{}:iso/{}".format(storage, filename)
    return rtnval


def list_iso_volumes(*, client: Any, node_name: str, storage: str,
                     aspects: Any) -> List[str]:
    """
        List the ``iso`` volume ids on a storage.

        :param client: The Proxmox client.
        :param node_name: The node the storage is on.
        :param storage: The storage name.
        :param aspects: Behaviour control for the client.

        :returns: The volume ids.
    """
    leaf = compose_leaf(parts=["nodes", node_name, "storage", storage,
                               "content"])
    response = client.request(method="GET", leaf=leaf,
                              params={"content": "iso"}, aspects=aspects)
    data = extract_data(response=response, action="list iso volumes")
    rtnval: List[str] = []
    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and "volid" in entry:
                rtnval.append(str(entry["volid"]))
    return rtnval


def delete_volume(*, client: Any, node_name: str, storage: str, volid: str,
                  aspects: Any) -> None:
    """
        Delete a volume from a storage.

        :param client: The Proxmox client.
        :param node_name: The node the storage is on.
        :param storage: The storage name.
        :param volid: The volume id.
        :param aspects: Behaviour control for the client.

        :returns: ``None``.
    """
    leaf = compose_leaf(parts=["nodes", node_name, "storage", storage,
                               "content", volid])
    response = client.request(method="DELETE", leaf=leaf, aspects=aspects)
    data = extract_data(response=response, action="delete volume")
    _wait_for_task(client=client, node_name=node_name, response=response,
                   data=data, action="delete volume", aspects=aspects)
    return


def get_vm_config(*, client: Any, node_name: str, vmid: int,
                  aspects: Any) -> Dict[str, Any]:
    """
        Read a QEMU VM config.

        :param client: The Proxmox client.
        :param node_name: The node hosting the VM.
        :param vmid: The VM id.
        :param aspects: Behaviour control for the client.

        :returns: The config dictionary.
    """
    leaf = compose_leaf(parts=["nodes", node_name, "qemu", str(vmid),
                               "config"])
    response = client.request(method="GET", leaf=leaf, aspects=aspects)
    data = extract_data(response=response, action="get vm config")
    rtnval = data if isinstance(data, dict) else {}
    return rtnval


def update_vm_config(*, client: Any, node_name: str, vmid: int,
                     changes: Dict[str, Any], aspects: Any) -> None:
    """
        Set QEMU VM config keys (``PUT .../qemu/<vmid>/config``).

        :param client: The Proxmox client.
        :param node_name: The node hosting the VM.
        :param vmid: The VM id.
        :param changes: The config keys to set.
        :param aspects: Behaviour control for the client.

        :returns: ``None``.
    """
    leaf = compose_leaf(parts=["nodes", node_name, "qemu", str(vmid),
                               "config"])
    response = client.request(method="PUT", leaf=leaf, form_body=changes,
                              aspects=aspects)
    raise_for_status(response=response, action="update vm config")
    return


def set_vm_firewall_options(*, client: Any, node_name: str, vmid: int,
                            options: Dict[str, Any], aspects: Any) -> None:
    """
        Set a VM's firewall options
        (``PUT .../qemu/<vmid>/firewall/options``).

        :param client: The Proxmox client.
        :param node_name: The node hosting the VM.
        :param vmid: The VM id.
        :param options: The options (``enable``, ``policy_in`` ...).
        :param aspects: Behaviour control for the client.

        :returns: ``None``.
    """
    leaf = compose_leaf(parts=["nodes", node_name, "qemu", str(vmid),
                               "firewall", "options"])
    response = client.request(method="PUT", leaf=leaf, form_body=options,
                              aspects=aspects)
    raise_for_status(response=response, action="set vm firewall options")
    return


def with_property(*, value: str, key: str, setting: str) -> str:
    """
        Set one ``key=value`` entry of a Proxmox property string (``net0``).

        :param value: The property string.
        :param key: The entry key.
        :param setting: The entry value.

        :returns: The updated property string.
    """
    entries = [part for part in value.split(",") if len(part) > 0]
    replaced = False
    out: List[str] = []
    for entry in entries:
        name, _, _ = entry.partition("=")
        if name == key:
            out.append("{}={}".format(key, setting))
            replaced = True
        else:
            out.append(entry)
    if replaced is not True:
        out.append("{}={}".format(key, setting))
    rtnval = ",".join(out)
    return rtnval


__all__ = ["delete_volume", "get_vm_config", "list_iso_volumes",
           "set_vm_firewall_options", "update_vm_config", "upload_iso",
           "with_property"]
