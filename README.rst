============================
Code Craft AI Provisioning
============================

The ``codecraftai-provisioning`` package provides the cloud-provisioning layer for the ccai suite. It defines a vendor-neutral model for declaring cloud resources and a set of venue-specific provisioner implementations that can realise those resources on the three major public clouds.

Highlights
==========

- Vendor-neutral ``CloudResourceProfile``, ``CloudDevice``, ``CloudGroup``, ``CloudVenue``, and abstract ``CloudProvisioner`` under ``provisioning/model/cloud/``.
- Concrete provisioners under ``provisioning/venues/``: ``AwsCloudProvisioner``, ``AzureCloudProvisioner``, and ``GoogleCloudProvisioner``.
- Top-level ``ProvisioningEngine`` that drives a provisioning run end-to-end.
- Integrates with ``codecraftai-landscaping`` so cloud-provisioned hosts can be folded into a landscape once they exist.
- Cloud authentication via ``codecraftai-credentials``.
- VPN joins: Tailscale (minted single-use auth keys) and Twingate (D80). For a Twingate join the venue's ``vpn_control_plane`` must be a ``ccai.restclient.twingate.TwingateClient`` (``codecraftai-restclient-twingate>=1.4.0``). Apply creates the Remote Network named by ``vpn_join.network`` if it is missing, and creates one Connector per instance, named from ``hostname_template`` (which must contain ``{run_id}``). cloud-init receives the connector's tokens and runs Twingate's connector setup. Destroy deletes the run's connectors, plus the Remote Network if the run created it and it is empty. With a state store, destroy and re-apply also work from a fresh process. Requirements: the template must contain ``{name}`` and ``{run_id}``; images need apt-get or dnf (not RHEL 7 or Amazon Linux 2); and the Twingate API key must have the "Read, Write & Provision" level. See ``specs/cloud-init-injection/design.md``.

Repository Structure
====================

- ``development/`` - Runtime environment scripts.
- ``repository-setup/`` - Repository homing and setup scripts.
- ``source/packages/`` - Package source code.
- ``source/testroots/testbase/`` - TestBase test roots.
- ``userguide/`` - Standards, conventions, and documentation.

Environment Setup
=================

When working in a Codex container:

.. code-block:: bash

   ./development/setup-agent-container

For local development:

.. code-block:: bash

   ./repository-setup/rehome-repository
   ./development/setup-envrionment

Running Tests
=============

Activate the virtual environment:

.. code-block:: bash

   source .venv/bin/activate

Run TestBase tests (when test roots are populated):

.. code-block:: bash

   testbase testing run --root source/testroots/testbase --includes=ccai --output=./.output

Standards and Conventions
=========================

- Naming conventions: ``userguide/10-02-naming-conventions.rst``
- Code organization: ``userguide/10-01-code-organization.rst``
- Coding standards: ``userguide/10-00-coding-standards.rst``

Additional Resources
====================

- User guide entry point: ``userguide/userguide.rst``
